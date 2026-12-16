"""A compiler tier resumes each pass at the entry the last one left as its cursor, and ends
a pass before an entry whose last run would not fit the time the pass has left, so every
entry runs once a sweep of the others; the sweep's seconds are a gauge. The code entry and
ingest leases last three write timeouts, 180 s at least, and in Postgres mode the leader's
tier and ingest passes hold each entry's lease and fence their writes by it;
ClickHouse-only takes none."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

import server.core.ch as ch_mod
from server.code.app.index import compiler_tier, entry_lock
from server.code.app.index import ingest_pass as ingest_worker
from server.code.app.index import pass_budget as ingest_budget
from server.code.app.index import pass_stream as ingest_stream
from server.code.app.index import tier_health as tier_health_app
from server.code.domain.index import tier_health
from server.code.store.index.base import CodeRepoBase
from server.code.store.index.rows import build_row
from server.code.workers.scip_py_delta import CodeScipPyDeltaResult
from server.core import leases
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context
from tests.unit.claims_fake import HeldLease
from tests.unit.clock_fake import ManualClock
from tests.unit.code_fixtures import repo_config
from tests.unit.test_code_ingest_fair_fetch import _wire_streams
from tests.unit.test_code_ingest_pass_budget import _cfg, _Clock, _wire_run
from tests.unit.test_write_deadline import _Driver

WORKER = "code_scip_py_delta"
DEADLINE_S = 100.0


class _Cut(BaseException):
    """The supervisor cancelling the pass at its deadline."""


class _StateRepo:
    async def get_state(self, org: str, ns: str, key: str) -> str:
        return ""

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        return None


@pytest.fixture(autouse=True)
def _fresh_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compiler_tier, "_last_runs", {})
    monkeypatch.setattr(metrics_gauges, "_code_tier_sweeps", {})


def _entries(*names: str) -> list[Any]:
    return [repo_config(org="o", namespace=n) for n in names]


class _Tier:
    """A tier over `costs` (seconds each entry's run takes) on a manual clock, its passes
    run as the supervisor runs them: from the cursor the last one left, cut at the
    deadline."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, costs: dict[str, float]) -> None:
        self.costs = costs
        self.clock = ManualClock(t=1000.0)
        self.cursor = ""
        self.deadline_at = 0.0
        monkeypatch.setattr(compiler_tier, "time", self.clock)
        monkeypatch.setattr(pass_context, "time", self.clock)

    async def run_repo(self, repo: Any, cfg: Any, result: Any) -> None:
        cost = self.costs[cfg.namespace]
        if self.clock.t + cost > self.deadline_at:
            self.clock.t = self.deadline_at
            raise _Cut
        self.clock.advance(cost)
        result.deltas_applied += 1
        self.ran.append(cfg.namespace)

    async def run_pass(self) -> SimpleNamespace:
        """One pass: the entries it ran to their end, whether the deadline cut it, and
        whether it ended behind."""
        self.ran: list[str] = []
        ctx = pass_context.begin(WORKER, resume_cursor=self.cursor)
        self.deadline_at = self.clock.t + DEADLINE_S
        ctx.deadline_at = self.deadline_at
        cut = False
        try:
            with (
                patch("server.code.store.index.CodeRepo", return_value=_StateRepo()),
                patch(
                    "server.code.domain.index.repos.configured_repos",
                    return_value=_entries(*self.costs),
                ),
                patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
            ):
                await compiler_tier.run_tier(
                    WORKER, "python", "scip_commit_py", CodeScipPyDeltaResult(), self.run_repo
                )
        except _Cut:
            cut = True
        finally:
            pass_context.clear()
        if ctx.cursor:  # as the supervisor keeps the last cursor
            self.cursor = ctx.cursor
        self.clock.advance(5.0)  # the wait before the next pass
        return SimpleNamespace(ran=self.ran, cut=cut, behind=ctx.behind)


@pytest.mark.asyncio
async def test_a_pass_ends_before_an_entry_that_will_not_fit_and_the_next_starts_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first two entries always fit a pass and the third does not fit after them. A
    pass that started at the top every time would cut the third at the deadline, pass
    after pass, and never finish it."""
    tier = _Tier(monkeypatch, {"code-a": 40.0, "code-b": 40.0, "code-c": 50.0})
    passes = [await tier.run_pass() for _ in range(7)]
    # Unknown, code-c starts and is cut; its run is unknown still, and it opens the next.
    assert (passes[0].ran, passes[0].cut) == (["code-a", "code-b"], True)
    assert [p.ran for p in passes[1:]] == [
        ["code-c", "code-a"],
        ["code-b", "code-c"],
        ["code-a", "code-b"],
        ["code-c", "code-a"],
        ["code-b", "code-c"],
        ["code-a", "code-b"],
    ]
    # No pass is cut again: each ends before the entry, behind, so the next comes soon.
    assert not any(p.cut for p in passes[1:])
    assert all(p.behind for p in passes[1:])
    assert tier.cursor == "o/code-c"


@pytest.mark.asyncio
async def test_a_full_sweep_leaves_the_cursor_where_the_pass_began(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tier = _Tier(monkeypatch, {"code-a": 10.0, "code-b": 10.0, "code-c": 10.0})
    tier.cursor = "o/code-b"  # where a cut pass left it
    first = await tier.run_pass()
    assert first.ran == ["code-b", "code-c", "code-a"] and not first.behind
    assert tier.cursor == "o/code-b"
    assert (await tier.run_pass()).ran == ["code-b", "code-c", "code-a"]


@pytest.mark.asyncio
async def test_the_first_entry_of_a_pass_runs_whatever_its_last_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry longer than the time a pass has left after another opens the next pass,
    which gives it the whole deadline."""
    tier = _Tier(monkeypatch, {"code-a": 30.0, "code-b": 90.0})
    await tier.run_pass()  # a, then b is cut: its run stays unknown
    second = await tier.run_pass()
    assert second.ran == ["code-b"] and second.behind and tier.cursor == "o/code-a"
    assert (await tier.run_pass()).ran == ["code-a"]
    assert (await tier.run_pass()).ran == ["code-b"]


@pytest.mark.asyncio
async def test_the_sweep_gauge_sums_the_last_runs_per_tier_and_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tier = _Tier(monkeypatch, {"code-a": 10.0, "code-b": 20.0, "code-c": 30.0})
    await tier.run_pass()
    assert metrics_gauges.code_tier_sweeps() == {
        ("python", "all"): 60.0,
        ("python", "active"): 60.0,
    }
    # Eight days on, only code-a runs again: the others still count, but not as active.
    tier.clock.advance(8 * 86400.0)
    compiler_tier._note_run("python", _entries("code-a")[0], 12.0)
    assert metrics_gauges.code_tier_sweeps() == {
        ("python", "all"): 62.0,
        ("python", "active"): 12.0,
    }
    # An entry no longer configured leaves the sum.
    tier.costs.pop("code-c")
    await tier.run_pass()
    sweeps = metrics_gauges.code_tier_sweeps()
    assert sweeps[("python", "all")] == 30.0 and sweeps[("python", "active")] == 30.0


@pytest.mark.parametrize(("write_s", "ttl_s"), [(60.0, 180.0), (90.0, 270.0), (0.0, 180.0)])
def test_an_entry_lease_gives_a_write_checked_before_its_loss_time_to_land(
    monkeypatch: pytest.MonkeyPatch, write_s: float, ttl_s: float
) -> None:
    """A holder counts its lease lost at half the TTL: the other half outlasts a write."""
    monkeypatch.setattr(settings, "ch_timeout_write_s", write_s)
    assert entry_lock.entry_lease_ttl_s() == ttl_s


# ---------------------------------------------------------------------------
# Postgres mode: the leader's passes hold each entry's lease
# ---------------------------------------------------------------------------


class _Leases:
    """Every lease `leases.take` was asked for, in order; one whose name ends with an entry
    in `held` another process holds."""

    def __init__(self) -> None:
        self.taken: list[HeldLease] = []
        self.asked: list[dict[str, Any]] = []
        self.held: list[str] = []

    async def take(self, name: str, **kw: Any) -> HeldLease | None:
        self.taken.append(HeldLease(name))
        self.asked.append(kw)
        return None if name.endswith(tuple(self.held)) else self.taken[-1]


def _mode(monkeypatch: pytest.MonkeyPatch, module: Any, *, postgres: bool) -> _Leases:
    """`module` in Postgres mode or not, its leases taken from a `_Leases`."""
    monkeypatch.setattr(module, "pg", SimpleNamespace(enabled=lambda: postgres))
    taken = _Leases()
    monkeypatch.setattr(leases, "take", taken.take)
    return taken


async def _tier_pass(run_repo: Any, names: tuple[str, ...]) -> CodeScipPyDeltaResult:
    pass_context.begin(WORKER)
    try:
        with (
            patch("server.code.store.index.CodeRepo", return_value=_StateRepo()),
            patch("server.code.domain.index.repos.configured_repos", return_value=_entries(*names)),
            patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
        ):
            return await compiler_tier.run_tier(
                WORKER, "python", "scip_commit_py", CodeScipPyDeltaResult(), run_repo
            )
    finally:
        pass_context.clear()


@pytest.mark.asyncio
async def test_the_leaders_tier_pass_holds_each_entrys_lease_and_skips_a_held_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mode = _mode(monkeypatch, compiler_tier, postgres=True)
    mode.held.append("o/code-b")
    seen: list[tuple[str, str]] = []

    async def run_repo(repo: Any, cfg: Any, result: Any) -> None:
        seen.append((cfg.namespace, entry_lock.current_holder()))

    result = await _tier_pass(run_repo, ("code-a", "code-b"))
    assert [t.name for t in mode.taken] == [
        "code_tier:python:o/code-a",
        "code_tier:python:o/code-b",
    ]
    assert mode.asked[0]["ttl_s"] == 180 and mode.asked[0]["wait_s"] == 0.0
    assert seen == [("code-a", mode.taken[0].holder)], "code-b is another process's"
    assert result.skipped == ["code-b: entry lease held (another process runs it)"]
    assert mode.taken[0].released


@pytest.mark.asyncio
async def test_a_tier_pass_that_lost_its_lease_writes_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mode = _mode(monkeypatch, compiler_tier, postgres=True)
    ch = _FakeCH()

    async def run_repo(repo: Any, cfg: Any, result: Any) -> None:
        await CodeRepoBase(ch).set_state(cfg.org, cfg.namespace, "a", "1")
        mode.taken[-1].lost = True
        await CodeRepoBase(ch).set_state(cfg.org, cfg.namespace, "b", "2")

    result = await _tier_pass(run_repo, ("code-a",))
    assert [r["state_key"] for r in ch.inserted] == ["a"]
    assert result.errors and "EntryLockLost" in result.errors[0]


@pytest.mark.asyncio
async def test_a_clickhouse_only_tier_pass_takes_no_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    mode = _mode(monkeypatch, compiler_tier, postgres=False)
    ran: list[str] = []

    async def run_repo(repo: Any, cfg: Any, result: Any) -> None:
        ran.append(entry_lock.current_holder())

    await _tier_pass(run_repo, ("code-a", "code-b"))
    assert mode.taken == [] and ran == ["", ""]


def _ingest_plans(*cfgs: Any) -> dict[str, ingest_budget.RepoPass | None]:
    return {
        c.namespace: ingest_budget.RepoPass(c, object(), "h", "w", False, walk=True) for c in cfgs
    }


def _units_see_their_lease(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Each commit and walk unit with the holder of the lease it runs under."""
    seen: list[tuple[str, str]] = []
    run_repo, walk = ingest_worker._run_repo, ingest_worker._walk_leg

    async def commits(cfg: Any, result: Any, budget: Any = None) -> Any:
        seen.append((f"commits:{cfg.namespace}", entry_lock.current_holder()))
        return await run_repo(cfg, result, budget)

    async def walk_leg(plan: Any, result: Any, budget: Any) -> None:
        seen.append((f"walk:{plan.cfg.namespace}", entry_lock.current_holder()))
        await walk(plan, result, budget)

    monkeypatch.setattr(ingest_worker, "_run_repo", commits)
    monkeypatch.setattr(ingest_worker, "_walk_leg", walk_leg)
    return seen


def test_the_leaders_ingest_pass_holds_each_entrys_refresh_lease_and_skips_a_held_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b, c = _cfg("code-a"), _cfg("code-b"), _cfg("code-c")
    plans = _ingest_plans(a, b)  # code-c has nothing new: no unit after its commits
    _wire_run(monkeypatch, [a, b, c], {**plans, "code-c": None}, _Clock())
    seen = _units_see_their_lease(monkeypatch)
    mode = _mode(monkeypatch, ingest_worker, postgres=True)
    mode.held.append("o/code-b")
    released_when: list[list[str]] = []
    walk = ingest_worker._walk_leg

    async def walk_leg(plan: Any, result: Any, budget: Any) -> None:
        released_when.append([t.name for t in mode.taken if t.released])
        await walk(plan, result, budget)

    monkeypatch.setattr(ingest_worker, "_walk_leg", walk_leg)
    asyncio.run(ingest_worker.run_pass())
    names = [t.name for t in mode.taken]
    assert names == ["code_refresh:o/code-a", "code_refresh:o/code-b", "code_refresh:o/code-c"]
    assert mode.asked == [{"ttl_s": 180, "renew": True}] * 3
    lease_a, _, lease_c = mode.taken
    assert seen == [
        ("commits:code-a", lease_a.holder),
        ("commits:code-c", lease_c.holder),
        ("walk:code-a", lease_a.holder),
    ], "code-b is another process's"
    # code-c's lease goes once its commits are done: a refresh of it need not wait.
    assert released_when == [["code_refresh:o/code-c"]]
    assert lease_a.released and lease_c.released


def _health_written(ch: Any) -> list[tuple[str, str]]:
    """The (namespace, state key) of each tier-health row that reached `ch`."""
    return [
        (r["namespace"], r["state_key"])
        for r in ch.inserted
        if r.get("state_key", "").startswith(tier_health.STATE_PREFIX)
    ]


def test_an_ingest_pass_that_lost_an_entrys_lease_writes_nothing_more_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = _cfg("code-a"), _cfg("code-b")
    _wire_run(monkeypatch, [a, b], _ingest_plans(a, b), _Clock())
    mode = _mode(monkeypatch, ingest_worker, postgres=True)
    ch = _FakeCH()
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: CodeRepoBase(ch))

    async def walk(plan: Any, result: Any, budget: Any) -> None:
        if plan.cfg.namespace == "code-a":
            mode.taken[0].lost = True
        await CodeRepoBase(ch).set_state("o", plan.cfg.namespace, "walk", "done")

    monkeypatch.setattr(ingest_worker, "_walk_leg", walk)
    result = asyncio.run(ingest_worker.run_pass())
    assert {r["namespace"] for r in ch.inserted} == {"code-b"}
    assert any("EntryLockLost" in e for e in result.errors)
    # code-a is another process's now: this pass records no tier health for it
    assert _health_written(ch) == [("code-b", tier_health.state_key("ingest"))]


def _commit_plans(ch: Any, pending: dict[str, list[str]]) -> dict[str, Any]:
    """A plan per entry with its `pending` commits, writing through the code store to `ch`."""
    plans: dict[str, Any] = {}
    for ns, commits in pending.items():
        plan = ingest_budget.RepoPass(_cfg(ns), CodeRepoBase(ch), commits[-1], "w0", False)
        plan.pending = list(commits)
        plans[ns] = plan
    return plans


@pytest.mark.parametrize("lanes", [1, 2])
def test_a_commit_after_the_entrys_lease_is_lost_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, lanes: int
) -> None:
    """code-a loses its lease once its first commit has landed: its second commit's rows
    and watermark never reach the store, and code-b's commits all land."""
    ch = _FakeCH()
    clock = _Clock()
    plans = _commit_plans(ch, {"code-a": ["a1", "a2"], "code-b": ["b1", "b2"]})
    _wire_run(monkeypatch, [_cfg("code-a"), _cfg("code-b")], plans, clock)
    _wire_streams(monkeypatch, clock)
    mode = _mode(monkeypatch, ingest_worker, postgres=True)
    monkeypatch.setattr(settings, "code_ingest_lanes", lanes)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: CodeRepoBase(ch))

    async def ingest_commit(
        repo: Any, org: str, ns: str, git_dir: str, base: str, sha: str, **kw: Any
    ) -> None:
        if sha == "a2":
            mode.taken[0].lost = True
        await repo.insert_rows("code_commit_rows", [{"namespace": ns, "sha": sha}])

    monkeypatch.setattr(ingest_stream, "_ingest_commit", ingest_commit)
    result = asyncio.run(ingest_worker.run_pass())
    assert sorted(r["sha"] for r in ch.inserted if "sha" in r) == ["a1", "b1", "b2"]
    heads = [
        (r["namespace"], r["state_value"]) for r in ch.inserted if r.get("state_key") == "git_head"
    ]
    assert sorted(heads) == [("code-a", "a1"), ("code-b", "b1"), ("code-b", "b2")]
    assert any("EntryLockLost" in e for e in result.errors)
    assert [ns for ns, _ in _health_written(ch)] == ["code-b"]


@pytest.mark.parametrize("phase", ["commits", "walk"])
def test_a_pass_resumes_after_its_cut_entry_when_another_process_holds_it(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """The last pass was cut before code-b's commits or walk, and a refresh holds code-b
    now: that phase starts at code-c, the entry after it, not at the top."""
    a, b, c = _cfg("code-a"), _cfg("code-b"), _cfg("code-c")
    order = _wire_run(monkeypatch, [a, b, c], _ingest_plans(a, b, c), _Clock())
    mode = _mode(monkeypatch, ingest_worker, postgres=True)
    mode.held.append("o/code-b")
    pass_context.begin("code_ingest", resume_cursor=f"o/code-b:{phase}")
    try:
        asyncio.run(ingest_worker.run_pass())
    finally:
        pass_context.clear()
    assert [o for o in order if o.startswith(f"{phase}:")] == [f"{phase}:code-c", f"{phase}:code-a"]


def test_a_walk_resumes_after_its_cut_entry_when_that_entry_owes_no_walk_this_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse-only, the last walk was cut before code-b, which has nothing to index
    this pass: the walk starts at code-c, the entry after it."""
    a, b, c = _cfg("code-a"), _cfg("code-b"), _cfg("code-c")
    plans = {**_ingest_plans(a, c), "code-b": None}
    order = _wire_run(monkeypatch, [a, b, c], plans, _Clock())
    _mode(monkeypatch, ingest_worker, postgres=False)
    pass_context.begin("code_ingest", resume_cursor="o/code-b:walk")
    try:
        asyncio.run(ingest_worker.run_pass())
    finally:
        pass_context.clear()
    assert [o for o in order if o.startswith("walk:")] == ["walk:code-c", "walk:code-a"]


def test_a_leased_entry_gives_its_lease_up_once_its_own_work_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """code-a's walk is its last unit: its post-steps run and its lease goes before code-b's
    walk starts, so a refresh of code-a waits for code-a's work alone."""
    a, b = _cfg("code-a"), _cfg("code-b")
    order = _wire_run(monkeypatch, [a, b], _ingest_plans(a, b), _Clock())
    _mode(monkeypatch, ingest_worker, postgres=True)
    release = leases.release_shielded

    async def released(lease: Any) -> None:
        if not lease.released:
            order.append(f"release:{lease.name}")
        await release(lease)

    monkeypatch.setattr(leases, "release_shielded", released)
    asyncio.run(ingest_worker.run_pass())
    assert order == [
        "commits:code-a",
        "commits:code-b",
        "walk:code-a",
        "post:code-a",
        "release:code_refresh:o/code-a",
        "walk:code-b",
        "post:code-b",
        "release:code_refresh:o/code-b",
    ]


@pytest.mark.parametrize("postgres", [True, False])
def test_an_entrys_tier_health_is_recorded_while_the_pass_holds_its_lease(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """code-c's commits and code-a's walk fail. In Postgres mode each entry's outcome is
    recorded under its lease, before the lease goes, so a refresh that takes the lease
    after records the newer outcome; ClickHouse-only, every outcome after the last leg."""
    a, b, c = _cfg("code-a"), _cfg("code-b"), _cfg("code-c")
    order = _wire_run(monkeypatch, [a, b, c], _ingest_plans(a, b), _Clock())
    mode = _mode(monkeypatch, ingest_worker, postgres=postgres)
    run_repo, walk = ingest_worker._run_repo, ingest_worker._walk_leg

    async def commits(cfg: Any, result: Any, budget: Any = None) -> Any:
        plan = await run_repo(cfg, result, budget)
        if cfg.namespace == "code-c":
            raise RuntimeError("commits failed")
        return plan

    async def walk_leg(plan: Any, result: Any, budget: Any) -> None:
        await walk(plan, result, budget)
        if plan.cfg.namespace == "code-a":
            raise RuntimeError("walk failed")

    async def record(repo: Any, org: str, ns: str, tier: str, error: Any = None) -> None:
        if tier == "ingest":
            fenced = "fenced" if entry_lock.current_holder() else "unfenced"
            order.append(f"health:{ns}={'failed' if error else 'ok'} {fenced}")

    async def released(lease: Any) -> None:
        if not lease.released:
            order.append(f"release:{lease.name.rsplit('/', 1)[1]}")
        await lease.release()

    monkeypatch.setattr(ingest_worker, "_run_repo", commits)
    monkeypatch.setattr(ingest_worker, "_walk_leg", walk_leg)
    monkeypatch.setattr(tier_health_app, "record", record)
    monkeypatch.setattr(leases, "release_shielded", released)
    asyncio.run(ingest_worker.run_pass())
    if postgres:
        assert order == [
            "commits:code-a",
            "commits:code-b",
            "commits:code-c",
            "health:code-c=failed fenced",
            "release:code-c",
            "walk:code-a",
            "post:code-a",
            "health:code-a=failed fenced",
            "release:code-a",
            "walk:code-b",
            "post:code-b",
            "health:code-b=ok fenced",
            "release:code-b",
        ]
    else:
        assert mode.taken == []
        assert order[-4:] == [
            "post:code-b",
            "health:code-c=failed unfenced",
            "health:code-a=failed unfenced",
            "health:code-b=ok unfenced",
        ]


@pytest.mark.asyncio
async def test_a_second_cancellation_still_releases_every_entrys_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass cut at its deadline is cancelled again while it gives its leases up (its
    leadership lost): every release has started, so none is left renewed."""
    started: list[str] = []
    released = asyncio.Event()

    class _SlowRelease(HeldLease):
        async def release(self) -> None:
            started.append(self.name)
            await released.wait()

    async def take(name: str, **_: Any) -> HeldLease:
        return _SlowRelease(name)

    monkeypatch.setattr(leases, "take", take)
    cfgs = [_cfg(ns) for ns in ("code-a", "code-b", "code-c")]

    async def holding() -> None:
        async with ingest_worker._refresh_leases(cfgs, ingest_budget.CodeIngestResult()):
            await asyncio.Event().wait()

    task = asyncio.create_task(holding())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(5):
        await asyncio.sleep(0)
    assert sorted(started) == [f"code_refresh:o/code-{n}" for n in "abc"]
    released.set()


def test_a_clickhouse_only_ingest_pass_takes_no_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = _cfg("code-a"), _cfg("code-b")
    order = _wire_run(monkeypatch, [a, b], _ingest_plans(a, b), _Clock())
    seen = _units_see_their_lease(monkeypatch)
    mode = _mode(monkeypatch, ingest_worker, postgres=False)
    asyncio.run(ingest_worker.run_pass())
    assert mode.taken == []
    assert {holder for _, holder in seen} == {""} and "walk:code-b" in order


# ---------------------------------------------------------------------------
# the code store's writes inside a fenced block
# ---------------------------------------------------------------------------


class _FakeCH:
    """A ClickHouse client that keeps what reaches it; `after_insert` runs after each."""

    def __init__(self, after_insert: Any = None) -> None:
        self.tables: list[str] = []
        self.inserted: list[dict[str, Any]] = []
        self.executed: list[str] = []
        self.after_insert = after_insert

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        return {"v": 1, "state_value": ""}

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.tables.append(table)
        self.inserted.extend(rows)
        if self.after_insert is not None:
            self.after_insert()

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.executed.append(sql)


@pytest.fixture
def _vector_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Label `m`'s chunk rows go to a table of their own, with a twin table of width 2."""
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        '{"m": "loom.code_chunks_m", "prefix:2:m": {"table": "loom.code_chunks_m2", "dim": 2}}',
    )


def _chunk() -> dict[str, Any]:
    return build_row(
        "code_chunks", org="o", namespace="code-a", embedding_model="m", embedding=[0.6, 0.8, 0.0]
    )


_WRITES: dict[str, Any] = {
    "insert_rows": lambda repo: repo.insert_rows(
        "code_symbols", [build_row("code_symbols", org="o", namespace="code-a")]
    ),
    "insert_rows_vector_table": lambda repo: repo.insert_rows("code_chunks", [_chunk()]),
    "set_state": lambda repo: repo.set_state("o", "code-a", "k", "v"),
    "set_states": lambda repo: repo.set_states("o", "code-a", {"k": "v"}),
    "write_key_rows": lambda repo: repo.write_key_rows("k", {("o", "code-a"): ("v", "")}),
    "rewrite_state": lambda repo: repo.rewrite_state("o", "code-a", "k", "v"),
    "delete_state_keys": lambda repo: repo.delete_state_keys("o", "code-a", ["k"]),
}


@pytest.mark.usefixtures("_vector_tables")
@pytest.mark.parametrize("write", list(_WRITES))
@pytest.mark.asyncio
async def test_every_code_store_write_checks_the_fenced_lease_first(write: str) -> None:
    ch = _FakeCH()
    repo = CodeRepoBase(ch)
    lease = HeldLease("code_tier:python:o/code-a")

    def sent() -> int:
        return len(ch.tables) + len(ch.executed)

    with entry_lock.fenced(lease):
        await _WRITES[write](repo)
        once = sent()
        lease.lost = True
        with pytest.raises(entry_lock.EntryLockLost):
            await _WRITES[write](repo)
    assert once > 0 and sent() == once
    await _WRITES[write](repo)  # outside the block nothing is checked
    assert sent() == 2 * once


@pytest.mark.usefixtures("_vector_tables")
@pytest.mark.asyncio
async def test_a_chunk_insert_writes_no_twin_row_once_the_lease_is_lost() -> None:
    lease = HeldLease("code_refresh:o/code-a")

    def lose() -> None:
        lease.lost = True

    ch = _FakeCH(after_insert=lose)
    with entry_lock.fenced(lease), pytest.raises(entry_lock.EntryLockLost):
        await CodeRepoBase(ch).insert_rows("code_chunks", [_chunk()])
    assert ch.tables == ["loom.code_chunks_m"], "the twin table's insert never went"


@pytest.mark.parametrize("write", ["set_state", "delete_state_keys"])
@pytest.mark.asyncio
async def test_a_client_retry_sent_after_the_lease_is_lost_never_reaches_the_server(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """The first attempt goes while the lease is held and fails with a replica-bound error
    once it is lost: the ClickHouse client's retry is checked again and never sent."""
    fake = _Driver()
    client = ch_mod.CHClient()

    async def nothing(*args: Any, **kwargs: Any) -> None:
        return None

    def lost_in_flight() -> None:
        lease.lost = True
        raise DatabaseError("Code: 242. DB::Exception: Table is in readonly mode")

    monkeypatch.setattr(type(client), "client", property(lambda self: fake))
    monkeypatch.setattr(ch_mod, "guard_pending_schema", nothing)
    monkeypatch.setattr(client, "_reconnect", nothing)
    lease = HeldLease("code_refresh:o/code-a")
    fake.during = lost_in_flight
    with entry_lock.fenced(lease), pytest.raises(entry_lock.EntryLockLost):
        await _WRITES[write](CodeRepoBase(client))
    writes = [sql for sql in fake.sent if sql == "insert" or sql.startswith("DELETE")]
    assert len(writes) == 1
