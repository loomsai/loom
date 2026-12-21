"""ops.incidents' `source_contract` incidents: a source whose newest clocks row says its
deletion clock is past twice its bound, or whose newest probe row flags its card, read
with the failing sources, for a caller who reads the org whole, in the collections it
reaches, of active sources only."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import sharing
from server.knowledge.app import catalog
from server.knowledge.domain.sources import KnowledgeSource
from server.observability import degradations
from server.settings import settings
from tests.unit.ch_fake import server_error

# The incidents harness: its autouse fixture resets the caches, readiness and the org's
# limits around each test.
from tests.unit.test_ops_incidents import _FAILING, _ch, _clean, _incidents, _token  # noqa: F401

LAG = {
    "namespace": "team",
    "source_id": "id-decks",
    "source_name": "decks",
    "reason": "deletion_lag",
    "detail": "259200",
    "computed_at": datetime.now(UTC) - timedelta(minutes=5),
}


@pytest.fixture
def active(monkeypatch: pytest.MonkeyPatch) -> list[KnowledgeSource]:
    """The registry's active sources, which the read keeps the incidents to, every
    namespace of them active."""
    found = [
        KnowledgeSource(
            org="acme", namespace="team", name="decks", kind="gdrive", source_id="id-decks"
        )
    ]
    monkeypatch.setattr(catalog.source_store, "coverage_sources_in", AsyncMock(return_value=found))
    monkeypatch.setattr(catalog.source_store, "inactive_namespaces", AsyncMock(return_value=set()))
    return found


@pytest.mark.asyncio
async def test_a_deletion_lag_is_one_source_contract_incident(monkeypatch, active) -> None:
    ch = _ch(monkeypatch, contract=[LAG])

    out = await _incidents()

    [incident] = out.incidents
    assert (incident.kind, incident.subject, incident.severity) == (
        "source_contract",
        "team/decks",
        "warn",
    )
    assert incident.detail.startswith("deletion_lag: ") and "259200 s" in incident.detail
    assert out.status == "degraded"
    [read] = ch.statements("loom.knowledge_source_stats")
    assert read.params["org"] == "acme" and "'deletion_incident_at'" in read.sql
    assert "namespace = home_namespace" in read.sql  # never a mirror's row
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_a_failing_card_probe_is_one_incident_with_the_probes_line(
    monkeypatch, active
) -> None:
    """Fails when a failing probe raises no incident, or its detail is the row's body
    rather than a line that names what failed."""
    body = (
        '{"examples_sha256":"d","examples":[{"example":0,"outcome":"no_hit","reason":""},'
        '{"example":1,"outcome":"ok","reason":""}],"missing_fields":["severity"],"failing":true}'
    )
    probe = {**LAG, "reason": "card_probe_failing", "detail": body}
    ch = _ch(monkeypatch, contract=[LAG, probe])

    out = await _incidents()

    assert [i.detail for i in out.incidents] == [
        "deletion_lag: no complete listing within twice its 259200 s deletion bound",
        "card_probe_failing: 1 of 2 examples found nothing; fields missing: severity",
    ]
    [read] = ch.statements("loom.knowledge_source_stats")
    assert "'card_probe_failing'" in read.sql and "JSONExtractBool(body, 'failing')" in read.sql


@pytest.mark.asyncio
async def test_a_member_reads_no_contract_incident(monkeypatch, active) -> None:
    ch = _ch(monkeypatch, contract=[LAG])

    out = await _incidents(auth=_token())

    assert out.incidents == [] and out.sources.read == "not_permitted"
    assert ch.statements("loom.knowledge_source_stats") == []


@pytest.mark.asyncio
async def test_the_read_runs_the_callers_collection_scope(monkeypatch, active) -> None:
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=["col-board"]))
    ch = _ch(monkeypatch, contract=[])

    await _incidents()

    # The two state reads: the failing sources and the sources waiting for a notice.
    states = ch.statements("loom.code_index_state")
    [read] = ch.statements("loom.knowledge_source_stats")
    assert len(states) == 2
    for statement in [read, *states]:
        assert statement.params["col_readable"] == ["col-board"]
        assert "startsWith(namespace, {col_prefix:String})" in statement.sql


@pytest.mark.asyncio
async def test_a_removed_source_raises_none(monkeypatch, active) -> None:
    active.clear()
    _ch(monkeypatch, contract=[LAG])

    out = await _incidents()

    assert out.incidents == [] and out.status == "ok"


@pytest.mark.asyncio
async def test_a_source_of_a_deactivated_namespace_raises_none(monkeypatch, active) -> None:
    """No pass refreshes the sources of a deactivated namespace, whose last clocks row
    stays until the table's TTL: its rows are left out, and the sources are read without
    their secrets."""
    active.append(
        KnowledgeSource(
            org="acme", namespace="ops", name="runbooks", kind="gdrive", source_id="id-runbooks"
        )
    )
    inactive = AsyncMock(return_value={("acme", "team")})
    monkeypatch.setattr(catalog.source_store, "inactive_namespaces", inactive)
    runbooks = {**LAG, "namespace": "ops", "source_id": "id-runbooks", "source_name": "runbooks"}
    _ch(monkeypatch, contract=[LAG, runbooks])

    out = await _incidents()

    assert [i.subject for i in out.incidents] == ["ops/runbooks"]
    inactive.assert_awaited_once_with([("acme", "ops"), ("acme", "team")])
    catalog.source_store.coverage_sources_in.assert_awaited_once_with(
        "acme", ["ops", "team"], limit=catalog.catalog_store.STATS_SOURCES_READ_MAX
    )


@pytest.mark.asyncio
async def test_a_failed_read_leaves_the_kind_out_and_the_rest_answers(monkeypatch, active) -> None:
    def _down(sql: str, params: Any) -> Any:
        raise server_error("Connection refused", code=210)

    _ch(monkeypatch, contract=_down)

    out = await _incidents()

    assert out.incidents == [] and out.sources.read == "read"
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "ops.incidents: source_contract_unread"
    ]


@pytest.mark.asyncio
async def test_a_contract_read_that_never_runs_is_named_unread(monkeypatch, active) -> None:
    """The caller's collection reach, or whether it reads the org whole, cannot be read:
    the contract read does not run, and the answer names it unread beside the sources, so
    `status` reading `ok` never passes off unread incidents as none."""
    monkeypatch.setattr(sharing, "readable", AsyncMock(side_effect=RuntimeError("tree unread")))
    ch = _ch(monkeypatch, contract=[LAG])

    out = await _incidents()

    assert out.incidents == [] and out.sources.read == "unread"
    assert ch.statements("loom.knowledge_source_stats") == []
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "ops.incidents: sources_unread",
        "ops.incidents: source_contract_unread",
    ]

    degradations.begin()
    hidden = AsyncMock(return_value=(["*"], False))  # the restricted set is unread
    monkeypatch.setattr("server.auth.context.restricted_hidden", hidden)
    out = await _incidents()

    assert out.incidents == [] and (out.requests, out.sources.read) == ("unread", "unread")
    assert ch.statements("loom.knowledge_source_stats") == []
    assert degradations.current() == [
        "ops.incidents: requests_unread (ClassificationUnavailable)",
        "ops.incidents: sources_unread (ClassificationUnavailable)",
        "ops.incidents: source_contract_unread (ClassificationUnavailable)",
    ]


@pytest.mark.asyncio
async def test_a_cached_failed_read_is_named_on_every_answer_that_serves_it(
    monkeypatch, active
) -> None:
    """The contract read is cached as long as the sources' read: a poll served from the
    cache after the contract read failed says so too, never a complete answer."""

    def _down(sql: str, params: Any) -> Any:
        raise server_error("Connection refused", code=210)

    ch = _ch(monkeypatch, contract=_down)

    for _ in range(2):
        degradations.begin()
        out = await _incidents()
        assert out.incidents == [] and out.sources.read == "read"
        assert [n.split(" (")[0] for n in degradations.current()] == [
            "ops.incidents: source_contract_unread"
        ]
    assert len(ch.statements("loom.knowledge_source_stats")) == 1  # the second poll's cached


@pytest.mark.asyncio
async def test_a_contract_read_past_its_bound_leaves_the_failing_sources_answered(
    monkeypatch, active
) -> None:
    """The contract read runs beside the failing sources' read under its own bound: one
    slower than it leaves only the contract unread."""

    async def slow(*_: Any, **__: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(5)
        return [LAG]

    monkeypatch.setattr(catalog, "contract_incidents", slow)
    monkeypatch.setattr(settings, "readiness_check_timeout_s", 0.05)
    _ch(monkeypatch, sources=_FAILING)

    out = await _incidents()

    assert out.incidents == [] and (out.sources.read, out.sources.failing) == ("read", 7)
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "ops.incidents: source_contract_unread"
    ]


@pytest.mark.asyncio
async def test_removed_sources_fill_no_place_of_an_active_one(monkeypatch, active) -> None:
    """The read takes every source's newest row, and the removed ones are left out before
    the answer is cut to its sample."""
    from server.insights.app import incidents

    gone = [
        {**LAG, "source_id": f"id-gone-{i}", "source_name": f"gone-{i}"}
        for i in range(incidents.MAX_SOURCE_SAMPLE + 2)
    ]
    ch = _ch(monkeypatch, contract=[*gone, LAG])

    out = await _incidents()

    assert [i.subject for i in out.incidents] == ["team/decks"]
    [read] = ch.statements("loom.knowledge_source_stats")
    assert read.params["n"] > incidents.MAX_SOURCE_SAMPLE + 3


def test_the_contract_reasons_each_have_their_detail() -> None:
    from server.insights.app import incidents
    from server.knowledge.store.catalog import CONTRACT_REASONS

    assert set(incidents._CONTRACT_DETAIL) == set(CONTRACT_REASONS)
