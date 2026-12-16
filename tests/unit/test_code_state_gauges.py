"""The fleet code-tier lag gauges: per tier, the entries behind, measured and
unmeasured, from the `tier_lags` rows the ingest pass counts against each fetched
tip, read with no git and no code-row table; the entries whose content drift
outpaces repair; and the memory links behind their repositories. No tenant label."""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import Any

import pytest

from server.code.domain.index import tier_lags
from server.observability import metrics_gauges, otel_probes
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

NOW = dt.datetime(2026, 9, 9, 12, 0, 0)
TIP = "c" * 40


class _Meter:
    def __init__(self) -> None:
        self.gauges: dict[str, Any] = {}
        self.descriptions: dict[str, str] = {}
        self.units: dict[str, str] = {}

    def create_observable_gauge(
        self, *, name: str, callbacks: Any, description: str = "", unit: str = ""
    ) -> None:
        self.gauges[name] = callbacks[0]
        self.descriptions[name] = description
        self.units[name] = unit

    def create_observable_counter(self, **_kw: Any) -> None:
        pass


def _entry(
    lags: dict[str, tuple[str, int]],
    marks: dict[str, str],
    *,
    tip: str = TIP,
    counted_tip: str = TIP,
    fetched_s_ago: float = 60,
    records: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """One entry's state rows as the probe builds them."""
    state: dict[str, Any] = {
        "clone_head": {"value": tip, "updated_at": NOW - dt.timedelta(seconds=fetched_s_ago)},
        "tier_lags": {"value": tier_lags.TierLags(counted_tip, lags).to_json()},
    }
    for key, mark in marks.items():
        state[key] = {"value": mark}
    for tier, record in (records or {}).items():
        state[f"tier_health:{tier}"] = {"value": json.dumps(record)}
    return state


def _counts(
    states: dict[tuple[str, str], Any], tiers: tuple[str, ...] = tier_lags.LAG_TIERS
) -> dict[str, dict[str, int]]:
    return tier_lags.lag_counts(states, tiers=tiers, now=NOW, max_age_s=1800, stale_after=5)


def test_an_entry_counts_behind_above_the_threshold_and_a_moved_mark_as_measured() -> None:
    ok = {"clang": {"state": "ok"}}
    states = {
        ("o1", "a"): _entry(
            {"git_head": ("a1", 0), "scip_commit": ("s1", 0)},
            {"git_head": "a1", "scip_commit": "s1"},
            records=ok,
        ),
        ("o1", "b"): _entry(
            {"git_head": ("b1", 3), "scip_commit": ("s2", 3)},
            {"git_head": "b1", "scip_commit": "s2"},
            records=ok,
        ),
        ("o2", "c"): _entry(
            {"git_head": ("c1", 40), "scip_commit": ("s3", 40)},
            {"git_head": "c1", "scip_commit": "s3"},
            records=ok,
        ),
        # the watermark moved after the count: advancing, measured and not behind
        ("o2", "d"): _entry(
            {"git_head": ("d1", 40), "scip_commit": ("s4", 40)},
            {"git_head": "d2", "scip_commit": "s5"},
            records=ok,
        ),
    }
    counts = _counts(states)
    for tier in ("ingest", "clang"):
        assert counts[tier] == {
            "behind": 1,
            "measured": 4,
            "unmeasured": 0,
            "behind_orgs": 1,
            "unmeasured_orgs": 0,
        }, tier
    # no entry holds a Python record: the tier is not run, so it has no point at all
    assert "python" not in counts


def test_a_stale_fetch_or_another_tip_reads_unmeasured() -> None:
    marks = {"git_head": "a1"}
    states = {
        ("o1", "old"): _entry({"git_head": ("a1", 0)}, marks, fetched_s_ago=1801),
        ("o2", "moved"): _entry({"git_head": ("a1", 0)}, marks, tip="d" * 40),
        ("o2", "never"): {"git_head": {"value": "a1"}},
    }
    assert _counts(states)["ingest"] == {
        "behind": 0,
        "measured": 0,
        "unmeasured": 3,
        "behind_orgs": 0,
        "unmeasured_orgs": 2,
    }


def test_a_tenant_owned_failure_counts_neither_behind_nor_unmeasured() -> None:
    cmake = {"clang": {"state": "failing", "kind": "cmake"}}
    disk = {"clang": {"state": "failing", "kind": "disk"}}
    marks = {"git_head": "a1", "scip_commit": "s1"}
    lags = {"git_head": ("a1", 0), "scip_commit": ("s1", 90)}
    states = {
        ("o1", "own-build"): _entry(lags, marks, records=cmake),
        ("o1", "host-disk"): _entry(lags, marks, records=disk),
        ("o1", "no-mark"): _entry({}, {}, records=cmake),
    }
    assert _counts(states)["clang"] == {
        "behind": 1,
        "measured": 1,
        "unmeasured": 0,
        "behind_orgs": 1,
        "unmeasured_orgs": 0,
    }


def test_a_frozen_compiler_mark_reads_further_behind_as_the_tip_moves() -> None:
    """The ingest pass recounts against each new tip, so a tier that stopped advancing
    without a failure grows, where its last published status still read 0."""
    for tip, behind in (("t" * 40, 3), ("u" * 40, 9)):
        state = _entry(
            {"git_head": ("h", 0), "python": ("p", 0), "scip_commit_py": ("p1", behind)},
            {"git_head": "h", "scip_commit_py": "p1"},
            tip=tip,
            counted_tip=tip,
            records={"python": {"state": "ok"}},
        )
        state["status_snapshot"] = {"value": json.dumps({"compiler_tiers": [{"lag": 0}]})}
        assert tier_lags.known_lag(state, "scip_commit_py", NOW, 1800) == behind


def test_only_the_tiers_counted_get_a_point() -> None:
    state = _entry(
        {"git_head": ("a1", 0), "scip_commit_go": ("g1", 90)},
        {"git_head": "a1", "scip_commit_go": "g1"},
        records={"go": {"state": "ok"}},
    )
    assert set(_counts({("o", "a"): state})) == {"ingest", "go"}
    assert set(_counts({("o", "a"): state}, tiers=("ingest",))) == {"ingest"}
    assert _counts({("o", "a"): state}, tiers=()) == {}


def test_no_lag_is_counted_while_the_ingest_worker_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the ingest pass refreshes `clone_head` and counts lags: with it off every
    entry would read unmeasured. A tier whose worker is off is left out too."""
    from server.code.app.index.tier_lags import lag_tiers

    assert lag_tiers() == frozenset(tier_lags.LAG_TIERS)
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", False)
    assert lag_tiers() == frozenset(tier_lags.LAG_TIERS) - {"jvm"}
    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", False)
    assert lag_tiers() == frozenset(tier_lags.LAG_TIERS) - {"jvm", "go"}
    monkeypatch.setattr(settings, "code_ingest_enabled", False)
    assert lag_tiers() == frozenset()


def test_a_lag_stays_known_for_two_ingest_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index.tier_lags import max_age_s

    monkeypatch.setattr(settings, "code_ingest_interval_seconds", 3600)
    monkeypatch.setattr(settings, "code_ingest_max_pass_seconds", 900)
    assert max_age_s() == 2 * (3600 + 900)
    state = _entry({"git_head": ("a1", 9)}, {"git_head": "a1"}, fetched_s_ago=5000)
    assert tier_lags.known_lag(state, "git_head", NOW, max_age_s()) == 9


def _client(rows: list[tuple[Any, ...]], seen: list[tuple[str, Any]]) -> Any:
    class _Res:
        def __init__(self, r: list[tuple[Any, ...]]) -> None:
            self.result_rows = r

    class _Client:
        def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Res:
            seen.append((sql, parameters))
            return _Res(rows)

    return _Client()


def test_the_probe_runs_no_git_and_reads_only_the_state_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from server.observability import state_inputs as si

    def _no_git(*a: Any, **k: Any) -> Any:
        raise AssertionError("the probe must not run git")

    monkeypatch.setattr(subprocess, "run", _no_git)
    fetched = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    rows = [
        ("o", "a", "git_head", "a1", fetched),
        ("o", "a", "clone_head", TIP, fetched),
        (
            "o",
            "a",
            "tier_lags",
            tier_lags.TierLags(TIP, {"git_head": ("a1", 40)}).to_json(),
            fetched,
        ),
        ("o", "a", "reconcile", "450", fetched),
        ("o", "b", "reconcile", "7", fetched),
        ("o", "c", "reconcile", "", fetched),
        ("o", "gone", "git_head", "a1", fetched),  # not configured: counts nowhere
        ("o", "gone", "reconcile", "900", fetched),
    ]
    seen: list[tuple[str, Any]] = []
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: _client(rows, seen))
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 200)

    class _Repo:
        def __init__(self, ns: str) -> None:
            self.org, self.namespace = "o", ns

    real = si.state_inputs()
    repos = [_Repo("a"), _Repo("b"), _Repo("c")]
    monkeypatch.setattr(
        otel_probes,
        "state_inputs",
        lambda: type(real)(**{**_fields(real), "code_repos": lambda: repos}),
    )
    out = otel_probes._probe_code_state()
    assert out["code_tiers_behind"] == [(1.0, {"tier": "ingest"})]
    assert out["code_tiers_measured"] == [(1.0, {"tier": "ingest"})]
    assert out["code_tiers_unmeasured"] == [(2.0, {"tier": "ingest"})]
    # one entry's drift outpaces a pass's heal of 200 paths; b's 7 and c's none do not
    assert out["code_entries_with_stale_files"] == [(1.0, {})]
    assert len(seen) == 1 and "reconcile" in seen[0][1]["keys"]
    for sql, _params in seen:
        assert "loom.code_index_state" in sql
        for table in (
            "memory_code_links",
            "code_files",
            "code_chunks",
            "code_symbols",
            "code_edges",
        ):
            assert table not in sql


def _fields(inputs: Any) -> dict[str, Any]:
    return {name: getattr(inputs, name) for name in inputs.__dataclass_fields__}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_state_statement_returns_a_row_per_entry_and_key_and_a_record_shrunk() -> None:
    record = json.dumps({"state": "failing", "kind": "cmake", "error": "x" * 500})
    setup = [ddl("code_index_state")] + [
        "INSERT INTO loom.code_index_state (org, namespace, state_key, state_value) VALUES "
        f"('o', 'a', 'git_head', 'h'), ('o', 'a', 'clone_head', 't'), ('o', 'a', 'name_table', 'n'),"
        f" ('o', 'a', 'tier_health:clang', '{record}'), ('o', 'a', 'tier_health:go', '')"
    ]
    rows = run(
        setup,
        otel_probes._CODE_STATE_SQL + " ORDER BY state_key",
        {"keys": ["git_head", "clone_head", "tier_lags"]},
    )
    got = {r["state_key"]: r["state_value"] for r in rows}
    assert got.keys() == {"clone_head", "git_head", "tier_health:clang", "tier_health:go"}
    assert json.loads(got["tier_health:clang"]) == {"state": "failing", "kind": "cmake"}
    assert got["tier_health:go"] == ""


def _observe(gauge: Any) -> list[Any]:
    for _ in range(50):
        obs = gauge(None)
        if obs:
            return obs
        time.sleep(0.02)
    return []


def test_the_lag_gauges_register_with_entry_and_org_units() -> None:
    series = {"code_tiers_behind": [(4.0, {"tier": "ingest"})]}
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict, code_probe=lambda: series)
    for name in ("behind", "measured", "unmeasured"):
        assert meter.units[f"loom.code.tiers_{name}"] == "{entry}"
    for name in ("behind_orgs", "unmeasured_orgs"):
        assert meter.units[f"loom.code.tiers_{name}"] == "{org}"
    assert meter.units["loom.code.entries_with_stale_files"] == "{entry}"
    (o,) = _observe(meter.gauges["loom.code.tiers_behind"])
    assert o.value == 4.0 and dict(o.attributes) == {"tier": "ingest"}
    for gone in (
        "loom.code.index_age_seconds",
        "loom.code.scip_age_seconds",
        "loom.code.scip_py_age_seconds",
        "loom.code.pr_cursor_age_seconds",
        "loom.code.index_lag_commits",
        "loom.code.scip_lag_commits",
        "loom.code.tier_lag_seconds",
        "loom.code.stale_files",
        "loom.code.files_errored",
        "loom.code.embed_backlog",
        "loom.code.edges_unqualified",
        "loom.code.edges_low_confidence",
        "loom.code.symbols",
        "loom.code.grep.wrong_abstain_24h",
        "loom.memory.code_link_lag_commits",
        "loom.memory.code_link_lag_seconds",
        "loom.memory.code_links",
        "loom.memory.agent_labels_24h",
        "loom.memory.agent_labels_namespaces_at_pace",
        "loom.retention.active_rows",
        "loom.retention.never_recalled_ratio",
    ):
        assert gone not in meter.gauges, gone


def test_without_a_code_probe_the_lag_gauges_stay_silent() -> None:
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict)
    assert meter.gauges["loom.code.tiers_behind"](None) == []


def test_the_link_gauges_read_the_in_process_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import code_link_lag

    monkeypatch.setattr(
        code_link_lag, "_TRAILING", {("o", "a"): ("h", 0.0), ("o", "b"): ("h", 0.0)}
    )
    monkeypatch.setattr(code_link_lag, "_FOLLOWED", 7)
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict)
    (behind,) = meter.gauges["loom.memory.code_link_repos_behind"](None)
    (repos,) = meter.gauges["loom.memory.code_link_repos"](None)
    assert (behind.value, repos.value) == (code_link_lag.behind(), 7)
    assert (
        behind.attributes in (None, {})
        and meter.units["loom.memory.code_link_repos"] == "{repository}"
    )
    monkeypatch.setattr(code_link_lag, "_TRAILING", None)  # linking off
    assert meter.gauges["loom.memory.code_link_repos"](None) == []
