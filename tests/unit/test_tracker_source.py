"""The live tracker source: a standard namespace reads with the
public credential and `is_private = 0` on every statement; a restricted one
reads with the private credential and only while its directory row says
restricted; the budget, the breaker and the kill switch are one
`TrackerUnavailable`; rows come back in the tracker row shape; the cache pays once."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

import pytest

import server.identity.app.namespace_classification as ncls
import server.identity.app.namespace_ontology as namespace_ontology
import server.tracker.domain.namespaces as qn
import server.tracker.store.source as src
import server.tracker.store.source.qa_intel as qi
from server.core import ttl_cache
from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.settings import settings
from server.tracker.domain.contract import REL_BACKPORT_OF, REL_FIXES, REL_REFERENCES
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.item_ids import legacy_id
from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.usefixtures("seed_relations")

ORG = "clickhouse"
PUB, PRIV = "tracker-clickhouse", "tracker-example-private"
REPO, PREPO = "ClickHouse/ClickHouse", "ClickHouse/example-private"


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    qi.reset_for_tests()
    src.reset_cache_for_tests()
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        tracker_sources_json(
            f'{{"{REPO}": "{PUB}", "{PREPO}": "{PRIV}"}}',
            restricted=PRIV,
            audience={"containers": [PREPO]},
            org=ORG,
        ),
    )
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 300)
    yield
    qi.reset_for_tests()
    src.reset_cache_for_tests()


class _Upstream:
    """Records every statement with its credential; answers canned rows."""

    def __init__(self, rows: list[dict[str, Any]] | None = None, delay: float = 0.0) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.rows = rows or []
        self.delay = delay

    async def __call__(self, sql, params=None, *, credential="qa", **kw):
        self.calls.append((" ".join(sql.split()), dict(params or {}), credential))
        if self.delay:
            await asyncio.sleep(self.delay)
        return list(self.rows)


def _issue_upstream() -> dict[str, Any]:
    return {
        "kind": "issue",
        "source_id": f"{REPO}#100",
        "url": "u/100",
        "title": "Keeper crash",
        "author": "u",
        "labels": ["bug"],
        "assignees": [],
        "primary_component": "Keeper",
        "severity_level": "major",
        "is_private": 0,
        "created_at": datetime(2026, 9, 1),
        "updated_at": datetime(2026, 9, 2),
        "closed_at": datetime(1970, 1, 1),
        "state_reason": "",
        "affected_versions": ["26.4"],
        "is_flaky_test": 0,
        "is_crash_ci": 1,
        "is_performance": 0,
        "triage_bisect_outcome": "CONVERGED",
        "triage_reproduces_on": ["26.4"],
        "triage_clean_on": ["master"],
        "triage_introduced_commit": "abcdef1234567890",
        "triage_component": "Keeper",
        "triage_confidence": "HIGH",
    }


def test_namespace_config_inverts_the_allowlist() -> None:
    cfg = qn.org_namespaces(ORG)
    assert cfg[PUB].repos == (REPO,) and not cfg[PUB].restricted and cfg[PUB].credential == "qa"
    assert cfg[PRIV].restricted and cfg[PRIV].credential == "qa"
    assert qn.tracker_namespace(ORG, "nope") is None and qn.tracker_namespace("other", PUB) is None


@pytest.mark.asyncio
async def test_standard_namespace_reads_public_with_is_private_zero(monkeypatch) -> None:
    up = _Upstream([_issue_upstream()])
    monkeypatch.setattr(qi, "query_rows", up)
    rows = await src.TrackerSource(ORG, PUB).items_by_number(ORG, PUB, [100, 0, 7])
    assert list(rows) == [100]
    row = rows[100]
    assert row["is_pr"] == 0 and row["state"] == "open" and row["closed_at"] is None
    assert row["bisect_outcome"] == "CONVERGED" and row["reproduces_on"] == ["26.4"]
    assert row["is_crash_ci"] == 1 and row["repo"] == REPO
    # two key reads side by side (the issue and PR column lists differ in width,
    # so one UNION ALL is refused upstream)
    assert len(up.calls) == 2 and {c[0].split(" FROM ")[1].split(" ")[0] for c in up.calls} == {
        "qa_intelligence.github_issues",
        "qa_intelligence.github_prs",
    }
    for sql, params, cred in up.calls:
        assert cred == "qa" and sql.count("is_private = 0 AND") == 1
        assert "FINAL" in sql and params["refs"] == [f"{REPO}#7", f"{REPO}#100"]
    pr_sql = next(c[0] for c in up.calls if "github_prs" in c[0])
    assert "CAST([] AS Array(String)) AS labels" in pr_sql  # github_prs has no labels column


@pytest.mark.asyncio
async def test_restricted_namespace_needs_private_credential_and_restricted_row(
    monkeypatch,
) -> None:
    up = _Upstream([])
    monkeypatch.setattr(qi, "query_rows", up)

    async def _restricted(org, ns):
        return ns == PRIV

    monkeypatch.setattr(ncls, "is_restricted", _restricted)
    await src.TrackerSource(ORG, PRIV).items_by_number(ORG, PRIV, [5])
    assert len(up.calls) == 2
    for sql, params, cred in up.calls:
        # the private rows of its repositories, in the containers its audience declares
        assert cred == "qa" and "(is_private = 0 OR " in sql
        assert params["scope_repos"] == params["scope_containers"] == [PREPO]

    async def _standard(org, ns):
        return False

    monkeypatch.setattr(ncls, "is_restricted", _standard)
    src.reset_cache_for_tests()
    with pytest.raises(TrackerUnavailable, match="directory row is not"):
        await src.TrackerSource(ORG, PRIV).items_by_number(ORG, PRIV, [6])
    assert len(up.calls) == 2  # nothing was read

    monkeypatch.setattr(ncls, "is_restricted", _restricted)
    # one credential for every namespace: unset = unavailable everywhere
    monkeypatch.setattr(settings, "tracker_credentials_json", "")
    with pytest.raises(TrackerUnavailable, match="credential 'qa'"):
        await src.TrackerSource(ORG, PRIV).items_by_number(ORG, PRIV, [6])
    assert len(up.calls) == 2


@pytest.mark.asyncio
async def test_unknown_namespace_kill_switch_and_breaker_are_unavailable(monkeypatch) -> None:
    up = _Upstream([])
    monkeypatch.setattr(qi, "query_rows", up)
    with pytest.raises(TrackerUnavailable, match="not a configured tracker namespace"):
        await src.TrackerSource(ORG, "tracker-other").items_by_number(ORG, "tracker-other", [1])
    monkeypatch.setattr(settings, "tracker_live_serve", False)
    with pytest.raises(TrackerUnavailable, match="LOOM_TRACKER_LIVE_SERVE"):
        await src.TrackerSource(ORG, PUB).items_by_number(ORG, PUB, [1])
    monkeypatch.setattr(settings, "tracker_live_serve", True)

    async def _open(sql, params=None, *, credential="qa", **kw):
        raise qi.QaIntelUnavailable("qa_intel[public] breaker is OPEN")

    monkeypatch.setattr(qi, "query_rows", _open)
    with pytest.raises(TrackerUnavailable, match="OPEN"):
        await src.TrackerSource(ORG, PUB).items_by_number(ORG, PUB, [1])
    assert up.calls == []


@pytest.mark.asyncio
async def test_budget_exceeded_is_unavailable_but_not_a_breaker_failure(monkeypatch) -> None:
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 50)
    monkeypatch.setattr(qi, "query_rows", _Upstream([], delay=0.5))
    with pytest.raises(TrackerUnavailable, match="exceeded 50 ms"):
        await src.TrackerSource(ORG, PUB).items_by_number(ORG, PUB, [1])
    # both key reads of the item lookup time out — the caller's deadline, not
    # the upstream's outage: the breaker stays closed (under a
    # brief's fan-out three such timeouts would open it and refuse every point
    # read behind them)
    assert qi.circuit_status("qa") == {"state": "CLOSED", "consecutive_failures": 0}


@pytest.mark.asyncio
async def test_cache_pays_once_and_empty_results_expire_sooner(monkeypatch) -> None:
    up = _Upstream([_issue_upstream()])
    monkeypatch.setattr(qi, "query_rows", up)
    s = src.TrackerSource(ORG, PUB)
    await s.items_by_number(ORG, PUB, [100])
    await s.items_by_number(ORG, PUB, [100])
    assert len(up.calls) == 2  # one pass of two key reads, the second call served from cache
    up.rows = []
    await s.items_by_number(ORG, PUB, [101])
    assert len(up.calls) == 4
    # past an empty answer's TTL (at most 60 s) and inside a full one's (300 s)
    clock = ManualClock(t=time.monotonic() + 100)
    monkeypatch.setattr(ttl_cache, "time", clock)
    await s.items_by_number(ORG, PUB, [100])
    assert len(up.calls) == 4, "the full answer is still kept"
    await s.items_by_number(ORG, PUB, [101])
    assert len(up.calls) == 6, "the empty answer ran out and is read again"


@pytest.mark.asyncio
async def test_edges_resolve_both_directions_and_drop_unseen_ends(monkeypatch) -> None:
    calls: list[str] = []

    # our end's row id is the one its row holds; the edges are read under every form of it
    me = str(legacy_id("github_pr", f"{REPO}#200"))

    async def _q(sql, params=None, *, credential="qa", **kw):
        calls.append(" ".join(sql.split()))
        if "upstream_id" in sql:
            row = {"id": me, "source_id": f"{REPO}#200", "upstream_id": "", "family": "change"}
            return [{**row, "earlier": []}]
        if "{far:Array(UUID)}" in sql:
            return []  # no item moved
        if "FROM qa_intelligence.edges" in sql:
            private = str(legacy_id("github_pr_private", f"{REPO}#200"))
            assert me in params["ids"] and private in params["ids"]
            return [
                {
                    "relation": "fixes",
                    "from_type": "github_pr",
                    "to_type": "github_issue",
                    "from_id": me,
                    "to_id": "id-100",
                    "created_at": datetime(2026, 9, 3),
                },
                {
                    "relation": "caused_by",
                    "from_type": "github_issue",
                    "to_type": "github_pr",
                    "from_id": "id-300",
                    "to_id": me,
                    "created_at": datetime(2026, 9, 4),
                },
                {
                    "relation": "fixes",
                    "from_type": "github_pr",
                    "to_type": "github_issue",
                    "from_id": me,
                    "to_id": "id-private",
                    "created_at": datetime(2026, 9, 5),
                },
                {
                    "relation": "fixes",
                    "from_type": "github_pr",
                    "to_type": "github_issue",
                    "from_id": "someone-else",
                    "to_id": "id-100",
                    "created_at": datetime(2026, 9, 6),
                },
            ]
        return [
            {"id": "id-100", "end_id": "id-100", "source_id": f"{REPO}#100"},
            {"id": "id-300", "end_id": "id-300", "source_id": f"{REPO}#300"},
        ]

    monkeypatch.setattr(qi, "query_rows", _q)
    edges = await src.TrackerSource(ORG, PUB).edges_from(
        ORG, PUB, [f"{REPO}#200"], ["fixes", "caused_by"]
    )
    assert [(e["rel_type"], e["dst_ref"], e["direction"]) for e in edges] == [
        ("caused_by", f"{REPO}#300", "in"),
        ("fixes", f"{REPO}#100", "out"),
    ]
    assert edges[0]["src_kind"] == "github_pr" and edges[0]["dst_kind"] == "github_issue"
    # our rows with their earlier ids, their edges, the other ends by id, then the one end
    # unresolved as an earlier id of a moved item
    assert len(calls) == 4 and "rel_type IN {spellings:Array(String)}" in calls[1]
    # the limit counts links: rows of one (relation, from, to) are grouped before it
    assert "GROUP BY relation, from_id, to_id" in calls[1] and "LIMIT 2000" in calls[1]
    # our own rows are read by key under the scope before their edges
    assert "FROM qa_intelligence.github_issues FINAL WHERE is_private = 0" in calls[0]
    assert "source_id IN {refs:Array(String)}" in calls[0]
    # the other ends resolve in the tables their types name, with the privacy predicate,
    # under the row's id and its source_id form, which an edge end names it by
    assert (
        "is_private = 0 AND splitByChar('#', source_id)[1] IN {scope_repos:Array(String)} "
        "AND f IN {ids:Array(UUID)}"
    ) in calls[2]
    assert "ARRAY JOIN arrayDistinct([id, " in calls[2]
    # every other end here is typed github_issue: one table read, not five
    assert calls[2].count("UNION ALL") == 0 and "github_prs" not in calls[2]
    assert "item_aliases" in calls[0] and "item_aliases" in calls[3]


@pytest.mark.asyncio
async def test_other_ids_resolving_to_one_ref_answer_one_edge_the_newest(monkeypatch) -> None:
    me = str(legacy_id("github_pr", f"{REPO}#200"))

    def _fixes(to_id: str, day: int) -> dict[str, Any]:
        return {
            "relation": "fixes",
            "from_type": "github_pr",
            "to_type": "github_issue",
            "from_id": me,
            "to_id": to_id,
            "created_at": datetime(2026, 9, day),
        }

    async def _q(sql, params=None, *, credential="qa", **kw):
        if "upstream_id" in sql:
            return [{"id": me, "source_id": f"{REPO}#200", "upstream_id": "", "family": "change"}]
        if "FROM qa_intelligence.edges" in sql:
            # the newest is neither the first row nor the last
            return [_fixes("id-a", 3), _fixes("id-b", 7), _fixes("id-c", 5)]
        # one issue held under three ids, such as a public and a private one
        return [
            {"id": i, "end_id": i, "source_id": f"{REPO}#100"} for i in ("id-a", "id-b", "id-c")
        ]

    monkeypatch.setattr(qi, "query_rows", _q)
    edges = await src.TrackerSource(ORG, PUB).edges_from(ORG, PUB, [f"{REPO}#200"], [REL_FIXES])
    assert [(e["rel_type"], e["dst_ref"], e["direction"], e["observed_at"]) for e in edges] == [
        ("fixes", f"{REPO}#100", "out", datetime(2026, 9, 7))
    ]


@pytest.mark.asyncio
async def test_flaky_and_component_reads_scope_to_the_namespace_repos(monkeypatch) -> None:
    up = _Upstream([])
    monkeypatch.setattr(qi, "query_rows", up)
    s = src.TrackerSource(ORG, PUB)
    assert await s.flaky_issues_matching(ORG, PUB, "02345_Keeper-session", limit=99) == []
    sql, params, _ = up.calls[-1]
    # one index-served hasAnyTokens per token, every spelling (the upstream index is case-sensitive)
    assert (
        "hasAnyTokens(title, {t0:Array(String)}) AND hasAnyTokens(title, {t1:Array(String)})" in sql
    )
    assert params["t1"] == ["KEEPER", "Keeper", "keeper"] and params["t0"] == ["02345"]
    assert "hasAllTokens" not in sql and "lower(title)" not in sql
    assert params["scope_repos"] == [REPO] and params["limit"] == 50 and "is_flaky_test = 1" in sql
    assert await s.open_issues_by_component(ORG, PUB, "MergeTree") == []
    sql, params, _ = up.calls[-1]
    assert "closed_at <= toDateTime64(0, 3)" in sql and params["component"] == "MergeTree"
    risk = await s.component_risk_latest(ORG, PUB, ["MergeTree"])
    # each named component's latest snapshot in the window, the names bound before it; one
    # without a current row has what the read counted alone
    sql, params, _ = up.calls[-1]
    assert "AND component IN {comps:Array(String)} GROUP BY component" in sql
    assert risk == {"MergeTree": {"counted": {"latest_per": "component", "window_days": 7}}}
    assert params["comps"] == ["MergeTree"] and params["cur_window"] == 7
    rel = await s.release_items(ORG, PUB, "26.3")
    assert up.calls[-1][1] == {"v": "26.3", "repos": [REPO], "cur_window": 365}
    assert [r["item_kind"] for r in rel] == ["health"] and "snapshot_date" not in rel[0]


def test_pr_row_shape_matches_the_facts_contract() -> None:
    row = src.pr_row(
        {
            "source_id": f"{REPO}#200",
            "pr_number": 200,
            "state": "merged",
            "is_merged": 1,
            "has_test": None,
            "reviewers": ["a"],
            "closed_at": datetime(2026, 9, 9),
            "created_at": datetime(2026, 9, 1),
            "is_backport_pr": 1,
            "upstream_pr_number": 150,
        }
    )
    assert row["is_pr"] == 1 and row["has_test"] == -1 and row["is_merged"] == 1
    assert row["state"] == "merged" and row["upstream_pr_number"] == 150
    from server.tracker.app.facts import fact_of

    fact = fact_of(row, [])
    assert fact["kind"] == "pr" and "has_test" not in fact and fact["is_backport_pr"] is True


@pytest.mark.asyncio
async def test_bisect_candidates_scan_the_diff_once_per_row(monkeypatch) -> None:
    """Needles are searched in one pass (multiSearchAllPositions,
    multiMatchAllIndices), never one position()/match() per needle; an empty
    needle list is replaced by one that cannot occur, so the statement keeps
    its shape; directory widening adds the startsWith scope."""
    up = _Upstream([])
    monkeypatch.setattr(qi, "query_rows", up)
    s = src.TrackerSource(ORG, PUB)
    await s.merged_prs_touching(
        ORG,
        PUB,
        ["src/a.cpp"],
        ["26.4"],
        symbols=["loadDataParts"],
        patterns=["apply_patch_parts"],
        dirs=["src/Storages/MergeTree/"],
    )
    sql, params, _ = up.calls[-1]
    assert sql.count("multiSearchAllPositions(diff") == 2 and "multiMatchAllIndices(diff" in sql
    assert "position(diff" not in sql and "match(diff" not in sql
    assert params["added_res"] == [r"(?m)^\+[^\n]*apply_patch_parts"] and params["pats"] == [
        "apply_patch_parts"
    ]
    assert "arrayExists(d -> startsWith(f, d), {dirs:Array(String)})" in sql
    assert params["dirs"] == ["src/Storages/MergeTree/"]
    await s.merged_prs_touching(ORG, PUB, ["src/a.cpp"], ["26.4"])
    sql, params, _ = up.calls[-1]
    assert params["names"] == ["\x00loom-no-needle"] and params["pats"] == ["\x00loom-no-needle"]
    assert params["added_res"] == [] and "arrayExists" not in sql
    assert await s.issue_text(ORG, PUB, 0) == ""
    await s.issue_text(ORG, PUB, 100)
    sql, params, _ = up.calls[-1]
    assert "substring(body, 1, {chars:UInt32})" in sql and params["refs"] == [f"{REPO}#100"]


@pytest.mark.asyncio
async def test_graph_read_runs_under_the_scan_budget(monkeypatch) -> None:
    """`edges` is keyed (rel_type, from_id, to_id) but a read
    by our ids scans hundreds of thousands of rows; under the 300 ms
    point-read budget it would time out on every bisect call and drop the QA
    half of symbol_history, blame_range and the brief. Both statements of `edges_from` — the edges and the other ends —
    carry the scan budget, and a read slower than the point budget but
    inside the scan budget is served."""
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 100)
    monkeypatch.setattr(settings, "tracker_live_text_budget_ms", 900)
    me = str(legacy_id("github_pr", f"{REPO}#200"))
    seen: list[tuple[str, float | None]] = []

    async def _q(sql, params=None, *, credential="qa", max_execution_s=None, **kw):
        seen.append((" ".join(sql.split()), max_execution_s))
        await asyncio.sleep(0.15)  # past the point budget, inside the scan budget
        if "upstream_id" in sql:
            row = {"id": me, "source_id": f"{REPO}#200", "upstream_id": "", "family": "change"}
            return [{**row, "earlier": []}]
        if "{far:Array(UUID)}" in sql:
            return []  # no item moved
        if "FROM qa_intelligence.edges" in sql:
            return [
                {
                    "relation": "fixes",
                    "from_type": "github_pr",
                    "to_type": "github_issue",
                    "from_id": me,
                    "to_id": "id-100",
                    "created_at": datetime(2026, 9, 3),
                }
            ]
        return [{"id": "id-100", "end_id": "id-100", "source_id": f"{REPO}#100"}]

    monkeypatch.setattr(qi, "query_rows", _q)
    edges = await src.TrackerSource(ORG, PUB).edges_from(ORG, PUB, [f"{REPO}#200"], ["fixes"])
    assert [(e["rel_type"], e["dst_ref"]) for e in edges] == [("fixes", f"{REPO}#100")]
    assert len(seen) == 3 and all(budget == 0.9 for _, budget in seen)
    assert "item_aliases" in seen[0][0] and "FROM qa_intelligence.edges" in seen[1][0]
    assert "f IN {ids:Array(UUID)}" in seen[2][0]
    # the point reads keep the point budget: a number lookup is not a scan
    src.reset_cache_for_tests()
    seen.clear()
    with pytest.raises(TrackerUnavailable, match="exceeded 100 ms"):
        await src.TrackerSource(ORG, PUB).items_by_number(ORG, PUB, [200])
    assert seen and all(budget is None for _, budget in seen)
    # and the scan budget is a ceiling too
    src.reset_cache_for_tests()
    monkeypatch.setattr(settings, "tracker_live_text_budget_ms", 50)
    with pytest.raises(TrackerUnavailable, match="our_ids exceeded 50 ms"):
        await src.TrackerSource(ORG, PUB).edges_from(ORG, PUB, [f"{REPO}#200"], ["fixes"])


@pytest.mark.asyncio
async def test_duplicates_of_reads_the_graph_under_the_scan_budget(monkeypatch) -> None:
    """The `duplicates` statement reads the edge graph and the issues it names, a scan as
    in `edges_from`: it carries the scan budget, and a read slower than the point budget
    but inside the scan budget is served. Our item's row by its ref stays a point read."""
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 100)
    monkeypatch.setattr(settings, "tracker_live_text_budget_ms", 900)
    me = str(legacy_id("github_issue", f"{REPO}#1"))
    seen: list[tuple[str, float | None]] = []

    async def _q(sql, params=None, *, credential="qa", max_execution_s=None, **kw):
        if "WITH linked AS" not in sql:
            seen.append(("our_ids", max_execution_s))
            row = {"id": me, "source_id": f"{REPO}#1", "upstream_id": "", "family": "issue"}
            return [{**row, "earlier": []}]
        seen.append(("duplicates", max_execution_s))
        await asyncio.sleep(0.15)  # past the point budget, inside the scan budget
        return [{"rel_type": "duplicate_of", "direction": "in", "source_id": f"{REPO}#2"}]

    monkeypatch.setattr(qi, "query_rows", _q)
    (dup,) = await src.TrackerSource(ORG, PUB).duplicates_of(ORG, PUB, number=1)
    assert (dup["source_id"], dup["rel_type"], dup["direction"]) == (
        f"{REPO}#2",
        "duplicate_of",
        "in",
    )
    assert seen == [("our_ids", None), ("duplicates", 0.9)]


@pytest.mark.asyncio
async def test_prs_facts_reads_the_diff_under_the_scan_budget(monkeypatch) -> None:
    """`prs_facts` with names scans the diff column of every
    keyed row (hundreds of MB for a few dozen PRs); it carries the scan budget. Without
    names it is a point read and keeps the point budget."""
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 300)
    monkeypatch.setattr(settings, "tracker_live_text_budget_ms", 900)
    seen: list[tuple[str, float | None]] = []

    async def _q(sql, params=None, *, credential="qa", max_execution_s=None, **kw):
        seen.append((" ".join(sql.split()), max_execution_s))
        return [
            {
                "source_id": f"{REPO}#7",
                "pr_number": 7,
                "has_test": 1,
                "ci_result": "success",
                "minor_version": "26.9",
                "is_backport_pr": 0,
                "is_merged": 1,
                "closed_at": datetime(2026, 9, 1),
                "matched_symbols": ["loadDataParts"],
            }
        ]

    monkeypatch.setattr(qi, "query_rows", _q)
    facts = await src.TrackerSource(ORG, PUB).prs_facts(ORG, PUB, [7], names=["loadDataParts"])
    assert facts[7]["matched_symbols"] == ["loadDataParts"] and seen[-1][1] == 0.9
    assert "is_private = 0 AND" in seen[-1][0] and "position(diff, s)" in seen[-1][0]
    src.reset_cache_for_tests()
    await src.TrackerSource(ORG, PUB).prs_facts(ORG, PUB, [7])
    assert seen[-1][1] is None
    # the whole 120-PR window of symbol_history is settled in one read (cap 128)
    src.reset_cache_for_tests()
    await src.TrackerSource(ORG, PUB).prs_facts(ORG, PUB, list(range(1, 131)), names=["x"])
    assert len(seen[-1][0]) and seen[-1][0].count("{refs:Array(String)}") == 1


@pytest.mark.asyncio
async def test_an_unread_relation_registry_refuses_the_link_read_before_any_statement(
    monkeypatch,
) -> None:
    up = _Upstream([])
    monkeypatch.setattr(qi, "query_rows", up)

    async def _down(org, ns):
        raise RuntimeError("registry store down")

    monkeypatch.setattr(namespace_ontology, "load_relations", _down)
    with pytest.raises(TrackerUnavailable, match="relation registry unavailable: RuntimeError"):
        await src.TrackerSource(ORG, PUB).edges_from(ORG, PUB, [f"{REPO}#1"], [REL_FIXES])
    assert up.calls == []  # fails closed: never an unfiltered read


@pytest.mark.asyncio
async def test_a_relation_the_registry_does_not_spell_reads_nothing(monkeypatch) -> None:
    up = _Upstream([])
    monkeypatch.setattr(qi, "query_rows", up)

    async def _hidden(org, ns):
        # a stored entry this build cannot read hides the relation and its spellings
        return relations.index((), unreadable=("backport_of",))

    monkeypatch.setattr(namespace_ontology, "load_relations", _hidden)
    s = src.TrackerSource(ORG, PUB)
    assert await s.edges_from(ORG, PUB, [f"{REPO}#1"], [REL_BACKPORT_OF]) == []
    assert up.calls == []


@pytest.mark.asyncio
async def test_the_registry_is_read_once_per_source_and_its_spellings_key_the_cache(
    monkeypatch,
) -> None:
    up = _Upstream([])
    item = {
        "id": str(legacy_id("github_issue", f"{REPO}#1")),
        "source_id": f"{REPO}#1",
        "upstream_id": "",
        "family": "issue",
    }

    async def _q(sql, params=None, **kw):
        # our item's row by key, read once and then cached; the link reads are recorded
        return [item] if "upstream_id" in sql else await up(sql, params, **kw)

    monkeypatch.setattr(qi, "query_rows", _q)
    reads: list[str] = []
    registry = {"index": relations.index(())}

    async def _load(org, ns):
        reads.append(ns)
        return registry["index"]

    monkeypatch.setattr(namespace_ontology, "load_relations", _load)
    s = src.TrackerSource(ORG, PUB)
    await s.edges_from(ORG, PUB, [f"{REPO}#1"], [REL_REFERENCES])
    await s.duplicates_of(ORG, PUB, number=1)
    assert reads == [PUB] and len(up.calls) == 2
    assert up.calls[0][1]["spellings"] == ["references", "related_to"]
    assert up.calls[0][1]["names"] == ["references", "references"]
    # another request under the same registry is served from the cache
    await src.TrackerSource(ORG, PUB).edges_from(ORG, PUB, [f"{REPO}#1"], [REL_REFERENCES])
    assert len(up.calls) == 2
    # a registry that spells the relation otherwise reads again, under its own key
    registry["index"] = relations.index(
        [RelationDef("references", inverse="referenced_by", aliases=("related_to", "see_also"))]
    )
    await src.TrackerSource(ORG, PUB).edges_from(ORG, PUB, [f"{REPO}#1"], [REL_REFERENCES])
    assert len(up.calls) == 3
    assert up.calls[2][1]["spellings"] == ["references", "related_to", "see_also"]


@pytest.mark.asyncio
async def test_readers_gathered_on_one_source_share_its_registry_read(monkeypatch) -> None:
    monkeypatch.setattr(qi, "query_rows", _Upstream([]))
    reads: list[str] = []

    async def _load(org, ns):
        reads.append(ns)
        await asyncio.sleep(0.01)  # a cold registry: the second reader arrives mid-read
        return relations.index(())

    monkeypatch.setattr(namespace_ontology, "load_relations", _load)
    s = src.TrackerSource(ORG, PUB)
    await asyncio.gather(
        s.edges_from(ORG, PUB, [f"{REPO}#1"], [REL_FIXES]), s.duplicates_of(ORG, PUB, number=1)
    )
    assert reads == [PUB]
