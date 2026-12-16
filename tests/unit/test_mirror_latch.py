"""A negative deployment decision needs fresh, same-backend ordered evidence.

Each test here is about one proof. What requests share, and the one more proof a
request gets after a refused one, is `tests/unit/test_mirror_latch_shared.py`.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.core import request_work
from server.core.ch import (
    PROOF_SLOTS,
    CoordinationSessionLost,
    current_query_tag,
    query_tag,
    statement_settings,
)
from server.core.errors import BackendTimeoutError, BackendUnavailableError, OverloadedError
from server.knowledge.store import mirror_latch as store
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.mirror_latch_fake import A, B, KeeperWorld, one_proof_a_request


@pytest.fixture(autouse=True)
def one_proof(monkeypatch):
    one_proof_a_request(monkeypatch)


@pytest.mark.parametrize(
    "operation, stage, method",
    [
        (store.enabled, "enabled.head", "query_one"),
        (store.ensure, "ensure.set", "execute"),
    ],
)
async def test_refusal_logs_only_stage_exception_type_and_numeric_code(
    operation, stage, method, caplog, monkeypatch
):
    world = KeeperWorld()
    error = RuntimeError("Code: 999. private-body SELECT secret https://example.invalid/token")
    monkeypatch.setattr(world, method, AsyncMock(side_effect=error))
    with (
        caplog.at_level("WARNING", logger=store.__name__),
        pytest.raises(
            store.LatchUnavailable, match="^Session protection state could not be confirmed$"
        ),
    ):
        await operation(ch=world)

    records = [record for record in caplog.records if record.name == store.__name__]
    assert len(records) == 1
    assert records[0].args[1:4] == (stage, "RuntimeError", 999)
    _timing_fields(records[0])
    assert records[0].exc_info is None and records[0].stack_info is None
    assert "private-body" not in caplog.text and "example.invalid" not in caplog.text
    assert not world.leases


async def test_nonce_mismatch_logs_its_stage_and_keeps_the_refusal_and_cleanup(caplog):
    world = KeeperWorld()
    world.fault = "expired_nonce"
    with caplog.at_level("WARNING", logger=store.__name__), pytest.raises(store.LatchUnavailable):
        await store.enabled(ch=world)

    records = [record for record in caplog.records if record.name == store.__name__]
    assert len(records) == 1
    assert records[0].args[1:4] == ("enabled.ordered", "LatchUnavailable", None)
    _timing_fields(records[0])
    assert not world.leases and world.counts["release"] == 1


def _timing_fields(record):
    assert len(record.args) == 8
    assert record.args[0] == (store.request_id_var.get() or "unavailable")
    elapsed, current, expired, completed = record.args[4:]
    assert type(elapsed) is int and elapsed >= 0
    assert type(current) is int and 0 <= current <= elapsed
    assert type(expired) is bool
    assert isinstance(completed, dict)
    assert all(type(value) is int and 0 <= value <= elapsed for value in completed.values())
    return elapsed, current, expired, completed


@pytest.mark.parametrize("failure", ["nonce_release", "tail"])
async def test_nonce_cleanup_failure_names_the_exact_statement(failure, caplog, monkeypatch):
    clock = ManualClock(t=1000)
    monkeypatch.setattr(store, "monotonic", clock.monotonic)
    world = KeeperWorld()
    execute, query_one = world.execute, world.query_one

    async def release(sql, params=None):
        released = world.counts["release"]
        if sql == store.LOCK_RELEASE and failure == "nonce_release" and not released:
            world.route("release")
            clock.advance(0.375)
            raise TimeoutError("private-body SELECT secret https://example.invalid/token")
        return await execute(sql, params)

    async def verify(sql, params=None):
        if sql == store._TAIL and failure == "tail":
            clock.advance(0.375)
            raise TimeoutError("private-body SELECT secret https://example.invalid/token")
        return await query_one(sql, params)

    monkeypatch.setattr(world, "execute", release)
    monkeypatch.setattr(world, "query_one", verify)
    with caplog.at_level("WARNING", logger=store.__name__), pytest.raises(store.LatchUnavailable):
        await store.enabled(ch=world)

    records = [record for record in caplog.records if record.name == store.__name__]
    assert len(records) == 1
    assert records[0].args[1:4] == (f"enabled.{failure}", "TimeoutError", None)
    elapsed, current, expired, completed = _timing_fields(records[0])
    assert (elapsed, current, expired) == (375, 375, False)
    assert completed["enabled.ordered"] == 0
    assert ("enabled.nonce_release" in completed) is (failure == "tail")
    assert records[0].exc_info is None and records[0].stack_info is None
    assert "private-body" not in caplog.text and "example.invalid" not in caplog.text
    assert not world.leases and world.counts["release"] == 2 and world.counts["ordered"] == 1


@pytest.mark.parametrize("outer_expires", [False, True])
async def test_timeout_warning_records_phase_elapsed_and_actual_outer_expiry(
    outer_expires, caplog, monkeypatch
):
    clock = ManualClock(t=1000)
    monkeypatch.setattr(store, "monotonic", clock.monotonic, raising=False)
    deadlines = []

    real_timeout = asyncio.timeout

    def timeout(seconds):
        # The request's own 5 seconds, then the proof's, which start with its slot, then
        # the second a refused proof has to release its own key.
        assert seconds == (5, None, 1)[len(deadlines)]
        deadline = real_timeout(seconds)
        deadlines.append(deadline)
        return deadline

    monkeypatch.setattr(asyncio, "timeout", timeout)

    class TimedWorld(KeeperWorld):
        @asynccontextmanager
        async def coordination_session(self, *, stage=None):
            async with super().coordination_session(stage=stage):
                clock.advance(1)
                yield

        async def query_one(self, sql, params=None):
            if sql == store._ORDERED:
                clock.advance(0.375)
                if outer_expires:
                    assert deadlines[1].when() is not None
                    deadlines[1].reschedule(asyncio.get_running_loop().time() - 1)
                    await asyncio.sleep(0)
                    pytest.fail("the outer deadline must cancel the proof")
                raise TimeoutError("private-body SELECT secret https://example.invalid/token")
            clock.advance(0.125)
            return await super().query_one(sql, params)

    world = TimedWorld()
    # A `TimeoutError` a statement raised and the proof's own deadline are the same class.
    with caplog.at_level("WARNING", logger=store.__name__), pytest.raises(store.LatchUnreadable):
        await store.enabled(ch=world)

    records = [record for record in caplog.records if record.name == store.__name__]
    assert len(records) == 1
    assert records[0].args[1:4] == ("enabled.ordered", "TimeoutError", None)
    assert _timing_fields(records[0]) == (
        1500,
        375,
        outer_expires,
        {
            "enabled.gate": 0,
            "enabled.channel": 1000,
            "enabled.head": 1125,
            "enabled.barrier": 1125,
        },
    )
    # The request's deadline, the proof's, and the one second of the own-key cleanup.
    assert len(deadlines) == 3 and not deadlines[0].expired()
    assert deadlines[1].expired() is outer_expires
    assert records[0].exc_info is None and records[0].stack_info is None
    assert "private-body" not in caplog.text and "example.invalid" not in caplog.text
    assert world.calls == ["head", "barrier", "release"] and not world.leases


async def test_positive_latch_close_timeout_has_its_own_phase(caplog, monkeypatch):
    clock = ManualClock(t=1000)
    monkeypatch.setattr(store, "monotonic", clock.monotonic, raising=False)

    class ClosingWorld(KeeperWorld):
        @asynccontextmanager
        async def coordination_session(self, *, stage=None):
            async with super().coordination_session(stage=stage):
                clock.advance(0.25)
                yield
                clock.advance(1.5)
                raise TimeoutError("private close details")

        async def query_one(self, sql, params=None):
            clock.advance(0.5)
            return await super().query_one(sql, params)

    world = ClosingWorld(enabled=True, visible=True)
    # A timeout closing the session is unreadable even after the latch was read as set.
    with caplog.at_level("WARNING", logger=store.__name__), pytest.raises(store.LatchUnreadable):
        await store.enabled(ch=world)

    records = [record for record in caplog.records if record.name == store.__name__]
    assert len(records) == 1
    assert records[0].args[1:4] == ("enabled.close", "TimeoutError", None)
    assert _timing_fields(records[0]) == (
        2250,
        1500,
        False,
        {"enabled.gate": 0, "enabled.channel": 250, "enabled.head": 750},
    )
    assert world.calls == ["head"] and not world.leases
    assert "private close details" not in caplog.text


@pytest.fixture
def observed(monkeypatch):
    """Every observation of the proof histogram: proof, outcome, stage, seconds."""
    seen = []

    class _Histogram:
        def record(self, amount, attributes):
            assert set(attributes) == {"proof", "outcome", "stage"}
            seen.append((attributes["proof"], attributes["outcome"], attributes["stage"], amount))

    monkeypatch.setattr(store, "_PROOF_SECONDS", _Histogram())
    return seen


async def test_a_successful_proof_records_its_three_stages(observed, monkeypatch):
    """Fails when a proof that reaches a decision leaves no timing, when the wait for a
    slot, the channel open and the statements are not told apart, when a statement is
    counted as part of the channel open, or when `ensure` does not add up its two
    sessions."""
    clock = ManualClock(t=1000)
    monkeypatch.setattr(store, "monotonic", clock.monotonic)
    entry = {"gate": 0.25, "channel": 0.5}

    class TimedWorld(KeeperWorld):
        def entering(self, name):
            clock.advance(entry[name])

        async def query_one(self, sql, params=None):
            clock.advance(0.0625)
            return await super().query_one(sql, params)

    assert not await store.enabled(ch=TimedWorld())
    assert observed == [
        ("enabled", "absent", "gate_wait", 0.25),
        ("enabled", "absent", "channel_open", 0.5),
        # Three reads; the two writes of this world take no time.
        ("enabled", "absent", "statements", 0.1875),
    ]

    observed.clear()
    assert await store.enabled(ch=TimedWorld(enabled=True, visible=True))
    assert observed == [
        ("enabled", "set", "gate_wait", 0.25),
        ("enabled", "set", "channel_open", 0.5),
        ("enabled", "set", "statements", 0.0625),
    ]

    observed.clear()
    await store.ensure(ch=TimedWorld())
    assert observed == [
        ("ensure", "set", "gate_wait", 0.5),
        ("ensure", "set", "channel_open", 1.0),
        ("ensure", "set", "statements", 0.125),
    ]


@pytest.mark.parametrize(
    "stage, reached",
    [
        ("gate", [("gate_wait", 0.25)]),
        ("channel", [("gate_wait", 0.25), ("channel_open", 0.25)]),
    ],
)
async def test_a_refused_proof_records_its_outcome_and_names_its_stage(
    stage, reached, observed, caplog, monkeypatch
):
    """Fails when a proof refused while its session is entered leaves no timing, has
    that time counted as statements, records a stage it never reached, or logs a stage
    that does not say which part of the entry the deadline passed in."""
    clock = ManualClock(t=1000)
    monkeypatch.setattr(store, "monotonic", clock.monotonic)

    class BusyWorld(KeeperWorld):
        def entering(self, name):
            clock.advance(0.25)
            if name == stage:
                raise TimeoutError("private-body SELECT secret https://example.invalid/token")

    world = BusyWorld()
    with caplog.at_level("WARNING", logger=store.__name__), pytest.raises(store.LatchUnreadable):
        await store.enabled(ch=world)

    records = [record for record in caplog.records if record.name == store.__name__]
    assert len(records) == 1
    assert records[0].args[1:4] == (f"enabled.{stage}", "TimeoutError", None)
    _timing_fields(records[0])
    assert observed == [("enabled", "unreadable", part, seconds) for part, seconds in reached]
    assert world.calls == [] and not world.leases
    assert "private-body" not in caplog.text and "example.invalid" not in caplog.text


async def test_a_proof_that_distrusts_what_it_read_is_timed_as_unavailable(observed):
    """Fails when the two refusals share an outcome, when `ensure` is recorded as
    `enabled`, or when a cancelled proof, which reached no decision, is recorded or
    answers its request with anything but the retryable refusal."""
    for operation, proof in ((store.enabled, "enabled"), (store.ensure, "ensure")):
        world = KeeperWorld()
        world.fault = "wrong_engine"
        with pytest.raises(store.LatchUnavailable):
            await operation(ch=world)
        assert [seen[:3] for seen in observed] == [
            (proof, "unavailable", "gate_wait"),
            (proof, "unavailable", "channel_open"),
            (proof, "unavailable", "statements"),
        ]
        assert all(seen[3] >= 0 for seen in observed)
        observed.clear()

    world = KeeperWorld()
    world.fault = "cancelled_write"
    with pytest.raises(store.LatchUnreadable):
        await store.enabled(ch=world)
    assert observed == [] and world.sessions == 1


async def test_the_proof_instruments_have_units_and_buckets_that_tell_proofs_apart(monkeypatch):
    """Fails when an instrument is created under another name or unit, when its
    creation fails and is swallowed, or on the default boundaries, which put every
    proof inside its deadline into one bucket, and a proof for one request with a proof
    for four."""
    from opentelemetry import metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
    monkeypatch.setattr(store, "_PROOF_SECONDS", None)
    monkeypatch.setattr(store, "_PROOF_MEMBERS", None)
    monkeypatch.setattr(store, "_PROOF_KEPT", None)
    monkeypatch.setattr(store, "monotonic", ManualClock(t=1000).monotonic)
    try:
        world = KeeperWorld()
        assert not await store.enabled(ch=world)
        # The kept answer serves this one.
        assert not await store.enabled(ch=world)
        exported = [
            metric
            for resource in reader.get_metrics_data().resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        ]
    finally:
        provider.shutdown()

    exported.sort(key=lambda metric: metric.name)
    assert [(metric.name, metric.unit) for metric in exported] == [
        ("loom.knowledge.session_proof.duration", "s"),
        ("loom.knowledge.session_proof.kept", "{request}"),
        ("loom.knowledge.session_proof.members", "{request}"),
    ]
    (kept,) = exported[1].data.data_points
    assert dict(kept.attributes) == {"outcome": "absent", "proof": "enabled"}
    assert kept.value == 1
    (answered,) = exported[2].data.data_points
    assert dict(answered.attributes) == {"outcome": "absent", "proof": "enabled"}
    assert (answered.count, answered.sum) == (1, 1)
    assert tuple(answered.explicit_bounds) == store._PROOF_MEMBERS_BOUNDS
    # Nobody, one request and two each have a bucket: a bound is inclusive.
    assert store._PROOF_MEMBERS_BOUNDS[:3] == (0, 1, 2)
    points = exported[0].data.data_points
    assert sorted(tuple(sorted(point.attributes.items())) for point in points) == [
        (("outcome", "absent"), ("proof", "enabled"), ("stage", stage))
        for stage in ("channel_open", "gate_wait", "statements")
    ]
    for point in points:
        assert point.count == 1 and 0 <= point.sum < 5
        assert tuple(point.explicit_bounds) == store._PROOF_SECONDS_BOUNDS
    assert max(store._PROOF_SECONDS_BOUNDS) == 5 and min(store._PROOF_SECONDS_BOUNDS) > 0


async def test_a_recorder_that_raises_changes_no_answer(caplog, monkeypatch):
    """Fails when a histogram that raises, or a warning about it that raises, turns an
    admission into a refusal or a refusal into another answer, or when the failure is
    logged for every proof."""

    class _Broken:
        def record(self, amount, attributes):
            raise RuntimeError("private recorder failure")

    async def answers():
        assert not await store.enabled(ch=KeeperWorld())
        assert await store.enabled(ch=KeeperWorld(enabled=True, visible=True))
        ensured = KeeperWorld()
        await store.ensure(ch=ensured)
        assert ensured.enabled
        distrusted = KeeperWorld()
        distrusted.fault = "wrong_engine"
        with pytest.raises(
            store.LatchUnavailable, match="^Session protection state could not be confirmed$"
        ) as refused:
            await store.enabled(ch=distrusted)
        assert type(refused.value) is store.LatchUnavailable

    monkeypatch.setattr(store, "_PROOF_SECONDS", _Broken())
    monkeypatch.setattr(store, "_RECORD_FAILED", False)
    with caplog.at_level("WARNING", logger=store.__name__):
        await answers()
    dropped = [
        record
        for record in caplog.records
        if record.name == store.__name__ and "metrics" in record.msg
    ]
    assert len(dropped) == 1 and dropped[0].args == ("RuntimeError",)
    assert "private recorder failure" not in caplog.text

    def broken_logger(*args, **kwargs):
        raise RuntimeError("private logging failure")

    monkeypatch.setattr(store, "_RECORD_FAILED", False)
    monkeypatch.setattr(store.log, "warning", broken_logger)
    await answers()


async def test_diagnostic_logger_failure_cannot_replace_the_privacy_refusal(monkeypatch):
    world = KeeperWorld()
    monkeypatch.setattr(world, "query_one", AsyncMock(side_effect=TimeoutError("private timeout")))

    def broken_logger(*args, **kwargs):
        raise RuntimeError("private logging failure")

    monkeypatch.setattr(store.log, "warning", broken_logger)
    with pytest.raises(
        store.LatchUnavailable, match="^Session protection state could not be confirmed$"
    ):
        await store.enabled(ch=world)
    assert not world.leases


@pytest.mark.parametrize("operation", [store.enabled, store.ensure])
async def test_a_proof_that_timed_out_or_found_no_slot_is_unreadable(operation, monkeypatch):
    """Fails when a proof that read nothing is classed with a refusal of what was read,
    or when distrusted evidence, a connection failure, the client's statement deadline or
    a lost coordination session stops being that constant refusal."""
    for error in (
        TimeoutError("private timeout"),
        OverloadedError("every ClickHouse connection of this process is busy; retry shortly"),
    ):
        world = KeeperWorld()
        monkeypatch.setattr(world, "query_one", AsyncMock(side_effect=error))
        with pytest.raises(
            store.LatchUnreadable, match="^Session protection state could not be confirmed$"
        ):
            await operation(ch=world)
        assert not world.enabled and not world.leases

    distrusted = KeeperWorld()
    distrusted.fault = "wrong_engine"
    worlds = [distrusted]
    for error in (
        ConnectionError("private peer"),
        OperationalError("Network Error: private peer"),
        BackendUnavailableError("private reconnect"),
        # The client's own statement deadline, which is not a `TimeoutError`.
        BackendTimeoutError("private statement", statement_class="read", timeout_s=2),
        CoordinationSessionLost(),
    ):
        world = KeeperWorld()
        monkeypatch.setattr(world, "query_one", AsyncMock(side_effect=error))
        worlds.append(world)
    for world in worlds:
        with pytest.raises(store.LatchUnavailable) as refused:
            await operation(ch=world)
        assert type(refused.value) is store.LatchUnavailable
        assert not world.enabled and not world.leases


@pytest.mark.parametrize("operation", [store.enabled, store.ensure])
async def test_a_statement_clickhouse_was_too_busy_to_run_is_unreadable(operation, monkeypatch):
    """Fails when ClickHouse short of shared memory, or at its limit of queries, answers
    as a set latch because the statement ran inside a coordination session, where the
    error stays the driver's; or when the statement's own memory limit, or a state of the
    latch's own store, turns retryable."""
    for busy in (
        "Code: 241. DB::Exception: (total) memory limit exceeded: private detail",
        "Code: 241. DB::Exception: Memory limit (for user) exceeded: private detail",
        "Code: 241. DB::Exception: User memory limit exceeded: private detail",
        "Code: 202. DB::Exception: Too many simultaneous queries. Maximum: 100",
    ):
        world = KeeperWorld()
        monkeypatch.setattr(world, "query_one", AsyncMock(side_effect=DatabaseError(busy)))
        with pytest.raises(
            store.LatchUnreadable, match="^Session protection state could not be confirmed$"
        ):
            await operation(ch=world)
        assert not world.enabled and not world.leases

    for own in (
        "Code: 241. DB::Exception: Query memory limit exceeded: private detail",
        "Code: 241. DB::Exception: Memory limit (for query) exceeded: private detail",
        "Code: 225. DB::Exception: Cannot use any of provided ZooKeeper nodes",
        "Code: 999. DB::Exception: Session expired",
        "Code: 242. DB::Exception: Table is in readonly mode",
        "Code: 319. DB::Exception: Unknown status, client must retry",
    ):
        world = KeeperWorld()
        monkeypatch.setattr(world, "query_one", AsyncMock(side_effect=DatabaseError(own)))
        with pytest.raises(store.LatchUnavailable) as refused:
            await operation(ch=world)
        assert type(refused.value) is store.LatchUnavailable
        assert not world.enabled and not world.leases


async def test_an_absence_is_reused_only_inside_its_window(monkeypatch):
    """Fails when an absence answers a call that arrives `KEPT_SECONDS` after the call
    its proof was started for: a latch set by another process would stay unseen."""
    clock = ManualClock(t=1000)
    monkeypatch.setattr(store, "monotonic", clock.monotonic)
    world = KeeperWorld()
    assert not await store.enabled(ch=world)
    assert not world.leases and world.counts["barrier"] == 1
    # Another process enables after the first decision; this follower has not seen it.
    world.enabled = True
    assert not await store.enabled(ch=world)
    assert world.counts["barrier"] == 1
    clock.advance(store.KEPT_SECONDS)
    assert await store.enabled(ch=world)
    assert not world.leases and world.counts["barrier"] == 2


async def test_ensure_never_takes_an_enabled_proofs_absence(monkeypatch):
    """Fails when `ensure` takes the absence an `enabled` proof kept: a process that must
    write the latch would admit with the latch unwritten."""
    # A stopped clock: every call is inside the window.
    monkeypatch.setattr(store, "monotonic", ManualClock(t=1000).monotonic)
    world = KeeperWorld()
    assert not await store.enabled(ch=world)
    await store.ensure(ch=world, reuse_kept=True)
    assert world.counts["set"] == 1 and world.enabled
    # The `set` that write confirmed answers the next `ensure` that asks for it.
    await store.ensure(ch=world, reuse_kept=True)
    assert world.counts["set"] == 1 and not world.leases


async def test_known_positive_latch_needs_no_barrier_or_cleanup():
    """Fails when a latch read as set costs more than the session's first statement."""
    world = KeeperWorld(enabled=True, visible=True)
    assert await store.enabled(ch=world)
    assert world.calls == ["head"] and world.sessions == 1 and not world.leases


async def test_an_absent_proof_sends_five_statements_in_order():
    """Fails when an absent proof sends a statement more or fewer than its five, sends
    them in another order (the ordered read before the barrier, the tail before the
    release), or leaves its own key behind."""
    world = KeeperWorld()
    assert not await store.enabled(ch=world)
    assert world.calls == ["head", "barrier", "ordered", "release", "tail"]
    assert world.sessions == 1 and not world.leases


async def test_ensure_sends_a_head_the_write_and_a_head():
    """Fails when `ensure` sends a separate engines or latch statement, skips the write
    because its first head read the latch as set, or confirms in the first session."""
    for visible in (False, True):
        world = KeeperWorld(enabled=False, visible=visible)
        await store.ensure(ch=world)
        assert world.calls == ["head", "set", "head"]
        assert world.sessions == 2 and world.enabled and not world.leases


@pytest.mark.parametrize("statement", ["head", "barrier", "ordered", "release"])
async def test_a_keeper_client_replaced_after_any_statement_is_refused(statement):
    """Fails when a proof whose Keeper client changed between its head and its tail
    admits: its barrier and its ordered latch read may not have used one client. After
    `ordered` is the case only the tail can see."""
    world = KeeperWorld()
    world.keeper_replaced_after = statement
    with pytest.raises(
        store.LatchUnavailable, match="^Session protection state could not be confirmed$"
    ) as refused:
        await store.enabled(ch=world)
    assert type(refused.value) is store.LatchUnavailable
    assert world.calls[:5] == ["head", "barrier", "ordered", "release", "tail"]
    assert world.clients[A] > 101 and not world.leases


@pytest.mark.parametrize("visible", [False, True])
async def test_a_wrong_engine_sends_no_barrier_whatever_the_head_read_of_the_latch(visible):
    """Fails when the latch value of a head whose engines are wrong is trusted: a table
    that is not the Keeper-backed latch answers neither `set` nor a barrier write."""
    world = KeeperWorld(enabled=visible, visible=visible)
    world.fault = "wrong_engine"
    with pytest.raises(store.LatchUnavailable) as refused:
        await store.enabled(ch=world)
    assert type(refused.value) is store.LatchUnavailable
    assert world.calls == ["head"] and not world.leases


@pytest.mark.parametrize("deadline", [False, True])
@pytest.mark.parametrize("statement", ["head", "barrier", "ordered", "release", "tail"])
async def test_a_proof_refused_at_any_statement_admits_nobody_and_the_next_proof_starts_from_its_own_head(
    statement, deadline
):
    """Fails when a proof one of whose statements failed, or outlasted the deadline,
    after the store ran it admits its request, leaves its own key once the barrier was
    sent, or hands anything to the next proof: that one sends all five statements, in
    a session of its own, with a key of its own."""
    world = KeeperWorld()
    query_one, execute = world.query_one, world.execute
    keys = []

    async def failing(real, sql, params=None):
        if sql == store._BARRIER:
            keys.append((params["name"], params["me"]))
        result = await real(sql, params)
        if world.calls[-1] == statement and world.counts[statement] == 1:
            if deadline:
                await asyncio.sleep(10)
            raise RuntimeError("private backend detail")
        return result

    world.query_one = partial(failing, query_one)
    world.execute = partial(failing, execute)
    with idle_time(asyncio.get_running_loop(), ManualClock(t=1000.0)):
        with pytest.raises(store.LatchUnavailable) as refused:
            await store.enabled(ch=world)
        assert type(refused.value) is (
            store.LatchUnreadable if deadline else store.LatchUnavailable
        )
        # The refused proof ends by itself, after the release of its own key.
        for _ in range(20):
            if not world.proof_tasks:
                break
            await asyncio.sleep(0)
        assert not world.proof_tasks and not world.leases
        sent = ["head", "barrier", "ordered", "release", "tail"]
        sent = sent[: sent.index(statement) + 1]
        # A proof that sent its barrier releases its own key, once more than it had.
        assert world.calls == sent + (["release"] if statement != "head" else [])

        del world.calls[:]
        assert not await store.enabled(ch=world)
    assert world.calls == ["head", "barrier", "ordered", "release", "tail"]
    assert world.sessions == 2 and not world.leases
    assert len(keys) == len({name for name, _ in keys}) == len({me for _, me in keys})
    assert len(keys) == (1 if statement == "head" else 2)


@pytest.mark.parametrize("stage", ["ordered", "tail"])
async def test_every_read_attests_its_backend_even_when_the_latch_or_nonce_is_empty(stage):
    world = KeeperWorld()
    world.routes[stage, 1] = B
    with pytest.raises(
        store.LatchUnavailable, match="^Session protection state could not be confirmed$"
    ):
        await store.enabled(ch=world)
    # Refused, and the key the proof wrote is released.
    assert world.calls[-1] == "release" and not world.leases


async def test_write_on_another_bootstrap_backend_cannot_pass_an_a_b_a_read_sequence():
    world = KeeperWorld(enabled=True)
    world.routes["barrier", 1] = B
    with pytest.raises(store.LatchUnavailable):
        await store.enabled(ch=world)
    assert not world.visible[A] and world.visible[B]
    assert world.counts["ordered"] == 1 and not world.leases


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_engine",
        "wrong_ensemble",
        "wrong_primary_key",
        "missing_keeper",
        "expired_keeper",
        "expired_nonce",
        "latch_backend_error",
        "ambiguous_write",
    ],
)
async def test_uncertain_or_changed_evidence_never_authorizes_an_absence(fault):
    world = KeeperWorld()
    world.fault = fault
    with pytest.raises(
        store.LatchUnavailable, match="^Session protection state could not be confirmed$"
    ):
        await store.enabled(ch=world)
    assert not world.leases


async def test_a_duplicate_barrier_is_not_accepted_and_foreign_ownership_is_preserved():
    world = KeeperWorld()
    world.fault = "foreign_duplicate"
    with pytest.raises(store.LatchUnavailable):
        await store.enabled(ch=world)
    assert len(world.leases) == 1
    assert next(iter(world.leases.values()))[0] == "foreign-holder"
    assert world.counts["ordered"] == 0


async def test_cleanup_failure_cannot_turn_an_unlatched_read_into_admission():
    world = KeeperWorld()
    world.fault = "cleanup_error"
    with pytest.raises(store.LatchUnavailable):
        await store.enabled(ch=world)
    assert len(world.leases) == 1 and world.counts["release"] == 2


async def test_cancellation_after_commit_cleans_only_the_own_key_and_never_admits():
    world = KeeperWorld()
    world.fault = "cancelled_write"
    # The proof's task is cancelled, not the request: the request is refused, retryably.
    with pytest.raises(store.LatchUnreadable):
        await store.enabled(ch=world)
    assert not world.leases and world.counts["release"] == 1
    assert world.slots._value == PROOF_SLOTS and not world.proof_tasks


@pytest.mark.parametrize("racing", [False, True])
async def test_positive_enablement_is_confirmed_without_a_negative_barrier(racing):
    world = KeeperWorld()
    world.fault = "racing_set" if racing else ""
    await store.ensure(ch=world)
    assert world.enabled and world.visible[A]
    assert world.counts["set"] == 1 and not world.counts["barrier"]
    # A plain `ensure`, the heartbeat's, writes again inside the window.
    await store.ensure(ch=world)
    assert world.counts["set"] == 2


async def test_enablement_after_an_erasure_does_not_trust_a_followers_stale_positive():
    world = KeeperWorld(enabled=False, visible=True)
    await store.ensure(ch=world)
    assert world.enabled and world.counts["set"] == 1


@pytest.mark.parametrize("operation", [store.enabled, store.ensure])
@pytest.mark.parametrize("outcome", ["success", "refusal", "cancelled"])
async def test_admission_restores_the_callers_query_tag_after_every_exit(operation, outcome):
    class CancelledWorld(KeeperWorld):
        async def query_one(self, sql, params=None):
            raise asyncio.CancelledError()

    world = CancelledWorld() if outcome == "cancelled" else KeeperWorld()
    if outcome == "refusal":
        world.fault = "wrong_engine"
    with request_work.http_owner({}), query_tag("memory.search caller-request-id"):
        request_work.begin()
        if outcome == "success":
            await operation(ch=world)
        else:
            # A proof cancelled in its own task refuses the request; it cancels nothing.
            error = store.LatchUnreadable if outcome == "cancelled" else store.LatchUnavailable
            with pytest.raises(error):
                await operation(ch=world)
        assert current_query_tag() == "memory.search caller-request-id"
        following = statement_settings("SELECT 42")
        assert following["log_comment"] == "memory.search caller-request-id"
        assert following["query_id"].startswith("caller-request-id:")


async def test_positive_repair_refuses_a_write_routed_away_from_the_validated_store():
    world = KeeperWorld(enabled=False, visible=True)
    # Both metadata reads and the stale positive stay on A; only SET reaches drifted B.
    world.routes["set", 1] = B
    world.detached_stores.add(B)
    with pytest.raises(store.LatchUnavailable):
        await store.ensure(ch=world)
    assert not world.enabled
