"""decision.record's depends_on against a live ClickHouse: each key becomes a watched
`depends_on` edge out of the decision, the answer says which keys have no history or no
live row, an invalid key writes nothing, a failed edge write fails the call with its own
status after the decision is recorded, recording again names the notes it settled, and
memory.chain walks a dependency from the decision to what it rests on and back.

The SDK cases run against LOOM_BASE_URL; the in-process ones skip without LOOM_CH_HOST
(house rule).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("depends-on")
AGENT = "claude-code"
ASSUMPTION = "assumption/pg-row-locks"
FIELDS: dict[str, Any] = {
    "category": "design:ledger",
    "scenario": "how ledger writers order their locks",
    "reasoning": "row locks serialize writers on one balance",
    "outcome": "take the row lock before the balance update",
}


async def test_depends_on_writes_watched_edges_and_the_chain_walks_them(agent) -> None:
    await agent.memory.set(ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    out = await agent.decision.record(**FIELDS, depends_on=[ASSUMPTION, "assumption/typo"])
    key = out["memory_key"]
    assert out["depends_on_linked"] == [ASSUMPTION, "assumption/typo"]
    assert out["depends_on_unknown"] == ["assumption/typo"]
    assert out["watches_upstream"] is True and out["notes_settled"] == []
    # The key with no row is counted, never shown.
    up = await agent.client.memory.chain({"memory_key": key, "direction": "why"})
    assert [(n["memory_key"], n["hop"], n["direction"]) for n in up["nodes"]] == [
        (key, 0, "seed"),
        (ASSUMPTION, 1, "why"),
    ]
    assert [(e["from_key"], e["to_key"], e["relation"]) for e in up["edges"]] == [
        (key, ASSUMPTION, "depends_on")
    ]
    assert up["not_shown"] == 1
    down = await agent.client.memory.chain({"memory_key": ASSUMPTION, "direction": "impact"})
    assert [(n["memory_key"], n["hop"], n["direction"]) for n in down["nodes"]] == [
        (ASSUMPTION, 0, "seed"),
        (key, 1, "impact"),
    ]
    assert [(e["from_key"], e["to_key"]) for e in down["edges"]] == [(key, ASSUMPTION)]
    assert down["not_shown"] == 0


async def test_an_invalid_depends_on_key_writes_nothing(agent) -> None:
    from loom.errors import ValidationError

    with pytest.raises(ValidationError) as e:
        await agent.decision.record(**FIELDS, depends_on=[ASSUMPTION, "x" * 1025])
    assert e.value.detail["reason"] == "field_invalid"
    assert e.value.detail["field"] == "depends_on"
    found = await agent.decision.precedents(query=FIELDS["scenario"])
    assert found["precedents"] == []


@pytest.fixture
async def ns() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core.ch import get_client

    await get_client().connect()
    return f"depends-on-{uuid.uuid4().hex[:8]}"


async def _set(namespace: str, key: str, value: str) -> Any:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    return await handle_memory_set(
        MemorySetInput(org=ORG, namespace=namespace, agent=AGENT, memory_key=key, value=value)
    )


async def _record(namespace: str, **over: Any) -> Any:
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    return await handle_decision_record(
        DecisionRecordInput(org=ORG, namespace=namespace, agent=AGENT, **{**FIELDS, **over})
    )


async def _changes(namespace: str, key: str) -> list[str]:
    """The kinds of the upstream changes memory.get lists for the decision, read with a
    slice no cold first read outruns."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import upstream

    ref = upstream.RowRef(namespace, AGENT, "-", "-", key)
    found = await upstream.notes_for_rows(
        ORG, [ref], scope=WHOLE_NAMESPACE, slice_s=5.0, with_others=True, op="memory.get"
    )
    notes = found.get(ref)
    assert notes is None or notes.state != "unknown"
    entries, _ = upstream.change_entries(notes, namespace) if notes else ([], 0)
    return [e.change for e in entries]


async def _revised(namespace: str) -> str:
    """A decision resting on the assumption, and the assumption revised after it."""
    await _set(namespace, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    out = await _record(namespace, depends_on=[ASSUMPTION])
    await asyncio.sleep(1.1)
    await _set(namespace, ASSUMPTION, "Billing moved to Postgres advisory locks.")
    assert await _changes(namespace, out.memory_key) == ["revised"]
    return out.memory_key


async def test_recording_again_with_depends_on_settles_the_note(ns: str) -> None:
    key = await _revised(ns)
    out = await _record(ns, depends_on=[ASSUMPTION])
    assert [(n.upstream_key, n.change) for n in out.notes_settled] == [(ASSUMPTION, "revised")]
    assert await _changes(ns, key) == []


async def test_new_decision_text_settles_and_the_same_text_does_not(ns: str) -> None:
    key = await _revised(ns)
    same = await _record(ns)
    assert same.notes_settled == [] and await _changes(ns, key) == ["revised"]
    restated = await _record(ns, outcome="take an advisory lock before the balance update")
    assert [n.change for n in restated.notes_settled] == ["revised"]
    assert await _changes(ns, key) == []


async def test_a_depends_on_key_with_no_live_row_names_its_replacement(ns: str) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await _set(ns, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=ns, agent=AGENT, memory_key=ASSUMPTION)
    )
    out = await _record(ns, depends_on=[ASSUMPTION])
    assert [(n.key, n.successor_key) for n in out.upstream_not_live] == [(ASSUMPTION, None)]
    assert out.depends_on_unknown == []


async def test_a_depends_on_key_replaced_at_another_key_names_its_successor(ns: str) -> None:
    import server.memory.store as memory_repo

    successor = "assumption/pg-advisory-locks"
    up = await _set(ns, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    new = await _set(ns, successor, "Billing uses advisory locks.")
    replaced = {"agent": AGENT, "user_id": "-", "session_id": "-", "memory_key": ASSUMPTION}
    await memory_repo.supersede_duplicates(
        ORG,
        [{**replaced, "memory_id": str(up.memory_id), "superseded_by": str(new.memory_id)}],
        namespace=ns,
        strong=True,
    )
    out = await _record(ns, depends_on=[ASSUMPTION])
    assert [(n.key, n.successor_key) for n in out.upstream_not_live] == [(ASSUMPTION, successor)]
    assert out.depends_on_unknown == []


@pytest.mark.parametrize(
    ("error", "status"),
    [("unavailable", 503), ("bug", 500)],
)
async def test_a_failed_edge_fails_the_call_after_the_decision_is_recorded(
    ns: str, monkeypatch: pytest.MonkeyPatch, error: str, status: int
) -> None:
    from server.core.ch import get_client
    from server.core.errors import BackendUnavailableError, DependsOnNotLinkedError
    from server.memory.app import ops
    from server.memory.store import operator_edges

    real = ops.link_edge

    async def failing(row: dict[str, Any]) -> None:
        if row["relation"] == "depends_on":
            raise BackendUnavailableError("no answer") if error == "unavailable" else KeyError()
        await real(row)

    monkeypatch.setattr(ops, "link_edge", failing)
    with pytest.raises(DependsOnNotLinkedError) as e:
        await _record(ns, depends_on=[ASSUMPTION], caused_by=["incident/ledger-deadlock"])
    assert e.value.status_code == status
    assert e.value.extra["depends_on_failed"] == [ASSUMPTION]
    key = e.value.extra["memory_key"]
    # the decision and its causal edge are written (the record: `superseded_prior` below);
    # the dependency is not
    assert await operator_edges.watched_edge_rows(ORG, ns, key) == []
    caused = await get_client().query_all(
        """
        SELECT from_key FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND to_key = {key:String}
          AND relation = 'caused' AND tombstoned_at IS NULL
        """,
        params={"org": ORG, "ns": ns, "key": key},
    )
    assert [r["from_key"] for r in caused] == ["incident/ledger-deadlock"]
    monkeypatch.setattr(ops, "link_edge", real)
    again = await _record(ns, depends_on=[ASSUMPTION])
    assert again.memory_key == key and again.superseded_prior
    assert again.depends_on_linked == [ASSUMPTION]
