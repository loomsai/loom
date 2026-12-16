"""The fleet code-tier gauges: per tier the deployment runs, the entries the
`code_tier_failing` problem reports by kind, owner and severity (zeros included),
the entries and orgs that run the tier, and the orgs with an operator or shared
failure, from the process's snapshot. No entry, org or namespace is a label. The
records a compiler tier holds are the entries it runs: a first success and an owned
entry found not due each get an ok record."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from server.code.app.index import tier_health as recorder
from server.code.domain.index import tier_health
from server.core.datetimes import utc_now
from server.observability import metrics_gauges
from server.observability.metrics_gauges import code_tier_series
from server.observability.state_inputs import state_inputs
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


@pytest.fixture(autouse=True)
def _grades(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_tier_failing_warn_passes", 3)
    monkeypatch.setattr(settings, "code_tier_failing_warn_hours", 3.0)
    monkeypatch.setattr(settings, "code_tier_failing_error_lag_commits", 100)


def _failing(kind: str, passes: int = 3, tier: str = "clang") -> tier_health.TierHealth:
    health = None
    for _ in range(passes):
        health = tier_health.failed(health, tier, "x", utc_now() - timedelta(hours=1), kind=kind)
    assert health is not None
    return health


def _tier(org: str, ns: str, health: tier_health.TierHealth, lag: int = 5) -> Any:
    return recorder.FailingTier(org, ns, health, lag, "o/r", "main", False)


def _points(counts: Any, series: str) -> dict[tuple[str, ...], int]:
    return {tuple(a.values()): v for v, a in code_tier_series(counts)[series]}


def test_failing_entries_count_by_kind_owner_and_severity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        recorder,
        "_FAILING",
        (
            _tier("o1", "a", _failing("credential")),
            _tier("o2", "b", _failing("cmake")),
            _tier("o3", "c", _failing("disk"), lag=413),  # far behind: error
            _tier("o4", "d", _failing("network", passes=1)),  # transient: not reported
            _tier("o5", "e", _failing("from_a_newer_build")),
        ),
    )
    monkeypatch.setattr(recorder, "_RUNNING", {"clang": (5000, 40), "ingest": (5000, 40)})
    counts = recorder.fleet_counts()
    assert counts is not None
    failing = _points(counts, "failing")
    assert failing[("clang", "credential", "shared", "warn")] == 1
    assert failing[("clang", "cmake", "tenant", "warn")] == 1
    assert failing[("clang", "disk", "operator", "error")] == 1
    assert failing[("clang", "network", "shared", "warn")] == 0
    assert failing[("clang", "unknown", "shared", "warn")] == 1  # a kind outside REASONS
    assert sum(failing.values()) == 4
    assert _points(counts, "entries") == {("clang",): 5000, ("ingest",): 5000}
    # the tenant's own build is not an operator's org
    assert _points(counts, "failing_orgs") == {("clang",): 3, ("ingest",): 0}


def test_every_kind_has_an_owner() -> None:
    assert set(tier_health.OWNER_BY_KIND) == set(tier_health.REASONS)
    assert {k for k, _ in tier_health._KINDS} <= set(tier_health.OWNER_BY_KIND)
    assert tier_health.owner("credential") == "shared"
    assert tier_health.owner("cmake") == "tenant"
    assert tier_health.owner("disk") == "operator"
    assert tier_health.owner("network") == "shared"
    assert tier_health.owner("dependency_unavailable") == "tenant"
    assert tier_health.owner("something new") == "shared"


def test_a_healthy_deployment_exports_its_zeros_and_no_tier_it_does_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recorder, "_FAILING", ())
    monkeypatch.setattr(recorder, "_RUNNING", {"fetch": (3, 2), "ingest": (3, 2), "go": (1, 1)})
    counts = recorder.fleet_counts()
    failing = _points(counts, "failing")
    assert len(failing) == 3 * len(tier_health.OWNER_BY_KIND) * 2
    assert set(failing.values()) == {0}
    assert {key[0] for key in failing} == {"fetch", "ingest", "go"}
    for key in failing:
        assert key[2] == tier_health.OWNER_BY_KIND[key[1]]
    assert _points(counts, "failing_orgs") == {("fetch",): 0, ("go",): 0, ("ingest",): 0}
    assert _points(counts, "orgs") == {("fetch",): 2, ("go",): 1, ("ingest",): 2}


def test_before_the_first_read_nothing_is_exported() -> None:
    assert recorder.fleet_counts() is None
    assert state_inputs().code_tier_counts() is None


class _Repo:
    """The state rows of entries, and the reads and writes made of them."""

    def __init__(self) -> None:
        self.state: dict[tuple[str, str, str], str] = {}
        self.reads = 0
        self.writes: list[str] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.reads += 1
        return self.state.get((org, ns, key), "")

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.writes.append(key)
        self.state[(org, ns, key)] = value


@pytest.mark.asyncio
async def test_a_first_success_writes_an_ok_record_and_a_second_writes_nothing() -> None:
    repo = _Repo()
    await recorder.record(repo, "o", "a", "clang")
    assert json.loads(repo.state[("o", "a", "tier_health:clang")])["state"] == "ok"
    await recorder.record(repo, "o", "a", "clang")
    assert repo.writes == ["tier_health:clang"]


@pytest.mark.asyncio
async def test_an_owned_entry_not_due_gets_a_record_once_per_process() -> None:
    repo = _Repo()
    await recorder.owned(repo, "o", "a", "clang")
    assert json.loads(repo.state[("o", "a", "tier_health:clang")])["state"] == "ok"
    reads = repo.reads
    await recorder.owned(repo, "o", "a", "clang")
    assert repo.reads == reads and repo.writes == ["tier_health:clang"]
    # one it no longer owns drops its records, and a later ownership writes again
    await recorder.forget(repo, "o", "a", ("clang", "clang_full"))
    assert repo.state[("o", "a", "tier_health:clang")] == ""
    await recorder.owned(repo, "o", "a", "clang")
    assert json.loads(repo.state[("o", "a", "tier_health:clang")])["state"] == "ok"


@pytest.mark.asyncio
async def test_a_failing_record_is_kept_by_owned() -> None:
    repo = _Repo()
    await recorder.record(repo, "o", "a", "clang", "fatal: unable to access")
    await recorder.owned(repo, "o", "a", "clang")
    assert json.loads(repo.state[("o", "a", "tier_health:clang")])["state"] == "failing"


class _BrokenRepo(_Repo):
    def __init__(self, broken: str) -> None:
        super().__init__()
        self.broken = broken  # the call that raises

    async def get_state(self, org: str, ns: str, key: str) -> str:
        if self.broken == "get_state":
            raise ConnectionError("no answer")
        return await super().get_state(org, ns, key)

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        if self.broken == "set_state":
            raise ConnectionError("no answer")
        await super().set_state(org, ns, key, value, detail)


@pytest.mark.asyncio
async def test_forget_returns_the_tiers_it_could_not_drop() -> None:
    repo = _Repo()
    await recorder.record(repo, "o", "a", "go", "fatal: unable to access")
    assert await recorder.forget(repo, "o", "a", ("go",)) == ()
    assert repo.state[("o", "a", "tier_health:go")] == ""
    assert await recorder.forget(repo, "o", "a", ("go",)) == ()  # no record left
    for broken in ("get_state", "set_state"):
        repo = _BrokenRepo(broken)
        repo.state[("o", "a", "tier_health:go")] = _failing("disk", tier="go").to_json()
        assert await recorder.forget(repo, "o", "a", ("go",)) == ("go",)


class _Cfg:
    def __init__(self, org: str, ns: str, indexer: str = "local") -> None:
        self.org, self.namespace, self.indexer = org, ns, indexer
        self.repo, self.git_branch = "o/r", "main"


class _Store:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.asked = 0

    async def tier_records(self, prefix: str) -> Any:
        self.asked += 1
        return self.rows

    async def all_state_many(self, pairs: list[tuple[str, str]]) -> Any:
        return {p: {} for p in pairs}


def _record(org: str, ns: str, tier: str, failing: str = "") -> dict[str, Any]:
    return {"org": org, "namespace": ns, "tier": tier, "failing": failing}


def _refresh_over(monkeypatch: pytest.MonkeyPatch, cfgs: list[_Cfg], rows: list[Any]) -> _Store:
    store = _Store(rows)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda ch=None: store)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: cfgs)
    monkeypatch.setattr("server.code.app.index.repo_registry.registry_read", lambda: True)

    async def _open(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(recorder, "_restricted", _open)
    return store


@pytest.mark.asyncio
async def test_the_refresh_reads_every_record_in_one_statement_and_counts_the_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.store.index import CodeRepo

    assert not hasattr(CodeRepo, "state_rows_with_prefix")
    cfgs = [_Cfg(f"o{i % 400}", f"e{i}") for i in range(5000)]
    cfgs.append(_Cfg("o2", "far", "external"))
    # 3 first failures among 5,000 healthy clang entries, and a record of an entry no
    # longer configured, which counts nowhere
    rows = [_record(c.org, c.namespace, "clang") for c in cfgs[3:5000]]
    rows += [_record(c.org, c.namespace, "clang", _failing("disk").to_json()) for c in cfgs[:3]]
    rows.append(_record("gone", "old", "clang", _failing("disk").to_json()))
    store = _refresh_over(monkeypatch, cfgs, rows)
    await recorder.refresh_failing()
    assert store.asked == 1
    counts = recorder.fleet_counts()
    assert counts is not None
    assert _points(counts, "entries") == {
        ("clang",): 5000,
        ("clang_full",): 5000,  # clang's own entries
        ("fetch",): 5000,  # the configured entries this deployment indexes itself
        ("ingest",): 5000,
    }
    assert _points(counts, "orgs")[("clang_full",)] == 400
    assert _points(counts, "failing")[("clang", "disk", "operator", "warn")] == 3


@pytest.mark.asyncio
async def test_a_tier_whose_worker_is_disabled_counts_no_entries_but_its_failures_stay_problems(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disabled worker's ok records say nothing about the entries now, but a failing
    record may come from cron (`scip-full`, `entry-lock`) or `code.refresh`."""
    cfgs = [_Cfg("o1", "a"), _Cfg("o2", "b")]
    rows = [
        _record("o1", "a", "go"),
        _record("o2", "b", "go", _failing("disk", tier="go").to_json()),
        _record("o1", "a", "fetch", _failing("credential", tier="fetch").to_json()),
        _record("o1", "a", "python"),
    ]
    _refresh_over(monkeypatch, cfgs, rows)
    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", False)
    monkeypatch.setattr(settings, "code_ingest_enabled", False)
    await recorder.refresh_failing()
    counts = recorder.fleet_counts()
    assert counts is not None
    assert _points(counts, "entries") == {("python",): 1}
    rows_out = recorder.problem_rows()
    assert rows_out is not None
    assert sorted((r["namespace"], r["tier"]) for r in rows_out) == [("a", "fetch"), ("b", "go")]


@pytest.mark.asyncio
async def test_the_full_run_counts_its_own_entries_while_the_delta_worker_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfgs = [_Cfg("o1", "a"), _Cfg("o2", "b"), _Cfg("o3", "c")]
    rows = [_record("o1", "a", "clang"), _record("o1", "a", "clang_full")]
    rows.append(_record("o2", "b", "clang_full", _failing("disk", tier="clang_full").to_json()))
    _refresh_over(monkeypatch, cfgs, rows)
    monkeypatch.setattr(settings, "code_scip_delta_enabled", False)
    await recorder.refresh_failing()
    counts = recorder.fleet_counts()
    assert counts is not None
    assert _points(counts, "entries")[("clang_full",)] == 2
    assert ("clang",) not in _points(counts, "entries")
    assert _points(counts, "failing")[("clang_full", "disk", "operator", "warn")] == 1


def test_each_tier_names_the_registered_worker_that_writes_its_records() -> None:
    from server.workers.registry import worker_meta

    assert set(recorder.RECORDED_BY) == set(tier_health.TIERS)
    assert set(recorder.RECORDED_BY.values()) <= set(worker_meta())


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_the_record_statement_returns_each_record_and_only_a_failing_ones_value() -> None:
    from server.code.store.index import CodeRepo

    ok, bad = tier_health.recovered("clang", utc_now()).to_json(), _failing("disk").to_json()
    rows = [
        ("o", "a", "tier_health:clang", ok),
        ("o", "b", "tier_health:clang", bad),
        ("o", "c", "tier_health:clang", ""),  # dropped by `forget`
        ("o", "a", "tier_health:python", ok),
        ("o", "a", "git_head", "a" * 40),
    ]
    values = ", ".join(
        "('{}', '{}', '{}', '{}')".format(o, n, k, v.replace("'", "\\'")) for o, n, k, v in rows
    )
    insert = f"INSERT INTO loom.code_index_state (org, namespace, state_key, state_value) VALUES {values}"
    got = await CodeRepo(LocalCH(ddl("code_index_state"), insert)).tier_records("tier_health:")
    assert sorted((r["namespace"], r["tier"], r["failing"]) for r in got) == [
        ("a", "clang", ""),
        ("a", "python", ""),
        ("b", "clang", bad),
    ]


class _Meter:
    def __init__(self) -> None:
        self.units: dict[str, str] = {}
        self.callbacks: dict[str, Any] = {}

    def create_observable_gauge(
        self, *, name: str, callbacks: Any, description: str = "", unit: str = ""
    ) -> None:
        self.units[name] = unit
        self.callbacks[name] = callbacks[0]

    def create_observable_counter(self, **_: Any) -> None:
        """The other state gauges register counters too."""


def test_the_gauges_register_with_annotation_units_and_read_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recorder, "_FAILING", (_tier("o1", "a", _failing("disk")),))
    monkeypatch.setattr(recorder, "_RUNNING", {"clang": (60, 10)})
    meter = _Meter()
    metrics_gauges._register_code_tier_gauges(meter)
    # annotation units: an OTLP-to-Prometheus export adds no `_ratio` suffix to the names
    assert meter.units == {
        "loom.code.tiers_failing": "{entry}",
        "loom.code.tier_entries": "{entry}",
        "loom.code.tier_orgs": "{org}",
        "loom.code.tiers_failing_orgs": "{org}",
        "loom.code.tier_sweep_seconds": "s",
        "loom.code.mirror_bytes": "By",
        "loom.code.mirror_disk_bytes": "By",
        "loom.memory.code_link_repos_behind": "{repository}",
        "loom.memory.code_link_repos": "{repository}",
        "loom.knowledge.anchor_repos_behind": "{repository}",
        "loom.knowledge.anchor_repos_failing": "{repository}",
        "loom.knowledge.anchor_mark_lag_p95_seconds": "s",
    }
    (entries,) = meter.callbacks["loom.code.tier_entries"](None)
    assert entries.value == 60 and dict(entries.attributes) == {"tier": "clang"}
    disk = [
        o
        for o in meter.callbacks["loom.code.tiers_failing"](None)
        if o.attributes["kind"] == "disk"
    ]
    assert sorted((o.attributes["severity"], o.value) for o in disk) == [("error", 0), ("warn", 1)]


def test_the_state_gauges_register_the_tier_gauges_and_not_the_per_entry_ones() -> None:
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict)
    assert {"loom.code.tiers_failing", "loom.code.tier_entries"} <= set(meter.units)
    assert not {"loom.code.tier_failing", "loom.code.tier_lag_commits"} & set(meter.units)
