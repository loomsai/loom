"""memory.link on a watched edge against a live ClickHouse: the keep_call a note carries
re-affirms the stored edge, or moves it to the row that replaced its upstream, and the
answer names the notes the write settled; a re-affirm that has nothing to re-write, or an
edge that raises no note, refuses with what to send instead; a new watched edge says when
its upstream has no live row or no history.

Handlers run in-process and skip without LOOM_CH_HOST (house rule); the `loom_op` case
runs against LOOM_BASE_URL.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("link-settle")
AGENT = "claude-code"
DECISION = "decisions/ledger-locking"
ASSUMPTION = "assumption/pg-row-locks"
SUCCESSOR = "assumption/pg-advisory-locks"


@pytest.fixture
async def ns() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core.ch import get_client

    await get_client().connect()
    return f"link-settle-{uuid.uuid4().hex[:8]}"


async def _set(namespace: str, key: str, value: str, agent: str = AGENT, **more: Any) -> Any:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    return await handle_memory_set(
        MemorySetInput(
            org=ORG, namespace=namespace, agent=agent, memory_key=key, value=value, **more
        )
    )


async def _link(where: str, **fields: Any) -> Any:
    """memory.link in namespace `where`; `fields` may carry a keep_call's arguments, its
    namespace among them."""
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app.ops import handle_memory_link

    base = {"namespace": where, "from_key": DECISION, "to_key": ASSUMPTION}
    return await handle_memory_link(
        MemoryLinkInput(org=ORG, **{**base, "relation": "depends_on", **fields})
    )


async def _changes(namespace: str, key: str = DECISION) -> list[dict[str, Any]]:
    """The upstream changes memory.get lists for the writer's row at `key`, read with a
    slice no cold first read outruns (memory.get's own answers unknown past it)."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import upstream

    ref = upstream.RowRef(namespace, AGENT, "-", "-", key)
    found = await upstream.notes_for_rows(
        ORG, [ref], scope=WHOLE_NAMESPACE, slice_s=5.0, with_others=True, op="memory.get"
    )
    notes = found.get(ref)
    assert notes is None or notes.state != "unknown"
    entries, _ = upstream.change_entries(notes, namespace) if notes else ([], 0)
    return [e.model_dump(mode="json") for e in entries]


async def _edges(namespace: str) -> dict[str, dict[str, Any]]:
    """The newest row of each watched edge out of the decision, by its to_key."""
    from server.memory.store import operator_edges

    rows = await operator_edges.watched_edge_rows(ORG, namespace, DECISION)
    return {str(r["to_key"]): r for r in rows}


async def _rested(namespace: str) -> Any:
    """The assumption, the decision resting on it through an edge with an explanation, and
    the second that edge was written passed."""
    up = await _set(namespace, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await _set(namespace, DECISION, "Ledger writers take a row lock first.")
    out = await _link(namespace, explanation="the lock order rests on row locks", confidence=0.7)
    assert out.watches_upstream and out.notes_settled == []
    await asyncio.sleep(1.1)
    return up


async def _supersede(namespace: str, up: Any, key: str = SUCCESSOR, agent: str = AGENT) -> Any:
    """`agent`'s row `up` at the assumption's key replaced by a new row at `key`."""
    import server.memory.store as memory_repo

    successor = await _set(namespace, key, "Billing uses advisory locks.")
    await memory_repo.supersede_duplicates(
        ORG,
        [
            {
                "memory_id": str(up.memory_id),
                "agent": agent,
                "user_id": "-",
                "session_id": "-",
                "memory_key": ASSUMPTION,
                "superseded_by": str(successor.memory_id),
            }
        ],
        namespace=namespace,
        strong=True,
    )
    return successor


async def test_the_keep_call_reaffirms_the_stored_edge_and_names_what_it_settled(
    ns: str,
) -> None:
    await _rested(ns)
    before = (await _edges(ns))[ASSUMPTION]
    await _set(ns, ASSUMPTION, "Billing moved to Postgres advisory locks for ledger writes.")
    (change,) = await _changes(ns)
    call = change["keep_call"]
    assert call == {
        "op": "memory.link",
        "arguments": {
            "namespace": ns,
            "from_key": DECISION,
            "to_key": ASSUMPTION,
            "relation": "depends_on",
            "reaffirm": True,
            "successor_key": None,
        },
    }
    out = await _link(ns, **call["arguments"])
    assert out.watches_upstream and out.confidence == 0.7 and out.repointed_to is None
    (settled,) = out.notes_settled
    assert (settled.upstream_key, settled.relation, settled.change) == (
        ASSUMPTION,
        "depends_on",
        "revised",
    )
    assert [(r.agent, r.user_id, r.session_id) for r in settled.rows] == [(AGENT, "-", "-")]
    after = (await _edges(ns))[ASSUMPTION]
    # the edge keeps who declared it and why; only its write time moves
    for column in ("author", "explanation", "evidence", "confidence", "run_id"):
        assert after[column] == before[column], column
    assert after["created_at"] > before["created_at"] and after["tombstoned_at"] is None
    assert await _changes(ns) == []
    again = await _link(ns, reaffirm=True)
    assert again.notes_settled == []


async def test_a_reaffirm_settles_its_own_edge_on_every_row_at_the_key(ns: str) -> None:
    other = "assumption/ledger-isolation"
    await _set(ns, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await _set(ns, other, "Ledger writes run at read committed.")
    claim = "Ledger writers take a row lock first."
    await _set(ns, DECISION, claim)
    await _set(ns, DECISION, claim, agent="reviewer")
    await _set(ns, DECISION, claim, user_id="u-2")
    await _link(ns, explanation="the lock order rests on row locks")
    await _link(ns, to_key=other)
    await asyncio.sleep(1.1)
    await _set(ns, ASSUMPTION, "Billing moved to advisory locks.")
    await _set(ns, other, "Ledger writes run serializable.")
    # a label or explanation sent with a re-affirm is not written
    out = await _link(ns, reaffirm=True, explanation="another reason", label="x")
    (settled,) = out.notes_settled
    assert settled.upstream_key == ASSUMPTION
    assert sorted((r.agent, r.user_id) for r in settled.rows) == [
        (AGENT, "-"),
        (AGENT, "u-2"),
        ("reviewer", "-"),
    ]
    stored = (await _edges(ns))[ASSUMPTION]
    assert (stored["explanation"], stored["label"]) == ("the lock order rests on row locks", "")
    assert [c["key"] for c in await _changes(ns)] == [other]


async def test_a_tombstone_of_a_flagged_edge_names_its_note(ns: str) -> None:
    await _rested(ns)
    await _set(ns, ASSUMPTION, "Billing moved to advisory locks.")
    out = await _link(ns, tombstone=True)
    assert not out.watches_upstream
    assert [n.change for n in out.notes_settled] == ["revised"]
    assert await _changes(ns) == []


async def test_a_plain_relink_names_what_it_settled(ns: str) -> None:
    await _rested(ns)
    await _set(ns, ASSUMPTION, "Billing moved to advisory locks.")
    out = await _link(ns)
    assert [n.change for n in out.notes_settled] == ["revised"]
    assert await _changes(ns) == []


async def test_a_repoint_moves_the_edge_and_removes_the_old_one(ns: str) -> None:
    up = await _rested(ns)
    await _supersede(ns, up)
    (change,) = await _changes(ns)
    args = change["keep_call"]["arguments"]
    assert (args["to_key"], args["successor_key"]) == (ASSUMPTION, SUCCESSOR)
    out = await _link(ns, **args)
    assert out.repointed_to == SUCCESSOR and out.kept_old_edge is None
    assert [n.change for n in out.notes_settled] == ["superseded"]
    edges = await _edges(ns)
    assert edges[ASSUMPTION]["tombstoned_at"] is not None
    assert edges[SUCCESSOR]["tombstoned_at"] is None
    assert edges[SUCCESSOR]["explanation"] == "the lock order rests on row locks"
    assert await _changes(ns) == []
    # the same call again, its answer lost: the same answer, nothing written
    retry = await _link(ns, **args)
    assert retry.repointed_to == SUCCESSOR and retry.notes_settled == []
    assert await _edges(ns) == edges
    # the decision now rests on the successor: its next revision flags it
    await asyncio.sleep(1.1)
    await _set(ns, SUCCESSOR, "Billing moved to serializable transactions.")
    assert [(c["key"], c["change"]) for c in await _changes(ns)] == [(SUCCESSOR, "revised")]


async def test_a_repoint_onto_an_edge_the_row_has_only_removes_the_old_one(ns: str) -> None:
    up = await _rested(ns)
    await _supersede(ns, up)
    await _link(ns, to_key=SUCCESSOR, explanation="the lock order rests on advisory locks")
    before = (await _edges(ns))[SUCCESSOR]
    out = await _link(ns, reaffirm=True, successor_key=SUCCESSOR)
    assert out.repointed_to == SUCCESSOR and out.kept_old_edge is None
    edges = await _edges(ns)
    assert edges[ASSUMPTION]["tombstoned_at"] is not None
    # the edge to the successor is not written again over the one the row has
    assert edges[SUCCESSOR] == before


async def test_a_repoint_keeps_the_old_edge_while_a_live_row_remains(ns: str) -> None:
    up = await _rested(ns)
    await _set(ns, ASSUMPTION, "Billing uses Postgres row locks too.", agent="reviewer")
    await _supersede(ns, up)
    out = await _link(ns, reaffirm=True, successor_key=SUCCESSOR)
    assert out.repointed_to == SUCCESSOR
    assert out.kept_old_edge is not None and out.kept_old_edge.reason == "live_rows_remain"
    edges = await _edges(ns)
    assert edges[ASSUMPTION]["tombstoned_at"] is None
    assert edges[SUCCESSOR]["tombstoned_at"] is None


async def test_two_successors_keep_the_old_edge_until_the_last_repoint(ns: str) -> None:
    up = await _rested(ns)
    theirs = await _set(ns, ASSUMPTION, "Billing uses Postgres row locks.", agent="reviewer")
    await _supersede(ns, up)
    await _supersede(ns, theirs, key="assumption/pg-serializable", agent="reviewer")
    first = await _link(ns, reaffirm=True, successor_key=SUCCESSOR)
    assert first.kept_old_edge is not None
    assert first.kept_old_edge.reason == "other_successors"
    assert first.kept_old_edge.other_successors == ["assumption/pg-serializable"]
    assert (await _edges(ns))[ASSUMPTION]["tombstoned_at"] is None
    last = await _link(ns, reaffirm=True, successor_key="assumption/pg-serializable")
    assert last.kept_old_edge is None
    edges = await _edges(ns)
    assert edges[ASSUMPTION]["tombstoned_at"] is not None
    assert {k for k, e in edges.items() if e["tombstoned_at"] is None} == {
        SUCCESSOR,
        "assumption/pg-serializable",
    }


async def test_a_reaffirm_refuses_what_it_cannot_rewrite(ns: str) -> None:
    from server.core.errors import NotFoundError, PreconditionFailedError, ValidationError

    await _rested(ns)
    # no such edge: the 404 names the watched relation that does join the keys
    await _link(ns, to_key="assumption/other", relation="derived_from")
    with pytest.raises(NotFoundError) as missing:
        await _link(ns, to_key="assumption/other", reaffirm=True)
    assert missing.value.extra["watched_relations"] == ["derived_from"]
    # a relation nobody watches
    with pytest.raises(ValidationError) as unwatched:
        await _link(ns, relation="related_to", reaffirm=True)
    assert unwatched.value.extra["reason"] == "edge_raises_no_note"
    # a successor nothing replaced the row with
    with pytest.raises(PreconditionFailedError) as none:
        await _link(ns, reaffirm=True, successor_key=SUCCESSOR)
    assert none.value.extra["reason"] == "no_successor"
    assert (await _edges(ns)).get(SUCCESSOR) is None


async def test_a_successor_that_is_not_the_replacement_names_the_one_that_is(
    ns: str,
) -> None:
    from server.core.errors import PreconditionFailedError

    up = await _rested(ns)
    await _supersede(ns, up)
    with pytest.raises(PreconditionFailedError) as e:
        await _link(ns, reaffirm=True, successor_key="assumption/elsewhere")
    assert e.value.extra["reason"] == "successor_changed"
    assert [s["key"] for s in e.value.extra["successors"]] == [SUCCESSOR]


async def test_a_run_reflection_edge_raises_no_note(ns: str) -> None:
    from server.core.errors import ValidationError

    reflection = "reflection:r1"
    out = await _link(ns, from_key=reflection, relation="derived_from", run_id="r1")
    assert out.linked and not out.watches_upstream
    with pytest.raises(ValidationError) as e:
        await _link(ns, from_key=reflection, relation="derived_from", reaffirm=True)
    assert e.value.extra["reason"] == "edge_raises_no_note"


async def test_a_new_edge_says_when_its_upstream_is_unknown_or_not_live(ns: str) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await _set(ns, DECISION, "Ledger writers take a row lock first.")
    unknown = await _link(ns, to_key="assumption/never-written")
    assert unknown.watches_upstream and unknown.upstream_unknown
    gone = "assumption/gone"
    await _set(ns, gone, "Billing pins its connection pool.")
    await handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=ns, agent=AGENT, memory_key=gone)
    )
    out = await _link(ns, to_key=gone)
    assert [(n.key, n.successor_key) for n in out.upstream_not_live] == [(gone, None)]
    assert not out.upstream_unknown
    up = await _set(ns, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await _supersede(ns, up)
    replaced = await _link(ns)
    assert [(n.key, n.successor_key) for n in replaced.upstream_not_live] == [
        (ASSUMPTION, SUCCESSOR)
    ]


async def _mcp(c: httpx.AsyncClient, token: str, tool: str, arguments: dict[str, Any]) -> Any:
    """The result of one MCP `tools/call` of `tool`."""
    r = await c.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        },
    )
    assert r.status_code == 200, r.text[:400]
    return r.json()["result"]


async def test_the_keep_call_runs_through_loom_op_unchanged(control_plane_url: str) -> None:
    """The `keep_call` a `memory.get` answer carries, sent as `loom_op`'s `op` and
    `arguments` on a connection whose default namespace is another one: not refused,
    nothing ignored, and the note settles in the namespace the row lives in."""
    from server.auth.jwt import mint_token

    org, home, there = unique_org("keep-call"), "home", "ledger"
    token = mint_token(
        subject="ana",
        org=org,
        namespaces=[home, there],
        roles=["writer"],
        ttl_seconds=600,
        is_service_account=False,
    )
    auth = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60, headers=auth) as c:

        async def op(name: str, **body: Any) -> dict[str, Any]:
            r = await c.post(f"/v1/{name}", json={"org": org, "namespace": there, **body})
            assert r.status_code == 200, r.text[:400]
            return dict(r.json())

        async def get() -> dict[str, Any]:
            return await op("memory.get", agent=AGENT, memory_key=DECISION)

        await op("memory.set", agent=AGENT, memory_key=ASSUMPTION, value="Billing uses row locks.")
        await op("memory.set", agent=AGENT, memory_key=DECISION, value="Writers lock the row.")
        await op("memory.link", from_key=DECISION, to_key=ASSUMPTION, relation="depends_on")
        await asyncio.sleep(1.1)
        await op("memory.set", agent=AGENT, memory_key=ASSUMPTION, value="Billing moved on.")
        (change,) = (await get())["upstream_changes"]
        call = change["keep_call"]
        assert call["arguments"]["namespace"] == there
        result = await _mcp(c, token, "loom_op", call)
        assert result.get("isError") is not True, result
        answer = result["structuredContent"]
        assert not answer.get("ignored_args"), answer
        assert [n["upstream_key"] for n in answer["notes_settled"]] == [ASSUMPTION]
        assert "upstream_changes" not in await get()
