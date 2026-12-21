"""`loom tracker-contract-check --json`: stdout is the JSON document alone —
an unconfigured or unreachable source is reported on stderr and fails the
exit code — and the tracker client is closed on every path."""

from __future__ import annotations

import argparse
import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import tracker
from server.tracker.app import registry_sources


@pytest.fixture(autouse=True)
def _connected_on_no_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The command runs on no store, and its registry read finds no row."""

    async def refresh(**_kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(registry_sources, "refresh_db_sources", refresh)
    monkeypatch.setattr(tracker, "run_connected", lambda run, **_kw: asyncio.run(run(None)))


def test_json_stdout_parses_when_sources_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.tracker.app import contract
    from server.tracker.domain import sources
    from server.tracker.store.source import qa_intel

    closed: list[bool] = []

    async def _close() -> None:
        closed.append(True)

    async def _check(name: str, database: str) -> None:
        raise ConnectionError("refused")

    eps = {"down": SimpleNamespace(database="d1"), "nocred": SimpleNamespace(database="d2")}
    monkeypatch.setattr(sources, "endpoints", lambda: eps)
    monkeypatch.setattr(
        "server.tracker.domain.sources.credential_configured", lambda name: name == "down"
    )
    monkeypatch.setattr(qa_intel, "close", _close)
    monkeypatch.setattr(contract, "check", _check)

    args = argparse.Namespace(source="", namespace="", json=True)
    assert tracker._cmd_tracker_contract_check(args) == 1
    out, err = capsys.readouterr()
    assert json.loads(out) == {}
    assert "down (d1): UNAVAILABLE" in err and "nocred: not configured" in err
    assert closed == [True]


def test_the_check_names_the_tables_a_hidden_catalogue_refused_or_left_unknown() -> None:
    """A refused optional table and the undescribed ones each get a line, apart from the
    absent tables, which no line names."""
    from server.tracker.domain import contract as rc

    rep = rc.diff(
        "widgets",
        "loom_qa",
        {},
        refused=["checks"],
        undescribed=["component_risk_snapshot", "core_incidents"],
    )
    lines = tracker._render_contract_report(rep)
    assert "  optional refused to this credential: checks" in lines
    assert "  optional not described (unknown): component_risk_snapshot, core_incidents" in lines


def _source_with_two_private_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Source `src`, whose private namespace `tracker-w` declares an audience and
    `tracker-n` none; the source holds rows of `acme/widgets` only."""
    from server.tracker.app import contract
    from server.tracker.domain import contract as rc
    from server.tracker.domain import sources
    from server.tracker.domain.scope import Audience
    from server.tracker.domain.sources import NamespaceEntry
    from server.tracker.store.source import qa_intel, source_health
    from tests.unit.test_tracker_sources import _full_schema

    async def _close() -> None:
        return None

    async def _check(name: str, database: str) -> rc.ContractReport:
        return rc.diff(name, database, _full_schema())

    async def _present(credential, database, report, containers, *, max_execution_s):
        return {"acme/widgets"} & set(containers)

    async def _sample(credential, database, report, n, *, max_execution_s):
        return source_health.DanglingSample(sampled=10, by_reason={"issue": 2, "restricted": 1})

    entries = {
        "tracker-w": NamespaceEntry(
            org="acme",
            namespace="tracker-w",
            source="src",
            repos=("acme/widgets",),
            restricted=True,
            audience=Audience(containers=["acme/widgets", "acme/gone"], values=["widgets"]),
        ),
        "tracker-n": NamespaceEntry(
            org="acme",
            namespace="tracker-n",
            source="src",
            repos=("acme/billing",),
            restricted=True,
        ),
        "tracker-p": NamespaceEntry(
            org="acme",
            namespace="tracker-p",
            source="src",
            repos=("acme/widgets",),
            restricted=False,
        ),
    }
    endpoint = SimpleNamespace(database="db", org="acme")
    monkeypatch.setattr(sources, "endpoints", lambda: {"src": endpoint})
    monkeypatch.setattr(sources, "credential_configured", lambda name: True)
    monkeypatch.setattr(sources, "namespace_entries", lambda: entries)
    monkeypatch.setattr(sources, "namespace_entries_for", lambda org: entries)
    monkeypatch.setattr(qa_intel, "close", _close)
    monkeypatch.setattr(contract, "check", _check)
    monkeypatch.setattr(source_health, "containers_present", _present)
    monkeypatch.setattr(source_health, "dangling_edge_sample", _sample)


def test_each_private_namespace_gets_a_line_and_one_without_an_audience_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _source_with_two_private_namespaces(monkeypatch)
    args = argparse.Namespace(source="", namespace="", json=False)
    assert tracker._cmd_tracker_contract_check(args) == 1
    out = capsys.readouterr().out.splitlines()
    assert "  ids follow upstream_id" in out
    assert "  dangling edges: 3 of 10 sampled (issue 2, restricted 1)" in out
    # the operator holds the credential: the unmatched containers are named
    assert out[-3:] == [
        "  audience tracker-n: FAIL, declares no audience; it serves nothing",
        "  audience tracker-w: OK (containers 2, values 1)",
        "    unmatched: acme/gone",
    ]


def test_the_json_report_lists_the_audiences_beside_the_contract(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _source_with_two_private_namespaces(monkeypatch)
    args = argparse.Namespace(source="", namespace="", json=True)
    assert tracker._cmd_tracker_contract_check(args) == 1
    report = json.loads(capsys.readouterr().out)["src"]
    assert report["ok"] is True
    assert (report["id_basis"], report["id_note"]) == ("upstream_id", "")
    assert report["dangling_edges"] == {
        "sampled": 10,
        "dangling": 3,
        "by_reason": {"issue": 2, "restricted": 1},
        "note": "",
    }
    n, w = report["audiences"]
    assert (n["namespace"], n["declared"], n["ok"]) == ("tracker-n", False, False)
    assert (w["namespace"], w["ok"], w["unmatched_containers"]) == (
        "tracker-w",
        True,
        ["acme/gone"],
    )
    assert w["tables"]["support_cases"] == "containers+values"
    # one namespace: only its line
    args = argparse.Namespace(source="", namespace="tracker-w", org="acme", json=True)
    assert tracker._cmd_tracker_contract_check(args) == 0
    assert [a["namespace"] for a in json.loads(capsys.readouterr().out)["src"]["audiences"]] == [
        "tracker-w"
    ]


def _report_without_lifecycle_and_vectors() -> Any:
    from server.tracker.domain import contract as rc
    from server.tracker.domain import feature_sample as fs
    from tests.unit.test_tracker_sources import _full_schema

    described = _full_schema()
    del described["slack_incidents"], described["support_cases"]
    rep = rc.diff("widgets", "loom_qa", described)
    fs.advertise(
        rep,
        {
            "vector": {"github_issues": fs.ZERO, "github_prs": fs.EMPTY},
            "bisect": {"github_prs": fs.REAL},
            "merge_time": {"github_prs": fs.REAL},
        },
    )
    return rep


def test_the_check_names_templates_and_parts_not_provided_and_what_the_samples_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.tracker.domain.contract import SETTING_INPUT

    monkeypatch.setattr(
        "server.settings.settings.tracker_restricted_repos_json",
        json.dumps({"incident": "acme/incidents"}),
    )
    lines = tracker._render_contract_report(_report_without_lifecycle_and_vectors())
    templates = next(ln for ln in lines if ln.startswith("  templates: "))
    assert templates.endswith(" not provided") and " ready, " in templates
    assert (
        f"  not provided: escalation_context, it needs support_cases, {SETTING_INPUT}escalation"
        in lines
    )
    assert "  not provided: incident_context, it needs slack_incidents (part lifecycle)" in lines
    assert lines[-1].startswith("  features: vector=no (github_issues zero, github_prs empty), ")
    assert "bisect=yes," in lines[-1]


def test_a_template_not_provided_leaves_the_exit_code_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.tracker.app import contract
    from server.tracker.domain import sources
    from server.tracker.store.source import qa_intel

    async def _close() -> None:
        return None

    async def _check(name: str, database: str) -> Any:
        return _report_without_lifecycle_and_vectors()

    monkeypatch.setattr(sources, "endpoints", lambda: {"widgets": SimpleNamespace(database="d")})
    monkeypatch.setattr("server.tracker.domain.sources.credential_configured", lambda name: True)
    monkeypatch.setattr(qa_intel, "close", _close)
    monkeypatch.setattr(contract, "check", _check)
    args = argparse.Namespace(source="", namespace="", json=False)
    assert tracker._cmd_tracker_contract_check(args) == 0
    assert "  templates: " in capsys.readouterr().out
    args = argparse.Namespace(source="", namespace="", json=True)
    assert tracker._cmd_tracker_contract_check(args) == 0
    out = json.loads(capsys.readouterr().out)
    rows = {r["template"]: r for r in out["widgets"]["readiness"]}
    assert rows["area_escalations"]["status"] == "not_provided"
    assert out["widgets"]["feature_samples"]["vector"]["github_prs"] == "empty"


def test_dangling_edges_it_could_not_read_say_why() -> None:
    from server.tracker.api.models import DanglingEdges

    note = "ids follow source_id; moves need item_aliases"
    lines = tracker._render_ids("source_id", note, DanglingEdges(note="unchecked: TimeoutError"))
    assert lines == [f"  {note}", "  dangling edges: unchecked: TimeoutError"]
    lines = tracker._render_ids("upstream_id", "", DanglingEdges(sampled=4))
    assert lines == ["  ids follow upstream_id", "  dangling edges: 0 of 4 sampled"]
