"""The Python SDK gives an op the attempt timeout the server declares for it
(`Operation.client_timeout_s`) while its caller set none, as the TypeScript SDK does."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from loom import Agent, Datapack, SyncAgent
from loom.erasure import ErasureClient
from loom.ops import OPS
from loom.reference_client import ReferenceClient
from loom.transport import Transport

from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S
from server.operations.registry import ALL_OPERATIONS

_Sent = list[tuple[float, float]]


def _recorder(seen: _Sent) -> httpx.MockTransport:
    """A transport that records each request's (read, connect) timeout."""

    def handler(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions["timeout"]
        seen.append((timeout["read"], timeout["connect"]))
        return httpx.Response(200, json={})

    return httpx.MockTransport(handler)


def _timeouts(agent: Agent, send: Callable[[Agent], Awaitable[Any]]) -> _Sent:
    """The (read, connect) timeout each request `send` makes went out with."""
    seen: _Sent = []

    async def go() -> None:
        agent.transport._client._transport = _recorder(seen)
        await send(agent)
        await agent.close()

    asyncio.run(go())
    return seen


def _calls(*calls: tuple[str, float | None]) -> Callable[[Agent], Awaitable[None]]:
    async def send(agent: Agent) -> None:
        for op, timeout_s in calls:
            await agent.call(op, _BODIES[op], timeout_s=timeout_s)

    return send


_BODIES = {"memory.redact": {"memory_id": "m", "version": 1}, "memory.get": {"memory_key": "k"}}
_CLIENT = {"base_url": "http://x", "api_key": "k", "auto_run": False}


def _agent(**kw: Any) -> Agent:
    return Agent("acme", "support", "assistant", **_CLIENT, **kw)


def test_an_op_that_declares_a_timeout_waits_that_long_for_its_answer() -> None:
    sent = _timeouts(_agent(), _calls(("memory.redact", None), ("memory.get", None)))
    assert sent == [(PUBLISHER_WAIT_TIMEOUT_S, 60), (60, 60)]


def test_a_timeout_the_caller_set_applies_to_every_op() -> None:
    sent = _timeouts(_agent(timeout_s=45), _calls(("memory.redact", None), ("memory.get", None)))
    assert sent == [(45, 45), (45, 45)]
    assert _timeouts(_agent(), _calls(("memory.redact", 7.0))) == [(7, 7)]


async def _erase_and_export(agent: Agent) -> None:
    erasure, subject = ErasureClient(agent), {"scope_type": "user_id", "scope_value": "u"}
    await erasure.request(**subject, requester="r")
    await erasure.export(**subject, requester="r")


def test_an_erasure_and_an_export_take_the_declared_or_the_callers_timeout() -> None:
    sent = _timeouts(_agent(), _erase_and_export)
    assert sent == [(PUBLISHER_WAIT_TIMEOUT_S, 60), (300, 60)]
    assert _timeouts(_agent(timeout_s=90), _erase_and_export) == [(90, 90)] * 2


def test_a_sync_agent_and_a_datapacks_agent_leave_an_unset_timeout_unset() -> None:
    seen: _Sent = []
    with SyncAgent("acme", "support", "assistant", **_CLIENT) as sync:
        sync.transport._client._transport = _recorder(seen)
        sync.memory.redact("m", 1)
    assert seen == [(PUBLISHER_WAIT_TIMEOUT_S, 60)]
    spawned = Datapack("acme", "support", **_CLIENT).agent("assistant")
    assert _timeouts(spawned, _calls(("memory.redact", None))) == [(PUBLISHER_WAIT_TIMEOUT_S, 60)]


def _reference_timeouts(transport: Transport | None = None, **kw: Any) -> _Sent:
    """The timeouts a `ReferenceClient` sends `erasure.request` and `memory.get` with,
    through its own transport or `transport`."""
    seen: _Sent = []

    async def go() -> None:
        async with ReferenceClient(
            "acme",
            "support",
            consumer="t",
            base_url="http://x",
            api_key="k",
            transport=transport,
            **kw,
        ) as client:
            client._transport._client._transport = _recorder(seen)
            await client.call("erasure.request", {"scope_type": "user_id", "scope_value": "u"})
            await client.call("memory.get", {"memory_key": "k"})
        if transport is not None:
            await transport.close()

    asyncio.run(go())
    return seen


def test_the_reference_client_waits_the_longer_of_its_own_and_the_declared_timeout() -> None:
    assert _reference_timeouts() == [(PUBLISHER_WAIT_TIMEOUT_S, 60), (30, 30)]
    assert _reference_timeouts(timeout_s=600) == [(600, 600), (600, 600)]
    # A transport the caller built is sent the longer timeout itself, whatever its own.
    injected = _reference_timeouts(Transport("http://x", "k", 10), timeout_s=100)
    assert injected == [(PUBLISHER_WAIT_TIMEOUT_S,) * 2, (100, 100)]


def test_the_op_table_carries_every_declared_timeout() -> None:
    declared = {op.name: op.client_timeout_s for op in ALL_OPERATIONS if op.client_timeout_s}
    assert declared
    assert {name: s.client_timeout_s for name, s in OPS.items() if s.client_timeout_s} == declared
