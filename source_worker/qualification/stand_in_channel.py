"""A stand-in for an account host's tool channel, to record a protocol server on one machine.

Beside an account host the recorder's `ToolCaller` is the host's channel. `Channel`
stands in for it over a server that needs no credential, started as a local process:

    RECORD_SERVER_COMMAND='["node", "server.js"]' \
    python source_worker/qualification/record_mapped.py --caller stand_in_channel:local ...

It lists the server's tools as advertised, refuses a result over its size cap, and
refuses as a channel does when the account needs a sign-in, the server is not enabled
or a tool is not allowed. Each refusal is a `ReaderError` with the reader's code and no
text of any host. The package never imports this module.
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from loom_source_worker.mapping import canonical
from loom_source_worker.sync_types import ReaderError, ToolCaller, ToolDefinition, ToolResult
from record_mapped import definition

# The stand-in's cap on one result: its text blocks and its structured content.
MAX_RESULT_BYTES = 1_000_000


class Stdio:
    """`ToolCaller` over a protocol server started as a local process, which reads and
    writes one JSON-RPC message a line. A call waits for its answer on the pipe, so no
    deadline ends it. The process ends with the one that started it."""

    def __init__(self, command: Sequence[str]) -> None:
        self._command = list(command)
        self._process: subprocess.Popen[bytes] | None = None
        self._sent = 0

    def _write(self, message: dict[str, Any]) -> None:
        assert self._process is not None and self._process.stdin is not None
        self._process.stdin.write(json.dumps(message).encode() + b"\n")
        self._process.stdin.flush()

    def _answer(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._process is None:
            self._process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            atexit.register(self._process.terminate)
            client = {"name": "record-mapped", "version": "0"}
            hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client}
            self._answer("initialize", hello)
            self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert self._process.stdout is not None
        self._sent += 1
        self._write({"jsonrpc": "2.0", "id": self._sent, "method": method, "params": params})
        while line := self._process.stdout.readline():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == self._sent:
                result = message.get("result")
                if not isinstance(result, dict):
                    # A JSON-RPC error is no tool result.
                    raise ReaderError("protocol")
                return result
        raise ReaderError("upstream_unavailable")

    async def list_tools(self) -> list[ToolDefinition]:
        tools: list[ToolDefinition] = []
        params: dict[str, Any] = {}
        while True:
            page = self._answer("tools/list", params)
            tools += map(definition, page["tools"])
            if not page.get("nextCursor"):
                return tools
            params = {"cursor": page["nextCursor"]}

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        result = self._answer("tools/call", {"name": name, "arguments": arguments})
        texts = [block["text"] for block in result.get("content", []) if block["type"] == "text"]
        return ToolResult(result.get("structuredContent"), texts, result.get("isError") is True)


@dataclass
class Channel:
    """`ToolCaller` between a reader and `server`, as an account host's channel stands
    between them. `signed_in`: the account has a credential the channel can add.
    `enabled`: the server is turned on for the agent. `refused_tools`: the tools the
    host's policy does not allow; they are still listed."""

    server: ToolCaller
    max_result_bytes: int = MAX_RESULT_BYTES
    signed_in: bool = True
    enabled: bool = True
    refused_tools: frozenset[str] = frozenset()

    def _admit(self) -> None:
        if not self.enabled:
            raise ReaderError("server_off")
        if not self.signed_in:
            raise ReaderError("reconnect_required")

    async def list_tools(self) -> list[ToolDefinition]:
        self._admit()
        return await self.server.list_tools()

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        self._admit()
        if name in self.refused_tools:
            raise ReaderError("tool_not_allowed")
        result = await self.server.call_tool(name, arguments, deadline=deadline)
        size = sum(len(text.encode()) for text in result.texts)
        if result.structured is not None:
            size += len(canonical(result.structured))
        if size > self.max_result_bytes:
            # The channel carries no part of a result over its cap.
            raise ReaderError("too_large")
        return result


def local() -> Channel:
    """The channel over the server whose command line `RECORD_SERVER_COMMAND` holds,
    as a JSON list. The server reads its own settings from the environment."""
    return Channel(Stdio(json.loads(os.environ["RECORD_SERVER_COMMAND"])))
