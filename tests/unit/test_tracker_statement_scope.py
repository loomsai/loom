"""Every statement every tracker reader sends carries its table's scope: the item tables
bind the namespace's repositories, the restricted tables its audience, and no repository,
container or value is ever written into a statement. A restricted namespace with no
audience sends nothing at all."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

import pytest

from server.settings import settings
from server.tracker.domain import contract as rc
from server.tracker.domain.columns import INSTANCES
from server.tracker.domain.errors import AudienceRequired
from server.tracker.domain.item_ids import id_forms, legacy_id
from server.tracker.domain.scope import CONTAINER_TABLES
from server.tracker.store.source import TrackerSource, base, reset_cache_for_tests
from server.tracker.store.source import contract_reports as reports
from tests.unit._tracker_statements import (
    CALLS,
    INCIDENTS,
    ORG,
    READER_CALLS,
    REPO,
    SOURCE,
    T0,
    Captured,
    RecordingGate,
    capture,
    configure,
    no_rows,
    plausible_rows,
    readers,
)
from tests.unit.test_tracker_sources import _full_schema

PUB, PRIV, NONE, VALUES = "tracker-pub", "tracker-priv", "tracker-none", "tracker-values"
CONTAINER, VALUE = "zz-sentinel/c1", "zz-sentinel-v"
RESTRICTED = {PRIV, NONE, VALUES}
NAMESPACES: dict[str, dict[str, Any]] = {
    PUB: {"repos": [REPO]},
    PRIV: {
        "repos": [REPO],
        "restricted": True,
        "audience": {"containers": [CONTAINER, INCIDENTS], "values": [VALUE]},
    },
    NONE: {"repos": [REPO], "restricted": True},
    VALUES: {"repos": [REPO], "restricted": True, "audience": {"values": [VALUE]}},
}
ITEM_TABLE = re.compile(r"\.github_(?:issues|prs)\b")


@pytest.fixture(autouse=True)
def _source(monkeypatch: pytest.MonkeyPatch) -> Any:
    configure(monkeypatch, NAMESPACES)
    # a source whose restricted tables hold a real `audience` column
    reports.mark_for_tests(SOURCE, rc.diff(SOURCE, "loom", _full_schema()))
    yield
    reports.reset_for_tests()


async def _all(monkeypatch: pytest.MonkeyPatch, ns: str) -> list[tuple[str, Captured]]:
    """Every statement of every call, each answered with a row (what the rows lead to)
    and with none (what a reader reads instead)."""
    out: list[tuple[str, Captured]] = []
    for respond in (plausible_rows, no_rows):
        reset_cache_for_tests()
        for reader, call in CALLS:
            statements, _ = await capture(
                monkeypatch, ns, reader, restricted=RESTRICTED, respond=respond, call=call
            )
            out.extend((reader, s) for s in statements)
    return out


def _naming(sent: list[tuple[str, Captured]], tables: set[str]) -> list[tuple[str, Captured]]:
    return [
        (reader, s)
        for reader, s in sent
        if any(re.search(rf"\.{t}\b", s.sql) for t in sorted(tables))
    ]


def test_every_reader_has_a_call() -> None:
    assert set(READER_CALLS) == readers()


@pytest.mark.parametrize("ns", [PUB, PRIV])
async def test_every_item_statement_binds_the_repositories(monkeypatch, ns) -> None:
    sent = await _all(monkeypatch, ns)
    assert sum(bool(ITEM_TABLE.search(s.sql)) for _, s in sent) > 40
    for reader, s in sent:
        if ITEM_TABLE.search(s.sql):
            assert "{scope_repos:Array(String)}" in s.sql, reader
            assert s.params["scope_repos"] == [REPO], reader


@pytest.mark.parametrize(
    ("ns", "tables", "binds", "minimum"),
    [
        # containers and values, the tables holding the audience column
        (PRIV, set(CONTAINER_TABLES), ("scope_containers", "scope_values"), 16),
        (PRIV, {INSTANCES}, ("scope_values",), 8),
        # values only: every restricted table, the lifecycle one included, by value
        (VALUES, {*CONTAINER_TABLES, "slack_incidents", INSTANCES}, ("scope_values",), 28),
    ],
)
async def test_every_restricted_table_statement_binds_the_audience(
    monkeypatch, ns, tables, binds, minimum
) -> None:
    named = _naming(await _all(monkeypatch, ns), tables)
    assert len(named) >= minimum
    expected = {"scope_containers": sorted([CONTAINER, INCIDENTS]), "scope_values": [VALUE]}
    for reader, s in named:
        for name in binds:
            assert f"{{{name}:Array(String)}}" in s.sql, (reader, name)
            assert s.params[name] == expected[name], (reader, name)


async def test_the_incident_lifecycle_is_read_whole_through_the_incident_repository(
    monkeypatch,
) -> None:
    named = _naming(await _all(monkeypatch, PRIV), {"slack_incidents"})
    assert named
    for reader, s in named:
        assert "{scope_" not in s.sql.split("slack_incidents", 1)[1].split("FROM", 1)[0], reader


async def test_no_repository_container_or_value_is_written_into_a_statement(monkeypatch) -> None:
    sent = await _all(monkeypatch, PRIV)
    for reader, s in sent:
        for secret in (REPO, CONTAINER, VALUE):
            assert secret not in s.sql, (reader, secret)
    bound = [repr(s.params) for _, s in sent]
    for secret in (REPO, CONTAINER, VALUE):
        assert any(secret in b for b in bound), secret


@pytest.mark.parametrize(
    ("reader", "call"), CALLS, ids=[f"{name}-{i}" for i, (name, _) in enumerate(CALLS)]
)
async def test_a_restricted_namespace_without_an_audience_sends_nothing(
    monkeypatch, reader, call
) -> None:
    statements, error = await capture(monkeypatch, NONE, reader, restricted=RESTRICTED, call=call)
    assert statements == []
    assert isinstance(error, AudienceRequired) and error.lacking == ["audience"]
    assert "tracker.source" not in str(error) and "Edit audience" in str(error)


@pytest.mark.parametrize(
    "reader", ["duplicates_of", "edges_from", "fix_prs_of_issue", "fix_prs_of_issues"]
)
async def test_a_graph_read_reads_its_own_rows_under_the_scope(monkeypatch, reader) -> None:
    """A graph read reads the rows of the items it starts from by key under the scope, and
    binds only the ids those rows give: a ref with no row in reach has no edge read."""
    statements, _ = await capture(monkeypatch, PRIV, reader, restricted=RESTRICTED)
    ours, edges = statements[0], next(s for s in statements if ".edges" in s.sql)
    assert "source_id IN {refs:Array(String)}" in ours.sql and ".edges" not in ours.sql
    assert ours.params["refs"] == [f"{REPO}#7"]
    assert ours.params["scope_containers"] == sorted([CONTAINER, INCIDENTS])
    # every form of the one row the harness answers, and nothing derived from a ref alone
    (row,) = plausible_rows(ours.sql, ours.params)
    forms = id_forms("issue", row_id=UUID(row["id"]), upstream_key="", source_id=row["source_id"])
    assert edges.params["ids"] == sorted(str(f) for f in forms)
    assert "{refs:" not in edges.sql
    statements, _ = await capture(monkeypatch, PRIV, reader, restricted=RESTRICTED, respond=no_rows)
    assert [s for s in statements if ".edges" in s.sql] == []


async def test_an_edge_a_ref_out_of_scope_asserts_is_not_read_as_ours(monkeypatch) -> None:
    """A ref out of scope has no row in reach, so no form of it is ours. An edge from it to
    a ref in scope is the in-scope ref's edge in, so its far end is the ref out of scope,
    which resolves to nothing: no edge is answered."""
    outside = str(legacy_id("github_pr_private", "acme/billing#9"))
    inside = str(legacy_id("github_issue_private", f"{REPO}#9"))
    edge = {
        "rel_type": "fixes",
        "from_type": "github_pr_private",
        "to_type": "github_issue_private",
        "from_id": outside,
        "to_id": inside,
        "created_at": T0,
    }

    def respond(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if ".edges" in sql:
            return [edge]
        if "{refs:" in sql:
            # only the ref in scope has a row
            return [{"id": inside, "source_id": f"{REPO}#9", "upstream_id": "", "family": "issue"}]
        return []

    gate = RecordingGate(RESTRICTED, respond=respond)
    monkeypatch.setattr(base, "_gate", gate)
    source = TrackerSource(ORG, PRIV)
    refs = ["acme/billing#9", f"{REPO}#9"]
    assert await source.edges_from(ORG, PRIV, refs, ["fixes"]) == []
    sent = gate.statements
    (edges,) = [s for s in sent if ".edges" in s.sql]
    (resolve,) = [s for s in sent if ".edges" not in s.sql and "{ids:Array(UUID)}" in s.sql]
    (moved,) = [s for s in sent if "{far:Array(UUID)}" in s.sql]
    assert outside not in edges.params["ids"] and inside in edges.params["ids"]
    # neither by row id nor as an earlier form of a moved item
    assert resolve.params["ids"] == moved.params["far"] == [outside]


def _without_audience_column() -> None:
    """The source's report: its restricted tables hold no `audience` column."""
    described = _full_schema()
    for columns in described.values():
        columns.pop("audience", None)
    reports.mark_for_tests(SOURCE, rc.diff(SOURCE, "loom", described))


async def test_a_refusal_names_where_a_person_declares_the_audience_never_an_op(
    monkeypatch,
) -> None:
    # values only, and no audience column for them to match: no restricted table is reached
    _without_audience_column()
    refusals = []
    for reader, call in CALLS:
        _, error = await capture(monkeypatch, VALUES, reader, restricted=RESTRICTED, call=call)
        if isinstance(error, AudienceRequired):
            refusals.append((reader, str(error)))
    assert len(refusals) >= 9
    for reader, text in refusals:
        assert VALUES in text and "Edit audience" in text, reader
        assert "set_audience" not in text and "tracker.source" not in text, reader


async def test_a_restricted_leg_the_audience_does_not_reach_is_not_read(monkeypatch) -> None:
    # values only, and no audience column for them to match: no restricted table is reached
    _without_audience_column()
    gate = RecordingGate(RESTRICTED)
    monkeypatch.setattr(base, "_gate", gate)
    source = TrackerSource(ORG, VALUES)
    await source._resolve_ids(
        ["00000000-0000-0000-0000-000000000001"],
        {"core_incident", "support_case", "github_issue"},
        tag="resolve",
    )
    (s,) = gate.statements
    assert "github_issues" in s.sql and "core_incidents" not in s.sql
    assert "support_cases" not in s.sql
    # every leg refused: nothing is read
    gate.statements.clear()
    assert await source._resolve_ids(["x"], {"core_incident"}, tag="resolve") == []
    assert gate.statements == []


class _CheckingGate(RecordingGate):
    """The gate's contract check as on a fresh replica: no report is cached until the
    check describes the source."""

    async def ensure_contract(self, cfg: Any) -> None:
        if reports.cached(cfg.credential) is None:
            reports.mark_for_tests(cfg.credential, rc.diff(SOURCE, "loom", _full_schema()))


@pytest.mark.parametrize("reader", ["version_exposure", "similar_bugs"])
async def test_a_values_audience_is_served_before_the_contract_report_is_cached(
    monkeypatch, reader
) -> None:
    """A reader builds its clause before its first statement: admission runs first, so the
    clause reads the report the contract check caches, never a cold one."""
    reports.reset_for_tests()
    gate = _CheckingGate(RESTRICTED)
    monkeypatch.setattr(base, "_gate", gate)
    args, kwargs = READER_CALLS[reader]
    await getattr(TrackerSource(ORG, VALUES), reader)(ORG, VALUES, *args, **kwargs)
    assert gate.statements
    for s in gate.statements:
        assert "{scope_values:Array(String)}" in s.sql and s.params["scope_values"] == [VALUE]


async def test_a_changed_audience_is_read_again_and_an_unchanged_one_is_cached(
    monkeypatch,
) -> None:
    async def sent() -> int:
        statements, _ = await capture(
            monkeypatch, PRIV, "escalations_in_area", restricted=RESTRICTED
        )
        return len(statements)

    assert await sent() == 1
    assert await sent() == 0  # the same scope: served from the cache
    widened = {**NAMESPACES[PRIV], "audience": {"containers": [CONTAINER, "acme/cases"]}}
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        json.dumps(
            {
                "sources": json.loads(settings.tracker_sources_json)["sources"],
                "namespaces": {
                    **{
                        ns: {"org": ORG, "source": SOURCE, **spec}
                        for ns, spec in NAMESPACES.items()
                    },
                    PRIV: {"org": ORG, "source": SOURCE, **widened},
                },
            }
        ),
    )
    statements, _ = await capture(monkeypatch, PRIV, "escalations_in_area", restricted=RESTRICTED)
    assert len(statements) == 1
    assert statements[0].params["scope_containers"] == ["acme/cases", CONTAINER]
