"""Each template's readiness on a source: `ready`, or `not_provided` naming the deciding
inputs the source lacks, with the parts it would leave out. `tracker.contract` reports it
for a named source only to a caller who can view one of that source's namespaces, and
answers anyone else as it answers an unknown name."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.auth import authz
from server.core.errors import ValidationError
from server.operations.base import Role
from server.settings import settings
from server.tracker.api.models import (
    DanglingEdges,
    TrackerContractInput,
    TrackerSourceCheckInput,
)
from server.tracker.app import contract as ct
from server.tracker.app import sources as tracker_sources
from server.tracker.domain import catalogue as cat
from server.tracker.domain import contract as rc
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.scope import settings_held
from server.tracker.store.source import contract_reports
from tests.unit import _tracker_statements as h
from tests.unit.test_tracker_sources import _full_schema

PUB, PRIV = "tracker-pub", "tracker-priv"
BOTH = frozenset({rc.SETTING_INPUT + "incident", rc.SETTING_INPUT + "escalation"})
RCA = [
    "core_incidents.rca_confidence",
    "core_incidents.rca_caused_by_prs",
    "core_incidents.rca_fix_prs",
]


@pytest.fixture(autouse=True)
def _source(monkeypatch: pytest.MonkeyPatch):
    h.configure(
        monkeypatch,
        {
            PUB: {"repos": [h.REPO], "restricted": False},
            PRIV: {"repos": [h.REPO], "restricted": True},
        },
    )
    monkeypatch.setattr(settings, "tracker_self_service_enabled", False, raising=False)
    contract_reports.reset_for_tests()
    yield
    contract_reports.reset_for_tests()


def _complete(**drop: list[str]) -> rc.Described:
    """Every column the statements read, less `drop` (table → columns, `[]` the table)."""
    described = _full_schema()
    for table in rc.REQUIRED:
        for col in COLUMNS_READ[table]:
            described[table].setdefault(col, "String")
    for table, cols in drop.items():
        if not cols:
            del described[table]
        for col in cols:
            del described[table][col]
    return described


def _by_template(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["template"]: r for r in rows}


def test_without_a_report_every_template_is_unchecked_and_lists_its_inputs() -> None:
    rows = cat.readiness(None, settings_set=BOTH)
    assert [r["template"] for r in rows] == list(cat.TEMPLATES)
    for r in rows:
        t = cat.TEMPLATES[r["template"]]
        assert r == {
            "template": t.name,
            "access": t.access,
            "status": "unchecked",
            "inputs": sorted(t.inputs()),
        }


def test_a_source_with_every_input_is_ready_for_every_template() -> None:
    report = rc.diff(h.SOURCE, h.DATABASE, _complete())
    for r in cat.readiness(report, settings_set=BOTH):
        assert r["status"] == "ready", r
        assert r["not_provided"] == [] and r["parts_not_provided"] == {}, r
        assert r["when_not_provided"] == {}, r


def test_a_partial_source_names_what_each_template_and_part_lacks() -> None:
    report = rc.diff(
        h.SOURCE,
        h.DATABASE,
        _complete(
            support_cases=[],
            slack_incidents=[],
            core_incidents=[c.partition(".")[2] for c in RCA],
            github_prs=["changelog_entry"],
        ),
    )
    rows = _by_template(
        cat.readiness(report, settings_set=frozenset({rc.SETTING_INPUT + "incident"}))
    )
    assert rows["escalation_context"]["status"] == "not_provided"
    assert rows["escalation_context"]["not_provided"] == [
        "support_cases",
        rc.SETTING_INPUT + "escalation",
    ]
    incident = rows["incident_context"]
    assert incident["status"] == "ready"
    assert incident["parts_not_provided"] == {"rca": RCA, "lifecycle": ["slack_incidents"]}
    customer = rows["customer_state"]
    assert customer["status"] == "ready" and set(customer["parts_not_provided"]) == {
        "escalations",
        "incidents",
    }
    assert rows["area_escalations"]["not_provided"] == [
        "support_cases",
        "support_cases.created_at",
    ]
    # a step parameter's inputs are reported apart: the template still serves without it
    assert rows["changelog"]["status"] == "ready"
    assert rows["changelog"]["when_not_provided"] == {"term": ["github_prs.changelog_entry"]}
    assert rows["person_activity"]["parts_not_provided"] == {
        "escalated": ["support_cases", "support_cases.author", "support_cases.created_at"]
    }


def _viewer_of(monkeypatch: pytest.MonkeyPatch, *viewable: str) -> list[str]:
    asked: list[str] = []

    async def _row_in_scope(org: str, namespace: str, role: Role = Role.VIEWER, **kw: Any):
        asked.append(namespace)
        assert org == h.ORG and role == Role.VIEWER
        return namespace in viewable

    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)
    return asked


@pytest.mark.asyncio
async def test_the_contract_without_a_source_lists_each_templates_inputs() -> None:
    out = await tracker_sources.handle_tracker_contract(TrackerContractInput(org=h.ORG))
    assert out.tables and [r.status for r in out.readiness] == ["unchecked"] * len(cat.TEMPLATES)
    assert out.readiness[0].inputs == sorted(cat.TEMPLATES[out.readiness[0].template].inputs())


@pytest.mark.asyncio
async def test_a_viewer_of_one_namespace_gets_the_sources_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _viewer_of(monkeypatch, PRIV)
    report = rc.diff(h.SOURCE, h.DATABASE, _complete(slack_incidents=[]))
    contract_reports.mark_for_tests(h.SOURCE, report)
    out = await tracker_sources.handle_tracker_contract(
        TrackerContractInput(org=h.ORG, source=h.SOURCE)
    )
    rows = _by_template([r.model_dump() for r in out.readiness])
    assert rows["incident_context"]["parts_not_provided"] == {"lifecycle": ["slack_incidents"]}
    assert rows["item"]["status"] == "ready"


@pytest.mark.asyncio
async def test_a_caller_who_views_none_of_its_namespaces_is_answered_as_for_an_unknown_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _viewer_of(monkeypatch)
    contract_reports.mark_for_tests(h.SOURCE, rc.diff(h.SOURCE, h.DATABASE, _complete()))
    answers = []
    for name in (h.SOURCE, "nowhere"):
        with pytest.raises(ValidationError) as refused:
            await tracker_sources.handle_tracker_contract(
                TrackerContractInput(org=h.ORG, source=name)
            )
        detail = refused.value.to_detail()
        answers.append((detail["code"], str(refused.value).replace(repr(name), "<name>")))
    assert answers[0] == answers[1] == ("NOT_A_SOURCE", "<name> is not a configured tracker source")
    assert sorted(asked) == [PRIV, PUB]


@pytest.mark.asyncio
async def test_a_caller_in_another_org_who_views_a_namespace_of_the_same_name_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source's namespaces belong to the org their entries name: another org's viewer
    of a namespace spelled the same gets the unknown name's answer, and no check reads the
    source."""
    other = "globex"
    asked: list[str] = []

    async def _row_in_scope(org: str, namespace: str, role: Role = Role.VIEWER, **kw: Any):
        asked.append(namespace)
        return org == other

    async def _check(name: str, database: str) -> rc.ContractReport:
        raise AssertionError("a caller in another org must not check the source")

    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)
    monkeypatch.setattr(ct, "check", _check)
    answers = []
    for name in (h.SOURCE, "nowhere"):
        with pytest.raises(ValidationError) as refused:
            await tracker_sources.handle_tracker_contract(
                TrackerContractInput(org=other, source=name)
            )
        detail = refused.value.to_detail()
        answers.append((detail["code"], str(refused.value).replace(repr(name), "<name>")))
    assert answers[0] == answers[1] == ("NOT_A_SOURCE", "<name> is not a configured tracker source")
    assert asked == []


@pytest.mark.asyncio
async def test_a_source_that_does_not_answer_is_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    _viewer_of(monkeypatch, PUB)

    async def _down(name: str, database: str) -> rc.ContractReport:
        raise TimeoutError

    monkeypatch.setattr(ct, "check", _down)
    out = await tracker_sources.handle_tracker_contract(
        TrackerContractInput(org=h.ORG, source=h.SOURCE)
    )
    assert {r.status for r in out.readiness} == {"unchecked"}


@pytest.mark.asyncio
async def test_the_source_check_reports_readiness(monkeypatch: pytest.MonkeyPatch) -> None:
    report = rc.diff(h.SOURCE, h.DATABASE, _complete(support_cases=[]))

    async def _check(name: str, database: str) -> rc.ContractReport:
        return report

    async def _no_sample(*args: Any, **kwargs: Any) -> DanglingEdges:
        return DanglingEdges()  # the dangling-edge sample reads the source itself

    monkeypatch.setattr(ct, "check", _check)
    monkeypatch.setattr(tracker_sources, "dangling_edges", _no_sample)
    out = await tracker_sources.handle_tracker_source_check(
        TrackerSourceCheckInput(org=h.ORG, name=h.SOURCE)
    )
    rows = _by_template([r.model_dump() for r in out.readiness])
    assert rows["area_escalations"]["status"] == "not_provided"
    assert rows["flaky"]["status"] == "ready"

    async def _down(name: str, database: str) -> rc.ContractReport:
        raise TimeoutError

    monkeypatch.setattr(ct, "check", _down)
    out = await tracker_sources.handle_tracker_source_check(
        TrackerSourceCheckInput(org=h.ORG, name=h.SOURCE)
    )
    assert not out.reachable and {r.status for r in out.readiness} == {"unchecked"}


@pytest.mark.asyncio
async def test_cold_callers_share_one_check_and_one_that_stops_waiting_leaves_it_to_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tracker.contract` and the card's contract view, both cold, wait on one check of
    the source. A caller past its budget answers unchecked, and the check it left
    running caches the report the next read finds."""
    _viewer_of(monkeypatch, PRIV)
    monkeypatch.setattr(ct, "_enforce", True)
    report = rc.diff(h.SOURCE, h.DATABASE, _complete())
    calls: list[str] = []
    release = asyncio.Event()

    async def _check(name: str, database: str) -> rc.ContractReport:
        calls.append(name)
        await release.wait()
        contract_reports.remember(name, report)
        return report

    monkeypatch.setattr(ct, "check", _check)
    answer = asyncio.ensure_future(
        tracker_sources.handle_tracker_contract(TrackerContractInput(org=h.ORG, source=h.SOURCE))
    )
    view = asyncio.ensure_future(
        tracker_sources._contract_view(h.SOURCE, h.SOURCE, h.DATABASE, True)
    )
    # both are waiting before the check answers: a second check would have started
    await asyncio.sleep(0.05)
    assert calls == [h.SOURCE] and not answer.done() and not view.done()
    release.set()
    out, card = await asyncio.gather(answer, view)
    assert calls == [h.SOURCE]
    assert {r.status for r in out.readiness} == {"ready"}
    assert card["readiness"]["ready"] == len(cat.TEMPLATES)

    contract_reports.reset_for_tests()
    calls.clear()
    release.clear()
    monkeypatch.setattr(settings, "tracker_contract_check_budget_s", 0.05)
    out = await tracker_sources.handle_tracker_contract(
        TrackerContractInput(org=h.ORG, source=h.SOURCE)
    )
    assert {r.status for r in out.readiness} == {"unchecked"}
    assert calls == [h.SOURCE] and contract_reports.cached(h.SOURCE) is None
    release.set()
    for _ in range(100):
        if contract_reports.cached(h.SOURCE) is not None:
            break
        await asyncio.sleep(0.01)
    assert contract_reports.cached(h.SOURCE) is report


# The keys the source card's contract view carried before readiness: a build that
# reads a view this one published still finds each of them
_VIEW_KEYS = {"ok", "summary", "checked_at", "optional_present", "features"}


@pytest.mark.asyncio
async def test_the_cards_contract_view_keeps_every_key_and_counts_the_templates() -> None:
    unchecked = await tracker_sources._contract_view(h.SOURCE, h.SOURCE, h.DATABASE, False)
    assert _VIEW_KEYS <= set(unchecked) and unchecked["readiness"] is None
    report = rc.diff(h.SOURCE, h.DATABASE, _complete(support_cases=[]))
    contract_reports.mark_for_tests(h.SOURCE, report)
    view = await tracker_sources._contract_view(h.SOURCE, h.SOURCE, h.DATABASE, True)
    assert _VIEW_KEYS <= set(view)
    rows = cat.readiness(report, settings_set=settings_held())
    lacking = [r for r in rows if r["status"] == "not_provided"]
    assert view["readiness"] == {
        "ready": len(rows) - len(lacking),
        "not_provided": [
            {"template": r["template"], "missing": r["not_provided"]} for r in lacking
        ],
    }
    assert {
        "template": "area_escalations",
        "missing": ["support_cases", "support_cases.created_at"],
    } in view["readiness"]["not_provided"]
    json.dumps(view)
