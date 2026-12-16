"""A coordination proof cannot cross a backend, credential or client replacement."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import ch
from server.core.tenant_pool import TenantPool
from server.core.traffic_context import traffic_class_var


class _Stream:
    async def __aenter__(self) -> _Stream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Driver:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.error: BaseException | None = None
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.closed = False

    async def query(self, sql: str, *, parameters: Any, settings: Any, **kwargs: Any) -> Any:
        self.calls.append((sql, dict(settings), kwargs))
        if self.release is not None:
            self.entered.set()
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return SimpleNamespace(column_names=["value"], result_rows=[[1]], summary={})

    async def command(self, sql: str, *, parameters: Any, settings: Any, **kwargs: Any) -> None:
        self.calls.append((sql, dict(settings), kwargs))
        if self.error is not None:
            raise self.error

    async def raw_stream(self, sql: str, *, parameters: Any, settings: Any, **kwargs: Any) -> Any:
        self.calls.append((sql, dict(settings), kwargs))
        return _Stream()

    async def close(self) -> None:
        self.closed = True

    def _force_close(self) -> None:
        self.closed = True


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> ch.CHClient:
    monkeypatch.setattr(ch.settings, "ch_reader_user", "read_only")
    connection = ch.CHClient()
    connection._client = _Driver()  # type: ignore[assignment]
    connection._connection_config = ch.connection_kwargs()
    channels: list[_Driver] = []
    connection.__dict__["proofs"] = channels

    async def create(**_kwargs: Any) -> _Driver:
        driver = _Driver()
        channels.append(driver)
        return driver

    monkeypatch.setattr(ch.clickhouse_connect, "get_async_client", create)
    return connection


@pytest.mark.asyncio
async def test_reads_and_writes_keep_one_checked_session_and_service_principal(client: Any) -> None:
    with ch.caller_shaped():
        await client.query_one("SELECT 1")
        async with client.coordination_session():
            await client.query_one("SELECT 2")
            await client.execute(
                "SELECT 3", settings={"session_id": "replacement", "session_check": 0}
            )
        await client.query_one("SELECT 4")
    calls = client.client.calls
    assert "Authorization" in calls[0][2]["transport_settings"]
    assert "Authorization" in calls[-1][2]["transport_settings"]
    proof = client.proofs[0].calls
    session_ids = {settings["session_id"] for _, settings, _ in proof}
    assert len(session_ids) == 1 and session_ids != {"replacement"}
    assert [settings["session_check"] for _, settings, _ in proof] == [0, 1]
    assert all(kwargs == {} for _, _, kwargs in proof)
    assert all(
        settings["use_query_cache"] == settings["use_query_condition_cache"] == 0
        for _, settings, _ in proof
    )
    assert "session_id" not in calls[0][1] and "session_id" not in calls[-1][1]


@pytest.mark.asyncio
async def test_the_first_statement_opens_the_session_and_later_ones_check_it(client: Any) -> None:
    """Fails when the session sends a statement of its own before its caller's first,
    when that first statement requires a session nothing created, or when a later one
    could create the session again on another backend."""
    async with client.coordination_session():
        assert client.proofs[0].calls == []
        await client.query_one("SELECT 2")
        await client.execute("SELECT 3")
        await client.query_all("SELECT 4")
    proof = client.proofs[0].calls
    assert [sql for sql, _, _ in proof] == ["SELECT 2", "SELECT 3", "SELECT 4"]
    assert not any("coordination_ready" in sql for sql, _, _ in proof)
    assert [settings["session_check"] for _, settings, _ in proof] == [0, 1, 1]
    assert len({settings["session_id"] for _, settings, _ in proof}) == 1
    assert client.client.calls == []
    await client.disconnect()


@pytest.mark.asyncio
async def test_a_session_inside_a_share_takes_no_share_slot(client: Any) -> None:
    """Fails when a session's statement waits on the review brief's share: it holds a proof
    slot, so it would hold up every request waiting for that proof."""
    client._share_slots = TenantPool(lambda: 1)
    assert client._share_slots.take()  # a share that never frees

    async def _session() -> None:
        async with client.coordination_session():
            await client.query_one("SELECT 2")

    with ch.bulk_share():
        await asyncio.wait_for(_session(), timeout=1.0)
    assert [sql for sql, _, _ in client.proofs[0].calls] == ["SELECT 2"]
    await client.disconnect()


@pytest.mark.asyncio
async def test_a_session_that_sends_no_statement_creates_no_session(client: Any) -> None:
    """Fails when entering a session sends anything: a session whose caller sends no
    statement must leave nothing on the server."""
    async with client.coordination_session():
        pass
    assert client.proofs[0].calls == [] and client.client.calls == []
    await client.disconnect()


@pytest.mark.asyncio
async def test_two_statements_sent_at_once_send_one_unchecked(client: Any) -> None:
    """Fails when two statements a session sends at once both go unchecked: each could
    create the session on a backend of its own."""
    async with client.coordination_session():
        driver = client._statement_client()
        driver.release = asyncio.Event()
        pending = [asyncio.create_task(client.query_one(f"SELECT {n}")) for n in (2, 3)]
        await driver.entered.wait()
        for _ in range(50):
            if len(driver.calls) == 2:
                break
            await asyncio.sleep(0)
        # Both are with the driver, and neither has been answered.
        assert len(driver.calls) == 2 and not any(task.done() for task in pending)
        driver.release.set()
        await asyncio.gather(*pending)
        await client.query_one("SELECT 4")
    assert sorted(settings["session_check"] for _, settings, _ in driver.calls[:2]) == [0, 1]
    assert driver.calls[2][1]["session_check"] == 1
    await client.disconnect()


@pytest.mark.asyncio
async def test_a_session_whose_first_statement_fails_sends_nothing_more_and_lends_no_channel(
    client: Any,
) -> None:
    """Fails when a session whose first statement failed sends another (the session may
    not exist, or exist on a backend nobody named), or when its channel serves the next
    session, which must build one and create a session of its own."""
    async with client.coordination_session():
        first = client._statement_client()
        first.error = ConnectionResetError("connection reset")
        with pytest.raises(ConnectionResetError):
            await client.query_one("SELECT 2")
        first.error = None
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 3")
    assert [sql for sql, _, _ in first.calls] == ["SELECT 2"]
    assert first.calls[0][1]["session_check"] == 0 and first.closed
    assert client._coordination_idle == []
    async with client.coordination_session():
        assert client._statement_client() is not first
        await client.query_one("SELECT 4")
    assert len(client.proofs) == 2
    (sent,) = client.proofs[1].calls
    assert sent[1]["session_check"] == 0
    assert sent[1]["session_id"] != first.calls[0][1]["session_id"]
    await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["generation", "driver"])
async def test_a_replaced_client_refuses_before_sending_another_query(
    client: Any, replacement: str
) -> None:
    original = client.client
    async with client.coordination_session():
        if replacement == "generation":
            client._generation += 1
        else:
            client._client = _Driver()
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 2")
    assert original.calls == [] and client.proofs[0].calls == []
    if replacement == "driver":
        assert client.client.calls == []


@pytest.mark.asyncio
async def test_a_network_failure_never_reconnects_or_reuses_a_negative_proof(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconnect = AsyncMock()
    monkeypatch.setattr(client, "_reconnect", reconnect)
    error = ConnectionResetError("connection reset")
    async with client.coordination_session():
        driver = client._statement_client()
        driver.error = error
        with pytest.raises(ConnectionResetError) as caught:
            await client.query_one("SELECT 2")
        assert caught.value is error
        driver.error = None
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 3")
    assert len(driver.calls) == 1 and driver.closed
    reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_ordinary_read_retains_its_existing_network_retry(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = client.client
    driver.error = ConnectionResetError("connection reset")

    async def reconnect(seen: int) -> None:
        driver.error = None
        client._generation += 1

    retry = AsyncMock(side_effect=reconnect)
    monkeypatch.setattr(client, "_reconnect", retry)
    assert await client.query_one("SELECT 2") == {"value": 1}
    retry.assert_awaited_once()
    assert len(driver.calls) == 2


@pytest.mark.asyncio
async def test_cancellation_invalidates_the_shared_proof_and_joins_the_query(client: Any) -> None:
    async with client.coordination_session():
        driver = client._statement_client()
        driver.release = asyncio.Event()
        pending = asyncio.create_task(client.query_one("SELECT 2"))
        await driver.entered.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert pending.done()
        driver.release = None
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 3")
    assert len(driver.calls) == 1 and driver.closed


@pytest.mark.asyncio
async def test_a_child_cannot_reuse_the_session_after_its_owner_exits(client: Any) -> None:
    release = asyncio.Event()

    async def later() -> None:
        await release.wait()
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 2")

    async with client.coordination_session():
        pending = asyncio.create_task(later())
    release.set()
    await pending
    assert client.proofs[0].calls == []


@pytest.mark.asyncio
async def test_an_analyst_or_nested_client_cannot_change_the_protocol_identity(client: Any) -> None:
    with ch.as_analyst("analyst", "fake-password", {}):
        with pytest.raises(ch.CoordinationSessionLost):
            async with client.coordination_session():
                pytest.fail("an analyst entered privileged coordination")
    assert client.client.calls == []
    async with client.coordination_session():
        with pytest.raises(ch.CoordinationSessionLost):
            async with client.coordination_session():
                pytest.fail("a nested session replaced its owner")
        other = ch.CHClient()
        other._client = _Driver()
        with pytest.raises(ch.CoordinationSessionLost):
            await other.query_one("SELECT 2")
        assert other.client.calls == []


@pytest.mark.asyncio
async def test_concurrent_protocols_have_distinct_sessions_without_leaking_to_other_work(
    client: Any,
) -> None:
    release = asyncio.Event()
    arrived = 0

    async def proof() -> None:
        nonlocal arrived
        async with client.coordination_session():
            arrived += 1
            if arrived == 2:
                release.set()
            await release.wait()
            await client.query_one("SELECT 2")

    await asyncio.gather(proof(), proof())
    await client.query_one("SELECT 3")
    assert len(client.proofs) == 2
    assert not any(driver.closed for driver in client.proofs)
    sessions = [
        settings["session_id"] for driver in client.proofs for _, settings, _ in driver.calls
    ]
    assert len(sessions) == len(set(sessions)) == 2
    assert len(client.client.calls) == 1 and "session_id" not in client.client.calls[0][1]
    await client.disconnect()
    assert all(driver.closed for driver in client.proofs)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_client", [False, True])
async def test_schema_refresh_stays_advisory_before_and_during_a_checked_session(
    client: Any, monkeypatch: pytest.MonkeyPatch, same_client: bool
) -> None:
    from server.core import ch_schema_guard
    from server.core.schema import status

    client._slots = TenantPool(lambda: 1)
    metadata = client if same_client else ch.CHClient()
    if not same_client:
        metadata._client = _Driver()  # type: ignore[assignment]
    monkeypatch.setattr(ch, "get_client", lambda: metadata)
    monkeypatch.setattr(status, "_cache", {"at": 0, "value": None})
    cache = {"at": None, "tables": {}, "refreshing": False}
    monkeypatch.setattr(ch_schema_guard, "_schema_guard", cache)
    async with client.coordination_session():
        # The statement that creates the session refreshes the ledger, and so does one
        # that requires it.
        await client.query_one("SELECT 2")
        cache["at"] = None
        status._cache["value"] = None
        await client.query_one("SELECT 3")
    assert len(metadata.client.calls) == 2
    assert all("session_id" not in extra for _, extra, _ in metadata.client.calls)
    assert [extra["session_check"] for _, extra, _ in client.proofs[0].calls] == [0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["schema", "heartbeat"])
async def test_preflight_refusal_invalidates_the_scope_without_sending(
    client: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    async with client.coordination_session():
        refused = AsyncMock(side_effect=RuntimeError("bounded preflight refused"))
        target = "guard_pending_schema" if failure == "schema" else "acquire_slot"
        monkeypatch.setattr(ch, target, refused)
        if failure == "heartbeat":
            # The schema guard reads the migrations ledger, through a slot, whenever the
            # process's schema status is not cached: only the statement's own wait counts.
            monkeypatch.setattr(ch, "guard_pending_schema", AsyncMock(return_value=None))
        # A session's statement waits for no request-pool slot; inside `heartbeat_slot()`
        # it still takes the heartbeat gate, the one slot wait left to refuse it.
        with pytest.raises(RuntimeError, match="bounded preflight refused"), ch.heartbeat_slot():
            await client.query_one("SELECT 2")
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 3")
    assert client.proofs[0].calls == []
    refused.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_heartbeat_slot_waiter_invalidates_the_scope_without_leaking_a_slot(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def waiting(_slots: asyncio.Semaphore, _what: str) -> None:
        entered.set()
        await release.wait()

    async with client.coordination_session():
        monkeypatch.setattr(ch, "acquire_slot", waiting)
        before = ch._POOL_IN_USE
        capacity = client._heartbeat_slots._value
        with ch.heartbeat_slot():
            pending = asyncio.create_task(client.query_one("SELECT 2"))
        await entered.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert pending.done() and ch._POOL_IN_USE == before
        assert client._heartbeat_slots._value == capacity
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 3")
    assert client.proofs[0].calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stream", "insert"])
async def test_unsupported_operations_refuse_before_any_send_and_poison_the_scope(
    client: Any, operation: str
) -> None:
    other = ch.CHClient()
    other._client = _Driver()  # type: ignore[assignment]
    async with client.coordination_session():
        with pytest.raises(ch.CoordinationSessionLost):
            if operation == "stream":
                async with other.raw_stream("SELECT 2"):
                    pytest.fail("streaming entered a coordination proof")
            else:
                await other.insert("loom._migration_lock", [{"name": "test"}])
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 3")
    assert client.proofs[0].calls == [] and other.client.calls == []


@pytest.mark.asyncio
async def test_sequential_proofs_reuse_transport_but_bootstrap_distinct_sessions(
    client: Any,
) -> None:
    for index in range(3):
        async with client.coordination_session():
            await client.query_one(f"SELECT {index + 2}")
            await client.query_one(f"SELECT {index + 2}")

    assert len(client.proofs) == 1
    driver = client.proofs[0]
    assert not driver.closed
    assert len(driver.calls) == 6
    sessions = [extra["session_id"] for _, extra, _ in driver.calls]
    assert len(set(sessions)) == 3
    assert all(sessions.count(value) == 2 for value in set(sessions))
    assert [extra["session_check"] for _, extra, _ in driver.calls] == [0, 1] * 3
    assert all(
        extra["use_query_cache"] == extra["use_query_condition_cache"] == 0
        for _, extra, _ in driver.calls
    )
    assert client.client.calls == []
    await client.disconnect()
    assert driver.closed


@pytest.mark.asyncio
async def test_a_caught_failure_discards_the_reusable_transport(client: Any) -> None:
    async with client.coordination_session():
        first_channel = client._statement_client()
        await client.query_one("SELECT 2")
    first = client.proofs[0]
    async with client.coordination_session():
        assert client._statement_client() is first_channel
        first.error = ConnectionResetError("connection reset")
        with pytest.raises(ConnectionResetError):
            await client.query_one("SELECT 3")
    assert first.closed
    async with client.coordination_session():
        assert client._statement_client() is not first_channel
        await client.query_one("SELECT 4")
    assert len(client.proofs) == 2
    await client.disconnect()
    assert all(driver.closed for driver in client.proofs)


@pytest.mark.asyncio
async def test_reusable_transport_is_not_shared_between_clients(client: Any) -> None:
    async with client.coordination_session():
        original_channel = client._statement_client()
        await client.query_one("SELECT 2")
    original = client.proofs[0]
    other = ch.CHClient()
    other._client = _Driver()
    other._connection_config = dict(client._connection_config)
    async with other.coordination_session():
        assert other._statement_client() is not original_channel
        await other.query_one("SELECT 3")
    assert len(client.proofs) == 2
    assert not original.closed
    await other.disconnect()
    assert not original.closed
    await client.disconnect()
    assert original.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["generation", "driver", "configuration"])
async def test_idle_transport_cannot_cross_a_connection_replacement(
    client: Any, replacement: str
) -> None:
    async with client.coordination_session():
        original_channel = client._statement_client()
        await client.query_one("SELECT 2")
    original = client.proofs[0]
    if replacement == "generation":
        client._generation += 1
    elif replacement == "driver":
        client._client = _Driver()
    else:
        client._connection_config = dict(client._connection_config, username="different")
    async with client.coordination_session():
        assert client._statement_client() is not original_channel
        await client.query_one("SELECT 3")
    assert len(client.proofs) == 2 and original.closed
    await client.disconnect()
    assert all(driver.closed for driver in client.proofs)


@pytest.mark.asyncio
async def test_owner_exit_discards_a_channel_with_an_inflight_child(client: Any) -> None:
    pending = None
    try:
        async with client.coordination_session():
            original_channel = client._statement_client()
            original = client.proofs[0]
            original.release = asyncio.Event()
            pending = asyncio.create_task(client.query_one("SELECT 2"))
            await original.entered.wait()
        assert original.closed
        async with client.coordination_session():
            assert client._statement_client() is not original_channel
            await client.query_one("SELECT 3")
    finally:
        if pending is not None:
            original.release.set()
            outcomes = await asyncio.gather(pending, return_exceptions=True)
        await client.disconnect()
    assert isinstance(outcomes[0], ch.CoordinationSessionLost)
    assert all(driver.closed for driver in client.proofs)


@pytest.mark.asyncio
async def test_idle_transport_reuse_never_revives_an_old_child_session(client: Any) -> None:
    release = asyncio.Event()

    async def later() -> None:
        await release.wait()
        with pytest.raises(ch.CoordinationSessionLost):
            await client.query_one("SELECT 2")

    pending = None
    try:
        async with client.coordination_session():
            original_channel = client._statement_client()
            pending = asyncio.create_task(later())
        async with client.coordination_session():
            assert client._statement_client() is original_channel
            release.set()
            await pending
            await client.query_one("SELECT 3")
        assert len(client.proofs) == 1 and len(client.proofs[0].calls) == 1
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["first_statement", "preflight", "unsupported", "body"])
async def test_a_refused_reused_transport_is_not_lent_to_the_next_proof(
    client: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    async with client.coordination_session():
        original_channel = client._statement_client()
    original = client.proofs[0]
    try:
        if failure == "first_statement":
            original.error = ConnectionResetError("connection reset")
            async with client.coordination_session():
                assert client._statement_client() is original_channel
                with pytest.raises(ConnectionResetError):
                    await client.query_one("SELECT 2")
            original.error = None
        elif failure == "body":
            with pytest.raises(ValueError, match="proof refused"):
                async with client.coordination_session():
                    raise ValueError("proof refused")
        else:
            async with client.coordination_session():
                if failure == "preflight":
                    with monkeypatch.context() as patch:
                        patch.setattr(
                            ch, "guard_pending_schema", AsyncMock(side_effect=ValueError())
                        )
                        with pytest.raises(ValueError):
                            await client.query_one("SELECT 2")
                else:
                    with pytest.raises(ch.CoordinationSessionLost):
                        await client.insert("loom._migration_lock", [{"name": "test"}])
        assert original.closed
        async with client.coordination_session():
            assert client._statement_client() is not original_channel
            await client.query_one("SELECT 3")
        assert len(client.proofs) == 2
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_a_cancelled_first_statement_discards_the_reused_transport_and_returns_capacity(
    client: Any,
) -> None:
    async with client.coordination_session():
        pass
    original = client.proofs[0]
    original.release = asyncio.Event()
    capacity = client._proof_slots._value

    async def proof() -> None:
        async with client.coordination_session():
            await client.query_one("SELECT 1")
            pytest.fail("a statement that was never answered admitted a proof")

    pending = asyncio.create_task(proof())
    try:
        await original.entered.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert original.closed and client._proof_slots._value == capacity
        async with client.coordination_session():
            await client.query_one("SELECT 2")
        assert len(client.proofs) == 2
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await client.disconnect()


@pytest.mark.asyncio
async def test_disconnect_cannot_receive_an_idle_channel_from_an_active_proof(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    closing, closed = asyncio.Event(), asyncio.Event()

    async def proof() -> None:
        async with client.coordination_session():
            entered.set()
            await release.wait()

    async def close_shared() -> None:
        closing.set()
        await closed.wait()

    monkeypatch.setattr(client.client, "close", close_shared)
    pending = asyncio.create_task(proof())
    disconnect = None
    try:
        await entered.wait()
        disconnect = asyncio.create_task(client.disconnect())
        await closing.wait()
        release.set()
        await pending
        assert client.proofs[0].closed
        with pytest.raises(ch.CoordinationSessionLost):
            async with client.coordination_session():
                pytest.fail("a disconnecting client admitted a proof")
    finally:
        release.set()
        closed.set()
        await asyncio.gather(pending, *([disconnect] if disconnect is not None else []))
    assert not client.connected and client._coordination_idle == []


@pytest.mark.asyncio
async def test_reused_channel_keeps_the_service_principal_for_each_fresh_session(
    client: Any,
) -> None:
    try:
        with ch.caller_shaped():
            for _ in range(2):
                async with client.coordination_session():
                    await client.query_one("SELECT 2")
            await client.query_one("SELECT 3")
        assert len(client.proofs) == 1
        calls = client.proofs[0].calls
        assert all(kwargs == {} for _, _, kwargs in calls)
        assert [settings["session_check"] for _, settings, _ in calls] == [0, 0]
        assert len({settings["session_id"] for _, settings, _ in calls}) == 2
        assert "Authorization" in client.client.calls[0][2]["transport_settings"]
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_the_session_reports_its_slot_wait_and_its_channel_open(client: Any) -> None:
    """Fails when the wait for a slot or the channel open is not named to the caller as
    it begins (a caller times a refused entry by the last name it got), or when the
    entry sends a statement."""
    seen: list[tuple[str, int, int]] = []

    def stage(name: str) -> None:
        sent = sum(len(channel.calls) for channel in client.proofs)
        seen.append((name, len(client.proofs), sent))

    async def proof() -> None:
        async with client.coordination_session(stage=stage):
            seen.append(("entered", len(client.proofs), len(client.proofs[0].calls)))

    for _ in range(ch.PROOF_SLOTS):
        await client._proof_slots.acquire()
    pending = asyncio.create_task(proof())
    try:
        for _ in range(3):
            await asyncio.sleep(0)
        # Every slot is held: the session waits, with no channel and no statement.
        assert seen == [("gate", 0, 0)]
        client._proof_slots.release()
        await pending
        assert seen == [("gate", 0, 0), ("channel", 0, 0), ("entered", 1, 0)]
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        for _ in range(ch.PROOF_SLOTS - 1):
            client._proof_slots.release()
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["gate", "channel"])
async def test_a_stage_report_that_raises_refuses_the_session_and_returns_its_slot(
    client: Any, failing: str
) -> None:
    """Fails when a caller's report that raises admits the session, keeps its slot or
    leaves its channel for the next proof."""

    def stage(name: str) -> None:
        if name == failing:
            raise RuntimeError("report failed")

    capacity = client._proof_slots._value
    with pytest.raises(RuntimeError, match="^report failed$"):
        async with client.coordination_session(stage=stage):
            pytest.fail("a failed report admitted a proof")
    assert client._proof_slots._value == capacity
    assert client._coordination_idle == []
    assert all(channel.closed for channel in client.proofs)
    await client.disconnect()


@pytest.mark.asyncio
async def test_a_proof_is_admitted_while_four_streams_are_held_open(client: Any) -> None:
    """Fails when a session waits on the slots streamed reads hold: downloads their
    clients read slowly would then refuse every proof until one of them ends."""
    try:
        async with AsyncExitStack() as streams:
            for _ in range(ch.STREAM_SLOTS):
                await streams.enter_async_context(client.raw_stream("SELECT data"))
            assert client._stream_slots.locked()
            # The bound only ends a session that waits; an admitted one never reaches it.
            async with asyncio.timeout(1), client.coordination_session():
                assert await client.query_one("SELECT 2") == {"value": 1}
            assert client._stream_slots.locked()
        assert [sql for sql, _, _ in client.proofs[0].calls] == ["SELECT 2"]
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_a_proof_finishes_while_the_request_pool_is_full(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a statement of a session waits for a request-pool slot: a pool full of
    slow reads would then spend the proof's deadline, though the session owns its
    transport."""
    monkeypatch.setattr(ch.settings, "ch_pool_wait_ms", 20)
    client._slots = TenantPool(lambda: 1)
    assert client._slots.take()  # a pool that never frees
    in_use = ch._POOL_IN_USE
    try:
        async with client.coordination_session():
            assert await client.query_one("SELECT 2") == {"value": 1}
            await client.execute("SELECT 3")
            assert ch._POOL_IN_USE == in_use
        assert len(client.proofs[0].calls) == 2
        # The pool is full for everything else.
        with pytest.raises(ch.OverloadedError):
            await client.query_one("SELECT 4")
        assert client.client.calls == [] and ch._POOL_IN_USE == in_use
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_a_proof_statement_carries_no_traffic_class_setting(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a statement of a session takes its caller's class settings: a proof a
    `bench` caller starts would then run at that class's priority, behind production
    reads."""
    by_class = {"priority": 10, "max_threads": 4, "max_memory_usage": 1_000_000}
    monkeypatch.setattr(
        ch.settings, "ch_settings_by_traffic_class", '{"bench": ' + json.dumps(by_class) + "}"
    )
    token = traffic_class_var.set(("bench", ""))
    shared = client.client
    try:
        await client.query_one("SELECT 1")
        async with client.coordination_session():
            await client.query_one("SELECT 2")
            await client.query_all("SELECT 3", settings={"max_threads": 2})
        await client.query_one("SELECT 4")
    finally:
        traffic_class_var.reset(token)
        await client.disconnect()
    # The class settings reach the caller's own reads, before and after the session.
    assert len(shared.calls) == 2
    for _, sent, _ in shared.calls:
        assert {name: sent[name] for name in by_class} == by_class
    plain, own = (sent for _, sent, _ in client.proofs[0].calls)
    assert not by_class.keys() & plain.keys()
    # What the statement sets itself and the session's own settings are unchanged.
    assert own["max_threads"] == 2 and not {"priority", "max_memory_usage"} & own.keys()
    for sent in (plain, own):
        assert sent["max_execution_time"] and sent["session_id"] and sent["session_timeout"]
        assert sent["use_query_cache"] == sent["use_query_condition_cache"] == 0


@pytest.mark.asyncio
async def test_no_more_than_the_gate_runs_at_once(client: Any) -> None:
    """Fails when sessions are not bounded by `PROOF_SLOTS`: with the stream slots out
    of the way, every waiting proof would open a transport of its own."""
    client._stream_slots = asyncio.Semaphore(100)
    proofs = ch.PROOF_SLOTS + 2
    release = asyncio.Event()
    running = peak = finished = 0

    async def proof() -> None:
        nonlocal running, peak, finished
        async with client.coordination_session():
            running += 1
            peak = max(peak, running)
            await release.wait()
            await client.query_one("SELECT 2")
            running -= 1
        finished += 1

    tasks = [asyncio.create_task(proof()) for _ in range(proofs)]
    try:
        for _ in range(50):
            await asyncio.sleep(0)
        assert running == ch.PROOF_SLOTS and len(client.proofs) == ch.PROOF_SLOTS
        assert client._proof_slots.locked()
        release.set()
        await asyncio.gather(*tasks)
        assert finished == proofs and peak == ch.PROOF_SLOTS
        # The waiting proofs took the transports the first ones returned.
        assert len(client.proofs) == ch.PROOF_SLOTS
        assert client._proof_slots._value == ch.PROOF_SLOTS
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.disconnect()
    assert all(driver.closed for driver in client.proofs)
