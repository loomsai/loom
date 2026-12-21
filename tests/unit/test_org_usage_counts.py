"""An org's limits under the Postgres authority: each commit applies its change of live
heads to the org's counter rows and is refused there past the limit
(server/core/usage_counts.py); a process refuses early only an org it saw at its limit,
and the recount corrects the counters once no process of an older build may still
commit."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from server.core import instances, org_quota, pg, usage_counts
from server.core.errors import QuotaExceededError
from server.identity.workers import org_usage_recount
from server.memory.store import pg_memory
from server.observability import metrics
from server.settings import settings
from server.workers import registry

AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def postgres(monkeypatch: pytest.MonkeyPatch) -> Any:
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "org_default_max_memories", 0)
    monkeypatch.setattr(settings, "org_default_max_documents", 0)
    yield
    org_quota.reset()


class _Conn:
    """The counter statement's answer (`usage_counts.USAGE_ANSWER`): the org's sum, whether
    it is counted and whether the delta was applied, beside the delta and limit sent."""

    def __init__(self, n: int, *, counted: bool = True, applied: bool = True) -> None:
        self.n, self.counted, self.applied = n, counted, applied
        self.calls: list[tuple[Any, ...]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append(args)
        orgs, _shards, deltas, caps, retiring, _unit = args
        return [
            {
                "org": org,
                "n": self.n,
                "counted_at": AT if self.counted else None,
                "cap": cap,
                "delta": delta,
                "retiring": retiring,
                "applied": self.applied,
            }
            for org, delta, cap in zip(orgs, deltas, caps, strict=True)
        ]


@pytest.mark.asyncio
async def test_a_refused_commit_raises_with_the_count_it_read_and_holds_a_hint() -> None:
    org_quota.set_limit("o", org_quota.MEMORIES, 10)
    conn = _Conn(10, applied=False)
    with pytest.raises(QuotaExceededError) as refused:
        await usage_counts.apply(conn, "o", org_quota.MEMORIES, 1, key="k")
    assert refused.value.status_code == 409
    assert refused.value.extra["usage"] == 10 and refused.value.extra["limit"] == 10
    assert refused.value.extra["measured_at"]
    [args] = conn.calls
    assert args[0] == ["o"] and args[2:] == ([1], [10], 0, "memories")
    assert 0 <= args[1][0] < usage_counts.USAGE_SHARDS
    assert org_quota._state()["hints"] == [("o", "memories")]


@pytest.mark.asyncio
async def test_a_commit_that_changes_no_count_runs_no_statement() -> None:
    conn = _Conn(0)
    await usage_counts.apply(conn, "o", org_quota.MEMORIES, 0, key="k")
    assert conn.calls == []


@pytest.mark.asyncio
async def test_no_limit_is_sent_as_null_and_the_offset_rides_the_statement() -> None:
    conn = _Conn(3)
    await usage_counts.apply(conn, "o", org_quota.DOCUMENTS, 1, key="k")
    assert conn.calls[-1][3] == [None]  # no limit: always applied
    org_quota.set_limit("o", org_quota.DOCUMENTS, 4)
    with org_quota.retiring(1):
        await usage_counts.apply(conn, "o", org_quota.DOCUMENTS, 1, key="k")
    assert conn.calls[-1][3:5] == ([4], 1)


@pytest.mark.asyncio
async def test_a_commit_that_reaches_the_limit_holds_a_hint_once_counted() -> None:
    org_quota.set_limit("o", org_quota.MEMORIES, 5)
    await usage_counts.apply(_Conn(4, counted=False), "o", org_quota.MEMORIES, 1, key="k")
    assert org_quota._state()["hints"] == []  # an uncounted org's sum proves nothing
    await usage_counts.apply(_Conn(3), "o", org_quota.MEMORIES, 1, key="k")
    assert org_quota._state()["hints"] == []
    await usage_counts.apply(_Conn(4), "o", org_quota.MEMORIES, 1, key="k")
    assert org_quota._state()["hints"] == [("o", "memories")]


def test_the_shard_is_stable_and_within_the_rows() -> None:
    shards = {usage_counts.shard(f"key-{i}") for i in range(200)}
    assert shards == set(range(usage_counts.USAGE_SHARDS))
    assert usage_counts.shard("a/b") == usage_counts.shard("a/b")


class _Reads:
    """The org's count as `counted_usage` reads it; None: not counted."""

    def __init__(self, count: int | None) -> None:
        self.count, self.reads = count, 0

    async def __call__(self, org: str, unit: str) -> int | None:
        self.reads += 1
        return self.count


@pytest.mark.asyncio
async def test_an_early_check_reads_only_for_a_hinted_org_and_drops_the_hint_at_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(10)
    monkeypatch.setattr(org_quota, "counted_usage", reads)
    org_quota.set_limit("o", org_quota.MEMORIES, 10)
    await org_quota.refuse("o", org_quota.MEMORIES, 1)
    assert reads.reads == 0  # no hint: the commit checks
    org_quota.hold("o", org_quota.MEMORIES)
    with pytest.raises(QuotaExceededError) as refused:
        await org_quota.refuse("o", org_quota.MEMORIES, 1)
    assert reads.reads == 1 and refused.value.extra["usage"] == 10
    with org_quota.retiring(1):
        await org_quota.refuse("o", org_quota.MEMORIES, 1)  # adds none: admitted unread
    assert reads.reads == 1
    reads.count = 7  # another process deleted some
    await org_quota.refuse("o", org_quota.MEMORIES, 1)
    assert reads.reads == 2 and org_quota._state()["hints"] == []
    await org_quota.refuse("o", org_quota.MEMORIES, 1)
    assert reads.reads == 2


@pytest.mark.asyncio
async def test_a_bulk_op_reads_the_count_whatever_the_hints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(90)
    monkeypatch.setattr(org_quota, "counted_usage", reads)
    monkeypatch.setattr(settings, "org_default_max_memories", 100)
    await org_quota.refuse("o", org_quota.MEMORIES, 10, read=True)
    with pytest.raises(QuotaExceededError):
        await org_quota.refuse("o", org_quota.MEMORIES, 11, read=True)
    assert reads.reads == 2
    assert await org_quota.room("o", org_quota.MEMORIES, read=True) == 10
    assert await org_quota.room("free", org_quota.DOCUMENTS, read=True) is None
    assert reads.reads == 3


@pytest.mark.asyncio
async def test_a_worker_holds_back_only_for_a_hinted_org(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _Reads(5)
    monkeypatch.setattr(org_quota, "counted_usage", reads)
    org_quota.set_limit("o", org_quota.DOCUMENTS, 5)
    assert await org_quota.room("o", org_quota.DOCUMENTS) is None and reads.reads == 0
    org_quota.hold("o", org_quota.DOCUMENTS)
    assert await org_quota.room("o", org_quota.DOCUMENTS) == 0
    reads.count = 2
    assert await org_quota.room("o", org_quota.DOCUMENTS) == 3
    assert org_quota._state()["hints"] == []


@pytest.mark.asyncio
async def test_an_org_not_counted_is_not_refused_early_whatever_its_sum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # After a rollback an org's sum can be too high until it is counted again.
    reads = _Reads(None)
    monkeypatch.setattr(org_quota, "counted_usage", reads)
    org_quota.set_limit("o", org_quota.MEMORIES, 5)
    await org_quota.refuse("o", org_quota.MEMORIES, 1, read=True)
    assert await org_quota.room("o", org_quota.MEMORIES, read=True) is None
    org_quota.hold("o", org_quota.MEMORIES)
    assert await org_quota.room("o", org_quota.MEMORIES) is None
    assert org_quota._state()["hints"] == [] and reads.reads == 3
    org_quota.hold("o", org_quota.MEMORIES)
    await org_quota.refuse("o", org_quota.MEMORIES, 1)
    assert org_quota._state()["hints"] == [] and reads.reads == 4


def test_the_hints_keep_within_their_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org_quota, "_HINTS_CAP", 3)
    for i in range(5):
        org_quota.hold(f"o{i}", org_quota.MEMORIES)
    org_quota.hold("o2", org_quota.MEMORIES)  # seen again: the newest
    assert org_quota._state()["hints"] == [
        ("o3", "memories"),
        ("o4", "memories"),
        ("o2", "memories"),
    ]


def _key(memory_key: str, org: str = "o") -> tuple[str, ...]:
    return (org, "ns", "a", "-", "-", memory_key)


def _row(memory_key: str, version: int, *, deleted: bool = False, org: str = "o") -> dict:
    return {
        "org": org,
        "namespace": "ns",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": memory_key,
        "version": version,
        "tombstoned_at": "2026-01-01T00:00:00" if deleted else None,
    }


def test_a_commit_counts_each_key_whose_head_turns_live_or_deleted() -> None:
    stored = [
        _row("new", 1),  # no head: +1
        _row("revised", 2),  # over a live head: 0
        _row("deleted", 3, deleted=True),  # tombstone over a live head: -1
        _row("back", 4),  # live over a tombstone: +1
        _row("stale", 1),  # below its head: writes nothing
        _row("other", 1, org="p"),  # another org's own count
    ]
    keys = [_key(r["memory_key"], r["org"]) for r in stored]
    current = {
        _key("revised"): _row("revised", 1),
        _key("deleted"): _row("deleted", 1),
        _key("back"): _row("back", 1, deleted=True),
        _key("stale"): _row("stale", 5),
    }
    heads = {k: i for i, k in enumerate(keys)}
    change = pg_memory._live_change(stored, heads, sorted(keys), current)
    assert {org: delta for org, (delta, _first) in change.items()} == {"o": 1, "p": 1}
    assert change["o"][1] == min(k for k in keys if k[0] == "o")
    deletes_only = pg_memory._live_change(
        [_row("revised", 2, deleted=True)], {_key("revised"): 0}, [_key("revised")], current
    )
    assert deletes_only == {"o": (-1, _key("revised"))}
    assert pg_memory._live_change([_row("revised", 2)], {_key("revised"): 0}, [], current) == {}


class _Recount:
    """The worker's stores: the older build's beats, the due pairs, each recount's
    answer, and what it recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> None:
        self.age_s = 1e9  # since an older build's process last beat
        self.answers = answers
        self.counted: list[tuple[str, str, float]] = []
        self.skipped: list[list[tuple[str, str]]] = []
        self.uncounted: list[float] = []
        self.drift: list[tuple[str, int]] = []
        self.timeouts: list[str] = []
        # A clock that moves only as a recount runs: each costs `seconds[org]`.
        self.now = 1000.0
        self.seconds: dict[str, float] = {}
        org_usage_recount._passed_over.clear()
        monkeypatch.setattr(org_usage_recount, "_near_due", 0.0)
        monkeypatch.setattr(org_usage_recount.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(org_usage_recount, "get_client", lambda: None)
        monkeypatch.setattr(usage_counts, "older_build", self._older_build)
        monkeypatch.setattr(usage_counts, "due", self._due)
        monkeypatch.setattr(usage_counts, "recount", self._recount)
        monkeypatch.setattr(usage_counts, "uncount", self._uncount)
        monkeypatch.setattr(
            metrics, "record_org_usage_recount_drift", lambda u, n: self.drift.append((u, n))
        )
        monkeypatch.setattr(metrics, "record_org_usage_recount_timeout", self.timeouts.append)

    async def _older_build(self, _ch: Any) -> float:
        return self.age_s

    async def _due(
        self, interval_s: int, limit: int, skip: list[tuple[str, str]]
    ) -> list[tuple[str, str, bool]]:
        assert interval_s == settings.org_usage_recount_interval_s
        self.skipped.append(list(skip))
        return [
            (org, "memories", org.startswith("old"))
            for org in self.answers
            if (org, "memories") not in skip
        ]

    async def _recount(self, org: str, unit: str, *, timeout_s: float) -> int | None:
        self.counted.append((org, unit, timeout_s))
        self.now += self.seconds.get(org, 0.0)
        answer = self.answers[org]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _uncount(self, older_than_s: float) -> int:
        self.uncounted.append(older_than_s)
        return 3


def _timeout() -> Exception:
    return asyncpg.exceptions.QueryCanceledError("canceling statement due to statement timeout")


@pytest.mark.asyncio
async def test_the_recount_waits_while_an_older_build_is_live_and_counts_drift_only_after_a_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores = _Recount(monkeypatch, {"new": 7, "old": -2, "busy": None})
    stores.age_s = 1.0  # an older build's process is live
    assert await org_usage_recount.run_pass() == 0 and stores.counted == []
    stores.age_s = 1e9
    assert await org_usage_recount.run_pass() == 2
    assert [c[0] for c in stores.counted] == ["new", "old", "busy"]
    assert {c[2] for c in stores.counted} == {settings.org_usage_recount_timeout_s}
    # The first count of `new` is its baseline; `old` was off by 2 since its last count.
    assert stores.drift == [("memories", 2)]


@pytest.mark.asyncio
async def test_while_an_older_build_runs_every_org_is_marked_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    margin = usage_counts.older_build_margin_s()
    stores = _Recount(monkeypatch, {"old": 0})
    stores.age_s = 5.0
    assert await org_usage_recount.run_pass() == 0
    # Every count is older than the margin less the beat's age: all of them.
    assert stores.uncounted == [5.0 - margin] and stores.uncounted[0] < 0
    assert stores.counted == [] and stores.skipped == []
    stores.age_s = 600.0
    assert await org_usage_recount.run_pass() == 1
    assert stores.uncounted[-1] == 600.0 - margin


@pytest.mark.asyncio
async def test_an_older_build_stopped_before_the_first_pass_still_uncounts_its_orgs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A rollback with one replica or a Recreate rollout: the older build never runs
    # beside this one, so no pass sees it live; its newest beat, kept for good, is
    # 90 seconds old.
    stores = _Recount(monkeypatch, {"o": 0})
    stores.age_s = 90.0
    assert await org_usage_recount.run_pass() == 1
    assert stores.uncounted == [90.0 - usage_counts.older_build_margin_s()]
    assert stores.counted == [("o", "memories", settings.org_usage_recount_timeout_s)]


@pytest.mark.asyncio
async def test_nothing_is_counted_while_an_older_build_may_drain_after_its_stop_beat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A 2 s beat makes a 6 s live window, but the older build's stop beat, 8 s ago, came
    # before its shutdown drains, which may still commit for up to 40 s.
    monkeypatch.setattr(settings, "instance_heartbeat_seconds", 2.0)
    margin = 6.0 + instances.SHUTDOWN_DRAIN_BUDGET_S
    assert usage_counts.older_build_margin_s() == margin
    stores = _Recount(monkeypatch, {"o": 0})
    stores.age_s = 8.0
    assert await org_usage_recount.run_pass() == 0
    # Every org counted before the drains can end is marked not counted: all of them.
    assert stores.uncounted == [8.0 - margin]
    assert stores.counted == [] and stores.skipped == []
    stores.age_s = margin + 1
    assert await org_usage_recount.run_pass() == 1
    assert stores.uncounted[-1] == 1.0


@pytest.mark.asyncio
async def test_a_recount_past_its_bound_is_passed_over_and_the_pass_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores = _Recount(monkeypatch, {"big": _timeout(), "small": 0})
    # The timeout outlasts the pass budget, and does not use it up.
    stores.seconds["big"] = settings.org_usage_recount_timeout_s
    assert settings.org_usage_recount_timeout_s > org_usage_recount.PASS_BUDGET_S
    assert await org_usage_recount.run_pass() == 1
    assert [c[0] for c in stores.counted] == ["big", "small"]
    assert stores.timeouts == ["memories"]
    # The next pass leaves `big` out of what it reads, so it cannot hold the front.
    stores.counted.clear()
    assert await org_usage_recount.run_pass() == 1
    assert stores.skipped[-1] == [("big", "memories")]
    assert [c[0] for c in stores.counted] == ["small"]
    # Once the interval has passed, `big` is tried again.
    org_usage_recount._passed_over[("big", "memories")] = 0.0
    await org_usage_recount.run_pass()
    assert stores.skipped[-1] == []


@pytest.mark.asyncio
async def test_a_second_timeout_ends_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    stores = _Recount(monkeypatch, {"big": _timeout(), "huge": _timeout(), "small": 0})
    assert await org_usage_recount.run_pass() == 0
    assert [c[0] for c in stores.counted] == ["big", "huge"]
    assert stores.timeouts == ["memories", "memories"]


@pytest.mark.asyncio
async def test_a_pass_starts_no_recount_past_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    stores = _Recount(monkeypatch, {"slow": 0, "next": 0})
    stores.seconds["slow"] = org_usage_recount.PASS_BUDGET_S + 1
    assert await org_usage_recount.run_pass() == 1
    assert [c[0] for c in stores.counted] == ["slow"]


def test_the_pass_deadline_allows_two_timeouts_and_the_budget() -> None:
    from server.settings import Settings

    [row] = [r for r in registry._WORKERS if r.name == "org_usage_recount"]
    assert row.max_pass_setting == "org_usage_recount_timeout_s"
    [bound] = [
        m.le
        for m in Settings.model_fields["org_usage_recount_timeout_s"].metadata
        if getattr(m, "le", None) is not None
    ]
    # Worst pass: a timed-out recount, the budget, a second recount at the bound, and a
    # minute for connects and locks, against a deadline of the timeout plus the headroom.
    assert row.max_pass_headroom >= bound + org_usage_recount.PASS_BUDGET_S + 60


def test_the_recount_timeout_is_bounded() -> None:
    from pydantic import ValidationError

    from server.settings import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, org_usage_recount_timeout_s=301)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, org_usage_recount_interval_s=60)  # type: ignore[call-arg]


def test_the_gate_migration_is_the_marker_file() -> None:
    from server.core.paths import MIGRATIONS_DIR

    marker = MIGRATIONS_DIR / f"{usage_counts.GATE_MIGRATION}_org_usage_counts_gate.sql"
    assert marker.exists()
    assert not [line for line in marker.read_text().splitlines() if not line.startswith("--")]
    assert instances.schema_version() >= usage_counts.GATE_MIGRATION


@pytest.mark.asyncio
async def test_the_older_build_is_read_from_the_client_it_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[tuple[Any, int]] = []

    async def _read_below(ch: Any, migration: int) -> tuple[int, bool]:
        reads.append((ch, migration))
        return 90_000, False

    monkeypatch.setattr(instances, "read_below", _read_below)
    client = object()
    assert await usage_counts.older_build(client) == 90.0
    assert reads == [(client, usage_counts.GATE_MIGRATION)]


def _run_recount_command(
    monkeypatch: pytest.MonkeyPatch, age_s: float
) -> tuple[int, list[tuple[str, str, float]]]:
    """`loom org-usage recount --org o`, with the recount itself recorded."""
    import asyncio

    from server.cli import app, org_usage

    recounted: list[tuple[str, str, float]] = []

    async def _age(_ch: Any) -> float:
        return age_s

    async def _recount(org: str, unit: str, *, timeout_s: float) -> int:
        recounted.append((org, unit, timeout_s))
        return 0

    monkeypatch.setattr(usage_counts, "older_build", _age)
    monkeypatch.setattr(usage_counts, "recount", _recount)
    monkeypatch.setattr(org_usage, "run_connected", lambda run, orgs: asyncio.run(run(None)))
    return app.main(["org-usage", "recount", "--org", "o"]), recounted


# 1 s: the older build is live. Past the live window: it may still be draining.
@pytest.mark.parametrize("age_s", [1.0, instances.live_window_s() + 1])
def test_the_recount_command_refuses_while_an_older_build_runs_or_may_drain(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    age_s: float,
) -> None:
    assert age_s < usage_counts.older_build_margin_s()
    assert _run_recount_command(monkeypatch, age_s) == (1, [])
    assert "keeps no usage counts" in capsys.readouterr().err


def test_the_recount_command_counts_once_the_older_build_is_past_its_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    age_s = usage_counts.older_build_margin_s() + 1
    # Each unit of the named org, with no time bound.
    counted = [("o", unit, 0) for unit in org_quota.COUNTED_UNITS]
    assert _run_recount_command(monkeypatch, age_s) == (0, counted)


@pytest.mark.asyncio
async def test_an_early_refusal_from_the_room_read_reads_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(5)
    monkeypatch.setattr(org_quota, "counted_usage", reads)
    org_quota.set_limit("o", org_quota.DOCUMENTS, 5)
    org_quota.hold("o", org_quota.DOCUMENTS)
    left = await org_quota.room("o", org_quota.DOCUMENTS)
    assert left == 0
    org_quota.refuse_past_room("o", org_quota.DOCUMENTS, 0, left)  # a new version: admitted
    with pytest.raises(QuotaExceededError) as refused:
        org_quota.refuse_past_room("o", org_quota.DOCUMENTS, 1, left)
    assert refused.value.extra["usage"] == 5 and reads.reads == 1


@pytest.mark.parametrize("postgres_mode", [True, False])
def test_a_new_version_is_admitted_to_an_org_past_its_limit(
    monkeypatch: pytest.MonkeyPatch, postgres_mode: bool
) -> None:
    # The limit was lowered under what the org holds: its room is negative.
    monkeypatch.setattr(pg, "enabled", lambda: postgres_mode)
    org_quota.set_limit("o", org_quota.DOCUMENTS, 3)
    org_quota.refuse_past_room("o", org_quota.DOCUMENTS, 0, -2)
    with pytest.raises(QuotaExceededError):
        org_quota.refuse_past_room("o", org_quota.DOCUMENTS, 1, -2)
