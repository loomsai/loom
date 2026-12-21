"""A walk over co-occurrence pairs and a path follow a pair only while a live row names
both of its entities at its current value, against ClickHouse. Each test writes through
the handlers in its own org and reads the walk the handler returns; the relink pass is
reported as having gone past every namespace unless a test says otherwise."""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.datetimes import iso_utc_ms, naive_utc_now
from server.core.hashing import sha256_value
from server.memory.domain.graph_relink import Cursor
from server.operations.base import Role
from tests.integration._memory import retire_reversibly
from tests.integration._resources import past_rate_limit, unique_org

NS = "walk-support"
ROTA, DESK = ["alice", "dev"], ["alice", "erin"]
# How long a test waits for a read to change, seconds.
_WAIT_S = 15.0


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("walk-support")


@pytest.fixture
def swept(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """The relink worker's cursor as this process reads it: one finished sweep that
    keyed links. A test sets `["cursor"]` to another place."""
    from server.memory.app import graph_support
    from server.workers import status_store

    stored = {"cursor": Cursor(1, keyed=1).text()}

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        assert worker == "graph_relink"
        return [stored["cursor"]]

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    monkeypatch.setattr(graph_support, "_REFRESH_SECONDS", 0.0)
    graph_support.forget()
    yield stored
    graph_support.forget()


@pytest.fixture(autouse=True)
def fresh_marks(swept: dict[str, str], ch: Any) -> Any:
    from server.memory.app import facts, graph_write_marks

    graph_write_marks._reset_for_tests()
    facts.reset_traverse_cache()
    yield
    facts.reset_traverse_cache()


async def _set(org: str, key: str, value: str, entities: list[str], **more: Any) -> Any:
    """One `memory.set` naming `entities`, its graph projection landed."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import after_write
    from server.memory.app.write import handle_memory_set

    out = await handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=NS,
            agent="bot",
            memory_key=key,
            value=value,
            entities=entities,
            **more,
        )
    )
    await after_write.drain()
    return out


async def _bulk(org: str, *entries: dict[str, Any]) -> None:
    """One `memory.bulk_set` of `entries`, its graph projection landed."""
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app import after_write
    from server.memory.app.bulk_set import handle_memory_bulk_set

    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=NS, agent="bot", entries=list(entries))
    )
    await after_write.drain()


async def _delete(org: str, key: str) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    out = await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=NS, agent="bot", memory_key=key)
    )
    assert out.tombstoned


async def _walk(org: str, seed: str = "alice", *, remembered: bool = False, **args: Any) -> Any:
    """`facts.traverse` from `seed`; read anew unless `remembered` walks may answer."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts

    if not remembered:
        facts.reset_traverse_cache()
    return await facts.handle_facts_traverse(
        FactsTraverseInput(org=org, namespace=NS, seed_entity=seed, **args)
    )


async def _reached(org: str, seed: str = "alice", **args: Any) -> set[str]:
    return {n.entity for n in (await _walk(org, seed, **args)).nodes}


async def _until(read: Any, accept: Any) -> Any:
    """The first answer of `read()` that `accept` takes, or the last one after
    `_WAIT_S`."""
    deadline = asyncio.get_running_loop().time() + _WAIT_S
    while True:
        got = await read()
        if accept(got) or asyncio.get_running_loop().time() >= deadline:
            return got
        await asyncio.sleep(0.2)


async def test_a_walk_does_not_reach_an_entity_only_a_deleted_row_named(org) -> None:
    # Fails when a pair outlives the only row that named it: the walk reaches cara.
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "mentoring", "Alice mentors Cara every Friday", ["alice", "cara"])
    assert await _reached(org) == {"bob", "cara"}

    await _delete(org, "mentoring")
    assert await _reached(org) == {"bob"}


async def test_a_seed_whose_pairs_all_lost_their_row_returns_no_node(org) -> None:
    # Fails when an unsupported pair is still walked, or reported as a cut-off walk.
    await _set(org, "desk", "Dana sits beside Erin", ["dana", "erin"])
    assert await _reached(org, "dana") == {"erin"}

    await _delete(org, "desk")
    walk = await _walk(org, "dana")
    assert (walk.nodes, walk.truncated) == ([], False)


async def test_a_walk_does_not_reach_at_any_hop_an_entity_only_the_replaced_value_named(
    org,
) -> None:
    # Fails when a revision leaves the pairs of the value it replaced: bob still leads
    # to cara at the second hop.
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app import after_write
    from server.memory.app.update import handle_memory_update_by_id

    written = await _set(
        org,
        "team",
        "Alice works with Bob and manages Cara",
        ["alice", "bob", "cara"],
        relations=[("alice", "works_with", "bob"), ("alice", "manages", "cara")],
    )
    assert await _reached(org, max_hops=2) == {"bob", "cara"}

    out = await handle_memory_update_by_id(
        MemoryUpdateByIdInput(
            org=org,
            namespace=NS,
            memory_id=written.memory_id,
            value="Alice works with Bob",
            relations=[("alice", "works_with", "bob")],
        )
    )
    assert out.updated
    await after_write.drain()
    assert await _reached(org, max_hops=2) == {"bob"}
    assert await _reached(org, "cara", max_hops=2) == set()


async def test_a_walk_keeps_a_pair_another_live_row_names(org) -> None:
    # Fails when a delete stops a pair a second row still names.
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "lunch", "Bob and Alice share a lunch table", ["alice", "bob"])
    await _delete(org, "pairing")
    assert await _reached(org) == {"bob"}

    await _delete(org, "lunch")
    assert await _reached(org) == set()


async def test_a_rows_pairs_stop_at_its_expiry_before_any_sweep(org, ch) -> None:
    # Fails when an expired row's pairs wait for the expiry sweep to retire the row.
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app.handlers import handle_memory_touch

    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    assert await _reached(org) == {"bob"}

    await handle_memory_touch(
        MemoryTouchInput(org=org, namespace=NS, agent="bot", memory_key="pairing", ttl_seconds=1)
    )
    assert await _until(lambda: _reached(org), lambda reached: not reached) == set()
    # No sweep ran: the row is still there, live but for its expiry.
    (row,) = await ch.query_all(
        "SELECT status, tombstoned_at, expires_at FROM loom.memory FINAL"
        " WHERE org = {org:String} AND memory_key = 'pairing'"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org},
    )
    assert (row["status"], row["tombstoned_at"]) == ("active", None)
    assert row["expires_at"] is not None


async def test_a_restored_row_brings_its_pairs_back(org) -> None:
    # Fails when a retirement ends a pair for good, or a restore leaves it unwalked.
    from server.memory.api.models_crud import MemoryDeleteInput, MemoryRestoreInput
    from server.memory.app import after_write
    from server.memory.app.restore import handle_memory_restore

    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await retire_reversibly(
        MemoryDeleteInput(org=org, namespace=NS, agent="bot", memory_key="pairing")
    )
    assert await _reached(org) == set()

    undone = await handle_memory_restore(
        MemoryRestoreInput(org=org, namespace=NS, agent="bot", memory_key="pairing")
    )
    assert undone.restored
    await after_write.drain()
    assert await _reached(org) == {"bob"}


def _sign_in(org: str, subject: str, role: Role) -> None:
    set_current_auth(
        AuthInfo(
            subject=subject, org=org, namespaces=(NS,), roles=(role,), is_service_account=False
        )
    )


async def test_a_pending_proposals_pairs_are_not_walked_until_it_is_accepted(org) -> None:
    # Fails when a proposal nobody accepted reaches the graph a walk reads, or an
    # accepted one stays out of it.
    from server.memory.api.models_proposals import MemoryProposalDecideInput
    from server.memory.app import after_write
    from server.memory.app.proposals_ops import handle_memory_proposal_decide

    said = "Alice pairs with Bob on reviews"
    _sign_in(org, "walk-support-proposer", Role.WRITER)  # a proposal names its proposer
    try:
        await _set(org, "pairing", said, ["alice", "bob"], proposed=True)
    finally:
        set_current_auth(None)
    assert await _reached(org) == set()

    _sign_in(org, "walk-support-admin", Role.ADMIN)  # another person accepts it
    try:
        out = await handle_memory_proposal_decide(
            MemoryProposalDecideInput(
                org=org,
                namespace=NS,
                memory_keys=["pairing"],
                decision="accept",
                approved_sha256={"pairing": sha256_value(said)},
            )
        )
    finally:
        set_current_auth(None)
    assert out.decided == 1, out.results
    await after_write.drain()
    assert await _until(lambda: _reached(org), lambda reached: reached) == {"bob"}


async def _path(org: str, a: str, b: str, **args: Any) -> Any:
    from server.memory.api.models_facts import FactsPathInput
    from server.memory.app.facts import handle_facts_path

    return await handle_facts_path(
        FactsPathInput(org=org, namespace=NS, entity_a=a, entity_b=b, **args)
    )


async def test_a_path_does_not_cross_a_pair_only_a_deleted_row_named(org) -> None:
    # Fails when a path crosses a pair whose only row was deleted.
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "mentoring", "Bob mentors Cara every Friday", ["bob", "cara"])
    found = await _path(org, "alice", "cara")
    assert (found.found, found.path) == (True, ["alice", "bob", "cara"])

    await _delete(org, "mentoring")
    lost = await _path(org, "alice", "cara")
    assert (lost.found, lost.path, lost.truncated) == (False, [], False)
    kept = await _path(org, "alice", "bob")
    assert (kept.found, kept.path) == (True, ["alice", "bob"])


async def test_walk_and_path_exclude_a_pair_at_its_valid_to(org) -> None:
    now = naive_utc_now().replace(microsecond=0)
    began = now - timedelta(days=30)
    ends = now - timedelta(days=1)
    before = ends - timedelta(seconds=1)

    await _bulk(
        org,
        {
            "memory_key": "rota",
            "value": "Alice shares a rota with Dev",
            "entities": ROTA,
            "valid_at": began,
            "valid_to": ends,
        },
    )

    # The pair is reachable immediately before its validity ends.
    assert await _reached(org, as_of=before) == {"dev"}
    assert (await _path(org, "alice", "dev", as_of=before)).found

    # The upper bound is exclusive for both traversal and path search.
    assert await _reached(org, as_of=ends) == set()
    assert not (await _path(org, "alice", "dev", as_of=ends)).found


async def test_a_node_and_a_path_edge_carry_the_span_of_their_observations(org: str) -> None:
    # Fails when a walk leaves a node's validity window empty, or when a window takes a
    # bound from one observation where another leaves it open: `min` and `max` skip NULL.
    # Each pair has one open bound, the rota pair its end and the desk pair its start.
    now = naive_utc_now().replace(microsecond=0)
    began, later, ends, last = (now + timedelta(days=d) for d in (-30, -10, 1, 5))
    rota = {"entities": ROTA, "relations": [("alice", "shares_a_rota_with", "dev")]}
    desk = {"entities": DESK, "relations": [("alice", "sits_beside", "erin")]}
    await _bulk(
        org,
        {"memory_key": "rota", "value": "Alice shares a rota with Dev"}
        | {"valid_at": began, "valid_to": ends}
        | rota,
        {"memory_key": "night-rota", "value": "Alice shares the night rota with Dev"}
        | {"valid_at": later}
        | rota,
        {"memory_key": "desk", "value": "Alice sits beside Erin"}
        | {"valid_at": later, "valid_to": ends}
        | desk,
        {"memory_key": "new-desk", "value": "Alice sits beside Erin at the new desk"}
        | {"valid_to": last}
        | desk,
    )
    spans = {"dev": (iso_utc_ms(began), ""), "erin": ("", iso_utc_ms(last))}
    edge_sets: tuple[dict[str, Any], ...] = ({}, {"labeled": True})
    for edge_set in edge_sets:
        walk = await _walk(org, **edge_set)
        assert {n.entity: (n.valid_from, n.valid_to) for n in walk.nodes} == spans, edge_set
        for entity, span in spans.items():
            (edge,) = (await _path(org, "alice", entity, **edge_set)).edges
            assert (iso_utc_ms(edge.valid_from), iso_utc_ms(edge.valid_to)) == span, edge_set


async def test_a_past_time_walk_never_follows_a_deleted_rows_pair(org) -> None:
    # Fails when `as_of` serves a pair of a deleted row, or holds a pair with a recorded
    # end to a row that is live now: such a pair needs a row that named it and was not
    # deleted, and a pair with no recorded end a live row now.
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app.handlers import handle_memory_touch

    now = naive_utc_now()
    began, during, ends = (now + timedelta(days=d) for d in (-30, -20, 1))
    dated = {"valid_at": began, "valid_to": ends}
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "mentoring", "Alice mentors Cara every Friday", ["alice", "cara"])
    # A bulk write dates its pairs with the entry's validity: both end tomorrow.
    await _bulk(
        org,
        {"memory_key": "rota", "value": "Alice shares a rota with Dev", "entities": ROTA} | dated,
        {"memory_key": "desk", "value": "Alice sits beside Erin", "entities": DESK} | dated,
    )
    assert await _reached(org) == {"bob", "cara", "dev", "erin"}
    assert await _reached(org, as_of=during) == {"bob", "cara", "dev", "erin"}

    await _delete(org, "mentoring")
    await _delete(org, "desk")
    # The rota's row expires: it is no holder now, and it was not deleted.
    await handle_memory_touch(
        MemoryTouchInput(org=org, namespace=NS, agent="bot", memory_key="rota", ttl_seconds=1)
    )
    assert await _until(lambda: _reached(org), lambda reached: "dev" not in reached) == {"bob"}
    assert await _reached(org, as_of=during) == {"bob", "dev"}
    # After the recorded end of the rota's pair, no time serves it.
    assert await _reached(org, as_of=now + timedelta(days=2)) == {"bob"}


async def test_a_past_time_walk_counts_no_link_at_no_value_for_a_deleted_rows_pair(org, ch) -> None:
    # Fails when a link at no value counts as a row naming the pair. The relink pass
    # writes one for each pair a key name links and a row of that key does not hold, so
    # another session's live row under `desk` would serve the deleted row's pair.
    from server.memory.app.graph_relink import relink_namespace

    now = naive_utc_now()
    began, during, ends = (now + timedelta(days=d) for d in (-30, -20, 1))
    # The desk's pair has a recorded end; the same key name in another session names
    # another pair.
    desk = {"memory_key": "desk", "value": "Alice sits beside Erin", "entities": DESK}
    await _bulk(org, desk | {"valid_at": began, "valid_to": ends})
    other = await _set(org, "desk", "Alice plans with Finn", ["alice", "finn"], session_id="s2")
    await relink_namespace(ch, Cursor(0, org, NS))
    at_no_value = await ch.query_all(
        "SELECT entity_a, entity_b FROM loom.entity_edge_rows FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_id = {id:UUID}"
        " AND content_sha256 = '' SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "id": str(other.memory_id)},
    )
    assert [(r["entity_a"], r["entity_b"]) for r in at_no_value] == [("alice", "erin")]
    assert await _reached(org, as_of=during) == {"erin", "finn"}

    await _delete(org, "desk")
    assert await _reached(org, as_of=during) == {"finn"}
    assert not (await _path(org, "alice", "erin", as_of=during)).found


async def _remembered(org: str, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """A walk from alice this process remembers. Returns the count of walks read from
    ClickHouse, which the caller reads again later."""
    from server.memory.app import facts
    from server.settings import settings

    # No replication window: a walk right after a write is remembered.
    monkeypatch.setattr(settings, "ch_read_your_writes_window_s", 0.0)
    read = [0]
    uncached = facts._handle_facts_traverse_uncached

    async def counted(input: Any) -> Any:
        read[0] += 1
        return await uncached(input)

    monkeypatch.setattr(facts, "_handle_facts_traverse_uncached", counted)

    async def reads() -> int:
        before = read[0]
        await _walk(org, remembered=True)
        return read[0] - before

    # A walk is answered from the one before it once no write is in flight.
    assert await _until(reads, lambda count: count == 0) == 0
    return read


async def test_a_write_that_retires_nothing_keeps_the_remembered_walk(
    org, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when every memory write retires the namespace's remembered walks, and when a
    # revision or a delete leaves one in place.
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app import graph_write_marks
    from server.memory.app.handlers import handle_memory_touch

    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "mentoring", "Alice mentors Cara every Friday", ["alice", "cara"])
    await _set(org, "coaching", "Alice coaches Dana on Mondays", ["alice", "dana"])
    read = await _remembered(org, monkeypatch)
    before = read[0]

    # A first write that names one entity, and a new expiry: no pair, no retirement.
    await _set(org, "note", "The office closes at six", ["office"])
    await handle_memory_touch(
        MemoryTouchInput(org=org, namespace=NS, agent="bot", memory_key="pairing", ttl_seconds=3600)
    )
    await graph_write_marks.flush_now()
    walk = await _walk(org, remembered=True)
    assert ({n.entity for n in walk.nodes}, read[0]) == ({"bob", "cara", "dana"}, before)

    # A revision to a value that names no pair writes no graph row either: in a batch,
    # then alone.
    await _bulk(
        org, {"memory_key": "coaching", "value": "Mondays are for planning", "entities": []}
    )
    walk = await _walk(org, remembered=True)
    assert ({n.entity for n in walk.nodes}, read[0]) == ({"bob", "cara"}, before + 1)

    await _set(org, "mentoring", "Fridays are for reading", [])
    walk = await _walk(org, remembered=True)
    assert ({n.entity for n in walk.nodes}, read[0]) == ({"bob"}, before + 2)

    await _delete(org, "pairing")
    walk = await _walk(org, remembered=True)
    assert (walk.nodes, read[0]) == ([], before + 3)


async def test_a_touch_that_extends_an_expired_row_drops_the_remembered_walk(
    org, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a touch that makes an expired row live again leaves the walk remembered
    # while the row held no pair: the row holds its pairs again and the touch writes no
    # graph row.
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app.handlers import handle_memory_touch

    async def touch(ttl_seconds: int) -> None:
        out = await handle_memory_touch(
            MemoryTouchInput(
                org=org, namespace=NS, agent="bot", memory_key="pairing", ttl_seconds=ttl_seconds
            )
        )
        assert out.touched

    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "mentoring", "Alice mentors Cara every Friday", ["alice", "cara"])
    await touch(1)
    assert await _until(lambda: _reached(org), lambda reached: "bob" not in reached) == {"cara"}
    read = await _remembered(org, monkeypatch)
    before = read[0]
    walk = await _walk(org, remembered=True)
    assert ({n.entity for n in walk.nodes}, read[0]) == ({"cara"}, before)

    await touch(3600)
    walk = await _walk(org, remembered=True)
    assert ({n.entity for n in walk.nodes}, read[0]) == ({"bob", "cara"}, before + 1)


async def test_a_delete_drops_the_remembered_walk_on_another_process(
    org, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a delete one process serves leaves the walk another one remembered:
    # this process remembers the walk and the server deletes the row.
    base_url = os.environ.get("LOOM_BASE_URL") or pytest.skip("needs LOOM_BASE_URL")
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "mentoring", "Alice mentors Cara every Friday", ["alice", "cara"])
    read = await _remembered(org, monkeypatch)
    before = read[0]

    async with httpx.AsyncClient(base_url=base_url, timeout=60.0) as http:
        answer = await past_rate_limit(
            lambda: http.post(
                "/v1/memory.delete",
                json={"org": org, "namespace": NS, "agent": "bot", "memory_key": "mentoring"},
            )
        )
    assert answer.status_code == 200 and answer.json()["tombstoned"], answer.text

    async def walked() -> set[str]:
        return {n.entity for n in (await _walk(org, remembered=True)).nodes}

    # The server records the write within its flush interval; no read here drops the
    # remembered walk but the one of that mark.
    assert await _until(walked, lambda reached: "cara" not in reached) == {"bob"}
    assert read[0] == before + 1


async def test_a_walk_returns_no_node_of_a_row_whose_delete_died_after_its_tombstone(
    org, ch
) -> None:
    # Fails when hiding a deleted row's pairs needs anything a delete does after its
    # tombstone: here the tombstone is all that was written, and no mark was recorded.
    import server.memory.store as memory_repo
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import graph_write_marks
    from server.memory.app.handlers import _write_tombstone_row
    from server.memory.store.rows import Identity, version_over

    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "mentoring", "Alice mentors Cara every Friday", ["alice", "cara"])
    head = await memory_repo.get_by_key(
        Identity(org=org, namespace=NS, agent="bot", user_id="-", session_id="-"),
        "mentoring",
        fresh=True,
        strong=True,
        scope=WHOLE_NAMESPACE,
        ch=ch,
    )
    assert head is not None
    await _write_tombstone_row(head, version=version_over(head), refuse_value=True)
    graph_write_marks._reset_for_tests()  # the process died before it recorded a mark

    assert await _reached(org) == {"bob"}


async def test_no_walk_returns_a_node_whose_only_row_was_deleted_before_it_began(org) -> None:
    # Fails when a walk that begins after a delete answered still returns the deleted
    # row's entity: from a remembered walk, or from a pair that outlived its row.
    spokes = [f"spoke{i:02d}" for i in range(40)]
    await _bulk(
        org,
        *(
            {"memory_key": f"k-{spoke}", "value": f"Alice files report {spoke}"}
            | {"entities": ["alice", spoke]}
            for spoke in spokes
        ),
    )
    assert await _reached(org, top_k_per_hop=100) == set(spokes)
    deleted: set[str] = set()

    async def delete(spoke: str) -> set[str]:
        await _delete(org, f"k-{spoke}")
        deleted.add(spoke)
        return set()

    async def walk() -> set[str]:
        gone = set(deleted)  # answered before this walk began
        walk = await _walk(org, remembered=True, top_k_per_hop=100)
        return gone & {n.entity for n in walk.nodes}

    # Forty deletes and forty walks of one namespace, eight calls at a time.
    served: set[str] = set()
    for at in range(0, len(spokes), 4):
        calls = [call for spoke in spokes[at : at + 4] for call in (delete(spoke), walk())]
        served = served.union(*await asyncio.gather(*calls))
    assert served == set()
    assert await _reached(org, top_k_per_hop=100) == set()


async def test_a_namespace_the_backfill_has_not_reached_walks_as_before(org, swept) -> None:
    # Fails when a namespace whose older values are not linked yet is read by row links.
    from server.memory.app import graph_support

    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _set(org, "mentoring", "Alice mentors Cara every Friday", ["alice", "cara"])
    await _delete(org, "mentoring")
    assert await _reached(org) == {"bob"}

    # The first sweep stands at this namespace: it has not gone past it.
    swept["cursor"] = Cursor(0, org, NS).text()
    graph_support.forget()
    assert await _reached(org) == {"bob", "cara"}
    found = await _path(org, "alice", "cara")
    assert (found.found, found.path) == (True, ["alice", "cara"])


# One part of `loom.memory`: a version row of each (key, session, version, id, hash,
# deleted) given, under the agent `bot` and the user `-`.
_VERSIONS_SQL = """
    INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,
                             memory_type, value, version, memory_id, content_sha256,
                             tombstoned_at)
    SELECT {org:String}, {ns:String}, 'bot', '-', r.2, r.1, 'semantic', '"x"', r.3, r.4, r.5,
           if(r.6, now(), NULL)
    FROM (
        SELECT arrayJoin({rows:Array(Tuple(String, String, UInt64, UUID, String, UInt8))}) AS r
    )"""


async def _link(
    ch: Any,
    org: str,
    namespace: str,
    links: list[tuple[str, str, str, str, str]],
    *,
    keys: bool = True,
    keyed: bool = True,
) -> None:
    """Link each (key, session, id, hash, spoke): the pair of `alice` and the spoke to
    the row at that value, by the row's sort key unless `keyed` is off, and, with
    `keys`, to the row's key name."""
    scope = {"org": org, "namespace": namespace, "entity_a": "alice"}
    await ch.insert(
        "loom.entity_edge_rows",
        [
            scope
            | {"memory_id": mid, "user_id": "-", "content_sha256": sha, "entity_b": spoke}
            | ({"agent": "bot", "session_id": session, "memory_key": key} if keyed else {})
            for key, session, mid, sha, spoke in links
        ],
    )
    if not keys:
        return
    await ch.insert(
        "loom.entity_edge_memories",
        [
            scope | {"entity_b": spoke, "memory_key": key, "seen_at": naive_utc_now()}
            for key, _, _, _, spoke in links
        ],
    )


def _support_sql(test: str = "WHERE held") -> str:
    """The support fragment over the pairs of `alice` and `{spokes}`, as a hop places
    it, returning the pairs of `backed` that pass `test`."""
    from server.memory.store.graph_support import support_sql

    hub = "SELECT 'alice' AS src, arrayJoin({spokes:Array(String)}) AS dst"
    return support_sql(hub, ["src", "dst"]) + f" SELECT entity_a, entity_b FROM backed {test}"


async def _rows_read(ch: Any, tag: str) -> int:
    """`read_rows` of the statement sent under `tag`, from `system.query_log`. Fails
    when no statement ran under it: a missing read is not a read of no rows."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    (row,) = await ch.query_all(
        "SELECT count() AS statements, max(read_rows) AS read_rows FROM system.query_log"
        " WHERE position(log_comment, {tag:String}) > 0 AND type = 'QueryFinish'"
        " AND event_time > now() - INTERVAL 10 MINUTE",
        params={"tag": tag},
    )
    assert int(row["statements"]) > 0, f"no statement finished under {tag!r}"
    return int(row["read_rows"])


async def _support_read(ch: Any, org: str, namespace: str) -> tuple[int, int]:
    """One read of the pairs of `alice` and the hub's spokes that are supported: the
    rows it read, from `system.query_log`, and the pairs it kept."""
    from server.core.ch import query_tag

    tag = f"walk-support {namespace} {org}"
    with query_tag(tag):
        kept = await ch.query_all(
            _support_sql(), params={"org": org, "ns": namespace, "spokes": _SPOKES}
        )
    return await _rows_read(ch, tag), len(kept)


# The entities the hub `alice` is paired with, one row each.
_SPOKES = [f"spoke{i:03d}" for i in range(20)]


def _hub_rows(version: int = 1) -> list[tuple[str, str, int, str, str, int]]:
    """The rows of the hub's twenty pairs at `version`, each under a session of its own
    and with the same id and hash at every version."""
    import uuid

    return [
        (f"spoke/{i:03d}", f"hub{i:03d}", version, str(uuid.UUID(int=i + 1)), f"{i:064x}", 0)
        for i in range(len(_SPOKES))
    ]


async def _hub(ch: Any, org: str, namespace: str, *, keys: bool = True, keyed: bool = True) -> None:
    """The rows of the hub's twenty pairs, each under a session of its own, linked to
    their pairs by row (by the row's sort key unless `keyed` is off) and, with `keys`,
    by key name."""
    rows = _hub_rows()
    await ch.execute(_VERSIONS_SQL, params={"org": org, "ns": namespace, "rows": rows})
    await _link(
        ch,
        org,
        namespace,
        [
            (key, session, mid, sha, spoke)
            for (key, session, _, mid, sha, _), spoke in zip(rows, _SPOKES, strict=True)
        ],
        keys=keys,
        keyed=keyed,
    )


async def test_a_walk_from_a_hub_reads_no_more_link_rows_as_the_namespace_grows(org, ch) -> None:
    # Fails when the support test reads the namespace's links and not those of the
    # hub's pairs.
    import uuid

    async def fill(namespace: str, others: int) -> None:
        # The links of `others` pairs no read asks for, around the hub's twenty.
        await _hub(ch, org, namespace)
        await ch.insert(
            "loom.entity_edge_rows",
            [
                {
                    "org": org,
                    "namespace": namespace,
                    "memory_id": str(uuid.UUID(int=i + 1)),
                    "user_id": "-",
                    "content_sha256": f"{i:064x}",
                    "entity_a": f"m{i:07d}",
                    "entity_b": f"n{i:07d}",
                    "agent": "bot",
                    "session_id": "-",
                    "memory_key": f"other/{i}",
                }
                for i in range(len(_SPOKES), others + len(_SPOKES))
            ],
        )

    await fill("small", 40_000)
    await fill("large", 400_000)
    small, small_kept = await _support_read(ch, org, "small")
    large, large_kept = await _support_read(ch, org, "large")
    assert (small_kept, large_kept) == (len(_SPOKES), len(_SPOKES))
    # One index granule is the least a read can read; the bar is twice the small read.
    assert large <= 2 * max(small, 8192), (small, large)


async def test_a_walk_reads_no_more_memory_rows_as_the_namespace_grows(org, ch) -> None:
    # Fails when the support test finds the rows of its links by `memory_id`, which is
    # no key of `loom.memory`: the read then grows with the rows of the namespace.
    async def fill(namespace: str, others: int) -> None:
        # `others` rows no pair names, four to a session, around the hub's twenty.
        await _hub(ch, org, namespace)
        await ch.execute(
            """
            INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,
                                     memory_type, value, version, content_sha256)
            SELECT {org:String}, {ns:String}, 'bot', '-',
                   concat('s', leftPad(toString(intDiv(number, 4)), 7, '0')),
                   concat('other/', toString(number)), 'semantic', '"x"', 1,
                   lower(hex(SHA256(toString(number))))
            FROM numbers({others:UInt64})""",
            params={"org": org, "ns": namespace, "others": others},
        )

    await fill("small", 4_000)
    await fill("large", 200_000)
    small, small_kept = await _support_read(ch, org, "small")
    large, large_kept = await _support_read(ch, org, "large")
    assert (small_kept, large_kept) == (len(_SPOKES), len(_SPOKES))
    # One index granule is the least a read can read; the bar is twice the small read.
    assert large <= 2 * max(small, 8192), (small, large)


async def test_a_walk_reads_no_more_memory_rows_as_a_key_name_gains_holders(org, ch) -> None:
    # Fails when the support test reads every identity under the key names of its pairs:
    # users of one namespace share key names, so the read then grows with the users of
    # the namespace.
    async def fill(namespace: str, holders: int) -> None:
        # `holders` users who each hold the hub's twenty key names over rows that name
        # no pair.
        await _hub(ch, org, namespace)
        await ch.execute(
            """
            INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,
                                     memory_type, value, version, content_sha256)
            SELECT {org:String}, {ns:String}, 'bot',
                   concat('u', leftPad(toString(intDiv(number, 20)), 6, '0')), '-',
                   concat('spoke/', leftPad(toString(number % 20), 3, '0')), 'semantic', '"x"',
                   1, lower(hex(SHA256(toString(number))))
            FROM numbers({rows:UInt64})""",
            params={"org": org, "ns": namespace, "rows": holders * len(_SPOKES)},
        )

    await fill("few", 50)
    await fill("many", 5_000)
    few, few_kept = await _support_read(ch, org, "few")
    many, many_kept = await _support_read(ch, org, "many")
    # The rows of the other holders name no pair, so the answer is the hub's own.
    assert (few_kept, many_kept) == (len(_SPOKES), len(_SPOKES))
    # One index granule is the least a read can read; the bar is twice the small read.
    assert many <= 2 * max(few, 8192), (few, many)


async def test_a_walk_reads_no_more_memory_rows_as_a_key_name_gains_sessions(org, ch) -> None:
    # Fails when the support test reads every session of the links' user under the key
    # names of its pairs: with every row under the user `-`, the read then grows with
    # the sessions that hold one key name. A link names its row's whole sort key.
    async def fill(namespace: str, sessions: int) -> None:
        # `sessions` sessions of the user `-` that each hold the hub's twenty key names
        # over rows that name no pair.
        await _hub(ch, org, namespace)
        await ch.execute(
            """
            INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,
                                     memory_type, value, version, content_sha256)
            SELECT {org:String}, {ns:String}, 'bot', '-',
                   concat('s', leftPad(toString(intDiv(number, 20)), 6, '0')),
                   concat('spoke/', leftPad(toString(number % 20), 3, '0')), 'semantic', '"x"',
                   1, lower(hex(SHA256(toString(number))))
            FROM numbers({rows:UInt64})""",
            params={"org": org, "ns": namespace, "rows": sessions * len(_SPOKES)},
        )

    await fill("few", 50)
    await fill("many", 5_000)
    few, few_kept = await _support_read(ch, org, "few")
    many, many_kept = await _support_read(ch, org, "many")
    # The rows of the other sessions name no pair, so the answer is the hub's own.
    assert (few_kept, many_kept) == (len(_SPOKES), len(_SPOKES))
    # One index granule is the least a read can read; the bar is twice the small read.
    assert many <= 2 * max(few, 8192), (few, many)


async def test_an_erasure_leaves_another_users_row_supporting_its_pairs(org, ch) -> None:
    # A user's erasure removes key links by key name. Fails when the walk finds a row
    # through the key link of its pair: another user's row under that key name would
    # stop supporting its pairs once nothing else names them. The third row keeps the
    # pair's edge, which the erasure removes when the erased user's key names alone
    # link it.
    from server.erasure.store.steps_graph import delete_graph_links_by_user

    await _set(org, "desk", "erin sits at the desk with alice", DESK, user_id="u1")
    await _set(org, "desk", "alice shares the desk rota with dev", ROTA, user_id="u2")
    await _set(org, "rota", "alice is on the rota with dev", ROTA)
    assert await _reached(org) == {"dev", "erin"}
    await delete_graph_links_by_user(org, "u1")
    (left,) = await ch.query_all(
        "SELECT count() AS n FROM loom.entity_edge_memories"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'desk'"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    assert left["n"] == 0  # the key name's links are gone, the other user's among them
    assert await _reached(org) == {"dev"}
    # The other user's row under `desk` still names the pair.
    await _delete(org, "rota")
    assert await _reached(org) == {"dev"}


async def test_a_link_supports_its_pair_without_a_key_link(org, ch) -> None:
    # Fails when the row of a link is found through the key link of its pair: a link
    # names its row by the row's sort key.
    await _hub(ch, org, "linked")
    await _hub(ch, org, "unlinked", keys=False)
    assert (await _support_read(ch, org, "linked"))[1] == len(_SPOKES)
    assert (await _support_read(ch, org, "unlinked"))[1] == len(_SPOKES)


async def test_a_link_with_no_key_supports_nothing(org, ch) -> None:
    # A link written before links carried their row's key, or by a build that writes
    # none, names no row. Fails when such a link is followed: the read would then
    # follow a pair it found no row for, which serves a deleted memory's pair.
    await _hub(ch, org, "keyed")
    await _hub(ch, org, "unkeyed", keyed=False)
    assert (await _support_read(ch, org, "keyed"))[1] == len(_SPOKES)
    assert (await _support_read(ch, org, "unkeyed"))[1] == 0
    named = await ch.query_all(
        _support_sql(""), params={"org": org, "ns": "unkeyed", "spokes": _SPOKES}
    )
    assert named == []  # nor at a past time: no row was found to judge


async def test_a_live_row_with_no_stored_version_supports_its_pairs(org, ch) -> None:
    # A retention window removes a key's stored versions while a later expiry keeps its
    # row, and a row older than the versions mirror has none until its next write.
    # Fails when the walk finds a row through its stored versions: such a live row
    # would support nothing.
    await _hub(ch, org, NS)
    await ch.execute(
        "ALTER TABLE loom.memory_versions DELETE WHERE org = {org:String}"
        " SETTINGS mutations_sync = 2",
        params={"org": org},
    )
    (versions,) = await ch.query_all(
        "SELECT count() AS n FROM loom.memory_versions WHERE org = {org:String}",
        params={"org": org},
    )
    (held,) = await ch.query_all(
        "SELECT count() AS n FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": NS},
    )
    assert (versions["n"], held["n"]) == (0, len(_SPOKES))
    assert (await _support_read(ch, org, NS))[1] == len(_SPOKES)


async def test_the_support_test_reads_the_newest_of_versions_no_merge_has_folded(
    org, ch, pause_loom_memory_merges
) -> None:
    # Fails when the support test reads a version a later one replaced: a value the row
    # no longer holds, a row deleted since, or a row whose key another row took.
    import uuid

    ids = {name: str(uuid.uuid4()) for name in ("kept", "revised", "gone", "raced", "won", "back")}
    sha = {
        name: sha256_value(name) for name in ("kept", "old", "new", "gone", "raced", "won", "back")
    }
    parts = [
        [
            ("kept", "-", 1, ids["kept"], sha["kept"], 0),
            ("revised", "-", 1, ids["revised"], sha["old"], 0),
            ("gone", "-", 1, ids["gone"], sha["gone"], 0),
            ("taken", "-", 1, ids["raced"], sha["raced"], 0),
            ("back", "-", 1, ids["back"], sha["back"], 0),
        ],
        [
            ("revised", "-", 2, ids["revised"], sha["new"], 0),
            ("gone", "-", 2, ids["gone"], sha["gone"], 1),
            ("taken", "-", 2, ids["won"], sha["won"], 0),
            ("back", "-", 2, ids["back"], sha["back"], 1),
        ],
        [("back", "-", 3, ids["back"], sha["back"], 0)],
    ]
    for rows in parts:
        await ch.execute(_VERSIONS_SQL, params={"org": org, "ns": NS, "rows": rows})
    await _link(
        ch,
        org,
        NS,
        [
            ("kept", "-", ids["kept"], sha["kept"], "kept"),
            ("revised", "-", ids["revised"], sha["old"], "old"),
            ("revised", "-", ids["revised"], sha["new"], "new"),
            ("gone", "-", ids["gone"], sha["gone"], "gone"),
            ("taken", "-", ids["raced"], sha["raced"], "raced"),
            ("taken", "-", ids["won"], sha["won"], "won"),
            ("back", "-", ids["back"], sha["back"], "back"),
        ],
    )
    spokes = ["kept", "old", "new", "gone", "raced", "won", "back"]
    params = {"org": org, "ns": NS, "spokes": spokes}
    supported = await ch.query_all(_support_sql(), params=params)
    named = await ch.query_all(_support_sql(""), params=params)
    # No merge folded a version: the table still holds each one.
    (held,) = await ch.query_all(
        "SELECT count() AS n FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String}",
        params=params,
    )
    assert held["n"] == sum(len(rows) for rows in parts)
    assert {r["entity_b"] for r in supported} == {"kept", "new", "won", "back"}
    # At any of its values, while the row was not withdrawn.
    assert {r["entity_b"] for r in named} == {"kept", "old", "new", "won", "back"}


# Four index granules of links to rows that do not exist, one in every 1024 of them of
# the pair of alice and bob. Row ids are random, so the pair's links lie in every granule
# of the table's own order, where the skip index excludes none, and side by side in the
# projection's: ClickHouse reads the projection when it costs fewer marks.
_OTHER_LINKS_SQL = """
    INSERT INTO loom.entity_edge_rows
        (org, namespace, memory_id, user_id, content_sha256, entity_a, entity_b,
         agent, session_id, memory_key)
    SELECT {org:String}, {ns:String}, generateUUIDv4(), '-', hex(SHA256(toString(number))),
           if(number % 1024 = 0, 'alice', concat('m', toString(number))),
           if(number % 1024 = 0, 'bob', concat('n', toString(number))),
           'bot', '-', concat('other/', toString(number))
    FROM numbers(32768)"""


async def test_a_walk_reads_the_links_of_its_pairs_through_the_projection(org, ch) -> None:
    # Fails when the walk's statement reads the links of the pairs it reached in the
    # table's own order, by row id, where every granule of the namespace holds one.
    from server.core.ch import query_tag
    from server.core.ch_names import database

    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await ch.execute(_OTHER_LINKS_SQL, params={"org": org, "ns": NS})
    tag = f"walk-projection {org}"
    with query_tag(tag):
        assert await _reached(org) == {"bob"}
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    hops = await ch.query_all(
        "SELECT projections FROM system.query_log"
        " WHERE position(log_comment, {tag:String}) > 0 AND type = 'QueryFinish'"
        " AND event_time > now() - INTERVAL 10 MINUTE AND position(query, 'links_rows') > 0",
        params={"tag": tag},
    )
    # The hop from alice reaches the pair; the one from bob reaches none and reads no link.
    assert sorted(hop["projections"] for hop in hops) == [
        [],
        [f"{database()}.entity_edge_rows.by_fact"],
    ]


# --- a read tests only the pairs a parent can keep ----------------------------------

# The pairs every read of the case keeps of a parent: it tests the first twelve.
_KEEPS = 3
# How the only row behind a pair stopped holding it. A revised row holds another value
# than the one its link names.
_GONE = ("deleted", "expired", "rejected", "superseded", "revised")
# The leaves of a spoke by its kind, strongest first: `1` for a pair a live row names,
# `0` for one whose row is gone. Below its leaves a spoke is paired with two shared
# entities and with the hub, so in a walk from the hub a spoke with no leaf has fewer
# candidates than the reads keep and one with one leaf exactly as many. The last four:
# a window of pairs whose rows are gone with live pairs past it, a window of live
# pairs, a window with exactly the kept pairs live inside it (a hop is answered, a path
# cannot tell whether it trimmed), and a window with fewer live pairs than the reads
# keep and weaker candidates past it.
_KINDS: tuple[tuple[int, ...], ...] = (
    (),
    (1,),
    (1, 0),
    (0, 1, 1),
    (0,) * 13 + (1, 1, 1),
    (1,) * 16,
    (0, 1, 0, 1, 0, 1) + (0,) * 8,
    (0,) * 10 + (1, 1),
)
_SPOKES_OF_HUB = 40


def _adversarial(rng: random.Random) -> list[tuple[str, str, int, str, str]]:
    """The pairs of one namespace as (parent, child, weight, state of the pair's row,
    how its observation is dated). The hub's strongest pairs, more of them than a
    window, lost their rows; the weights below them tie; each spoke has the leaves of
    its kind; and ten entities are shared by spokes, so a path joins them."""
    pairs: list[tuple[str, str, int, str, str]] = []
    dated = ("open", "open", "ends later", "ended", "begins later")
    spokes = [f"spoke{i:02d}" for i in range(_SPOKES_OF_HUB)]
    rng.shuffle(spokes)
    run = rng.randint(4 * _KEEPS + 1, 6 * _KEEPS)
    for at, spoke in enumerate(spokes):
        if at < run:  # the strongest pairs of the hub, in a run longer than its window
            pairs.append(("hub", spoke, 9, _GONE[at % len(_GONE)], "open"))
        else:
            state = "live" if rng.random() < 0.6 else rng.choice(_GONE)
            pairs.append(("hub", spoke, rng.randint(1, 3), state, rng.choice(dated)))
    for at, spoke in enumerate(sorted(spokes)):
        kind = _KINDS[at % len(_KINDS)]
        for place, live in enumerate(kind):
            state = "live" if live else _GONE[(at + place) % len(_GONE)]
            # Strongest first, in ties of two: the name breaks them.
            weight = 2 * len(kind) - place - place % 2
            pairs.append((spoke, f"{spoke}leaf{place:02d}", weight, state, rng.choice(dated)))
        for shared in rng.sample(range(10), 2):
            state = "live" if rng.random() < 0.7 else rng.choice(_GONE)
            pairs.append((spoke, f"shared{shared}", rng.randint(1, 4), state, "open"))
    return pairs


async def _write_adversarial(ch: Any, org: str, rng: random.Random) -> None:
    """The rows, the pairs and the links of `_adversarial`, a row to each pair under a
    key of its own."""
    now = naive_utc_now()
    validity = {
        "open": (None, None),
        "ends later": (now - timedelta(days=30), now + timedelta(days=5)),
        "ended": (now - timedelta(days=30), now - timedelta(days=1)),
        "begins later": (now - timedelta(days=5), None),
    }
    rows, edges, links = [], [], []
    for parent, child, weight, state, dated in _adversarial(rng):
        a, b = sorted((parent, child))
        scope = {"org": org, "namespace": NS}
        key = {"agent": "bot", "user_id": "-", "session_id": "-", "memory_key": uuid.uuid4().hex}
        named = {"memory_id": str(uuid.uuid4()), "content_sha256": sha256_value(f"{a} {b}")}
        held = sha256_value(f"{a} {b} revised") if state == "revised" else named["content_sha256"]
        rows.append(
            scope
            | key
            | {
                "memory_id": named["memory_id"],
                "content_sha256": held,
                "memory_type": "semantic",
                "value": '"x"',
                "version": 1,
                "tombstoned_at": now if state == "deleted" else None,
                "expires_at": now - timedelta(hours=1) if state == "expired" else None,
                "status": state if state in ("rejected", "superseded") else "active",
            }
        )
        valid_from, valid_to = validity[dated]
        edges.append(
            scope
            | {"entity_a": a, "entity_b": b, "co_occur": weight, "last_seen": now}
            | {"valid_from": valid_from, "valid_to": valid_to}
        )
        links.append(scope | key | named | {"entity_a": a, "entity_b": b})
    await ch.insert("loom.memory", rows)
    await ch.insert("loom.entity_edges", edges)
    await ch.insert("loom.entity_edge_rows", links)


async def _every_pair_tested(ch: Any, op: str, windowed: str, whole: str, params: Any) -> Any:
    """`facts._supported_rows` as a read that tests every pair before the rank."""
    return await ch.query_all(whole, params=params)


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_a_read_that_tests_only_the_pairs_it_can_keep_answers_as_one_that_tests_all(
    org, ch, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a walk or a path that tests each parent's first pairs in rank order
    # answers anything but what the read that tests every pair before the rank answers:
    # a pair past a parent's window missed, a pair kept out of rank order, a trim told
    # wrongly to a path, or a short read served without the second read.
    from server.memory.app import facts
    from server.observability import metrics

    await _write_adversarial(ch, org, random.Random(seed))
    again: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: again.append(op))
    then = naive_utc_now() - timedelta(days=10)

    async def both(read: Any) -> tuple[Any, Any]:
        """One read as served, and with every pair tested."""
        served = await read()
        with monkeypatch.context() as tested:
            tested.setattr(facts, "_supported_rows", _every_pair_tested)
            return served, await read()

    def walked(walk: Any) -> Any:
        return walk.seed, [n.model_dump() for n in walk.nodes], walk.truncated, walk.hubs

    def crossed(path: Any) -> Any:
        edges = [e.model_dump() for e in path.edges]
        return path.found, path.path, edges, path.hops, path.truncated

    whole = {"top_k_per_hop": _KEEPS, "max_hops": 3, "hub_share": 0.0}
    walks: list[dict[str, Any]] = [
        {"seed": "hub", "rank_by": rank_by, "as_of": as_of}
        for rank_by in ("co_occur", "specificity", "cosine")
        for as_of in (None, then)
    ]
    # A spoke of each kind whose window is full, and the hub's weakest neighbours.
    walks += [
        {"seed": f"spoke{kind:02d}", "as_of": as_of} for kind in (4, 6, 7) for as_of in (None, then)
    ]
    for args in walks:
        served, tested = await both(lambda args=args: _walk(org, **whole, **args))
        assert walked(served) == walked(tested), args
        assert tested.nodes, args  # the case reads something
    paths = [("hub", "spoke04leaf14"), ("spoke04", "spoke05"), ("spoke06leaf01", "shared3")]
    for a, b in paths:
        for as_of in (None, then):
            args = {"top_k_per_hop": _KEEPS, "max_hops": 4, "as_of": as_of}
            served, tested = await both(lambda a=a, b=b, args=args: _path(org, a, b, **args))
            assert crossed(served) == crossed(tested), (a, b, as_of)
    # Both reads met a parent whose window could not answer and were made again.
    assert {"facts.traverse", "facts.path"} <= set(again), again

    # A parent with a full window of live pairs is answered by its window alone.
    before = len(again)
    served, tested = await both(lambda: _walk(org, "spoke05", top_k_per_hop=_KEEPS, max_hops=1))
    assert walked(served) == walked(tested) and len(served.nodes) == _KEEPS
    assert len(again) == before


# The rows of a namespace in one part of `loom.memory`, each under a session of its
# own, so a row lies at its number in the sort key. Every `step`th is the row of one of
# the hub's pairs: spoke `i` is named by the row at `(7 * i) % pairs * step`, so the
# rows of the hub's first pairs in rank order lie spread over the namespace.
_SPREAD_ROWS_SQL = """
    INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,
                             memory_type, value, version, memory_id, content_sha256)
    SELECT {org:String}, {ns:String}, 'bot', '-',
           concat('s', leftPad(toString(number), 7, '0')), 'note', 'semantic', '"x"', 1,
           toUUID(concat('00000000-0000-4000-8000-', leftPad(toString(number), 12, '0'))),
           lower(hex(SHA256(toString(number))))
    FROM numbers({pairs:UInt64} * {step:UInt64})"""
_SPREAD_LINKS_SQL = """
    INSERT INTO loom.entity_edge_rows
        (org, namespace, memory_id, user_id, content_sha256, entity_a, entity_b,
         agent, session_id, memory_key)
    SELECT {org:String}, {ns:String},
           toUUID(concat('00000000-0000-4000-8000-', leftPad(toString(at), 12, '0'))),
           '-', lower(hex(SHA256(toString(at)))),
           'alice', concat('spoke', leftPad(toString(number), 5, '0')),
           'bot', concat('s', leftPad(toString(at), 7, '0')), 'note'
    FROM (
        SELECT number, (7 * number) % {pairs:UInt64} * {step:UInt64} AS at
        FROM numbers({pairs:UInt64})
    )"""


async def test_a_hop_from_a_hub_tests_no_more_rows_as_the_hub_gains_pairs(org, ch) -> None:
    # Fails when a hop tests every pair of a hub and not the pairs it can keep. The
    # rows behind the hub's pairs lie spread over the sort key of `loom.memory`, where
    # a read by key takes a granule a row, so the test then reads rows in proportion
    # to the hub's pairs.
    from server.core.ch import query_tag
    from server.memory.store.graph_support import kept_sql, window_sql

    # The support test over the pairs of `alice` and `{spokes}`, as a hop that keeps
    # twenty pairs of a parent places it.
    hub = "SELECT 'alice' AS src, arrayJoin({spokes:Array(String)}) AS dst"
    sql = window_sql(hub, ["src", "dst"], rank="dst") + kept_sql(["src", "dst"], past=False)
    read: dict[str, int] = {}
    for namespace, pairs in (("few", 500), ("many", 5_000)):
        scope = {"org": org, "ns": namespace}
        for insert in (_SPREAD_ROWS_SQL, _SPREAD_LINKS_SQL):
            await ch.execute(insert, params=scope | {"pairs": pairs, "step": 40})
        spokes = [f"spoke{i:05d}" for i in range(pairs)]
        tag = f"walk-window {namespace} {org}"
        with query_tag(tag):
            kept = await ch.query_all(sql, params=scope | {"top_k_per_hop": 20, "spokes": spokes})
        assert [(row["dst"], row["short"]) for row in kept] == [(spoke, 0) for spoke in spokes[:20]]
        read[namespace] = await _rows_read(ch, tag)
    # One index granule is the least a read can read; the bar is twice the small read.
    assert read["many"] <= 2 * max(read["few"], 8192), read
