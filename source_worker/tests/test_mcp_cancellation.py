"""Cancellation, deadlines and refusals drain the HTTP work a client owns before it
returns, and never reach another client."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
import pytest
from loom_source_worker import mcp_client as source

ENDPOINT = "https://source.example/mcp"
IDENTITY = "doc://workspace/one"
TEXT = "selected body"
STRING = {"type": "string", "maxLength": 2048}
INPUT = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"id": STRING},
    "required": ["id"],
}
OUTPUT = {
    "type": "object",
    "additionalProperties": False,
    "properties": {name: STRING for name in ("id", "uri", "title", "text")},
    "required": ["id", "uri", "title", "text"],
}


async def access() -> None:
    return None


async def pin(host: str) -> ipaddress.IPv6Address:
    return ipaddress.IPv6Address("2600::10")


@dataclass
class ManualClock:
    """The loop's clock, moved only by the test."""

    t: float

    def monotonic(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@dataclass
class HTTPFixture:
    kind: str
    block: bool = True
    phase: str = "headers"
    hold_cleanup: bool = False
    block_initialize: bool = False
    started: asyncio.Event = field(default_factory=asyncio.Event)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    reads: int = 0
    requests: int = 0
    closing: asyncio.Event = field(default_factory=asyncio.Event)
    cleanup_release: asyncio.Event = field(default_factory=asyncio.Event)
    pool_closed: asyncio.Event = field(default_factory=asyncio.Event)
    pool_closes: int = 0

    async def cleanup(self) -> None:
        self.closing.set()
        if self.hold_cleanup:
            await self.cleanup_release.wait()
        self.stopped.set()

    def config(self) -> source.MCPSourceConfig:
        mapping = source.MCPToolMapping("read_document", INPUT, OUTPUT, "id")
        return source.MCPSourceConfig(
            ENDPOINT,
            read=mapping if self.kind == "tools" else None,
            limits=source.MCPLimits(timeout_seconds=5, request_seconds=2),
        )

    async def reply(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if request.method == "GET":
            return httpx.Response(405)
        payload = json.loads(await request.aread())
        method = payload["method"]
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            if self.block_initialize:
                self.started.set()
                try:
                    await self.release.wait()
                finally:
                    await self.cleanup()
            result = {
                "protocolVersion": "2025-11-25",
                "capabilities": {self.kind: {}},
                "serverInfo": {"name": "synthetic", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [{"name": "read_document", "inputSchema": INPUT, "outputSchema": OUTPUT}]
            }
        elif method in {"resources/read", "tools/call"}:
            self.reads += 1
            if self.phase != "headers":
                return httpx.Response(
                    200,
                    stream=ReadStream(self, payload["id"]),
                    headers={
                        "content-type": "text/event-stream"
                        if self.phase == "sse"
                        else "application/json"
                    },
                )
            self.started.set()
            try:
                if self.block:
                    await self.release.wait()
                result = self.document()
            finally:
                await self.cleanup()
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    def document(self) -> dict[str, Any]:
        if self.kind == "resources":
            return {"contents": [{"uri": IDENTITY, "text": TEXT}]}
        return {
            "content": [],
            "structuredContent": {"id": IDENTITY, "uri": IDENTITY, "title": "One", "text": TEXT},
        }

    def client(self) -> source.MCPSourceClient:
        return source.MCPSourceClient(
            self.config(),
            None,
            validate_access=access,
            _transport=FixtureTransport(self),
        )


class ReadStream(httpx.AsyncByteStream):
    def __init__(self, fixture: HTTPFixture, request_id: int) -> None:
        self.fixture, self.request_id = fixture, request_id

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.fixture.started.set()
        if self.fixture.block:
            await self.fixture.release.wait()
        body = json.dumps(
            {"jsonrpc": "2.0", "id": self.request_id, "result": self.fixture.document()}
        ).encode()
        yield b"event: message\ndata: " + body + b"\n\n" if self.fixture.phase == "sse" else body

    async def aclose(self) -> None:
        await self.fixture.cleanup()


class FixtureTransport(httpx.MockTransport):
    def __init__(self, fixture: HTTPFixture) -> None:
        super().__init__(fixture.reply)
        self.fixture = fixture

    async def aclose(self) -> None:
        await super().aclose()
        self.fixture.pool_closes += 1
        self.fixture.pool_closed.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
@pytest.mark.parametrize("phase", ["headers", "json", "sse"])
async def test_cancelled_read_drains_http_before_context_close(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    phase: str,
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture(kind, phase=phase)
    async with fixture.client() as remote:
        task = asyncio.create_task(remote.read(IDENTITY))
        try:
            await asyncio.wait_for(fixture.started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # Capture the invariant before either releasing upstream or closing the client.
            stopped_inside_open_context = fixture.stopped.is_set()
            assert task.cancelled()
            assert fixture.pool_closed.is_set()
            before = fixture.reads
            with pytest.raises(source.MCPSourceError, match="closed"):
                await remote.read(IDENTITY)
            assert fixture.reads == before
        finally:
            fixture.release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert stopped_inside_open_context, "cancelled read left its owned HTTP request running"
    assert fixture.pool_closes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
@pytest.mark.parametrize("phase", ["headers", "json", "sse"])
async def test_an_uninterrupted_read_returns_its_document(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    phase: str,
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture(kind, block=False, phase=phase)
    async with fixture.client() as remote:
        evidence = await remote.read(IDENTITY)
        assert (evidence.resource_id, evidence.text) == (IDENTITY, TEXT)
        assert fixture.stopped.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_repeated_cancellation_still_awaits_stream_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture(kind, phase="sse", hold_cleanup=True)
    async with fixture.client() as remote:
        task = asyncio.create_task(remote.read(IDENTITY))
        try:
            await asyncio.wait_for(fixture.started.wait(), timeout=1)
            task.cancel()
            await asyncio.wait_for(fixture.closing.wait(), timeout=1)
            assert not task.done()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert not fixture.stopped.is_set()
            fixture.cleanup_release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert fixture.stopped.is_set()
            assert fixture.pool_closed.is_set()
        finally:
            fixture.release.set()
            fixture.cleanup_release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_terminal_cancellation_does_not_stop_another_client(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    cancelled, neighbor = HTTPFixture(kind), HTTPFixture(kind)
    async with cancelled.client() as first, neighbor.client() as second:
        first_task = asyncio.create_task(first.read(IDENTITY))
        second_task = asyncio.create_task(second.read(IDENTITY))
        try:
            await asyncio.wait_for(cancelled.started.wait(), timeout=1)
            await asyncio.wait_for(neighbor.started.wait(), timeout=1)
            first_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first_task
            assert cancelled.stopped.is_set()
            assert not second_task.done()
            assert not neighbor.stopped.is_set()
            assert not neighbor.pool_closed.is_set()
            neighbor.release.set()
            evidence = await second_task
            assert evidence.text == TEXT
        finally:
            cancelled.release.set()
            neighbor.release.set()
            for task in (first_task, second_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(first_task, second_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_cancellation_during_initialize_drains_lifecycle_owner(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture(kind, block_initialize=True)

    async def opening() -> None:
        async with fixture.client():
            pytest.fail("a blocked initialize unexpectedly completed")

    task = asyncio.create_task(opening())
    try:
        await asyncio.wait_for(fixture.started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert fixture.stopped.is_set()
        assert fixture.pool_closed.is_set()
        assert fixture.reads == 0
    finally:
        fixture.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_idle_session_deadline_closes_pool_before_context_exit(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    monkeypatch.setattr(loop, "time", clock.monotonic)
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture(kind, block=False)
    closed_inside = False
    exit_failure = None
    try:
        async with fixture.client() as remote:
            clock.advance(6)
            # All fixture I/O is ready; let the expired timer and SDK cleanup run.
            for _ in range(100):
                await asyncio.sleep(0)
                if fixture.pool_closed.is_set():
                    break
            closed_inside = fixture.pool_closed.is_set()
            if closed_inside:
                with pytest.raises(source.MCPSourceError) as refusal:
                    await remote.read(IDENTITY)
                assert refusal.value.code == "timeout"
                assert fixture.reads == 0
    except source.MCPSourceError as error:
        exit_failure = error.code
    assert closed_inside, "the session deadline left its idle HTTP pool open"
    assert exit_failure is None, "cleanup repeated an already reported deadline refusal"
    assert fixture.pool_closes == 1


class HeartbeatStream(ReadStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        fixture = self.fixture
        assert isinstance(fixture, HeartbeatFixture)
        fixture.started.set()
        while not fixture.release.is_set():
            fixture.beats += 1
            yield b": keepalive\n\n" if fixture.phase == "sse" else b" "
            await asyncio.sleep(0.01)


@dataclass
class HeartbeatFixture(HTTPFixture):
    beats: int = 0

    async def reply(self, request: httpx.Request) -> httpx.Response:
        response = await super().reply(request)
        if request.method == "POST":
            payload = json.loads(await request.aread())
            if payload["method"] in {"resources/read", "tools/call"}:
                response.stream = HeartbeatStream(self, payload["id"])
        return response


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
@pytest.mark.parametrize("phase", ["json", "sse"])
async def test_active_request_deadline_joins_http_before_return(
    monkeypatch: pytest.MonkeyPatch, kind: str, phase: str
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HeartbeatFixture(kind, phase=phase)
    config = fixture.config()
    config = replace(config, limits=replace(config.limits, request_seconds=0.5))
    async with source.MCPSourceClient(
        config, None, validate_access=access, _transport=FixtureTransport(fixture)
    ) as remote:
        try:
            with pytest.raises(source.MCPSourceError) as refusal:
                await remote.read(IDENTITY)
            assert refusal.value.code == "timeout"
            assert fixture.beats >= 2
            assert fixture.stopped.is_set(), "request deadline left its HTTP stream active"
            assert fixture.pool_closed.is_set()
            beats, reads = fixture.beats, fixture.reads
            await asyncio.sleep(0.03)
            assert fixture.beats == beats
            with pytest.raises(source.MCPSourceError, match="timeout"):
                await remote.read(IDENTITY)
            assert fixture.reads == reads
        finally:
            fixture.release.set()
    assert fixture.pool_closes == 1


class RefusalStream(httpx.AsyncByteStream):
    def __init__(self, closed: asyncio.Event) -> None:
        self.closed = closed

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b""

    async def aclose(self) -> None:
        self.closed.set()


@dataclass
class StatefulFixture(HTTPFixture):
    refusal_closed: asyncio.Event = field(default_factory=asyncio.Event)
    background_status: int = 403
    background_media: str = "text/event-stream"

    async def reply(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            await self.started.wait()
            return httpx.Response(
                self.background_status,
                stream=RefusalStream(self.refusal_closed),
                headers={
                    "content-type": self.background_media,
                    "x-private-upstream": "synthetic-private-header",
                },
            )
        response = await super().reply(request)
        if json.loads(await request.aread())["method"] == "initialize":
            response.headers["mcp-session-id"] = "synthetic-session"
        return response


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
@pytest.mark.parametrize("repeat", [False, True])
async def test_background_refusal_preserves_cancel_and_joins_cleanup(
    monkeypatch: pytest.MonkeyPatch, kind: str, repeat: bool
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = StatefulFixture(kind, phase="sse", hold_cleanup=repeat)
    async with fixture.client() as remote:
        task = asyncio.create_task(remote.read(IDENTITY))
        try:
            await asyncio.wait_for(fixture.started.wait(), 1)
            await asyncio.wait_for(fixture.refusal_closed.wait(), 1)
            assert remote._transport is not None and remote._transport.failure == "denied"
            task.cancel("original caller cancellation")
            if repeat:
                await asyncio.wait_for(fixture.closing.wait(), 1)
                task.cancel("second caller cancellation")
                await asyncio.sleep(0)
                assert not task.done()
                assert not fixture.pool_closed.is_set()
                fixture.cleanup_release.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
            assert cancelled.value.args == ("original caller cancellation",)
            assert task.cancelled()
            assert fixture.stopped.is_set()
            assert fixture.pool_closed.is_set()
            with pytest.raises(source.MCPSourceError, match="^MCP source closed$"):
                await remote.read(IDENTITY)
        finally:
            fixture.release.set()
            fixture.cleanup_release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert fixture.pool_closes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
@pytest.mark.parametrize("cancel_cleanup", [False, True])
async def test_request_deadline_waits_for_finalizer_despite_repeated_cancel(
    monkeypatch: pytest.MonkeyPatch, kind: str, cancel_cleanup: bool
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HeartbeatFixture(kind, phase="sse", hold_cleanup=True)
    config = fixture.config()
    config = replace(config, limits=replace(config.limits, request_seconds=0.5))
    async with source.MCPSourceClient(
        config, None, validate_access=access, _transport=FixtureTransport(fixture)
    ) as remote:
        task = asyncio.create_task(remote.read(IDENTITY))
        try:
            await asyncio.wait_for(fixture.closing.wait(), 5)
            assert fixture.beats >= 2
            assert not task.done()
            assert not fixture.pool_closed.is_set()
            if cancel_cleanup:
                task.cancel("cleanup caller cancellation")
                await asyncio.sleep(0)
                task.cancel("repeated cleanup cancellation")
                await asyncio.sleep(0)
                assert not task.done()
            fixture.cleanup_release.set()
            if cancel_cleanup:
                with pytest.raises(asyncio.CancelledError) as cancelled:
                    await task
                assert cancelled.value.args == ("cleanup caller cancellation",)
                assert task.cancelled()
            else:
                with pytest.raises(source.MCPSourceError, match="timeout"):
                    await task
            assert fixture.stopped.is_set()
            assert fixture.pool_closed.is_set()
        finally:
            fixture.release.set()
            fixture.cleanup_release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert fixture.pool_closes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_total_deadline_drains_active_http_before_return(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    monkeypatch.setattr(loop, "time", clock.monotonic)
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture(kind, phase="sse")
    config = fixture.config()
    config = replace(config, limits=replace(config.limits, request_seconds=10))
    async with source.MCPSourceClient(
        config, None, validate_access=access, _transport=FixtureTransport(fixture)
    ) as remote:
        task = asyncio.create_task(remote.read(IDENTITY))
        try:
            await asyncio.wait_for(fixture.started.wait(), 1)
            assert not task.done()
            clock.advance(6)
            with pytest.raises(source.MCPSourceError, match="timeout"):
                await task
            assert fixture.stopped.is_set()
            assert fixture.pool_closed.is_set()
            assert fixture.reads == 1
        finally:
            fixture.release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert fixture.pool_closes == 1


@dataclass
class HandoffFixture(HTTPFixture):
    acquired: asyncio.Event = field(default_factory=asyncio.Event)
    checking: asyncio.Event = field(default_factory=asyncio.Event)
    authority_release: asyncio.Event = field(default_factory=asyncio.Event)
    private_failure: bool = False
    response_closes: int = 0

    async def reply(self, request: httpx.Request) -> httpx.Response:
        response = await super().reply(request)
        if request.method == "POST":
            method = json.loads(await request.aread())["method"]
            if method in {"resources/read", "tools/call"}:
                self.acquired.set()
        return response

    async def authority(self) -> None:
        if self.acquired.is_set():
            self.checking.set()
            if self.private_failure:
                raise RuntimeError("private callback details")
            await self.authority_release.wait()

    async def cleanup(self) -> None:
        self.response_closes += 1
        await super().cleanup()

    def client(self) -> source.MCPSourceClient:
        return source.MCPSourceClient(
            self.config(), None, validate_access=self.authority, _transport=FixtureTransport(self)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_response_handoff_private_failure_keeps_neighbor_independent(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HandoffFixture(
        kind, block=False, phase="sse", private_failure=True, hold_cleanup=True
    )
    neighbor = HTTPFixture(kind, phase="sse")
    async with fixture.client() as first, neighbor.client() as second:
        other = asyncio.create_task(second.read(IDENTITY))
        failed = asyncio.create_task(first.read(IDENTITY))
        try:
            await asyncio.wait_for(neighbor.started.wait(), 1)
            await asyncio.wait_for(fixture.closing.wait(), 1)
            assert not failed.done()
            assert not neighbor.pool_closed.is_set()
            assert not other.done()
            neighbor.release.set()
            evidence = await other
            assert evidence.text == TEXT
            fixture.cleanup_release.set()
            with pytest.raises(source.MCPSourceError) as refusal:
                await failed
            assert str(refusal.value) == "MCP source protocol"
            assert fixture.stopped.is_set()
            assert fixture.response_closes == 1
            assert fixture.pool_closed.is_set()
        finally:
            fixture.cleanup_release.set()
            neighbor.release.set()
            for task in (other, failed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(other, failed, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_state_guard_background_denial_refuses_the_read_without_caller_cancel(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture, neighbor = StatefulFixture(kind, phase="sse"), HTTPFixture(kind, phase="sse")
    async with fixture.client() as first, neighbor.client() as second:
        failed, other = (
            asyncio.create_task(first.read(IDENTITY)),
            asyncio.create_task(second.read(IDENTITY)),
        )
        try:
            await asyncio.wait_for(fixture.started.wait(), 1)
            await asyncio.wait_for(neighbor.started.wait(), 1)
            await asyncio.wait_for(fixture.refusal_closed.wait(), 1)
            assert first._transport is not None and first._transport.failure == "denied"
            assert not neighbor.pool_closed.is_set() and not other.done()
            fixture.release.set()
            neighbor.release.set()
            evidence = await other
            assert evidence.text == TEXT
            with pytest.raises(source.MCPSourceError, match="denied"):
                await failed
            assert fixture.stopped.is_set() and fixture.pool_closed.is_set()
            reads = fixture.reads
            with pytest.raises(source.MCPSourceError, match="denied"):
                await first.read(IDENTITY)
            assert fixture.reads == reads
        finally:
            fixture.release.set()
            neighbor.release.set()
            for task in (failed, other):
                if not task.done():
                    task.cancel()
            await asyncio.gather(failed, other, return_exceptions=True)


@dataclass
class StateRaceFixture(HTTPFixture):
    pause_at: str = "publication"
    background_status: int = 403
    background_content_type: str = "text/event-stream"
    read_status: int = 200
    delete_status: int = 204
    deletes: int = 0
    armed: bool = False
    acquired: bool = False
    sdk_checks: int = 0
    caller: asyncio.Task[Any] | None = None
    checking: asyncio.Event = field(default_factory=asyncio.Event)
    resume: asyncio.Event = field(default_factory=asyncio.Event)
    denied: asyncio.Event = field(default_factory=asyncio.Event)
    initialized: asyncio.Event = field(default_factory=asyncio.Event)
    get_started: asyncio.Event = field(default_factory=asyncio.Event)

    async def reply(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.get_started.set()
            await self.checking.wait()
            return httpx.Response(
                self.background_status,
                stream=RefusalStream(self.denied),
                headers={
                    "content-type": self.background_content_type,
                    "x-private-upstream": "synthetic-private-header",
                },
            )
        if request.method == "DELETE":
            self.deletes += 1
            return httpx.Response(self.delete_status)
        response = await super().reply(request)
        method = json.loads(await request.aread())["method"]
        if method == "initialize":
            response.headers["mcp-session-id"] = "synthetic-session"
        elif method == "notifications/initialized":
            self.initialized.set()
        elif method in {"resources/read", "tools/call"}:
            self.acquired = True
            response.status_code = self.read_status
        return response

    async def authority(self) -> None:
        if not self.armed or self.checking.is_set():
            return
        caller = asyncio.current_task() is self.caller
        if not caller and not self.acquired:
            self.sdk_checks += 1
        matches = {
            "operation": caller and not self.acquired,
            "dispatch": not caller and not self.acquired and self.sdk_checks == 1,
            "publication": caller and self.stopped.is_set(),
        }
        if matches[self.pause_at]:
            self.checking.set()
            await self.resume.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
@pytest.mark.parametrize("phase", ["operation", "dispatch", "publication"])
async def test_state_guard_rechecks_denial_after_suspended_authority(
    monkeypatch: pytest.MonkeyPatch, kind: str, phase: str
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = StateRaceFixture(kind, block=False, phase="sse", pause_at=phase)
    config = fixture.config()
    config = replace(config, limits=replace(config.limits, request_seconds=0.3))
    async with source.MCPSourceClient(
        config, None, validate_access=fixture.authority, _transport=FixtureTransport(fixture)
    ) as remote:
        await asyncio.wait_for(fixture.initialized.wait(), 1)
        await asyncio.wait_for(fixture.get_started.wait(), 1)
        fixture.armed = True
        requests_before = fixture.requests
        task = asyncio.create_task(remote.read(IDENTITY))
        fixture.caller = task
        try:
            await asyncio.wait_for(fixture.checking.wait(), 1)
            await asyncio.wait_for(fixture.denied.wait(), 1)
            assert remote._transport is not None and remote._transport.failure == "denied"
            fixture.resume.set()
            with pytest.raises(source.MCPSourceError, match="denied"):
                await task
            assert fixture.pool_closed.is_set()
            if phase in {"operation", "dispatch"}:
                assert fixture.reads == 0
                assert fixture.requests == requests_before
            else:
                assert fixture.stopped.is_set()
            reads = fixture.reads
            with pytest.raises(source.MCPSourceError, match="denied"):
                await remote.read(IDENTITY)
            assert fixture.reads == reads
        finally:
            fixture.resume.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "authority", "publication"])
async def test_state_guard_elapsed_deadline_refuses_the_read_before_any_request(
    monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    monkeypatch.setattr(loop, "time", clock.monotonic)
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture("resources")
    armed = False
    checks = 0

    async def authority() -> None:
        nonlocal checks
        if armed:
            checks += 1
            if when != "publication" or checks == 2:
                clock.advance(6)

    async with source.MCPSourceClient(
        fixture.config(), None, validate_access=authority, _transport=FixtureTransport(fixture)
    ) as remote:
        before = fixture.requests
        if when == "before":
            clock.advance(6)
        else:
            armed = True
        with pytest.raises(source.MCPSourceError, match="timeout"):
            await remote.read(IDENTITY)
        assert fixture.pool_closed.is_set()
        assert fixture.requests == before


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["denied", "limit", "protocol"])
async def test_state_guard_recheck_before_dispatch_refuses_terminal_failure(
    monkeypatch: pytest.MonkeyPatch, code: source.ErrorCode
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture("resources")
    checks = 0
    armed = False

    async def authority() -> None:
        nonlocal checks
        if armed:
            checks += 1
            if checks == 2:
                assert remote._transport is not None
                remote._transport.record_failure(source.MCPSourceError(code))

    async with source.MCPSourceClient(
        fixture.config(), None, validate_access=authority, _transport=FixtureTransport(fixture)
    ) as remote:
        armed = True
        with pytest.raises(source.MCPSourceError, match=code):
            await remote.read(IDENTITY)
        assert fixture.pool_closed.is_set()
        assert fixture.reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_state_guard_ordinary_stateful_session_still_returns_its_document_and_closes(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = StateRaceFixture(kind, block=False, phase="sse")
    async with source.MCPSourceClient(
        fixture.config(),
        None,
        validate_access=fixture.authority,
        _transport=FixtureTransport(fixture),
    ) as remote:
        await asyncio.wait_for(fixture.initialized.wait(), 1)
        await asyncio.wait_for(fixture.get_started.wait(), 1)
        evidence = await remote.read(IDENTITY)
        assert evidence.text == TEXT
        assert fixture.stopped.is_set()
        assert not fixture.pool_closed.is_set()
    assert fixture.pool_closed.is_set() and fixture.pool_closes == 1
    assert remote._transport is not None and remote._transport.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
@pytest.mark.parametrize(
    "status,media,code",
    [
        (404, "text/event-stream", "session_ended"),
        (500, "text/event-stream", "unavailable"),
        (429, "text/event-stream", "unavailable"),
        (200, "application/json", "protocol"),
        (204, "text/event-stream", "protocol"),
    ],
)
async def test_status_cursor_background_failure_refuses_the_read_in_flight(
    monkeypatch: pytest.MonkeyPatch, kind: str, status: int, media: str, code: str
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = StatefulFixture(kind, phase="sse", background_status=status, background_media=media)
    neighbor = HTTPFixture(kind, block=False, phase="sse")
    async with fixture.client() as remote, neighbor.client() as independent:
        task = asyncio.create_task(remote.read(IDENTITY))
        try:
            await asyncio.wait_for(fixture.started.wait(), 1)
            await asyncio.wait_for(fixture.refusal_closed.wait(), 1)
            assert remote._transport is not None and remote._transport.failure == code
            evidence = await independent.read(IDENTITY)
            assert evidence.text == TEXT
            with pytest.raises(source.MCPSourceError) as refusal:
                await asyncio.wait_for(task, 1)
            assert refusal.value.code == code
            assert fixture.stopped.is_set() and fixture.pool_closed.is_set()
            requests = fixture.requests
            with pytest.raises(source.MCPSourceError, match=f"^MCP source {code}$"):
                await remote.read(IDENTITY)
            assert fixture.requests == requests
            assert remote._transport.failure == code
        finally:
            fixture.release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert fixture.pool_closes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_status_cursor_cancellation_identity_survives_http_500(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = StatefulFixture(kind, phase="sse", hold_cleanup=True, background_status=500)
    async with fixture.client() as remote:
        task = asyncio.create_task(remote.read(IDENTITY))
        try:
            await asyncio.wait_for(fixture.started.wait(), 1)
            await asyncio.wait_for(fixture.refusal_closed.wait(), 1)
            assert remote._transport is not None and remote._transport.failure == "unavailable"
            task.cancel("original HTTP status cancellation")
            await asyncio.wait_for(fixture.closing.wait(), 1)
            task.cancel("repeated HTTP status cancellation")
            await asyncio.sleep(0)
            assert not task.done()
            assert not fixture.pool_closed.is_set()
            fixture.cleanup_release.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
            assert cancelled.value.args == ("original HTTP status cancellation",)
            assert fixture.pool_closed.is_set()
            assert remote._transport.failure == "unavailable"
        finally:
            fixture.release.set()
            fixture.cleanup_release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
# A server that already ended the session answers its DELETE with 404.
@pytest.mark.parametrize("delete_status", [405, 404])
async def test_status_cursor_optional_get_and_delete_405_are_allowed(
    monkeypatch: pytest.MonkeyPatch, kind: str, delete_status: int
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = StateRaceFixture(
        kind, block=False, phase="sse", background_status=405, delete_status=delete_status
    )
    async with source.MCPSourceClient(
        fixture.config(),
        None,
        validate_access=fixture.authority,
        _transport=FixtureTransport(fixture),
    ) as remote:
        fixture.checking.set()
        await asyncio.wait_for(fixture.denied.wait(), 1)
        assert remote._transport is not None and remote._transport.failure is None
        evidence = await remote.read(IDENTITY)
        assert evidence.text == TEXT
    assert fixture.deletes == 1
    assert fixture.pool_closed.is_set() and fixture.pool_closes == 1
    assert remote._transport.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [405, 201, 204, 206])
async def test_status_cursor_post_unexpected_status_is_terminal_protocol(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = StateRaceFixture(
        "resources", block=False, phase="sse", background_status=405, read_status=status
    )
    async with source.MCPSourceClient(
        fixture.config(),
        None,
        validate_access=fixture.authority,
        _transport=FixtureTransport(fixture),
    ) as remote:
        fixture.checking.set()
        await asyncio.wait_for(fixture.denied.wait(), 1)
        with pytest.raises(source.MCPSourceError, match="protocol"):
            await remote.read(IDENTITY)
        assert remote._transport is not None and remote._transport.failure == "protocol"
        assert fixture.stopped.is_set() and fixture.pool_closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resources", "tools"])
async def test_status_cursor_valid_background_sse_keeps_the_read(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = StateRaceFixture(kind, block=False, phase="sse")
    streaming, closed = asyncio.Event(), asyncio.Event()

    class Background(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            streaming.set()
            yield b": keepalive\n\n"
            await asyncio.Future[None]()

        async def aclose(self) -> None:
            closed.set()

    async def reply(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                stream=Background(),
                headers={"content-type": "text/event-stream; charset=utf-8"},
            )
        return await fixture.reply(request)

    transport = FixtureTransport(fixture)
    transport.handler = reply
    async with source.MCPSourceClient(
        fixture.config(), None, validate_access=fixture.authority, _transport=transport
    ) as remote:
        await asyncio.wait_for(streaming.wait(), 1)
        evidence = await remote.read(IDENTITY)
        assert evidence.text == TEXT
        assert remote._transport is not None and remote._transport.failure is None
    assert closed.is_set() and fixture.pool_closed.is_set()


class FailingCloseStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b": keepalive\n\n"

    async def aclose(self) -> None:
        raise ValueError("synthetic-private-finalizer-detail")


@pytest.mark.asyncio
async def test_response_finalizer_preserves_fixed_transport_failure() -> None:
    fixture = HTTPFixture("resources")

    async def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403, stream=FailingCloseStream(), headers={"content-type": "text/event-stream"}
        )

    transport = source._PinnedTransport(
        fixture.config(),
        None,
        asyncio.get_running_loop().time() + 5,
        access,
        closing=lambda: False,
        session_failure=lambda: None,
        transport=httpx.MockTransport(reply),
    )
    transport.target = httpx.URL("https://[2600::10]/mcp")
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(source.MCPSourceError, match="^MCP source denied$"):
            async with client.stream("GET", ENDPOINT):
                pass
        assert transport.failure == "denied"


@pytest.mark.asyncio
@pytest.mark.parametrize("during_read", [True, False], ids=["read", "idle"])
async def test_sdk_callback_error_refuses_read_or_close(
    monkeypatch: pytest.MonkeyPatch, during_read: bool
) -> None:
    monkeypatch.setattr(source, "resolve_public_address", pin)
    fixture = HTTPFixture("resources", block=False)
    caller = asyncio.current_task()

    async def authority() -> None:
        if asyncio.current_task() is caller and fixture.reads:
            await remote._message_handler(ValueError(TEXT))

    remote = source.MCPSourceClient(
        fixture.config(), None, validate_access=authority, _transport=FixtureTransport(fixture)
    )
    refusal = pytest.raises(source.MCPSourceError, match=r"^MCP source protocol$")
    if during_read:
        async with remote:
            with refusal:
                await remote.read(IDENTITY)
    else:
        with refusal:
            async with remote:
                await remote._message_handler(RuntimeError(TEXT))
    assert fixture.reads == int(during_read)
