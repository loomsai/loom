"""An incident's recorded root cause (the RCA columns) is
read with the head row and rendered first; escalations, which have no RCA
columns, are read without them. A record's links are read under every spelling
the namespace's relation registry maps, one per relation and other end, each
answered by its relation name."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

import server.identity.app.namespace_classification as ncls
import server.tracker.app.router as router
import server.tracker.store.source as src
import server.tracker.store.source.qa_intel as qi
from server.identity.domain import relations
from server.settings import settings
from server.tracker.domain.contract import SETTING_INPUT
from server.tracker.domain.errors import AudienceRequired, NotProvided
from server.tracker.domain.relation_names import RelationNames
from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json

pytestmark = pytest.mark.usefixtures("seed_relations")

ORG, PUB, PRIV = "clickhouse", "tracker-clickhouse", "tracker-example-private"
REPO, PREPO = "ClickHouse/ClickHouse", "ClickHouse/example-private"
INC = "acme/core-incidents#2124"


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
            audience={"containers": [PREPO, "acme/core-incidents", "acme/escalations"]},
            org=ORG,
        ),
    )
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    monkeypatch.setattr(
        settings,
        "tracker_restricted_repos_json",
        '{"escalation": "acme/escalations", "incident": "acme/core-incidents"}',
    )

    async def _restricted(org, ns):
        return ns == PRIV

    monkeypatch.setattr(ncls, "is_restricted", _restricted)
    yield
    qi.reset_for_tests()
    src.reset_cache_for_tests()


def _head(rca: bool) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "x",
        "source_id": INC,
        "url": "u",
        "title": "[CRASH] Reader cache",
        "severity_level": "critical",
        "primary_component": "Formats",
        "created_at": datetime(2026, 9, 10),
        "closed_at": datetime(1970, 1, 1),
        "excerpt": "trace",
    }
    if rca:
        row.update(
            {
                "rca_confidence": "high",
                "rca_caused_by_prs": [],
                "rca_fix_prs": [f"{PREPO}#4242"],
                "rca_backport_pending": ["26.8", "26.7"],
                "rca_affected_versions": ["26.6.1.2047"],
                "rca_same_root_cause": ["acme/core-incidents#2116"],
                "rca_duplicates_of": ["acme/core-incidents#2034"],
                "rca_notes": "Reader cache use-after-free.",
            }
        )
    return row


@pytest.mark.asyncio
async def test_incident_head_reads_the_rca_columns_and_the_context_carries_them(
    monkeypatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _q(sql, params=None, *, credential="qa", **kw):
        calls.append((" ".join(sql.split()), dict(params or {})))
        if "FROM qa_intelligence.core_incidents FINAL WHERE source_id" in sql:
            return [_head(rca=True)]
        return []

    monkeypatch.setattr(qi, "query_rows", _q)
    s = src.TrackerSource(ORG, PRIV)
    ctx = await s.incident_context(ORG, PRIV, number=2124)
    head_sql = next(q for q, _ in calls if "core_incidents FINAL WHERE source_id" in q)
    assert "rca_confidence, rca_caused_by_prs, rca_fix_prs, rca_backport_pending" in head_sql
    assert "substring(rca_notes, 1, 600) AS rca_notes" in head_sql
    assert ctx["rca"] == {
        "confidence": "high",
        "caused_by_prs": [],
        "fix_prs": [f"{PREPO}#4242"],
        "backport_pending": ["26.8", "26.7"],
        "affected_versions": ["26.6.1.2047"],
        "same_root_cause": ["acme/core-incidents#2116"],
        "duplicates_of": ["acme/core-incidents#2034"],
        "notes": "Reader cache use-after-free.",
    }
    assert ctx["doc"]["source_id"] == INC


@pytest.mark.asyncio
async def test_no_confidence_means_no_rca_and_escalations_read_no_rca_columns(monkeypatch) -> None:
    calls: list[str] = []

    async def _q(sql, params=None, *, credential="qa", **kw):
        calls.append(" ".join(sql.split()))
        if "core_incidents FINAL WHERE source_id" in sql:
            return [_head(rca=False)]
        if "support_cases FINAL WHERE source_id" in sql:
            return [{**_head(rca=False), "source_id": "acme/escalations#8676"}]
        return []

    monkeypatch.setattr(qi, "query_rows", _q)
    s = src.TrackerSource(ORG, PRIV)
    ctx = await s.incident_context(ORG, PRIV, number=2124)
    assert "rca" not in ctx and ctx["doc"]["source_id"] == INC
    ctx = await s.escalation_context(ORG, PRIV, number=8676)
    esc_sql = next(q for q in calls if "support_cases FINAL WHERE source_id" in q)
    assert "rca_" not in esc_sql and "rca" not in ctx


@pytest.mark.asyncio
async def test_a_number_names_the_record_in_the_configured_repository(monkeypatch) -> None:
    sids: list[str] = []

    async def _q(sql, params=None, *, credential="qa", **kw):
        if "FINAL WHERE source_id" in sql:
            sids.append(str((params or {}).get("sid")))
        return []

    monkeypatch.setattr(qi, "query_rows", _q)
    s = src.TrackerSource(ORG, PRIV)
    await s.escalation_context(ORG, PRIV, number=8676)
    await s.incident_context(ORG, PRIV, number=2124)
    assert sids == ["acme/escalations#8676", INC]

    monkeypatch.setattr(settings, "tracker_restricted_repos_json", "")
    sids.clear()
    # without an escalation repository no number names an escalation: the setting is named
    with pytest.raises(NotProvided) as unset:
        await s.escalation_context(ORG, PRIV, number=8676)
    assert unset.value.lacking == [SETTING_INPUT + "escalation"]
    # no incident repository, and no audience column to admit the lifecycle table by:
    # nothing the audience reaches, said as such rather than as no incident
    with pytest.raises(AudienceRequired) as refused:
        await s.incident_context(ORG, PRIV, number=2124)
    assert refused.value.lacking == ["audience:slack_incidents"]
    assert sids == []


@pytest.mark.asyncio
async def test_an_incident_not_found_beside_a_refused_lifecycle_is_not_provided(
    monkeypatch,
) -> None:
    """An audience of containers only reaches the incidents but not the lifecycle table:
    a found incident keeps the refused lifecycle as a named part, and a number it finds no
    incident for answers `not_provided`, never a served section of empty fields."""
    from server.tracker.domain import catalogue as cat

    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        tracker_sources_json(
            {PREPO: PRIV}, restricted=PRIV, audience={"containers": [PREPO]}, org=ORG
        ),
    )

    async def _q(sql, params=None, *, credential="qa", **kw):
        return [_head(rca=False)] if (params or {}).get("sid") == INC else []

    monkeypatch.setattr(qi, "query_rows", _q)
    s = src.TrackerSource(ORG, PRIV)
    ctx = await s.incident_context(ORG, PRIV, number=2124)
    assert ctx["doc"]["source_id"] == INC
    assert ctx["not_provided"] == {"lifecycle": ["audience:slack_incidents"]}
    step = cat.Step("incident_context", {"number": 2125}, "#2125 named as an incident")
    sec = await router._run_step(s, ORG, PRIV, step, True)
    assert (sec.status, sec.lacking) == ("not_provided", ["audience:slack_incidents"])


def test_renderer_puts_the_root_cause_before_the_graph() -> None:
    sec = router.Section(
        template="incident_context",
        title="Incident, its lifecycle and the PRs that fix it",
        access="restricted",
        params={},
        why="",
        status="served",
        rows={
            "doc": {
                "source_id": INC,
                "severity": "critical",
                "component": "Formats",
                "title": "[CRASH] Reader cache",
                "closed_at": None,
            },
            "rca": {
                "confidence": "high",
                "caused_by_prs": [],
                "fix_prs": [f"{PREPO}#4242"],
                "backport_pending": ["26.8", "26.7"],
                "affected_versions": ["26.6.1.2047"],
                "same_root_cause": ["acme/core-incidents#2116"],
                "duplicates_of": [],
                "notes": "Reader cache use-after-free.",
            },
            "links": [
                {
                    "rel_type": "fixes",
                    "direction": "in",
                    "kind": "github_pr",
                    "source_id": f"{PREPO}#4242",
                    "title": "Fix use-after-free",
                }
            ],
            "instances": [],
        },
    )
    ans = router.TrackerAnswer(
        intent="incident_context", anchors={}, namespace=PRIV, sections=[sec]
    )
    lines = router.render_lines(ans)
    assert lines[1] == (
        "- root cause (high): Reader cache use-after-free.; fixed by ClickHouse/example-private#4242;"
        " backport pending 26.8, 26.7; crashed on 26.6.1.2047;"
        " same root cause as acme/core-incidents#2116"
    )
    assert lines[2].startswith("- fixes in github_pr")
    # notes the source does not provide are not claimed empty; empty ones are
    del sec.rows["rca"]["notes"]
    assert router.render_lines(ans)[1].startswith("- root cause (high); fixed by ")
    sec.rows["rca"]["notes"] = ""
    assert router.render_lines(ans)[1].startswith("- root cause (high): no notes; fixed by ")


def test_renderer_of_a_lifecycle_alone_claims_no_incident() -> None:
    sec = router.Section(
        template="incident_context",
        title="Incident, its lifecycle and the PRs that fix it",
        access="restricted",
        params={},
        why="",
        status="served",
        rows={
            "lifecycle": {
                "incident_id": "INC-2124",
                "status": "resolved",
                "lifecycle_state": "closed",
                "urgency": "high",
                "mttr_seconds": 3600,
                "affected_orgs": ["Example Corp"],
            }
        },
    )
    ans = router.TrackerAnswer(
        intent="incident_context", anchors={}, namespace=PRIV, sections=[sec]
    )
    lines = router.render_lines(ans)
    assert lines[0] == "Incident, its lifecycle and the PRs that fix it:"
    assert lines[1].startswith("- lifecycle INC-2124: resolved / closed, urgency high, MTTR 60 min")


@pytest.mark.asyncio
async def test_a_source_with_only_the_incident_minimum_projects_every_column_it_lacks(
    monkeypatch,
) -> None:
    """A `core_incidents` view with only its minimum columns, on a source without the
    lifecycle or instance-mention tables: the head read projects each read column the view
    lacks at its default, and the context reads neither absent table."""
    from server.tracker.app import contract as ct
    from server.tracker.domain import contract as rc
    from server.tracker.domain.columns import COLUMNS_READ
    from tests.unit.test_tracker_contract_aliases import minimum
    from tests.unit.test_tracker_sources import _full_schema

    described = _full_schema(core_incidents=minimum("core_incidents"))
    del described["slack_incidents"]
    del described["rel_instance_mentions"]
    seen: list[str] = []

    async def _q(sql, params=None, *, credential="qa", **kw):
        if "system.columns" in sql:
            return [
                {"table": t, "name": c, "type": ty}
                for t, cols in described.items()
                for c, ty in cols.items()
            ]
        seen.append(" ".join(sql.split()))
        if "core_incidents" in sql and "{sid:String}" in sql:
            return [{**_head(rca=False), "rca_confidence": ""}]
        return []

    monkeypatch.setattr(ct, "_enforce", True)
    monkeypatch.setattr(qi, "query_rows", _q)
    ctx = await src.TrackerSource(ORG, PRIV).incident_context(ORG, PRIV, number=2124)
    head = next(q for q in seen if "core_incidents" in q and "{sid:String}" in q)
    lacking = {
        c: f
        for c, f in COLUMNS_READ["core_incidents"].items()
        if c not in rc.OPTIONAL["core_incidents"]
    }
    assert lacking and all(f"{rc.default_expr(f)} AS {c}" in head for c, f in lacking.items())
    assert not any("slack_incidents" in q or "rel_instance_mentions" in q for q in seen)
    assert ctx["doc"]["source_id"] == INC and "rca" not in ctx and "lifecycle" not in ctx


@pytest.mark.asyncio
async def test_beside_a_read_incident_an_undescribed_lifecycle_table_is_left_out(
    monkeypatch,
) -> None:
    """A credential refused the first optional table's DESCRIBE leaves the lifecycle
    table undescribed. Beside the incident its row is a part of the answer, left out
    unread where a refused read would fail the whole context. Without the incident the
    row is the whole answer, and it is read."""
    from server.tracker.domain.errors import TrackerUnavailable
    from tests.unit.test_tracker_sources import _full_schema, _hidden_catalogue

    def _rows(sql, params):
        if params.get("sid") == INC:
            return [{**_head(rca=False), "rca_confidence": ""}]
        return []

    seen = _hidden_catalogue(
        monkeypatch,
        _full_schema(),
        refused="checks",
        unreadable=frozenset({"slack_incidents"}),
        rows=_rows,
    )
    s = src.TrackerSource(ORG, PRIV)
    ctx = await s.incident_context(ORG, PRIV, number=2124)
    assert ctx["doc"]["source_id"] == INC and "lifecycle" not in ctx
    assert not any("slack_incidents" in q or "rel_instance_mentions" in q for q in seen)
    with pytest.raises(TrackerUnavailable):
        await s.incident_context(ORG, PRIV, number=2125)
    assert "FROM qa_intelligence.slack_incidents FINAL" in seen[-1]


@pytest.mark.asyncio
async def test_a_records_links_answer_relation_names_and_the_limit_counts_links(
    monkeypatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _q(sql, params=None, *, credential="qa", **kw):
        calls.append((" ".join(sql.split()), dict(params or {})))
        if "support_cases FINAL WHERE source_id" in sql:
            return [{**_head(rca=False), "source_id": "acme/escalations#8676"}]
        if "FROM qa_intelligence.edges" in sql:
            # the view wrote the alias `backports`: the read answers the name
            return [
                {
                    "relation": "backport_of",
                    "direction": "in",
                    "other_type": "github_pr",
                    "other_id": "id-4242",
                }
            ]
        if "IN {ids:Array(UUID)}" in sql:
            row = {"id": "id-4242", "source_id": f"{PREPO}#4242", "url": "u", "title": "Port"}
            return [{**row, "end_id": "id-4242"}]
        return []

    monkeypatch.setattr(qi, "query_rows", _q)
    s = src.TrackerSource(ORG, PRIV)
    ctx = await s.escalation_context(ORG, PRIV, number=8676)
    sql, params = next((q, p) for q, p in calls if "FROM qa_intelligence.edges" in q)
    seed = RelationNames.of(relations.index(()))
    assert params["spellings"] == seed.every() and "backports" in params["spellings"]
    assert params["names"] == seed.names(seed.every())
    assert "e.rel_type IN {spellings:Array(String)}" in sql
    assert "transform(e.rel_type, {spellings:Array(String)}, {names:Array(String)}, '')" in sql
    assert "GROUP BY relation, direction, other_type, other_id LIMIT {limit:UInt32}" in sql
    assert ctx["links"] == [
        {
            "rel_type": "backport_of",
            "direction": "in",
            "kind": "github_pr",
            "source_id": f"{PREPO}#4242",
            "title": "Port",
            "url": "u",
        }
    ]
    # another limit is another read, never the first one's links from the cache
    await s.escalation_context(ORG, PRIV, number=8676, limit=5)
    assert [p["limit"] for q, p in calls if "FROM qa_intelligence.edges" in q] == [60, 15]


_CAUSE = ("rca_confidence", "rca_caused_by_prs", "rca_fix_prs", "rca_notes")


def _without_cause_columns() -> dict[str, dict[str, str]]:
    from tests.unit.test_tracker_sources import _full_schema

    described = _full_schema()
    for col in _CAUSE:
        del described["core_incidents"][col]
    return described


def test_the_cause_columns_are_served_under_their_plain_names() -> None:
    from server.tracker.domain import catalogue as cat
    from server.tracker.domain import contract as rc

    described = _without_cause_columns()
    described["core_incidents"].update(
        root_cause_confidence="LowCardinality(String)",
        caused_by_prs="Array(String)",
        fix_prs="Array(String)",
        root_cause_notes="String",
    )
    rep = rc.diff("qa", "qa_intelligence", described)
    assert rep.ok and all(rep.has_column("core_incidents", c) for c in _CAUSE)
    assert rc.lacking_in(rep, cat.RCA_PART) == []
    sql = rep.rewrite(
        "SELECT rca_confidence FROM qa_intelligence.core_incidents FINAL", "qa_intelligence"
    )
    for plain, col in zip(
        ("root_cause_confidence", "caused_by_prs", "fix_prs", "root_cause_notes"),
        _CAUSE,
        strict=True,
    ):
        assert f"{plain} AS {col}" in sql


def test_a_per_source_rename_serves_the_cause_columns() -> None:
    from server.tracker.domain import catalogue as cat
    from server.tracker.domain import contract as rc

    described = _without_cause_columns()
    described["core_incidents"].update(
        cause_level="String", cause_prs="Array(String)", fixed_by="Array(String)"
    )
    renames = {
        "core_incidents": {
            "rca_confidence": "cause_level",
            "rca_caused_by_prs": "cause_prs",
            "rca_fix_prs": "fixed_by",
        }
    }
    rep = rc.diff("qa", "qa_intelligence", described, renames)
    assert rc.lacking_in(rep, cat.RCA_PART) == []
    assert not rep.has_column("core_incidents", "rca_notes")


@pytest.mark.asyncio
async def test_without_the_cause_columns_the_root_cause_part_is_not_provided(monkeypatch) -> None:
    """The head read selects no cause column and the context carries no root cause, empty
    or otherwise: the part is named with the columns it needs."""
    from server.tracker.domain import catalogue as cat
    from server.tracker.domain import contract as rc
    from server.tracker.store.source import contract_reports

    contract_reports.mark_for_tests(
        "qa", rc.diff("qa", "qa_intelligence", _without_cause_columns())
    )
    calls: list[str] = []

    async def _q(sql, params=None, *, credential="qa", **kw):
        calls.append(" ".join(sql.split()))
        return [_head(rca=False)] if (params or {}).get("sid") == INC else []

    monkeypatch.setattr(qi, "query_rows", _q)
    try:
        step = cat.Step("incident_context", {"number": 2124}, "#2124 named as an incident")
        sec = await router._run_step(src.TrackerSource(ORG, PRIV), ORG, PRIV, step, True)
    finally:
        contract_reports.reset_for_tests()
    assert sec.status == "served" and sec.parts_not_provided["rca"] == list(cat.RCA_PART)
    assert "rca" not in sec.rows and not any(k.startswith("rca_") for k in sec.rows["doc"])
    head = next(q for q in calls if "{sid:String}" in q)
    assert head.split(" FROM ")[0].count("rca_") == 0
    line = router.render_lines(router.TrackerAnswer(intent="", anchors={}, sections=[sec]))
    assert line[-1] == (
        "Incident, its lifecycle and the PRs that fix it: rca not provided, it needs "
        "core_incidents.rca_confidence, core_incidents.rca_caused_by_prs, "
        "core_incidents.rca_fix_prs (template incident_context)."
    )
