"""Tests read a recording through the recorder, which owns the recorded layout. The
watch tests script an upstream whose notification stream stays open."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "qualification"))


class _Events(httpx.AsyncByteStream):
    """A response body that yields each chunk when it is pushed and ends on None."""

    def __init__(self, chunks: asyncio.Queue[bytes | None]) -> None:
        self.chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while (chunk := await self.chunks.get()) is not None:
            yield chunk


class NotifyingUpstream(httpx.AsyncBaseTransport):
    """A scripted MCP resource server that names a session, opens the notification
    stream a GET asks for and sends each event when a test pushes it. The HTTP client's
    stock in-process transport buffers a response until it ends, so it cannot script a
    stream that stays open. Every JSON-RPC method that arrives is recorded."""

    def __init__(self, token: str) -> None:
        self.token = token
        # What the server advertises when a session opens; a test may replace it.
        self.capabilities: dict[str, Any] = {"resources": {"subscribe": True, "listChanged": True}}
        # The session the server names when one opens; None names none.
        self.session: str | None = "scripted-session"
        # The server's answer to the stream's GET: 200 opens it, 405 refuses it. The
        # answer waits for `stream_gate` when a test sets one.
        self.stream_status = 200
        self.stream_gate: asyncio.Event | None = None
        # JSON-RPC methods in the order they arrived, and the other HTTP methods.
        self.methods: list[str] = []
        self.http: list[str] = []
        # Each subscription request: "+" or "-" and the address. `requested` is set
        # when one arrives.
        self.subscriptions: list[str] = []
        self.requested = asyncio.Event()
        # Addresses whose subscribe request the server answers with an error.
        self.refused: set[str] = set()
        # The reply to an address's subscribe or unsubscribe request waits for its event.
        self.held: dict[str, asyncio.Event] = {}
        self.streams: list[asyncio.Queue[bytes | None]] = []

    def _send(self, message: dict[str, Any]) -> None:
        frame = f"event: message\ndata: {json.dumps(message)}\n\n".encode()
        for stream in self.streams:
            stream.put_nowait(frame)

    def notify(self, uri: str) -> None:
        """Say on every open stream that the resource at `uri` changed."""
        notice = {"method": "notifications/resources/updated", "params": {"uri": uri}}
        self._send({"jsonrpc": "2.0", **notice})

    def notify_list_changed(self) -> None:
        self._send({"jsonrpc": "2.0", "method": "notifications/resources/list_changed"})

    def count(self, method: str) -> int:
        return self.methods.count(method)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.headers["authorization"] != "Bearer " + self.token:
            # A token the server does not accept, such as one the account replaced.
            return httpx.Response(401)
        if request.method == "GET":
            self.http.append("GET")
            if self.stream_gate is not None:
                await self.stream_gate.wait()
            if self.stream_status != 200:
                return httpx.Response(self.stream_status)
            self.streams.append(asyncio.Queue())
            headers = {"content-type": "text/event-stream"}
            return httpx.Response(200, headers=headers, stream=_Events(self.streams[-1]))
        if request.method == "DELETE":
            self.http.append("DELETE")
            for stream in self.streams:
                stream.put_nowait(None)
            self.streams.clear()
            return httpx.Response(200)
        body = json.loads(await request.aread())
        method = body.get("method")
        if method is None or "id" not in body:
            # A reply to the server, or a notification: neither is answered.
            self.methods.extend([method] if method else [])
            return httpx.Response(202)
        self.methods.append(method)
        params = body.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": self.capabilities,
                "serverInfo": {"name": "scripted", "version": "1"},
            }
            named = {"mcp-session-id": self.session} if self.session else {}
            return self._reply(body["id"], result, named)
        if method == "ping":
            return self._reply(body["id"], {})
        if method in ("resources/subscribe", "resources/unsubscribe"):
            uri = params["uri"]
            self.subscriptions.append(("+" if method.endswith("/subscribe") else "-") + uri)
            self.requested.set()
            if uri in self.held:
                await self.held[uri].wait()
            if method.endswith("/subscribe") and uri in self.refused:
                return self._reply(body["id"], error={"code": -32002, "message": "refused"})
            return self._reply(body["id"], {})
        return self._reply(body["id"], error={"code": -32601, "message": "not scripted"})

    @staticmethod
    def _reply(
        request_id: int,
        result: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        error: dict[str, Any] | None = None,
    ) -> httpx.Response:
        answer = {"error": error} if error is not None else {"result": result}
        content = json.dumps({"jsonrpc": "2.0", "id": request_id, **answer}).encode()
        return httpx.Response(
            200, content=content, headers={"content-type": "application/json", **(headers or {})}
        )


@pytest.fixture
def notifying_upstream() -> type[NotifyingUpstream]:
    """The scripted server's class: a test builds one with its account's token."""
    return NotifyingUpstream
