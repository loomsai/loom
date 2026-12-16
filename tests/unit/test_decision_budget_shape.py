"""memory.get and memory.get_by_id price a decision's trust read as the `decision` shape
(`audited_decision` on an audited read), noted in the request's own context: a shape
noted inside a task the handler gathers would be lost to the transport. A recorded
decision reads its review records alone, no edge; `include_reviews` is priced as
`decision_reviews`; a read whose `fields` want no trust field keeps the plain shape. The
decision's `use_guidance` is decided with the upstream state the same answer read."""

from __future__ import annotations

from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth import authz
from server.core import pg
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput
from server.memory.app import decision_trust, handlers, query
from server.memory.app.upstream import RowUpstream
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import pg_memory
from server.observability import audit
from server.observability.budget_shape import current_budget_shape, note_budget_shape

MID = "6b47c9b7-0000-0000-0000-0000000000d1"
HEAD = {
    "memory_id": MID,
    "org": "o",
    "namespace": "n",
    "agent": EXTRACTOR_AGENT,
    "user_id": "-",
    "session_id": "-",
    "memory_key": "beta-date",
    "memory_type": "decision",
    "value": '"We ship the beta on Friday."',
    "confidence": 1.0,
    "version": 3,
    "created_at": "2026-02-01 00:00:00",
    "status": "active",
    "pinned": False,
    "run_id": "-",
    "source_trace": "",
    "source_resource_id": "knowledge:n/zoom://m#Weekly",
    "tags": [],
    "entities": [],
    "evidence_count": 0,
    "recall_count": 0,
    "last_recalled_at": None,
}


class _CH:
    """Answers every statement empty: the reads beside the trust read find nothing."""

    async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any] | None:
        return None

    async def insert(self, *_: Any, **__: Any) -> None:
        return None


@pytest.fixture
def head(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The row both reads find, under the Postgres authority; change it to change what is
    read. Its edges are read by `edges_of_decisions`, which counts its calls."""
    row = dict(HEAD)
    calls: list[int] = []

    async def by_key(*_: Any, **__: Any) -> dict[str, Any]:
        return dict(row)

    async def holders(*_: Any, **__: Any) -> list[str]:
        return ["n"]

    async def allowed(*_: Any, **__: Any) -> bool:
        return True

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def edges(org: str, keys: list[Any]) -> dict[Any, Any]:
        calls.append(len(keys))
        return {k: [_edge(k)] for k in keys}

    async def no_facts(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "head_by_key", by_key)
    monkeypatch.setattr(pg_memory, "head_by_id", by_key)
    monkeypatch.setattr(memory_repo, "namespaces_of_id", holders)
    monkeypatch.setattr(authz, "row_reach", allowed)
    monkeypatch.setattr(audit, "emit", nothing)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_: None)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", edges)
    monkeypatch.setattr(decision_trust.discussion_reads, "item_facts", no_facts)
    row["_edge_calls"] = calls
    return row


def _edge(key: Any) -> LineageEdge:
    return LineageEdge(
        org="o",
        key=key,
        doc_namespace="n",
        source_uri="zoom://m",
        memory_id=MID,
        section="Weekly",
        doc_revision=1,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="p",
    )


async def _get(head: dict[str, Any], **fields: Any) -> tuple[str, Any]:
    note_budget_shape("")
    out = await handlers.handle_memory_get(
        MemoryGetInput(
            org="o",
            namespace="n",
            agent=head["agent"],
            user_id="-",
            memory_key="beta-date",
            **fields,
        )
    )
    return current_budget_shape(), out


async def _get_by_id(_head: dict[str, Any]) -> tuple[str, Any]:
    note_budget_shape("")
    out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org="o", memory_id=MID))
    return current_budget_shape(), out


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _get_by_id], ids=["get", "get_by_id"])
@pytest.mark.parametrize(
    ("sensitivity", "shape"), [("normal", "decision"), ("high", "audited_decision")]
)
async def test_a_mined_decision_read_is_priced_as_its_decision_shape(
    head: dict[str, Any], read: Any, sensitivity: str, shape: str
) -> None:
    head["sensitivity"] = sensitivity
    noted, out = await read(head)
    assert (noted, out.origin) == (shape, "meeting")
    assert head["_edge_calls"] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _get_by_id], ids=["get", "get_by_id"])
@pytest.mark.parametrize(
    ("sensitivity", "shape"), [("normal", "decision"), ("high", "audited_decision")]
)
async def test_a_recorded_decision_reads_its_reviews_and_no_edge(
    head: dict[str, Any], read: Any, sensitivity: str, shape: str
) -> None:
    head.update(agent="claude-code", sensitivity=sensitivity)
    noted, out = await read(head)
    assert (noted, out.origin, out.confirmation.state) == (shape, "recorded", "unconfirmed")
    assert head["_edge_calls"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("sensitivity", ["normal", "high"])
async def test_a_read_with_its_reviews_is_priced_as_decision_reviews(
    head: dict[str, Any], sensitivity: str
) -> None:
    head["sensitivity"] = sensitivity
    noted, out = await _get(head, include_reviews=True)
    assert (noted, out.reviews) == ("decision_reviews", [])


@pytest.mark.asyncio
async def test_a_get_whose_fields_want_no_trust_field_keeps_its_shape(
    head: dict[str, Any],
) -> None:
    noted, out = await _get(head, fields=["value"])
    assert noted == ""
    assert head["_edge_calls"] == []


def _upstream_changed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The read's upstream read answers `changed`; each call names its op."""
    ops: list[str] = []

    async def changed(*_: Any, op: str, **__: Any) -> RowUpstream:
        ops.append(op)
        return RowUpstream([], 0, "changed")

    monkeypatch.setattr(handlers, "upstream_changes", changed)
    return ops


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _get_by_id], ids=["get", "get_by_id"])
async def test_a_decision_whose_upstream_changed_is_guided_to_recheck_it(
    head: dict[str, Any], read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a single-row read decides its `use_guidance` without the upstream state
    its own `upstream_changes` read: the answer would list changes beside guidance that
    does not ask for the recheck its search hit asks for."""
    _upstream_changed(monkeypatch)
    _, out = await read(head)
    g = out.use_guidance
    assert g is not None and g.freshness.upstream == "changed"
    assert "upstream_recheck_needed" in g.reasons


@pytest.mark.asyncio
async def test_a_get_that_wants_only_the_guidance_reads_the_upstream_state(
    head: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _upstream_changed(monkeypatch)
    _, out = await _get(head, fields=["use_guidance"])
    assert ops == ["memory.get"]
    assert out.use_guidance is not None and "upstream_recheck_needed" in out.use_guidance.reasons
