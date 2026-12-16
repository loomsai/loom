"""The Review queue's counts of one scope, read over HTTP, MCP, the Python SDK and the
command line, agree: `conflicts.list` with `count_only` (open conflicts as `total`, pending
proposals as `proposals`) and `memory.proposals` with `count_only` (pending proposals as
`total`), each inside the caller's read scope.

The scope is fixed: rows of `loom.memory` written directly, so the numbers are known. A
`conflicts.list` count comes from the answering process's cache unless the call passes
`fresh`, which the MCP listing does not offer. In each test MCP therefore reads first, in
an org no process has counted, and the other clients ask for a fresh count.

Skips without LOOM_BASE_URL and without an explicit ClickHouse target
(tests/integration/conftest.py). No provider is called."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from loom import Agent

from tests.integration._resources import unique_org

NS, OTHER = "review", "other"
BASE_AT = datetime(2026, 1, 1, tzinfo=UTC)
# The rows a count may include, by user: (conflicted, proposed).
_COUNTED = {"u1": (2, 1), "u2": (2, 2), "-": (1, 1)}
# What a token on the whole namespace counts, and a token pinned to `u1`: (total, proposals).
WHOLE, PINNED = (5, 4), (2, 1)

Counts = tuple[int, int]


class _Queue:
    """One fresh org whose namespace `review` holds the fixed rows, a token on the whole
    namespace and one pinned to user `u1`."""

    def __init__(self, base_url: str, ch: Any, mint: Callable[..., str]) -> None:
        self.base_url, self.ch = base_url, ch
        self.org = unique_org("review-counts")
        self.whole = mint(org=self.org, namespaces=[NS], roles=["admin"])
        self.pinned = mint(
            org=self.org, namespaces=[NS], roles=["admin"], read_scope="own_user", read_user_id="u1"
        )
        self._written = 0
        for user, (conflicted, proposed) in _COUNTED.items():
            for status, n in (("conflicted", conflicted), ("proposed", proposed)):
                for _ in range(n):
                    self.row(status, user)
        # Rows no count may include, all of `u1`: three other statuses, two tombstoned
        # rows, and two rows of another namespace.
        for status in ("active", "rejected", "superseded"):
            self.row(status, "u1")
        for status in ("conflicted", "proposed"):
            self.row(status, "u1", tombstoned=True)
            self.row(status, "u1", namespace=OTHER)

    def row(self, status: str, user: str, *, namespace: str = NS, tombstoned: bool = False) -> None:
        """A row of `loom.memory` written directly, with an actor and a content hash as
        a written row holds them."""
        self._written += 1
        at = BASE_AT + timedelta(seconds=self._written)
        key = f"{status}_{self._written}"
        columns = {
            "org": self.org,
            "namespace": namespace,
            "agent": "bot",
            "user_id": user,
            "session_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "value": f"stored value of {key}",
            "version": 1,
            "created_at": at,
            "updated_at": at,
            "memory_id": str(uuid.uuid4()),
            "status": status,
            "tombstoned_at": at if tombstoned else None,
            "actor": "process:writer",
            "content_sha256": f"{self._written:064x}",
        }
        self.ch.insert("loom.memory", [list(columns.values())], column_names=list(columns))

    def scope(self) -> dict[str, str]:
        return {"org": self.org, "namespace": NS}

    async def post(self, op: str, token: str, **body: Any) -> httpx.Response:
        async with httpx.AsyncClient(base_url=self.base_url, timeout=60) as http:
            return await http.post(
                f"/v1/{op}",
                json={**self.scope(), **body},
                headers={"Authorization": f"Bearer {token}"},
            )

    async def http(self, op: str, token: str, **body: Any) -> dict[str, Any]:
        r = await self.post(op, token, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def over_http(self, token: str) -> Counts:
        answer = await self.http("conflicts.list", token, count_only=True, fresh=True)
        return answer["total"], answer["proposals"]

    async def over_mcp(self, token: str) -> Counts:
        """`conflicts.list` through `loom_op`, which every toolset but the assistant's
        routes, with the arguments the MCP listing offers: no `fresh`."""
        call = {
            "name": "loom_op",
            "arguments": {
                "op": "conflicts.list",
                "arguments": {**self.scope(), "count_only": True},
            },
        }
        async with httpx.AsyncClient(base_url=self.base_url, timeout=60) as http:
            r = await http.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is not True, result
        counted = result["structuredContent"]
        return counted["total"], counted["proposals"]

    def sdk(self, token: str) -> Agent:
        return Agent(
            org=self.org, namespace=NS, agent="reviewer", base_url=self.base_url, api_key=token
        )

    async def over_sdk(self, token: str) -> Counts:
        async with self.sdk(token) as agent:
            answer = await agent.client.conflicts.list({"count_only": True, "fresh": True})
        return answer["total"], answer["proposals"]

    async def pending(self, token: str) -> tuple[int, int]:
        """`memory.proposals` with `count_only`: its `total` over HTTP and through the SDK."""
        async with self.sdk(token) as agent:
            through_sdk = await agent.client.memory.proposals({"count_only": True})
        over_http = await self.http("memory.proposals", token, count_only=True)
        return over_http["total"], through_sdk["total"]


@pytest.fixture
def queue(control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]) -> _Queue:
    return _Queue(control_plane_url, ch_client, mint_test_token)


@pytest.fixture
def loom(
    queue: _Queue,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> Callable[..., Any]:
    """Runs `loom <argv>` on the queue's namespace with `token` and answers its exit
    status and what it printed. No stored sign-in is read."""
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    from loom import cli

    where = ["--org", queue.org, "--namespace", NS, "--server", queue.base_url]

    async def run(token: str, *argv: str) -> tuple[int, str, str]:
        monkeypatch.setenv("LOOM_API_KEY", token)
        capsys.readouterr()
        code = await asyncio.to_thread(cli.main, [*argv, *where], "loom")
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    return run


_COUNT = ("call", "conflicts.list", "count_only:=true", "fresh:=true")


async def test_http_mcp_and_the_python_sdk_read_one_count(queue: _Queue) -> None:
    """Fails when a client answers another number than the rows written or leaves a
    field out, when the two reads disagree on the pending proposals, or when a count
    asked for as `fresh` is served from the cache."""
    # MCP first: the first count of this scope, so not another client's cached one.
    assert await queue.over_mcp(queue.whole) == WHOLE
    assert await queue.over_http(queue.whole) == WHOLE
    assert await queue.over_sdk(queue.whole) == WHOLE
    assert await queue.pending(queue.whole) == (WHOLE[1], WHOLE[1])

    # One more pending proposal before each read, written with no decision, so nothing
    # drops a cached count: a fresh count holds the row written since the count before.
    queue.row("proposed", "u2")
    assert await queue.over_http(queue.whole) == (WHOLE[0], WHOLE[1] + 1)
    queue.row("proposed", "u2")
    assert await queue.over_sdk(queue.whole) == (WHOLE[0], WHOLE[1] + 2)


async def test_the_command_line_prints_the_same_count(
    queue: _Queue, loom: Callable[..., Any]
) -> None:
    """Fails when `loom call`, `loom proposals list` or `loom curator status` prints
    another number than HTTP answered."""
    assert await queue.over_mcp(queue.whole) == WHOLE
    total, proposals = await queue.over_http(queue.whole)
    assert (total, proposals) == WHOLE

    code, out, err = await loom(queue.whole, *_COUNT)
    assert code == 0, err
    counted = json.loads(out)
    assert (counted["total"], counted["proposals"]) == (total, proposals)

    code, out, err = await loom(queue.whole, "proposals", "list")
    assert code == 0, err
    assert f"{proposals} pending" in out.splitlines()

    code, out, err = await loom(queue.whole, "curator", "status")
    assert code == 0, err
    assert any(line.startswith(f"proposals: {proposals} pending") for line in out.splitlines())


async def test_a_narrowed_tokens_count_leaves_out_rows_outside_its_scope(
    queue: _Queue, loom: Callable[..., Any]
) -> None:
    """Fails when a count, on any client, includes a row of another user, a row under
    no user, a tombstoned row or a row of another namespace, or when `curator.status`
    answers a narrowed token with a count."""
    assert await queue.over_mcp(queue.pinned) == PINNED
    assert await queue.over_http(queue.pinned) == PINNED
    assert await queue.over_sdk(queue.pinned) == PINNED
    code, out, err = await loom(queue.pinned, *_COUNT)
    assert code == 0, err
    counted = json.loads(out)
    assert (counted["total"], counted["proposals"]) == PINNED

    assert await queue.pending(queue.pinned) == (PINNED[1], PINNED[1])
    code, out, err = await loom(queue.pinned, "proposals", "list")
    assert code == 0, err
    assert f"{PINNED[1]} pending" in out.splitlines()

    # `curator.status` cannot keep its answer inside the token's read scope: it refuses
    # and serves no count.
    refused = await queue.post("curator.status", queue.pinned)
    assert refused.status_code == 403, refused.text[:400]
    assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    code, out, err = await loom(queue.pinned, "curator", "status")
    assert code != 0 and err.strip() != ""
    assert [line for line in out.splitlines() if line.startswith("proposals:")] == []

    # Control: the rows left out exist, and the scope is what left them out.
    assert await queue.over_http(queue.whole) == WHOLE
