"""The `acted` derivation of the usage fold.

One join statement per pass over memory_exposures ⋈ memory_versions(run_id);
rows become `acted` usage events through the key→id funnel; a lag window is
re-read and the pairs credited inside it remembered,
so nothing is credited twice; the fold itself is untouched by a failure.
Stub ClickHouse, no network.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import org_registry
from server.memory.workers import usage_fold
from server.memory.workers.usage_fold import (
    ACTED_CREDITS_SQL,
    ACTED_CREDITS_TABLE,
    ACTED_STATEMENT,
    CUT_STATEMENT,
    UsageFoldConfig,
    UsageFoldResult,
    acted_pass,
    run_pass,
)
from server.settings import settings
from server.workers import pass_context
from server.workers.status import get_registry


class StubCH:
    def __init__(self) -> None:
        self.query_one_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_one_returns: list[dict[str, Any] | None] = []
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        # The committed credit marks, answered to the credits read.
        self.credits: list[dict[str, Any]] = []
        self.credit_reads: list[dict[str, Any]] = []

    async def query_one(self, sql, params=None):
        self.query_one_calls.append((sql, params or {}))
        return self.query_one_returns.pop(0) if self.query_one_returns else None

    async def query_all(self, sql, params=None):
        if sql == ACTED_CREDITS_SQL:
            self.credit_reads.append(params or {})
            return [
                c for c in self.credits if c["first_write"] > params["since"].replace(tzinfo=None)
            ]
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def insert(self, table, rows, settings=None):
        if table == ACTED_CREDITS_TABLE:
            assert settings == {"async_insert": 0, "wait_for_async_insert": 1}
            self.credits.extend(rows)
            return
        self.inserted.append((table, rows))

    async def execute(self, sql, params=None):
        pass


T0 = datetime(2026, 9, 14, 22, 0, 0, tzinfo=UTC)
BUDGET_S = UsageFoldConfig().pass_time_budget_seconds


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):

    usage_fold.reset_watermark()
    get_registry().reset()
    yield
    usage_fold.reset_watermark()
    get_registry().reset()


@pytest.fixture
def events(monkeypatch) -> list[dict[str, Any]]:
    """Capture the usage events the key→id funnel would buffer; the funnel's
    own id lookup answers from the stub's query_all."""
    from server.memory.store import usage as u

    out: list[dict[str, Any]] = []

    async def record(**kw):
        out.append(kw)

    monkeypatch.setattr(u, "record_usage_event", record)
    return out


def _acted_row(
    key: str,
    run: str = "r1",
    how: str = "revised",
    ns: str = "n",
    agent: str = "cursor",
    org: str = "o",
    at: datetime = T0,
):
    return {
        "org": org,
        "namespace": ns,
        "run_id": run,
        "acted_key": key,
        "how": how,
        "agent": agent,
        "first_write": at.replace(tzinfo=None),
    }


def _id_rows(*keys: str, ns: str = "n"):
    return [{"memory_id": f"id-{k}", "namespace": ns, "memory_key": k} for k in keys]


def test_statement_shape_is_the_one_join_the_record_names() -> None:
    s = ACTED_STATEMENT
    assert "loom.memory_exposures" in s and "ARRAY JOIN returned_keys" in s
    assert "loom.memory_versions" in s and "run_id NOT IN ('-', '')" in s
    for how in ("'revised'", "'deleted'", "'duplicate_of'", "'superseded'"):
        assert how in s
    # PREWHERE is banned; parameters are typed.
    assert "PREWHERE" not in s
    for p in ("{since:DateTime}", "{since_exp:DateTime}", "{lim:UInt32}"):
        assert p in s
    # A same-key rewrite counts only after the key was shown to the run.
    assert "w.created_at > expk.first_seen" in s


def test_cold_start_watermark_is_the_last_acted_event_or_a_day_back(events) -> None:
    ch = StubCH()
    ch.query_one_returns.append({"last": None})

    async def _run() -> None:
        await acted_pass(ch, pass_budget_s=BUDGET_S, now=T0)
        assert usage_fold.current_acted_watermark() == T0 - timedelta(
            seconds=usage_fold.ACTED_WRITE_LAG_SECONDS
        )
        sql, params = ch.query_all_calls[0]
        assert sql == ACTED_STATEMENT
        assert params["since"] == T0 - timedelta(days=1)
        assert params["since_exp"] == params["since"] - timedelta(
            seconds=usage_fold.ACTED_EXPOSURE_LOOKBACK_SECONDS
        )
        assert params["lim"] == settings.memory_usage_fold_acted_max_rows_per_pass
        assert "event_type = 'acted'" in ch.query_one_calls[0][0]

    asyncio.run(_run())
    usage_fold.reset_watermark()
    ch2 = StubCH()
    last = (T0 - timedelta(hours=3)).replace(tzinfo=None)
    ch2.query_one_returns.append({"last": last})
    asyncio.run(acted_pass(ch2, pass_budget_s=BUDGET_S, now=T0))
    assert ch2.query_all_calls[0][1]["since"] == T0 - timedelta(hours=3) - timedelta(
        seconds=usage_fold.ACTED_WRITE_LAG_SECONDS
    )


def test_an_orgs_agents_share_one_key_lookup_and_each_credits_its_own_keys(events) -> None:
    ch = StubCH()
    ch.query_one_returns.append(None)
    ch.query_all_returns.append(
        [
            _acted_row("k1"),
            _acted_row("k2", how="duplicate_of"),
            _acted_row("k3", run="r2", agent="claude-code"),
            _acted_row("k1", run="r2", agent="claude-code"),  # same key, another run
        ]
    )
    ch.query_all_returns.append(_id_rows("k1", "k2", "k3"))  # the org's one lookup
    res = asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    assert res.acted_candidates == 4 and res.acted_emitted == 4 and res.acted_ms >= 0
    # One lookup per org, over the keys of all its agents.
    lookups = [p for s, p in ch.query_all_calls[1:]]
    assert [(p["org"], p["namespaces"], p["keys"]) for p in lookups] == [
        ("o", ["n"], ["k1", "k2", "k3"])
    ]
    assert {e["event_type"] for e in events} == {"acted"}
    assert sorted((e["memory_id"], e["agent"]) for e in events) == [
        ("id-k1", "claude-code"),
        ("id-k1", "cursor"),
        ("id-k2", "cursor"),
        ("id-k3", "claude-code"),
    ]
    assert all(e["org"] == "o" and e["namespace"] == "n" and e["event_count"] == 1 for e in events)


def test_the_lag_window_is_reread_but_pairs_are_credited_once(events) -> None:
    ch = StubCH()
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([_acted_row("k1")])
    ch.query_all_returns.append(_id_rows("k1"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    wm1 = usage_fold.current_acted_watermark()
    assert wm1 == T0 - timedelta(seconds=usage_fold.ACTED_WRITE_LAG_SECONDS)
    # Next pass, a minute later: the same pair is inside the re-read window
    # and comes back; a new pair appears beside it.
    later = T0 + timedelta(seconds=60)
    ch.query_all_returns.append([_acted_row("k1"), _acted_row("k9")])
    ch.query_all_returns.append(_id_rows("k9"))
    res = asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=later))
    assert ch.query_all_calls[2][1]["since"] == wm1  # the watermark, not now
    assert res.acted_candidates == 2 and res.acted_emitted == 1
    assert [e["memory_id"] for e in events] == ["id-k1", "id-k9"]
    assert sorted(ch.query_all_calls[3][1]["keys"]) == ["k9"]
    assert usage_fold.current_acted_watermark() == later - timedelta(
        seconds=usage_fold.ACTED_WRITE_LAG_SECONDS
    )
    # Nothing new: no funnel call, watermark still advances with the clock.
    ch.query_all_returns.append([])
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=later + timedelta(seconds=60)))
    assert len(ch.query_all_calls) == 5
    assert usage_fold.current_acted_watermark() == later + timedelta(seconds=60) - timedelta(
        seconds=usage_fold.ACTED_WRITE_LAG_SECONDS
    )


def test_a_new_leader_rereading_the_window_credits_nothing_twice(events) -> None:
    """The credited pairs live in ClickHouse, not the leader's memory: a cold
    start (another replica taking the lease) re-reads the lag window and
    emits nothing for the pairs the old leader already credited."""
    ch = StubCH()
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([_acted_row("k1")])
    ch.query_all_returns.append(_id_rows("k1"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    assert [c["pair_sha256"] for c in ch.credits] == [
        usage_fold._pair_sha256(("o", "n", "r1", "k1"))
    ]
    assert set(ch.credits[0]) == {"pair_sha256", "first_write"}
    # New leader: process state gone, the table is not.
    usage_fold.reset_watermark()
    ch.query_one_returns.append({"last": (T0 + timedelta(seconds=5)).replace(tzinfo=None)})
    ch.query_all_returns.append([_acted_row("k1"), _acted_row("k9")])
    ch.query_all_returns.append(_id_rows("k9"))
    res = asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0 + timedelta(seconds=30)))
    assert res.acted_emitted == 1
    assert [e["memory_id"] for e in events] == ["id-k1", "id-k9"]
    assert len(ch.credits) == 2


def _is_lookup(params: dict[str, Any] | None) -> bool:
    """A key→id lookup (`newest_key_ids`): the only read of the pass bound to one org."""
    return "org" in (params or {})


class LookupDown(StubCH):
    """The key→id lookup fails for the orgs named in `down`."""

    def __init__(self, *down: str) -> None:
        super().__init__()
        self.down = set(down)
        self.lookups: list[str] = []  # the org of each lookup tried

    async def query_all(self, sql, params=None):
        lookup = _is_lookup(params)
        if lookup:
            self.lookups.append(params["org"])
        if lookup and params["org"] in self.down:
            raise RuntimeError("down")
        return await super().query_all(sql, params)


def test_a_failed_id_lookup_loses_the_pairs_older_than_the_lag_window(events) -> None:
    ch = LookupDown("o")
    ch.query_one_returns.append(None)
    lag = timedelta(seconds=usage_fold.ACTED_WRITE_LAG_SECONDS)
    old = _acted_row("k_old", at=T0 - lag - timedelta(seconds=60))
    ch.query_all_returns.append([old, _acted_row("k_new")])
    assert asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0)).acted_emitted == 0
    assert ch.credits == [] and events == []
    # The next pass, one interval later, reads writes past T0 - lag only: what
    # ClickHouse returns for it holds k_new, not k_old.
    ch.down.clear()
    ch.query_all_returns.append([_acted_row("k_new")])
    ch.query_all_returns.append(_id_rows("k_new"))
    later = T0 + timedelta(seconds=settings.usage_fold_interval_seconds)
    assert asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=later)).acted_emitted == 1
    since = [p for sql, p in ch.query_all_calls if sql == ACTED_STATEMENT][-1]["since"]
    assert since == T0 - lag and old["first_write"] < since.replace(tzinfo=None)
    assert len(ch.credits) == 1 and [e["memory_id"] for e in events] == ["id-k_new"]


def test_a_lookup_that_fails_once_is_retried_in_the_pass(events) -> None:
    """A brief outage: the org's lookup is tried once more after the others, and its pairs
    are credited in the same pass."""

    class FailsOnce(LookupDown):
        async def query_all(self, sql, params=None):
            try:
                return await super().query_all(sql, params)
            except RuntimeError:
                self.down.clear()
                raise

    ch = FailsOnce("bad")
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([_acted_row("k1", org="bad"), _acted_row("k2")])
    ch.query_all_returns.append(_id_rows("k2"))
    ch.query_all_returns.append(_id_rows("k1"))
    ctx = pass_context.begin("usage_fold")
    try:
        assert asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0)).acted_emitted == 2
    finally:
        pass_context.clear()
    assert ch.lookups == ["bad", "o", "bad"] and ctx.count == 0
    assert sorted(e["memory_id"] for e in events) == ["id-k1", "id-k2"]
    assert len(ch.credits) == 2


def test_one_orgs_failing_lookup_leaves_the_org_behind_it_credited(events) -> None:
    """A key of one org that always fails costs that org's credits only, and one more
    lookup."""
    ch = LookupDown("bad")
    ch.query_one_returns.append(None)
    page = [_acted_row("k1", org="bad"), _acted_row("k2")]
    ch.query_all_returns.append(page)
    ch.query_all_returns.append(_id_rows("k2"))
    ctx = pass_context.begin("usage_fold")
    try:
        assert asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0)).acted_emitted == 1
    finally:
        pass_context.clear()
    assert ch.lookups == ["bad", "o", "bad"]
    assert [e["memory_id"] for e in events] == ["id-k2"]
    assert [c["pair_sha256"] for c in ch.credits] == [
        usage_fold._pair_sha256(("o", "n", "r1", "k2"))
    ]
    assert ctx.count == 1 and ctx.failures[0][:2] == ("acted lookup", "RuntimeError")
    # The next pass, with the lookup back, credits org bad's pair once and org o's not
    # again, and the watermark moves on.
    ch.down.clear()
    later = T0 + timedelta(seconds=settings.usage_fold_interval_seconds)
    ch.query_all_returns.append(page)
    ch.query_all_returns.append(_id_rows("k1"))
    assert asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=later)).acted_emitted == 1
    assert len(ch.credits) == 2 and [e["memory_id"] for e in events] == ["id-k2", "id-k1"]
    assert usage_fold.current_acted_watermark() == later - timedelta(
        seconds=usage_fold.ACTED_WRITE_LAG_SECONDS
    )


def test_failing_lookups_stop_at_a_quarter_of_the_budget_and_the_fold_runs(
    events, monkeypatch
) -> None:
    """A slow store fails every org's lookup, each after 5 s: no lookup starts once the
    lookups have run for a quarter of the pass's configured budget (not the setting's 120 s),
    before any retry, the orgs left stay unmarked and count as one failure, and the fold
    after them still runs."""
    clock = [0.0]
    monkeypatch.setattr(usage_fold, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    class SlowDown(LookupDown):
        async def query_all(self, sql, params=None):
            if _is_lookup(params):
                clock[0] += 5
            return await super().query_all(sql, params)

    orgs = [f"o{i}" for i in range(100)]
    ch = SlowDown(*orgs)
    ch.query_one_returns.append(None)  # acted watermark derivation
    ch.query_all_returns.append([_acted_row("k", org=org) for org in orgs])
    ch.query_one_returns.append(_NO_CUT)  # the fold's cut: nothing to fold
    ctx = pass_context.begin("usage_fold")
    try:
        res = asyncio.run(run_pass(UsageFoldConfig(pass_time_budget_seconds=60.0), ch=ch))
    finally:
        pass_context.clear()
    assert ch.lookups == orgs[:3] and clock[0] == 15
    assert res.acted_emitted == 0 and ch.credits == [] and events == []
    assert [what for what, _cls, _msg in ctx.failures] == ["acted lookup budget"]
    assert [sql for sql, _p in ch.query_one_calls][-1] == CUT_STATEMENT


class OverlappingLeader(StubCH):
    """Another leader marks `key`'s pair while this one looks its ids up."""

    def __init__(self, key: str) -> None:
        super().__init__()
        self.key = key

    async def query_all(self, sql, params=None):
        if _is_lookup(params):
            digest = usage_fold._pair_sha256(("o", "n", "r1", self.key))
            self.credits.append({"pair_sha256": digest, "first_write": T0.replace(tzinfo=None)})
        return await super().query_all(sql, params)


def test_a_pair_another_leader_marks_during_the_lookups_is_not_credited_twice(events) -> None:
    ch = OverlappingLeader("k1")
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([_acted_row("k1"), _acted_row("k2")])
    ch.query_all_returns.append(_id_rows("k1", "k2"))
    assert asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0)).acted_emitted == 1
    assert [e["memory_id"] for e in events] == ["id-k2"]
    assert len(ch.credit_reads) == 1  # the marks are read once, after the lookups
    assert [c["pair_sha256"] for c in ch.credits] == [
        usage_fold._pair_sha256(("o", "n", "r1", k)) for k in ("k1", "k2")
    ]


class StopsDuring(LookupDown):
    """The pass is stopped, as by a stale lease, while the lookup of `stop_at` runs, or the
    credit marks read when `stop_at` is "marks"."""

    def __init__(self) -> None:
        super().__init__()
        self.stop_at = ""

    async def query_all(self, sql, params=None):
        stop = self.stop_at == "marks" and sql == ACTED_CREDITS_SQL
        if stop or (_is_lookup(params) and params["org"] == self.stop_at):
            ctx = pass_context.current()
            assert ctx is not None
            ctx.stopped.set()
        return await super().query_all(sql, params)


def test_a_pass_stopped_during_the_lookups_writes_nothing_and_keeps_its_state(events) -> None:
    """Stopped while the first org's lookup runs: the org after it is not looked up, no
    mark or event is written, and the watermark and the remembered pairs stay as the last
    pass left them."""
    ch = StopsDuring()
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([_acted_row("k1")])
    ch.query_all_returns.append(_id_rows("k1"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    held, recent = usage_fold.current_acted_watermark(), set(usage_fold._acted_recent)
    assert recent and len(ch.credits) == 1 and len(events) == 1
    ch.lookups.clear()
    ch.stop_at = "a"
    later = T0 + timedelta(seconds=60)
    ch.query_all_returns.append([_acted_row("k2", org="a"), _acted_row("k3", org="b")])
    ch.query_all_returns.append(_id_rows("k2"))
    pass_context.begin("usage_fold")
    try:
        with pytest.raises(pass_context.PassStopped):
            asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=later))
    finally:
        pass_context.clear()
    assert ch.lookups == ["a"]
    assert len(ch.credit_reads) == 1 and len(ch.credits) == 1 and len(events) == 1
    assert usage_fold.current_acted_watermark() == held and usage_fold._acted_recent == recent


# The "marks" case fails when the check runs before the marks read.
@pytest.mark.parametrize("stop_at", ["o", "marks"])
def test_a_pass_stopped_during_its_last_lookup_or_the_marks_read_writes_nothing(
    events, stop_at
) -> None:
    """Stopped while the last org's lookup or the marks read runs: no lookup is left to see
    it, and the check before the writes stops the pass before it writes a mark or sends an
    event."""
    ch = StopsDuring()
    ch.stop_at = stop_at
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([_acted_row("k1")])
    ch.query_all_returns.append(_id_rows("k1"))
    pass_context.begin("usage_fold")
    try:
        with pytest.raises(pass_context.PassStopped):
            asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    finally:
        pass_context.clear()
    assert ch.lookups == ["o"]
    assert ch.credits == [] and events == []
    # The cold-start watermark, not advanced by the stopped pass.
    assert usage_fold.current_acted_watermark() == T0 - timedelta(days=1)
    assert usage_fold._acted_recent == set()


def test_a_new_leader_on_a_lagging_replica_credits_nothing_twice(events) -> None:
    """The old leader's marks are committed but not yet on the replica the new
    leader reads from: only a sequentially consistent read sees them."""
    from server.core.ch import sequential_reads_active

    class Lagging(StubCH):
        async def query_all(self, sql, params=None):
            if sql == ACTED_CREDITS_SQL and not sequential_reads_active():
                return []
            return await super().query_all(sql, params)

    ch = Lagging()
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([_acted_row("k1")])
    ch.query_all_returns.append(_id_rows("k1"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    usage_fold.reset_watermark()  # the lease moves: the new leader's memory is empty
    ch.query_one_returns.append({"last": (T0 + timedelta(seconds=5)).replace(tzinfo=None)})
    ch.query_all_returns.append([_acted_row("k1")])
    ch.query_all_returns.append(_id_rows("k1"))
    res = asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0 + timedelta(seconds=30)))
    assert res.acted_emitted == 0
    assert [e["memory_id"] for e in events] == ["id-k1"]


def test_a_schema_without_the_credits_table_still_credits(events) -> None:
    class NoTable(StubCH):
        async def query_all(self, sql, params=None):
            if sql == ACTED_CREDITS_SQL:
                raise RuntimeError("Code: 60. Unknown table")
            return await super().query_all(sql, params)

        async def insert(self, table, rows, settings=None):
            if table == ACTED_CREDITS_TABLE:
                raise RuntimeError("Code: 60. Unknown table")
            await super().insert(table, rows, settings)

    ch = NoTable()
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([_acted_row("k1")])
    ch.query_all_returns.append(_id_rows("k1"))
    res = asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    assert res.acted_emitted == 1
    # ...and the in-process set still dedups the re-read window.
    ch.query_all_returns.append([_acted_row("k1")])
    res = asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0 + timedelta(seconds=60)))
    assert len(events) == 1


def test_a_full_page_moves_the_watermark_to_the_second_before_its_last_write(
    events, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(settings, "memory_usage_fold_acted_max_rows_per_pass", 2)
    ch = StubCH()
    ch.query_one_returns.append(None)
    first = (T0 - timedelta(hours=5)).replace(tzinfo=None)
    second = (T0 - timedelta(hours=4)).replace(tzinfo=None)
    rows = [_acted_row("k1"), _acted_row("k2")]
    rows[0]["first_write"] = first
    rows[1]["first_write"] = second
    ch.query_all_returns.append(rows)
    ch.query_all_returns.append(_id_rows("k1", "k2"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    # The last write's second may hold more pairs than the page took.
    assert usage_fold.current_acted_watermark() == T0 - timedelta(hours=4, seconds=1)
    assert "MAX_ROWS_PER_PASS" not in caplog.text  # a page of two seconds loses nothing


# Fails when a full page holds the watermark at its last write less the write lag: a page
# whose writes all fall within one lag window after the watermark would hold it there, and
# every later pass would read the same page.
def test_a_full_page_within_one_lag_window_still_moves_the_watermark(events, monkeypatch) -> None:
    monkeypatch.setattr(settings, "memory_usage_fold_acted_max_rows_per_pass", 2)
    ch = StubCH()
    ch.query_one_returns.append(None)  # cold start: a day back
    start = T0 - timedelta(days=1)
    rows = [_acted_row("k1"), _acted_row("k2")]
    rows[0]["first_write"] = (start + timedelta(seconds=10)).replace(tzinfo=None)
    rows[1]["first_write"] = (start + timedelta(seconds=20)).replace(tzinfo=None)
    ch.query_all_returns.append(rows)
    ch.query_all_returns.append(_id_rows("k1", "k2"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    assert usage_fold.current_acted_watermark() == start + timedelta(seconds=19)
    # The next page reads the last write's second again: k2 is credited once. A page of
    # writes newer than the lag window moves the watermark no further than the lag.
    late = [rows[1], _acted_row("k3")]
    late[1]["first_write"] = (T0 - timedelta(seconds=10)).replace(tzinfo=None)
    ch.query_all_returns.append(late)
    ch.query_all_returns.append(_id_rows("k3"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    assert [e["memory_id"] for e in events] == ["id-k1", "id-k2", "id-k3"]
    assert usage_fold.current_acted_watermark() == T0 - timedelta(
        seconds=usage_fold.ACTED_WRITE_LAG_SECONDS
    )


# Fails without the one-second cut: a page filled by the second after the watermark would
# keep the watermark where it is, and every later pass would read the same page.
def test_a_full_page_within_one_second_moves_the_watermark_past_it(
    events, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(settings, "memory_usage_fold_acted_max_rows_per_pass", 2)
    ch = StubCH()
    ch.query_one_returns.append(None)  # cold start: a day back
    second = T0 - timedelta(days=1) + timedelta(seconds=1)
    rows = [_acted_row("k1"), _acted_row("k2")]
    for r in rows:
        r["first_write"] = second.replace(tzinfo=None)
    ch.query_all_returns.append(rows)
    ch.query_all_returns.append(_id_rows("k1", "k2"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    assert usage_fold.current_acted_watermark() == second
    assert "raise LOOM_MEMORY_USAGE_FOLD_ACTED_MAX_ROWS_PER_PASS" in caplog.text


# Fails when every page that one second fills warns: while the write lag still holds the
# watermark back, the page is read again and nothing is lost yet.
def test_a_one_second_page_warns_only_when_the_watermark_passes_its_second(
    events, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(settings, "memory_usage_fold_acted_max_rows_per_pass", 2)
    lag = timedelta(seconds=usage_fold.ACTED_WRITE_LAG_SECONDS)
    ch = StubCH()
    ch.query_one_returns.append({"last": T0.replace(tzinfo=None)})  # the watermark: T0 - lag
    second = T0 - lag + timedelta(seconds=1)
    rows = [_acted_row("k1", at=second), _acted_row("k2", at=second)]
    ch.query_all_returns.append(rows)
    ch.query_all_returns.append(_id_rows("k1", "k2"))
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    assert usage_fold.current_acted_watermark() == T0 - lag
    assert "MAX_ROWS_PER_PASS" not in caplog.text
    ch.query_all_returns.append(rows)
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0 + timedelta(seconds=1)))
    assert usage_fold.current_acted_watermark() == second
    assert caplog.text.count("MAX_ROWS_PER_PASS") == 1


def test_a_full_page_with_a_failed_org_holds_the_watermark_for_its_retry(
    events, monkeypatch
) -> None:
    """A full page whose last write is of an org whose lookup failed: the watermark is held
    at the second before that write, so the next pass reads it again and credits it."""
    monkeypatch.setattr(settings, "memory_usage_fold_acted_max_rows_per_pass", 2)
    held = T0 - timedelta(hours=4, seconds=1)
    last = T0 - timedelta(hours=4)
    page = [_acted_row("k1", at=last - timedelta(seconds=30)), _acted_row("k2", org="bad", at=last)]
    ch = LookupDown("bad")
    ch.query_one_returns.append(None)
    ch.query_all_returns.append(page)
    ch.query_all_returns.append(_id_rows("k1"))
    ctx = pass_context.begin("usage_fold")
    try:
        assert asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0)).acted_emitted == 1
    finally:
        pass_context.clear()
    assert ctx.count == 1 and usage_fold.current_acted_watermark() == held
    # The next pass reads the writes past the held watermark: the failed org's pair again.
    ch.down.clear()
    ch.lookups.clear()
    ch.query_all_returns.append(page[1:])
    ch.query_all_returns.append(_id_rows("k2"))
    res = asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0 + timedelta(seconds=60)))
    assert [p for sql, p in ch.query_all_calls if sql == ACTED_STATEMENT][-1]["since"] == held
    assert res.acted_emitted == 1 and ch.lookups == ["bad"]
    assert [e["memory_id"] for e in events] == ["id-k1", "id-k2"] and len(ch.credits) == 2


# The fold's cut statement over no totals.
_NO_CUT = {"n": 0, "last": None, "read_at": datetime(2026, 6, 12)}


def test_run_pass_runs_acted_first_and_a_failure_never_stops_the_fold(events, monkeypatch) -> None:
    ch = StubCH()
    ch.query_one_returns.append(None)  # acted watermark derivation
    ch.query_all_returns.append([_acted_row("k1")])
    ch.query_all_returns.append(_id_rows("k1"))
    ch.query_one_returns.append(_NO_CUT)  # the fold's cut: nothing to fold
    res = asyncio.run(run_pass(ch=ch))
    assert res.acted_candidates == 1 and res.acted_emitted == 1
    rec = get_registry().snapshot()["usage_fold"]
    assert rec["last_outcome"]["acted_emitted"] == 1 and rec["last_outcome"]["candidates"] == 0

    # A broken join is logged and the fold still runs.
    usage_fold.reset_watermark()
    get_registry().reset()

    class Boom(StubCH):
        async def query_all(self, sql, params=None):
            if sql == ACTED_STATEMENT:
                raise RuntimeError("Code: 207. ambiguous identifier")
            return await super().query_all(sql, params)

    ch2 = Boom()
    ch2.query_one_returns.append(None)
    ch2.query_one_returns.append(_NO_CUT)
    ctx = pass_context.begin("usage_fold")
    try:
        res2 = asyncio.run(run_pass(ch=ch2))
    finally:
        pass_context.clear()
    assert res2.acted_candidates == 0 and res2.acted_emitted == 0
    assert get_registry().snapshot()["usage_fold"]["last_outcome"]["candidates"] == 0
    # ...and the pass is partial, not a clean one.
    assert ctx.count == 1 and ctx.failures[0][:2] == ("acted", "RuntimeError")


def test_result_dataclass_carries_the_acted_counters() -> None:
    r = UsageFoldResult()
    assert (r.acted_candidates, r.acted_emitted, r.acted_ms) == (0, 0, 0)


def test_a_shut_cell_gate_credits_nothing_and_keeps_the_watermark(events, monkeypatch) -> None:
    async def shut() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", shut)
    ch = StubCH()
    ch.query_one_returns.append({"last": None})
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    held = usage_fold.current_acted_watermark()
    asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0 + timedelta(hours=1)))
    assert ch.query_all_calls == [] and events == []
    assert usage_fold.current_acted_watermark() == held == T0 - timedelta(days=1)


def test_a_refused_org_is_not_looked_up_or_credited(events, monkeypatch) -> None:
    """An org this cell takes no work for gets no lookup, mark or event; the org beside it is
    credited."""

    async def refuse_bad() -> list[str]:
        return ["bad"]

    monkeypatch.setattr(org_registry, "work_refused", refuse_bad)
    refused = _acted_row("k1", org="bad")
    ch = LookupDown()
    ch.query_one_returns.append(None)
    ch.query_all_returns.append([refused, _acted_row("k2")])
    ch.query_all_returns.append(_id_rows("k2"))
    res = asyncio.run(acted_pass(ch, pass_budget_s=BUDGET_S, now=T0))
    assert res.acted_candidates == 2 and res.acted_emitted == 1 and ch.lookups == ["o"]
    assert [e["memory_id"] for e in events] == ["id-k2"]
    assert [c["pair_sha256"] for c in ch.credits] == [
        usage_fold._pair_sha256(("o", "n", "r1", "k2"))
    ]
