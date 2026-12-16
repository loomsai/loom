"""The sign-in state sweep: expired keys deleted 500 to a strict statement, in at most
five reads of the table a pass, within the pass's stop, with a transient failure sent
again and a lost race costing only its batch."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.auth import claims
from server.core.ch import statement_timeout_var
from server.core.errors import BackendTimeoutError
from server.settings import settings
from server.workers import pass_context
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.asyncio

SESSION_EXPIRED = (
    "Code: 999. DB::Exception: Coordination error: Session expired. (KEEPER_EXCEPTION)"
)
CONNECTION_LOSS = (
    "Code: 999. DB::Exception: Coordination error: Connection loss. (KEEPER_EXCEPTION)"
)
NO_ZOOKEEPER = "Code: 225. DB::Exception: Cannot use ZooKeeper table. (NO_ZOOKEEPER)"
BAD_VERSION = (
    "Code: 999. DB::Exception: Transaction failed (Bad version): Op #0. (KEEPER_EXCEPTION)"
)
NO_NODE = (
    "Code: 999. DB::Exception: Transaction failed (No node): Op #3, path: "
    "/loom/oauth_signin_state/data/a2V5. (KEEPER_EXCEPTION)"
)
UNKNOWN_TABLE = "Code: 60. DB::Exception: Unknown table loom.oauth_signin_state. (UNKNOWN_TABLE)"


def _keys(n: int, tag: str = "k") -> list[str]:
    return [f"{tag}:{i}" for i in range(n)]


class _Client:
    """Records each statement the sweep sends. A read answers the next of `reads` (a key
    list, or an error it raises); the clock moves 1 s with each DELETE sent, and the
    DELETE then raises what `fail` answers for its number (1-based)."""

    def __init__(
        self,
        clock: ManualClock,
        reads: list[list[str] | BaseException],
        *,
        fail: Callable[[int], str | None] = lambda n: None,
        after_delete: Callable[[int], None] = lambda n: None,
        on_read: Callable[[int], None] = lambda n: None,
    ) -> None:
        self.clock, self.reads, self.fail = clock, list(reads), fail
        self.after_delete, self.on_read = after_delete, on_read
        self.selects: list[tuple[str, dict[str, Any], float]] = []
        self.deletes: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.selects.append((sql, dict(params or {}), statement_timeout_var.get()))
        self.on_read(len(self.selects))
        answer = self.reads.pop(0) if self.reads else []
        if isinstance(answer, BaseException):
            raise answer
        return [{"claim_key": k} for k in answer]

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        self.deletes.append((sql, dict(params or {})))
        self.clock.advance(1)
        n = len(self.deletes)
        self.after_delete(n)
        error = self.fail(n)
        if error is not None:
            raise DatabaseError(error)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock()
    monkeypatch.setattr(claims, "_clock", clock)
    monkeypatch.setattr(claims, "_sleep", clock.async_sleep)
    return clock


def _once(number: int, error: str) -> Callable[[int], str | None]:
    return lambda n: error if n == number else None


def _batches(ch: _Client) -> list[list[str]]:
    return [params["keys"] for _, params in ch.deletes]


async def test_a_pass_reads_the_expired_keys_once_and_deletes_them_500_to_a_strict_statement(
    clock: ManualClock,
) -> None:
    keys = _keys(1200)
    ch = _Client(clock, [keys])
    done = await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 1
    sql, params, _ = ch.selects[0]
    assert params == {"n": 100_000} and "LIMIT {n:UInt32}" in sql
    assert "expires_at < toUInt32(now())" in sql
    assert [len(b) for b in _batches(ch)] == [500, 500, 200]
    assert sum(_batches(ch), []) == keys
    for sql, _ in ch.deletes:
        assert "claim_key IN {keys:Array(String)}" in sql
        assert "expires_at < toUInt32(now())" in sql
        assert "keeper_map_strict_mode = 1" in sql
    assert done == claims.Swept(
        expired_seen=1200, batches_deleted=3, batches_voided=0, reads=1, stopped_short=0
    )


async def test_with_no_expired_key_a_pass_sends_only_its_read(clock: ManualClock) -> None:
    ch = _Client(clock, [[]])
    done = await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 1 and ch.deletes == []
    assert (done.expired_seen, done.stopped_short) == (0, 0)


async def test_the_read_runs_under_the_time_left_to_the_stop_capped_at_the_ddl_bound(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 600)
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 300.0)
    ch = _Client(clock, [_keys(600), _keys(10, "b")])
    await claims.sweep_keys(ch, stop_at=450)
    # The first read at 0 s; the second after two DELETEs, at 2 s.
    assert [scope for _, _, scope in ch.selects] == [300, 300]
    clock.t = 0
    ch = _Client(clock, [_keys(600), _keys(10, "b")])
    await claims.sweep_keys(ch, stop_at=100)
    assert [scope for _, _, scope in ch.selects] == [100, 98]


async def test_a_read_cut_by_its_deadline_before_the_stop_raises(clock: ManualClock) -> None:
    ch = _Client(clock, [BackendTimeoutError("read ran past 300 s")])
    with pytest.raises(BackendTimeoutError):
        await claims.sweep_keys(ch, stop_at=450)
    assert clock.sleeps == []


async def test_a_read_cut_at_the_stop_ends_the_pass_with_the_batches_that_landed(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 600)

    # The second read's scope is the time left to the stop: it runs out there.
    def run_out(n: int) -> None:
        if n == 2:
            clock.t = 450

    ch = _Client(clock, [_keys(600), BackendTimeoutError("cut")], on_read=run_out)
    done = await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 2 and len(ch.deletes) == 2
    assert (done.expired_seen, done.batches_deleted, done.stopped_short) == (600, 2, 1)


@pytest.mark.parametrize("race", [BAD_VERSION, NO_NODE])
async def test_a_key_changed_under_a_batch_voids_only_that_batch(
    clock: ManualClock, race: str
) -> None:
    ch = _Client(clock, [_keys(1200)], fail=_once(2, race))
    done = await claims.sweep_keys(ch, stop_at=450)
    assert [len(b) for b in _batches(ch)] == [500, 500, 200]
    assert (done.batches_deleted, done.batches_voided, done.stopped_short) == (2, 1, 1)
    assert clock.sleeps == []


async def test_a_voided_batch_a_later_round_deletes_does_not_stop_the_pass_short(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 1000)
    first = _keys(1000)
    ch = _Client(clock, [first, first[500:]], fail=_once(2, BAD_VERSION))
    done = await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 2 and _batches(ch)[-1] == first[500:]
    assert (done.batches_deleted, done.batches_voided, done.stopped_short) == (2, 1, 0)


@pytest.mark.parametrize("error", [SESSION_EXPIRED, CONNECTION_LOSS, NO_ZOOKEEPER])
async def test_a_transient_failure_of_a_batch_is_sent_again_and_lands(
    clock: ManualClock, error: str
) -> None:
    ch = _Client(clock, [_keys(1200)], fail=_once(2, error))
    done = await claims.sweep_keys(ch, stop_at=450)
    batches = _batches(ch)
    assert [len(b) for b in batches] == [500, 500, 500, 200] and batches[1] == batches[2]
    assert clock.sleeps == [1.0]
    assert (done.batches_deleted, done.batches_voided, done.stopped_short) == (3, 0, 0)


async def test_a_transient_failure_of_a_read_is_sent_again_within_the_read_budget(
    clock: ManualClock,
) -> None:
    ch = _Client(clock, [DatabaseError(SESSION_EXPIRED), _keys(3)])
    done = await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 2 and len(ch.deletes) == 1
    assert clock.sleeps == [1.0]
    assert (done.expired_seen, done.reads, done.stopped_short) == (3, 2, 0)


async def test_reads_that_keep_failing_raise_at_the_budget_of_five(clock: ManualClock) -> None:
    """Each read lists the whole table in Keeper: a re-sent one counts as one of five."""
    ch = _Client(clock, [DatabaseError(SESSION_EXPIRED)] * 20)
    with pytest.raises(DatabaseError, match="Session expired"):
        await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == claims._READS_PER_PASS == 5
    assert ch.deletes == [] and clock.sleeps == [1.0] * 4


async def test_a_transient_failure_of_the_last_read_ends_a_pass_that_deleted_keys(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 600)
    reads: list[list[str] | BaseException] = [_keys(600, f"r{i}") for i in range(4)]
    ch = _Client(clock, [*reads, DatabaseError(SESSION_EXPIRED)])
    done = await claims.sweep_keys(ch, stop_at=10_000)
    assert len(ch.selects) == 5 and len(ch.deletes) == 8 and clock.sleeps == []
    assert done == claims.Swept(
        expired_seen=2400, batches_deleted=8, batches_voided=0, reads=5, stopped_short=1
    )


async def test_a_read_failing_transiently_near_the_stop_ends_a_pass_that_deleted_keys(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 600)
    ch = _Client(clock, [_keys(600), DatabaseError(SESSION_EXPIRED)])
    # Two DELETEs bring the clock to 2 s: a 1 s wait before a re-send would reach the stop.
    done = await claims.sweep_keys(ch, stop_at=2.5)
    assert len(ch.selects) == 2 and len(ch.deletes) == 2 and clock.sleeps == []
    assert done == claims.Swept(
        expired_seen=600, batches_deleted=2, batches_voided=0, reads=2, stopped_short=1
    )
    assert [r.getMessage() for r in caplog.records if r.name == claims.log.name] == [
        f"oauth claims: sweep pass ended short on {SESSION_EXPIRED}"
    ]


async def test_a_transient_failure_that_persists_raises_once_the_stop_is_near(
    clock: ManualClock,
) -> None:
    ch = _Client(clock, [_keys(1200)], fail=lambda n: SESSION_EXPIRED)
    with pytest.raises(DatabaseError, match="Session expired"):
        await claims.sweep_keys(ch, stop_at=5)
    # DELETEs at 0, 2 and 4 s with a 1 s wait after the first two; at 5 s the next wait
    # would reach the stop.
    assert len(ch.deletes) == 3 and clock.sleeps == [1.0, 1.0]
    assert clock() == 5


@pytest.mark.parametrize("error", [SESSION_EXPIRED, CONNECTION_LOSS, NO_ZOOKEEPER])
async def test_a_batch_failing_transiently_near_the_stop_ends_a_pass_that_deleted_keys(
    clock: ManualClock, error: str
) -> None:
    ch = _Client(clock, [_keys(1200)], fail=lambda n: error if n >= 2 else None)
    done = await claims.sweep_keys(ch, stop_at=5)
    # DELETE 1 lands at 0 s; DELETE 2 fails at 1 and 3 s with a 1 s wait between, and at
    # 4 s the next wait would reach the stop.
    assert len(ch.deletes) == 3 and clock.sleeps == [1.0]
    assert _batches(ch)[1] == _batches(ch)[2]
    assert done == claims.Swept(
        expired_seen=1200, batches_deleted=1, batches_voided=0, reads=1, stopped_short=1
    )


async def test_a_batch_an_earlier_round_landed_lets_a_failing_batch_end_the_pass_short(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 600)
    ch = _Client(
        clock, [_keys(600), _keys(600, "b")], fail=lambda n: SESSION_EXPIRED if n >= 3 else None
    )
    done = await claims.sweep_keys(ch, stop_at=5)
    assert len(ch.selects) == 2 and len(ch.deletes) == 4 and clock.sleeps == [1.0]
    assert done == claims.Swept(
        expired_seen=1200, batches_deleted=2, batches_voided=0, reads=2, stopped_short=1
    )


async def test_another_error_after_a_batch_landed_still_raises_at_once(
    clock: ManualClock,
) -> None:
    ch = _Client(clock, [_keys(1200)], fail=_once(2, UNKNOWN_TABLE))
    with pytest.raises(DatabaseError, match="UNKNOWN_TABLE"):
        await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.deletes) == 2 and clock.sleeps == []


async def test_another_error_raises_at_once(clock: ManualClock) -> None:
    ch = _Client(clock, [_keys(1200)], fail=_once(1, UNKNOWN_TABLE))
    with pytest.raises(DatabaseError, match="UNKNOWN_TABLE"):
        await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.deletes) == 1 and clock.sleeps == []
    ch = _Client(clock, [DatabaseError(UNKNOWN_TABLE)])
    with pytest.raises(DatabaseError, match="UNKNOWN_TABLE"):
        await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 1 and clock.sleeps == []


async def test_a_full_round_starts_another_and_a_short_one_ends_the_pass(
    clock: ManualClock,
) -> None:
    ch = _Client(clock, [_keys(100_000), _keys(7, "b"), _keys(5, "c")])
    done = await claims.sweep_keys(ch, stop_at=10_000)
    assert len(ch.selects) == 2 and len(ch.deletes) == 201
    assert (done.expired_seen, done.stopped_short) == (100_007, 0)


async def test_a_full_round_whose_every_batch_was_voided_ends_the_pass(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 1000)
    ch = _Client(clock, [_keys(1000), _keys(1000), _keys(1000)], fail=lambda n: BAD_VERSION)
    done = await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 1 and len(ch.deletes) == 2
    assert (done.batches_deleted, done.batches_voided, done.stopped_short) == (0, 2, 1)


async def test_a_pass_reads_the_table_at_most_five_times(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 600)
    ch = _Client(clock, [_keys(600, f"r{i}") for i in range(7)])
    done = await claims.sweep_keys(ch, stop_at=10_000)
    assert len(ch.selects) == 5 and len(ch.deletes) == 10
    assert done == claims.Swept(
        expired_seen=3000, batches_deleted=10, batches_voided=0, reads=5, stopped_short=1
    )


async def test_the_stop_ends_the_pass_before_a_batch(clock: ManualClock) -> None:
    ch = _Client(clock, [_keys(1200)])
    done = await claims.sweep_keys(ch, stop_at=1.5)
    # The checks before the batches read 0, 1 and 2 s.
    assert [len(b) for b in _batches(ch)] == [500, 500]
    assert (done.expired_seen, done.batches_deleted, done.stopped_short) == (1200, 2, 1)


async def test_the_stop_ends_the_pass_before_a_round(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 600)
    ch = _Client(clock, [_keys(600), _keys(10, "b")])
    done = await claims.sweep_keys(ch, stop_at=1.5)
    assert len(ch.selects) == 1 and len(ch.deletes) == 2 and done.stopped_short == 1
    clock.t = 0
    ch = _Client(clock, [_keys(600), _keys(10, "b")])
    done = await claims.sweep_keys(ch, stop_at=100)
    assert len(ch.selects) == 2 and len(ch.deletes) == 3 and done.stopped_short == 0


async def test_with_the_stop_already_past_a_pass_sends_nothing(clock: ManualClock) -> None:
    ch = _Client(clock, [_keys(10)])
    done = await claims.sweep_keys(ch, stop_at=0)
    assert ch.selects == [] and ch.deletes == []
    assert done == claims.Swept(stopped_short=1)


async def test_a_stopped_pass_sends_no_further_statement(clock: ManualClock) -> None:
    with pass_context.ensure_pass("oauth_signin_state_sweep") as ctx:
        ch = _Client(clock, [_keys(1200)], after_delete=lambda n: ctx.stopped.set())
        with pytest.raises(pass_context.PassStopped):
            await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 1 and len(ch.deletes) == 1


async def test_a_stop_during_a_retry_sends_no_resend(clock: ManualClock) -> None:
    with pass_context.ensure_pass("oauth_signin_state_sweep") as ctx:

        def stop_on_second(n: int) -> None:
            if n == 2:
                ctx.stopped.set()

        ch = _Client(
            clock, [_keys(1200)], fail=_once(2, SESSION_EXPIRED), after_delete=stop_on_second
        )
        with pytest.raises(pass_context.PassStopped):
            await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.deletes) == 2 and clock.sleeps == []


async def test_a_stop_after_a_full_round_sends_no_second_read(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_KEYS_PER_ROUND", 600)
    with pass_context.ensure_pass("oauth_signin_state_sweep") as ctx:

        def stop_on_last(n: int) -> None:
            if n == 2:
                ctx.stopped.set()

        ch = _Client(clock, [_keys(600), _keys(10, "b")], after_delete=stop_on_last)
        with pytest.raises(pass_context.PassStopped):
            await claims.sweep_keys(ch, stop_at=450)
    assert len(ch.selects) == 1 and len(ch.deletes) == 2


async def test_a_pass_stopped_before_it_starts_sends_nothing(clock: ManualClock) -> None:
    with pass_context.ensure_pass("oauth_signin_state_sweep") as ctx:
        ctx.stopped.set()
        ch = _Client(clock, [_keys(10)])
        with pytest.raises(pass_context.PassStopped):
            await claims.sweep_keys(ch, stop_at=450)
    assert ch.selects == [] and ch.deletes == []


async def test_a_stale_lease_sends_nothing(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.workers import leader

    class _Stale:
        def fresh(self) -> bool:
            return False

    monkeypatch.setattr(leader, "current", lambda: _Stale())
    with pass_context.ensure_pass("oauth_signin_state_sweep"):
        ch = _Client(clock, [_keys(10)])
        with pytest.raises(pass_context.PassStopped):
            await claims.sweep_keys(ch, stop_at=450)
    assert ch.selects == [] and ch.deletes == []


async def test_the_worker_pass_stops_at_half_its_deadline_and_records_its_counts(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.core import ch as ch_module
    from server.workers.registry import pass_deadline_seconds
    from server.workers.status import public_counts_of

    assert pass_deadline_seconds("oauth_signin_state_sweep") / 2 == 450
    clock.t = 1000
    ch = _Client(clock, [_keys(1200)], fail=_once(2, BAD_VERSION))
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    stops: list[float] = []
    sweep_keys = claims.sweep_keys

    async def spy(client: Any, *, stop_at: float) -> claims.Swept:
        stops.append(stop_at)
        return await sweep_keys(client, stop_at=stop_at)

    monkeypatch.setattr(claims, "sweep_keys", spy)
    caplog.set_level("INFO", logger=claims.log.name)
    with pass_context.ensure_pass("oauth_signin_state_sweep") as ctx:
        await claims.sweep()
        counts = public_counts_of(ctx)
    assert stops == [1450]
    assert counts == {
        "expired_seen": 1200,
        "batches_deleted": 2,
        "batches_voided": 1,
        "reads": 1,
        "stopped_short": 1,
    }
    lines = [r.getMessage() for r in caplog.records if r.name == claims.log.name]
    assert lines == [
        "oauth claims: sweep pass expired_seen=1200 batches_deleted=2 batches_voided=1 "
        "reads=1 stopped_short=1"
    ]


async def test_a_worker_pass_a_failing_batch_ends_short_records_its_counts(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.core import ch as ch_module
    from server.workers.status import public_counts_of

    clock.t = 1000
    ch = _Client(clock, [_keys(1200)], fail=lambda n: SESSION_EXPIRED if n >= 2 else None)
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    caplog.set_level("INFO", logger=claims.log.name)
    with pass_context.ensure_pass("oauth_signin_state_sweep") as ctx:
        await claims.sweep()
        counts = public_counts_of(ctx)
    # DELETE 2 is sent again every 2 s until a wait would reach the stop at 1450.
    assert clock() == 1450 and len(ch.deletes) == 226
    assert counts == {
        "expired_seen": 1200,
        "batches_deleted": 1,
        "batches_voided": 0,
        "reads": 1,
        "stopped_short": 1,
    }
    lines = [r.getMessage() for r in caplog.records if r.name == claims.log.name]
    assert lines == [
        f"oauth claims: sweep pass ended short on {SESSION_EXPIRED}",
        "oauth claims: sweep pass expired_seen=1200 batches_deleted=1 batches_voided=0 "
        "reads=1 stopped_short=1",
    ]
