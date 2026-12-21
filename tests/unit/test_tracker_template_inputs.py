"""Each `tracker.answer` template declares every input its statements read: a census of the
statements the readers send, run once on a source read through views and once on one read
through a mapping of its core columns only. A template whose deciding input the source
lacks answers `not_provided` naming exactly that input, and reads nothing."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

import server.tracker.app.router as router
from server.settings import settings
from server.tracker.domain import catalogue as cat
from server.tracker.domain import contract as rc
from server.tracker.domain.columns import COLUMNS_READ, INSTANCES
from server.tracker.domain.current import CURRENT
from server.tracker.domain.scope import settings_held
from server.tracker.store.source import TrackerSource, base, contract_reports
from tests.unit import _tracker_statements as h
from tests.unit.test_tracker_mapping import ACME_LIVE, _acme_mapping
from tests.unit.test_tracker_sources import _full_schema

PUB, PRIV = "tracker-pub", "tracker-priv"

# Step parameters that set every `needs_when` parameter of each template
PARAMS: dict[str, dict[str, Any]] = {
    "escalation_context": {"number": 7},
    "incident_context": {"number": 7},
    "customer_state": {"org_name": "Example Corp", "days": 365},
    "area_incidents": {
        "component": "Formats",
        "path_prefix": "src/",
        "term": "reader crash",
        "days": 90,
        "untested": True,
    },
    "area_escalations": {"component": "Formats", "term": "reader crash", "days": 90},
    "customers_in_area": {"component": "Formats", "term": "reader crash", "days": 365},
    "similar_bugs": {"text": "reader crash", "component": "Formats", "version": "26.1"},
    "area_open_issues": {"component": "Formats", "severities": ["critical"]},
    "component_risk": {"components": ["Formats"]},
    "release_blockers": {"version": "26.1"},
    "changelog": {"version": "26.1", "term": "crash"},
    "prs_touching": {"path_prefix": "src/", "days": 30},
    "person_activity": {"login": "octo", "days": 7},
    "test_gaps": {"days": 365},
    "flaky": {"test_name": "test_x"},
    "item": {"numbers": [7]},
    "slack_threads": {"term": "crash", "channel": "incident", "days": 90},
    "version_exposure": {"version": "26.1"},
    "version_limits": {"version": "26.1"},
    "duplicates": {"number": 7},
    "severity_board": {"components": ["Formats"], "days": 90},
}

_TABLE = re.compile(rf"\b{h.DATABASE}\.(\w+)")
_LITERALS = re.compile(r"\{[^{}]*\}|'[^']*'")


@pytest.fixture(autouse=True)
def _namespaces(monkeypatch: pytest.MonkeyPatch):
    h.configure(
        monkeypatch,
        {
            PUB: {"repos": [h.REPO], "restricted": False},
            # an audience that reaches every restricted table, so what decides an answer
            # here is the source and the setting alone
            PRIV: {
                "repos": [h.REPO],
                "restricted": True,
                "audience": {"containers": [h.INCIDENTS, h.ESCALATIONS], "values": ["acme"]},
            },
        },
    )
    contract_reports.reset_for_tests()
    yield
    contract_reports.reset_for_tests()


def _namespaces_of(t: cat.Template) -> list[str]:
    """A public template runs on both kinds of namespace, and reads more on a restricted one."""
    return [PRIV] if t.access == cat.RESTRICTED else [PUB, PRIV]


def _pairs(sql: str) -> set[str]:
    """Each `table.column` a statement reads: a column `COLUMNS_READ` lists for a table the
    statement names, written as a whole word outside its literals and parameters."""
    text = _LITERALS.sub(" ", sql)
    return {
        f"{table}.{col}"
        for table in set(_TABLE.findall(sql))
        for col in COLUMNS_READ.get(table, {})
        if re.search(rf"(?<!\w){re.escape(col)}(?!\w)", text)
    }


def _minimum(pair: str) -> bool:
    """A column every source of the table holds, or one that filters rows or binds ids and
    is no template's input: the `audience` column the scope clause reads, which decides
    which rows a namespace sees, the `upstream_id` an item read binds a row's ids by
    (`stable_ids`), and a current rule's tier column, without which every environment
    counts, so it never makes a template not provided."""
    table, _, col = pair.partition(".")
    rule = CURRENT.get(table)
    tier = rule.tier.column if rule and rule.tier else None
    return (
        col in ("audience", tier)
        or col in rc.REQUIRED.get(table, {})
        or col in rc.OPTIONAL.get(table, {})
        or col in rc.FEATURES["stable_ids"].get(table, {})
    )


def _deciding(t: cat.Template) -> set[str]:
    return t.inputs() - set(t.shows)


async def _run(
    monkeypatch: pytest.MonkeyPatch, name: str, ns: str
) -> tuple[list[h.Captured], router.Section]:
    gate = h.RecordingGate({PRIV})
    monkeypatch.setattr(base, "_gate", gate)
    h.src.reset_cache_for_tests()
    step = cat.Step(name, {**PARAMS[name], "limit": 10}, "")
    sec = await router._run_step(TrackerSource(h.ORG, ns), h.ORG, ns, step, ns == PRIV)
    return gate.statements, sec


def test_every_template_has_census_params() -> None:
    assert set(PARAMS) == set(cat.TEMPLATES)
    for name, t in cat.TEMPLATES.items():
        assert {param for param, _ in t.needs_when} <= set(PARAMS[name]), name


def test_an_input_two_set_parameters_add_is_needed_once() -> None:
    params = {"component": "Formats", "term": "reader crash"}
    assert cat.step_needs(cat.TEMPLATES["area_escalations"], params) == (
        "support_cases",
        "support_cases.created_at",
        "support_cases.primary_component",
        "support_cases.body",
    )


def test_no_shown_column_is_also_an_input_elsewhere() -> None:
    for t in cat.TEMPLATES.values():
        elsewhere = [
            *t.needs,
            *(n for group in t.needs_any for n in group),
            *(n for _, group in t.needs_when for n in group),
            *(n for _, group in t.parts for n in group),
        ]
        assert not set(t.shows) & set(elsewhere), t.name
        assert len(set(t.shows)) == len(t.shows), t.name


@pytest.mark.asyncio
async def test_views_census_every_column_read_is_declared_and_every_declared_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run with no report, where every part is read, and with one holding every column,
    where the tier filter of a current rule applies too: each column a statement reads is
    a minimum column or declared, and each declared column is read by some statement. The
    source holds an `audience` column, so the audience reaches the instance table too.
    The projection is left out so the statements name the contract's tables."""

    async def _audience_column(self: Any, table: str) -> bool:
        return True

    monkeypatch.setattr(base.SourceBase, "_audience_column", _audience_column)
    monkeypatch.setattr(rc.ContractReport, "rewrite", lambda self, sql, database: sql)
    full = rc.diff(h.SOURCE, h.DATABASE, _every_column())
    assert full.tier_applies(INSTANCES)
    for name, t in cat.TEMPLATES.items():
        read: set[str] = set()
        for report in (None, full):
            for ns in _namespaces_of(t):
                contract_reports.reset_for_tests()
                if report is not None:
                    contract_reports.mark_for_tests(h.SOURCE, report)
                statements, sec = await _run(monkeypatch, name, ns)
                assert sec.status in ("served", "empty"), (name, ns, sec.status, sec.lacking)
                for c in statements:
                    read |= _pairs(c.sql)
        undeclared = {p for p in read if not _minimum(p) and p not in t.inputs()}
        assert not undeclared, (name, sorted(undeclared))
        declared = {n for n in t.inputs() if "." in n and not n.startswith(rc.SETTING_INPUT)}
        assert declared <= read, (name, sorted(declared - read))


@pytest.mark.asyncio
async def test_mapping_census_reads_only_declared_columns_and_names_what_it_lacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source mapped on its core columns only: a template it cannot provide names only
    its declared inputs and reads nothing; one it serves reads only minimum or declared
    columns. The projection is left out so the statements name the contract's tables."""
    report = rc.diff_mapped(h.SOURCE, h.DATABASE, _acme_mapping(), ACME_LIVE)
    assert report.ok
    monkeypatch.setattr(rc.ContractReport, "rewrite", lambda self, sql, database: sql)
    for name, t in cat.TEMPLATES.items():
        for ns in _namespaces_of(t):
            contract_reports.mark_for_tests(h.SOURCE, report)
            statements, sec = await _run(monkeypatch, name, ns)
            if sec.status == "not_provided":
                assert sec.lacking and set(sec.lacking) <= t.inputs(), (name, sec.lacking)
                assert statements == [], name
                continue
            assert sec.status in ("served", "empty"), (name, ns, sec.status)
            read = {p for c in statements for p in _pairs(c.sql)}
            undeclared = {p for p in read if not _minimum(p) and p not in t.inputs()}
            assert not undeclared, (name, sorted(undeclared))
            for part, inputs in sec.parts_not_provided.items():
                assert set(inputs) <= set(dict(t.parts)[part]), (name, part)


_LIVE = {
    "String": "String",
    "UInt": "UInt8",
    "DateTime": "DateTime64(3)",
    "UUID": "UUID",
    "Array(String)": "Array(String)",
    "Array(Float)": "Array(Float32)",
}


def _every_column() -> rc.Described:
    """A source with every column the statements read."""
    described = _full_schema()
    for table in rc.REQUIRED:
        for col, family in COLUMNS_READ[table].items():
            described[table].setdefault(col, _LIVE[family])
    return described


def _without(need: str) -> rc.Described:
    """A source with every column the statements read, except `need` and every column an
    alias of it reads, which would serve it."""
    described = _every_column()
    table, _, col = need.partition(".")
    if not col:
        del described[table]
        return described
    del described[table][col]
    for alias in rc.ALIASES.get(table, {}).get(col, ()):
        for live in alias.needs:
            described[table].pop(live, None)
    return described


@pytest.mark.asyncio
async def test_each_deciding_input_lacking_answers_not_provided_naming_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A schema without one deciding input of a template: the section is `not_provided`
    with exactly that input, and the reader sends nothing. Without a table, or a minimum
    column of an optional one that no alias stands in for, the table is not provided: the
    template's inputs on it are named with it. A required column no alias serves is never
    lacking: the contract fails without it."""
    for name, t in cat.TEMPLATES.items():
        needs = cat.step_needs(t, PARAMS[name])
        ns = _namespaces_of(t)[-1]
        for need in needs:
            if need.startswith(rc.SETTING_INPUT):
                continue
            report = rc.diff(h.SOURCE, h.DATABASE, _without(need))
            table, _, col = need.partition(".")
            if not report.ok:  # a required column, held by every source that serves
                assert report.missing_columns == {table: [col]}, (name, need)
                continue
            contract_reports.mark_for_tests(h.SOURCE, report)
            statements, sec = await _run(monkeypatch, name, ns)
            # an optional table without a minimum column no alias stands in for is absent
            whole = not col or (
                col in rc.OPTIONAL.get(table, {}) and col not in rc.ALIASES.get(table, {})
            )
            expected = [n for n in needs if n == need or (whole and n.partition(".")[0] == table)]
            assert (sec.status, sec.lacking) == ("not_provided", expected), (name, need)
            assert len(set(sec.lacking)) == len(sec.lacking), (name, sec.lacking)
            assert statements == [], (name, need)


@pytest.mark.asyncio
async def test_an_unset_restricted_repository_answers_not_provided_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings, "tracker_restricted_repos_json", json.dumps({"incident": h.INCIDENTS})
    )
    statements, sec = await _run(monkeypatch, "escalation_context", PRIV)
    assert (sec.status, sec.lacking) == ("not_provided", [rc.SETTING_INPUT + "escalation"])
    assert statements == []


@pytest.mark.asyncio
async def test_a_template_with_alternatives_lacks_only_when_every_one_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The incident's table and its lifecycle table both absent: `not_provided` naming
    both, unread. One of them present: the section reads it and names the other part."""
    described = _full_schema()
    del described["core_incidents"], described["slack_incidents"]
    contract_reports.mark_for_tests(h.SOURCE, rc.diff(h.SOURCE, h.DATABASE, described))
    statements, sec = await _run(monkeypatch, "incident_context", PRIV)
    assert (sec.status, sec.lacking) == ("not_provided", ["core_incidents", "slack_incidents"])
    assert statements == []
    described = _full_schema()
    del described["slack_incidents"]
    contract_reports.mark_for_tests(h.SOURCE, rc.diff(h.SOURCE, h.DATABASE, described))
    statements, sec = await _run(monkeypatch, "incident_context", PRIV)
    assert sec.status == "served" and sec.parts_not_provided == {"lifecycle": ["slack_incidents"]}
    assert not any("slack_incidents" in c.sql for c in statements)
    assert "lifecycle" not in sec.rows


@pytest.mark.asyncio
async def test_a_template_of_parts_alone_with_no_part_held_is_not_provided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The customer's escalations table left unknown by the check, and its other two
    tables absent: the alternatives pass on the unknown table, but a part counts it as
    lacking, so no part is held. The section is `not_provided` naming every part's
    inputs and reads nothing, never a customer with only a name."""
    described = _full_schema()
    for table in ("support_cases", INSTANCES, "slack_incidents"):
        del described[table]
    report = rc.diff(h.SOURCE, h.DATABASE, described, undescribed=["support_cases"])
    contract_reports.mark_for_tests(h.SOURCE, report)
    statements, sec = await _run(monkeypatch, "customer_state", PRIV)
    parts = cat.TEMPLATES["customer_state"].parts
    assert (sec.status, sec.lacking) == ("not_provided", [n for _, group in parts for n in group])
    assert statements == []
    # readiness agrees with the answer
    row = _readiness_of("customer_state", report)
    assert (row["status"], row["not_provided"]) == ("not_provided", sec.lacking)


@pytest.mark.asyncio
async def test_a_customer_whose_parts_are_refused_or_lacking_is_not_provided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An audience of values alone, and a source whose cases carry no `audience` column:
    the escalations are refused. The instances and incidents parts lack a column each. No
    part is left to read, so the section is `not_provided` naming the refusal and both
    columns, and reads nothing, never a customer with only a name."""
    h.configure(
        monkeypatch,
        {PRIV: {"repos": [h.REPO], "restricted": True, "audience": {"values": ["acme"]}}},
    )
    described = _full_schema()
    del described["support_cases"]["audience"]
    del described[INSTANCES]["org_name"]
    del described["slack_incidents"]["affected_orgs"]
    contract_reports.mark_for_tests(h.SOURCE, rc.diff(h.SOURCE, h.DATABASE, described))
    statements, sec = await _run(monkeypatch, "customer_state", PRIV)
    assert (sec.status, sec.lacking) == (
        "not_provided",
        ["audience:support_cases", f"{INSTANCES}.org_name", "slack_incidents.affected_orgs"],
    )
    assert statements == []


def _readiness_of(name: str, report: rc.ContractReport) -> dict[str, Any]:
    rows = cat.readiness(report, settings_set=settings_held())
    return next(r for r in rows if r["template"] == name)


@pytest.mark.asyncio
async def test_a_lifecycle_alone_names_what_the_unread_incident_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the incident's table, or without the repository whose numbers name it, the
    lifecycle row is the whole answer: the root cause and the instances read with the
    incident are named, as readiness names them, and the incident is not read."""
    described = _full_schema()
    del described["core_incidents"]
    report = rc.diff(h.SOURCE, h.DATABASE, described)
    contract_reports.mark_for_tests(h.SOURCE, report)
    statements, sec = await _run(monkeypatch, "incident_context", PRIV)
    assert sec.status in ("served", "empty")
    assert sec.parts_not_provided == {
        "rca": ["core_incidents", *cat.RCA_PART],
        "instances": ["core_incidents"],
    }
    assert sec.parts_not_provided == _readiness_of("incident_context", report)["parts_not_provided"]
    assert [c.sql for c in statements if "slack_incidents" in c.sql]
    assert not any("core_incidents" in c.sql for c in statements)

    unset = [rc.SETTING_INPUT + "incident"]
    monkeypatch.setattr(
        settings, "tracker_restricted_repos_json", json.dumps({"escalation": h.ESCALATIONS})
    )
    report = rc.diff(h.SOURCE, h.DATABASE, _full_schema())
    contract_reports.mark_for_tests(h.SOURCE, report)
    statements, sec = await _run(monkeypatch, "incident_context", PRIV)
    assert sec.parts_not_provided == {"rca": unset, "instances": unset}
    assert sec.parts_not_provided == _readiness_of("incident_context", report)["parts_not_provided"]
    assert not any("core_incidents" in c.sql for c in statements)


@pytest.mark.asyncio
async def test_a_column_served_only_by_a_default_is_lacking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`triage_bisect_outcome` read through its empty-string alias holds no data: the
    board leaves the count out, renders it unknown and names the part."""
    described = _full_schema()
    del described["github_issues"]["triage_bisect_outcome"]
    report = rc.diff(h.SOURCE, h.DATABASE, described)
    assert report.ok and not report.has_column("github_issues", "triage_bisect_outcome")
    contract_reports.mark_for_tests(h.SOURCE, report)
    statements, sec = await _run(monkeypatch, "severity_board", PUB)
    assert sec.parts_not_provided == {"bisected": ["github_issues.triage_bisect_outcome"]}
    assert all("AS bisected" not in c.sql for c in statements)
    assert sec.rows and all(r["bisected"] is None for r in sec.rows)
    line = router.render_lines(router.TrackerAnswer(intent="", anchors={}, sections=[sec]))[-1]
    assert line == (
        "Open issues by component and severity: bisected not provided, it needs "
        "github_issues.triage_bisect_outcome (template severity_board)."
    )
