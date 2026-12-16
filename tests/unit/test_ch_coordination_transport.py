"""A named coordination session belongs to one transport, not the shared pool."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import ch
from server.core.tenant_pool import TenantPool


class _RoutedDriver:
    def __init__(self, *, pooled: bool) -> None:
        self.pooled = pooled
        self.calls: list[dict[str, Any]] = []
        self.sessions: dict[int, set[str]] = {0: set(), 1: set()}
        self.closed = False
        self.fail_at: int | None = None
        self.close_calls = 0
        self.force_calls = 0

    def _send(self, settings: dict[str, Any]) -> None:
        connection = len(self.calls) % 2 if self.pooled else 0
        self.calls.append(dict(settings))
        if len(self.calls) == self.fail_at:
            raise DatabaseError("Code: 372. SESSION_NOT_FOUND")
        if "session_id" not in settings:
            return
        identifier = settings["session_id"]
        if settings["session_check"]:
            if identifier not in self.sessions[connection]:
                raise DatabaseError("Code: 372. SESSION_NOT_FOUND")
        else:
            self.sessions[connection].add(identifier)

    async def query(self, _sql: str, *, settings: Any, **_kwargs: Any) -> Any:
        self._send(settings)
        return SimpleNamespace(column_names=["value"], result_rows=[[1]], summary={})

    async def command(self, _sql: str, *, settings: Any, **_kwargs: Any) -> None:
        self._send(settings)

    async def raw_query(self, _sql: str, *, settings: Any, **_kwargs: Any) -> bytes:
        self._send(settings)
        return b"1"

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True

    def _force_close(self) -> None:
        self.force_calls += 1
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["query", "command", "raw"])
async def test_proof_uses_an_owned_transport_instead_of_rotating_the_shared_pool(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    shared = _RoutedDriver(pooled=True)
    channels: list[_RoutedDriver] = []
    options: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> _RoutedDriver:
        options.append(kwargs)
        channel = _RoutedDriver(pooled=False)
        channels.append(channel)
        return channel

    monkeypatch.setattr(ch, "guard_pending_schema", AsyncMock())
    monkeypatch.setattr(ch.clickhouse_connect, "get_async_client", create)
    client: Any = ch.CHClient()
    client._client = shared
    client._connection_config = ch.connection_kwargs()
    async with client.coordination_session():
        if operation == "query":
            assert await client.query_one("SELECT 1") == {"value": 1}
        elif operation == "command":
            await client.execute("SELECT 1")
        else:
            assert await client.raw_bytes("SELECT 1") == b"1"
    assert client.client is shared and shared.calls == [] and not shared.closed
    assert len(channels) == 1 and not channels[0].closed
    assert channels[0].close_calls == 0 and channels[0].force_calls == 0
    assert [call["session_check"] for call in channels[0].calls] == [0]
    assert channels[0].calls[0]["session_id"]
    assert {key: options[0][key] for key in client._connection_config} == client._connection_config
    assert options[0]["connector_limit"] == options[0]["connector_limit_per_host"] == 1
    assert options[0]["query_retries"] == 0
    assert options[0]["settings"]["use_query_cache"] == 0
    assert options[0]["settings"]["use_query_condition_cache"] == 0
    await client.disconnect()
    assert channels[0].closed and channels[0].close_calls == 1
    assert channels[0].force_calls == 0


def _client_with_channel(
    monkeypatch: pytest.MonkeyPatch, channel: _RoutedDriver
) -> tuple[Any, AsyncMock]:
    client: Any = ch.CHClient()
    client._client = _RoutedDriver(pooled=True)
    client._connection_config = ch.connection_kwargs()
    factory = AsyncMock(return_value=channel)
    monkeypatch.setattr(ch, "guard_pending_schema", AsyncMock())
    monkeypatch.setattr(ch.clickhouse_connect, "get_async_client", factory)
    return client, factory


@pytest.mark.asyncio
async def test_a_created_channel_is_owned_before_the_generation_postcheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _RoutedDriver(pooled=False)
    client, factory = _client_with_channel(monkeypatch, channel)
    capacity = client._proof_slots._value

    async def replaced(**_kwargs: Any) -> _RoutedDriver:
        client._generation += 1
        return channel

    factory.side_effect = replaced
    with pytest.raises(ch.CoordinationSessionLost):
        async with client.coordination_session():
            pytest.fail("a changed owner admitted the proof")
    assert channel.closed and channel.force_calls == 1 and channel.close_calls == 0
    assert channel.calls == [] and client._proof_slots._value == capacity
    assert not client.client.closed and ch._coordination_session.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", [1, 2])
async def test_a_missing_checked_session_closes_only_its_channel_without_rebootstrap(
    monkeypatch: pytest.MonkeyPatch, fail_at: int
) -> None:
    channel = _RoutedDriver(pooled=False)
    channel.fail_at = fail_at
    client, factory = _client_with_channel(monkeypatch, channel)
    reconnect = AsyncMock()
    monkeypatch.setattr(client, "_reconnect", reconnect)
    capacity = client._proof_slots._value
    with pytest.raises(DatabaseError, match="SESSION_NOT_FOUND"):
        async with client.coordination_session():
            # The statement that creates the session, then two that require it.
            for _ in range(3):
                await client.query_one("SELECT 1")
    assert len(channel.calls) == fail_at and channel.force_calls == 1
    assert [call["session_check"] for call in channel.calls] == [0, 1][:fail_at]
    assert channel.closed and not client.client.closed and client.client.calls == []
    assert client._proof_slots._value == capacity and ch._coordination_session.get() is None
    factory.assert_awaited_once()
    reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_disconnect_force_closes_the_idle_channel_and_keeps_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _RoutedDriver(pooled=False)
    monkeypatch.setattr(channel, "close", AsyncMock(side_effect=asyncio.CancelledError()))
    client, _ = _client_with_channel(monkeypatch, channel)
    capacity = client._proof_slots._value
    async with client.coordination_session():
        pass
    assert not channel.closed
    with pytest.raises(asyncio.CancelledError):
        await client.disconnect()
    assert channel.closed and channel.force_calls == 1 and not client.connected
    assert client._proof_slots._value == capacity and ch._coordination_session.get() is None


@pytest.mark.asyncio
async def test_cancelled_admission_does_not_allocate_a_channel_or_leak_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _RoutedDriver(pooled=False)
    client, factory = _client_with_channel(monkeypatch, channel)
    in_use = ch._POOL_IN_USE
    # The proof gate is the one wait of a session's entry: its channel open and its
    # statements take no request-pool slot.
    client._proof_slots = _ObservedSlots(0)
    entered = client._proof_slots.waiting
    capacity = client._proof_slots._value

    async def proof() -> None:
        async with client.coordination_session():
            pytest.fail("occupied capacity admitted a proof")

    pending = asyncio.create_task(proof())
    await entered.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert pending.done() and ch._POOL_IN_USE == in_use
    assert client._proof_slots._value == capacity and ch._coordination_session.get() is None
    factory.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_admitted_proof_waits_for_the_existing_transport_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _RoutedDriver(pooled=False)
    client, factory = _client_with_channel(monkeypatch, channel)
    client._proof_slots = _ObservedSlots(0)
    entered = client._proof_slots.waiting

    async def proof() -> None:
        async with client.coordination_session():
            assert client._proof_slots._value == 0

    pending = asyncio.create_task(proof())
    await entered.wait()
    factory.assert_not_awaited()
    client._proof_slots.release()
    await pending
    assert pending.done() and client._proof_slots._value == 1
    assert not channel.closed and not client.client.closed
    factory.assert_awaited_once()
    await client.disconnect()
    assert channel.closed


@pytest.mark.asyncio
async def test_ordinary_work_can_use_the_shared_driver_while_a_proof_owns_its_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _RoutedDriver(pooled=False)
    client, _ = _client_with_channel(monkeypatch, channel)
    release = asyncio.Event()

    async def ordinary() -> Any:
        await release.wait()
        return await client.query_one("SELECT 1")

    pending = asyncio.create_task(ordinary())
    async with client.coordination_session():
        release.set()
        assert await pending == {"value": 1}
        assert len(client.client.calls) == 1 and "session_id" not in client.client.calls[0]
        assert channel.calls == []
        assert await client.query_one("SELECT 1") == {"value": 1}
        assert len(channel.calls) == 1 and len(client.client.calls) == 1
    assert not channel.closed and not client.client.closed
    await client.disconnect()
    assert channel.closed


@pytest.mark.asyncio
async def test_ordinary_connect_keeps_its_pool_settings_and_startup_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _RoutedDriver(pooled=True)
    factory = AsyncMock(return_value=driver)
    cache_probe, vector_probe = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ch.clickhouse_connect, "get_async_client", factory)
    monkeypatch.setattr(ch, "_turn_off_unsafe_condition_cache", cache_probe)
    monkeypatch.setattr(ch, "_probe_vector_state", vector_probe)
    monkeypatch.setattr(ch.settings, "ch_pool_maxsize", 3)
    client = ch.CHClient()
    await client.connect()
    options = factory.await_args.kwargs
    assert {key: options[key] for key in client._connection_config} == client._connection_config
    assert (
        options["connector_limit"]
        == options["connector_limit_per_host"]
        == 3 + ch.STREAM_SLOTS + ch.HEARTBEAT_SLOTS
    )
    assert "query_retries" not in options
    assert options["settings"] == {
        "async_insert": 0,
        "wait_for_async_insert": 1,
        "insert_deduplicate": 0,
        "enable_filesystem_cache": 1,
        "session_timezone": "UTC",
        "input_format_try_infer_dates": 0,
        "input_format_try_infer_datetimes": 0,
    }
    assert client.client.server_tz is ch.UTC
    cache_probe.assert_awaited_once_with(client.client)
    vector_probe.assert_awaited_once_with(client)
    await client.disconnect()
    assert driver.closed


def _full_pool() -> TenantPool:
    """A request pool whose one slot never frees."""
    pool = TenantPool(lambda: 1)
    assert pool.take()
    return pool


class _ObservedSlots(asyncio.Semaphore):
    def __init__(self, value: int) -> None:
        super().__init__(value)
        self.waiting = asyncio.Event()

    async def acquire(self) -> bool:
        if self.locked():
            self.waiting.set()
        return await super().acquire()


@pytest.mark.asyncio
async def test_transport_queue_uses_the_original_proof_deadline_without_a_fifth_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.clock_fake import ManualClock

    client, factory = _client_with_channel(monkeypatch, _RoutedDriver(pooled=False))
    channels: list[_RoutedDriver] = []

    async def create(**_kwargs: Any) -> _RoutedDriver:
        channel = _RoutedDriver(pooled=False)
        channels.append(channel)
        return channel

    factory.side_effect = create
    slots = _ObservedSlots(ch.PROOF_SLOTS)
    client._proof_slots = slots
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    monkeypatch.setattr(loop, "time", clock)
    entered = [asyncio.Event() for _ in range(ch.PROOF_SLOTS + 1)]
    release = [asyncio.Event() for _ in entered]

    async def proof(index: int) -> None:
        async with asyncio.timeout(5), client.coordination_session():
            assert await client.query_one("SELECT 1") == {"value": 1}
            entered[index].set()
            await release[index].wait()

    tasks = [asyncio.create_task(proof(i)) for i in range(ch.PROOF_SLOTS)]
    try:
        await asyncio.gather(*(event.wait() for event in entered[:-1]))
        tasks.append(asyncio.create_task(proof(ch.PROOF_SLOTS)))
        await slots.waiting.wait()
        clock.advance(0.6)
        # Deliver any due short-admission timeout and its cancellation callbacks.
        for _ in range(8):
            await asyncio.sleep(0)
        assert not tasks[-1].done(), "transport queue spent the statement admission budget"
        assert len(channels) == ch.PROOF_SLOTS and slots._value == 0
        release[0].set()
        await entered[-1].wait()
        assert not channels[0].closed and len(channels) == ch.PROOF_SLOTS
        assert len({call["session_id"] for call in channels[0].calls}) == 2
        assert sum(not channel.closed for channel in channels) == ch.PROOF_SLOTS
    finally:
        for event in release:
            event.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    # Every transport is kept for the next proof: none is built while the gate is full.
    assert not any(channel.closed for channel in channels)
    assert slots._value == ch.PROOF_SLOTS
    assert not client.client.closed
    await client.disconnect()
    assert all(channel.closed for channel in channels)


@pytest.mark.asyncio
async def test_waiting_for_the_gate_retains_the_proof_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a proof that gets no slot inside its caller's deadline is admitted, or
    is refused before that deadline: the gate is the session's one wait, and a full
    request pool is none of it."""
    from tests.unit.clock_fake import ManualClock

    client, factory = _client_with_channel(monkeypatch, _RoutedDriver(pooled=False))
    slots = _ObservedSlots(0)
    client._proof_slots = slots
    client._slots = _full_pool()
    in_use = ch._POOL_IN_USE
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    monkeypatch.setattr(loop, "time", clock)

    async def proof() -> None:
        async with asyncio.timeout(5), client.coordination_session():
            pytest.fail("occupied capacity admitted the proof")

    pending = asyncio.create_task(proof())
    try:
        await slots.waiting.wait()
        clock.advance(0.6)
        # Deliver any due statement-admission timeout and its cancellation callbacks.
        for _ in range(8):
            await asyncio.sleep(0)
        assert not pending.done(), "the gate spent a statement's admission budget"
        clock.advance(4.5)
        with pytest.raises(TimeoutError):
            await pending
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    factory.assert_not_awaited()
    assert slots._value == 0
    assert ch._POOL_IN_USE == in_use and ch._coordination_session.get() is None


@pytest.mark.asyncio
async def test_idle_transports_are_kept_up_to_the_gate_and_closed_on_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when fewer transports than `PROOF_SLOTS` are kept idle (concurrent proofs
    would build a driver each time), or when `disconnect` leaves one open."""
    client, factory = _client_with_channel(monkeypatch, _RoutedDriver(pooled=False))
    channels: list[_RoutedDriver] = []

    async def create(**_kwargs: Any) -> _RoutedDriver:
        channel = _RoutedDriver(pooled=False)
        channels.append(channel)
        return channel

    factory.side_effect = create

    async def together(count: int) -> None:
        release = asyncio.Event()
        arrived = 0

        async def proof() -> None:
            nonlocal arrived
            async with client.coordination_session():
                arrived += 1
                if arrived == count:
                    release.set()
                await release.wait()
                assert await client.query_one("SELECT 1") == {"value": 1}

        await asyncio.gather(*(proof() for _ in range(count)))

    await together(ch.PROOF_SLOTS)
    assert len(channels) == ch.PROOF_SLOTS and not any(channel.closed for channel in channels)
    await together(ch.PROOF_SLOTS)
    assert len(channels) == ch.PROOF_SLOTS, "a full gate of proofs built a driver"
    assert not any(channel.closed for channel in channels)
    assert len(client._coordination_idle) == ch.PROOF_SLOTS
    shared = client.client
    await client.disconnect()
    assert all(channel.closed and channel.close_calls == 1 for channel in channels)
    assert not any(channel.force_calls for channel in channels)
    assert client._coordination_idle == [] and shared.calls == []


@pytest.mark.asyncio
async def test_a_stale_idle_transport_is_closed_not_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a transport kept before the client was replaced serves a later proof,
    or stays open beside the one that proof builds."""
    client, factory = _client_with_channel(monkeypatch, _RoutedDriver(pooled=False))
    channels: list[_RoutedDriver] = []

    async def create(**_kwargs: Any) -> _RoutedDriver:
        channel = _RoutedDriver(pooled=False)
        channels.append(channel)
        return channel

    factory.side_effect = create
    release = asyncio.Event()
    arrived = 0

    async def proof() -> None:
        nonlocal arrived
        async with client.coordination_session():
            arrived += 1
            if arrived == 2:
                release.set()
            await release.wait()

    await asyncio.gather(proof(), proof())
    assert len(channels) == 2 and not any(channel.closed for channel in channels)
    client._generation += 1
    async with client.coordination_session():
        assert await client.query_one("SELECT 1") == {"value": 1}
    assert len(channels) == 3 and not channels[2].closed and len(channels[2].calls) == 1
    for stale in channels[:2]:
        assert stale.closed and stale.force_calls == 1 and stale.calls == []
    await client.disconnect()
    assert channels[2].closed and channels[2].close_calls == 1
