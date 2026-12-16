"""`facts.list`, `facts.related` and a labeled walk serve a relation only while a live
row's current value states it, against ClickHouse. Each test writes in its own org and
reads what the handlers return; the relink pass is reported as having gone past every
namespace unless a test says otherwise.

The statements a relation read sends once the pass has gone past its namespace, and
the rows a list by subject reads, hold on every supported ClickHouse release: CI runs
the file on the oldest one too."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import naive_utc_now
from server.memory.domain.graph_relink import Cursor
from tests.integration._memory import retire_reversibly
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration.same_key._rows import (
    KEY,
    NS,
    USER,
    _follow_retirement,
    _legacy_stated,
    _stated,
)
from tests.integration.test_graph_links_at_current_value import (
    _VALUE_CHANGES,
    _accepted_proposal,
    _consolidated,
    _held_by,
    _restored,
    _retired_holding_a_carried_fact,
    _revised_to,
    _rolled_back,
)
from tests.integration.test_graph_walk_support import _rows_read

pytestmark = pytest.mark.oldest_clickhouse

# What the triple writer stores for each relation the tests state: the verb's stem.
PAIRS_WITH = ("alice", "pair_with", "bob")
MENTORS = ("alice", "mentor", "cara")
MANAGES = ("alice", "manag", "cara")
PARIS = ("user", "favourit_city", "paris")
SAID = "My favourite city is Paris"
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
    return unique_org("relation-support")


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


async def _set(
    org: str, key: str, value: str, *relations: tuple[str, str, str], **more: Any
) -> Any:
    """One `memory.set` stating `relations`, its graph projection landed."""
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
            relations=list(relations),
            **more,
        )
    )
    await after_write.drain()
    return out


async def _delete(org: str, key: str, **identity: Any) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    out = await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=NS, agent="bot", memory_key=key, **identity)
    )
    assert out.tombstoned


async def _list(org: str, **args: Any) -> Any:
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app.facts import handle_facts_list

    return await handle_facts_list(FactsListInput(org=org, namespace=NS, **args))


async def _listed(org: str, **args: Any) -> set[tuple[str, str, str]]:
    return {(r.subject, r.relation, r.object) for r in (await _list(org, **args)).rows}


async def _related(org: str, entity: str = "alice", **args: Any) -> set[str]:
    from server.memory.api.models_facts import FactsRelatedInput
    from server.memory.app.facts import handle_facts_related

    out = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=NS, entity=entity, **args)
    )
    return {r.entity for r in out.related}


async def _walked(org: str, seed: str = "alice", **args: Any) -> set[str]:
    """The entities a labeled `facts.traverse` from `seed` reaches, read anew."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts

    facts.reset_traverse_cache()
    args.setdefault("labeled", True)
    walk = await facts.handle_facts_traverse(
        FactsTraverseInput(org=org, namespace=NS, seed_entity=seed, **args)
    )
    return {n.entity for n in walk.nodes}


async def _until(read: Any, accept: Any) -> Any:
    """The first answer of `read()` that `accept` takes, or the last one after
    `_WAIT_S`."""
    deadline = asyncio.get_running_loop().time() + _WAIT_S
    while True:
        got = await read()
        if accept(got) or asyncio.get_running_loop().time() >= deadline:
            return got
        await asyncio.sleep(0.2)


async def _team(org: str) -> None:
    """Two rows, each stating one relation from alice."""
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ("alice", "pairs_with", "bob"))
    await _set(org, "mentoring", "Alice mentors Cara every Friday", ("alice", "mentors", "cara"))


async def test_a_deleted_memorys_relations_are_not_listed(org) -> None:
    # Fails when a relation outlives the only row that stated it: the list, the
    # neighbours and the sources of a deleted memory are still served.
    await _team(org)
    assert await _listed(org) == {PAIRS_WITH, MENTORS}
    assert await _related(org) == {"bob", "cara"}

    await _delete(org, "mentoring")
    assert await _listed(org) == {PAIRS_WITH}
    assert await _listed(org, subject="alice") == {PAIRS_WITH}
    assert await _listed(org, entity="alice", sort_by="recency") == {PAIRS_WITH}
    assert await _listed(org, relation="mentors") == set()
    assert await _listed(org, entity="cara") == set()
    assert await _related(org) == {"bob"}
    assert await _related(org, "cara") == set()
    (row,) = (await _list(org, include_sources=True, include_source_status=True)).rows
    assert row.source_keys == ["pairing"]
    assert [(s.memory_key, s.status) for s in row.sources] == [("pairing", "active")]
    assert row.stale is False


async def test_a_name_is_looked_up_under_every_spelling_a_row_can_store_it_in(org) -> None:
    # Fails when `facts.list` or `facts.related` under the support test looks a name up
    # under its canonical form alone: a writer keeps "repos" and "repo" as two names,
    # so a relation stored under one is a relation of the other name too, and it leaves
    # the reads with its row.
    uses, mirrors = ("repo", "use", "ci"), ("fork", "mirror", "repos")
    await _set(org, "build", "The repo uses CI", ("repo", "uses", "ci"))
    await _set(org, "forks", "A fork mirrors the repos", ("fork", "mirrors", "repos"))
    for name in ("repo", "repos"):
        assert await _listed(org, subject=name) == {uses}, name
        assert await _listed(org, object=name) == {mirrors}, name
        assert await _listed(org, entity=name) == {uses, mirrors}, name
        assert await _related(org, name) == {"ci", "fork"}, name

    await _delete(org, "build")
    assert await _listed(org, entity="repos") == {mirrors}
    assert await _listed(org, subject="repos") == set()
    assert await _related(org, "repo") == {"fork"}


async def test_a_relation_two_rows_state_is_listed_until_both_are_deleted(org) -> None:
    # Fails when a delete hides a relation a second row still states, when a deleted
    # row stays among its sources, or when a namespace whose relations all lost their
    # rows answers as a cut-off list.
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ("alice", "pairs_with", "bob"))
    await _set(org, "standup", "Alice pairs with Bob at standup", ("alice", "pairs_with", "bob"))
    (row,) = (await _list(org, include_sources=True)).rows
    assert row.source_keys == ["pairing", "standup"]

    await _delete(org, "pairing")
    (row,) = (await _list(org, include_sources=True)).rows
    assert ((row.subject, row.relation, row.object), row.source_keys) == (PAIRS_WITH, ["standup"])

    await _delete(org, "standup")
    out = await _list(org)
    assert (out.rows, out.truncated) == ([], False)
    assert await _related(org) == set()


async def test_a_relation_a_row_revised_away_is_not_served_after_its_other_source_is_deleted(
    org,
) -> None:
    # Fails when a row that no longer states a relation still supports it: the
    # relation stays open while another row states it, and no write ends it when that
    # row is deleted.
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app import after_write
    from server.memory.app.update import handle_memory_update_by_id

    written = await _set(
        org, "pairing", "Alice pairs with Bob on reviews", ("alice", "pairs_with", "bob")
    )
    await _set(org, "standup", "Alice pairs with Bob at standup", ("alice", "pairs_with", "bob"))
    out = await handle_memory_update_by_id(
        MemoryUpdateByIdInput(
            org=org, namespace=NS, memory_id=written.memory_id, value="Reviews are on Tuesday"
        )
    )
    assert out.updated
    await after_write.drain()
    (row,) = (await _list(org, include_sources=True)).rows
    assert ((row.subject, row.relation, row.object), row.source_keys) == (PAIRS_WITH, ["standup"])

    await _delete(org, "standup")
    assert await _listed(org) == set()
    assert await _walked(org) == set()


async def test_a_triple_the_winner_still_says_is_served_after_the_supersession(org, ch) -> None:
    # Fails when a relation the winner's text still states is read as the retired
    # row's alone, or the retired row's other relation is still served.
    lives, works = ("user", "live_in", "london"), ("user", "work_in", "london")
    loser = await _stated(
        ch, org, "s1", "I live in London and work in London", lives, also=(works,)
    )
    winner = await _stated(ch, org, "s2", "I live in Rome and work in London", extracted=False)
    await _follow_retirement(ch, org, loser, winner)
    assert await _listed(org) == {works, ("user", "live_in", "rome")}
    assert await _related(org, "user") == {"london", "rome"}


async def test_a_carried_relation_is_listed_right_after_the_revision(org, ch) -> None:
    # Fails when a revision that still states a relation, and does not name it again,
    # leaves it unserved until a later pass links it to the new value.
    row = await _stated(ch, org, "s1", SAID)
    assert await _listed(org) == {PARIS}
    await _revised_to("memory.update_by_id", org, row, SAID + ".")
    assert await _listed(org) == {PARIS}
    assert await _walked(org, "user") == {"paris"}


@pytest.mark.parametrize("op", _VALUE_CHANGES)
async def test_every_value_changing_op_leaves_the_rows_relations_served(
    org, ch, op, monkeypatch
) -> None:
    # Fails when an op gives a row a value whose relations the reads do not serve, or
    # serve a relation the row does not hold at that value.
    if op == "memory.restore":
        memory_id, winner = await _retired_holding_a_carried_fact(ch, org, monkeypatch)
        assert (await _restored(org, "s1", winner)).restored
    elif op == "namespace.rollback":
        # The revision the rollback undoes ended the relation, and a rollback restates
        # none: the row links it at the restored value and its interval stays ended.
        memory_id = await _rolled_back(ch, org)
        assert await _held_by(ch, org, memory_id) == {PARIS}
        assert await _listed(org) == set()
        return
    elif op == "memory.consolidate":
        memory_id = await _consolidated(ch, org)
    elif op == "memory.proposal_decide":
        memory_id = await _accepted_proposal(ch, org)
    else:
        row = await _stated(ch, org, "s1", SAID)
        await _revised_to(op, org, row, SAID + ".")
        memory_id = row["memory_id"]
    held = await _held_by(ch, org, memory_id)
    subjects = {"user", "alice"}

    async def served() -> set[tuple[str, str, str]]:
        return {t for t in await _listed(org) if t[0] in subjects}

    # A restore's winner keeps its own relation beside the restored row's.
    rock = {("alice", "like", "rock")} if op == "memory.restore" else set()
    assert await _until(served, lambda got: got == held | rock) == held | rock


async def test_a_labeled_walk_does_not_follow_a_deleted_rows_relation(org) -> None:
    # Fails when a walk over relations follows one whose only row was deleted, with or
    # without a relation filter.
    await _team(org)
    assert await _walked(org) == {"bob", "cara"}
    assert await _walked(org, relations=["mentors"], labeled=False) == {"cara"}

    await _delete(org, "mentoring")
    assert await _walked(org) == {"bob"}
    assert await _walked(org, relations=["mentors"], labeled=False) == set()
    assert await _walked(org, "cara") == set()


async def test_a_high_rows_relations_are_not_served(org) -> None:
    # Fails when a row marked `high` after it stated a relation still supports it: the
    # row is live and its link is at the value it holds.
    said = "Alice pairs with Bob on reviews"
    await _set(org, "pairing", said, ("alice", "pairs_with", "bob"))
    assert await _listed(org) == {PAIRS_WITH}

    await _set(org, "pairing", said, ("alice", "pairs_with", "bob"), sensitivity="high")
    assert await _listed(org) == set()
    assert await _related(org) == set()
    assert await _walked(org) == set()
    assert await _listed(org, as_of=naive_utc_now() - timedelta(days=1)) == set()


async def test_a_past_time_list_serves_an_ended_relation_of_a_live_row_and_none_of_a_deleted_row(
    org,
) -> None:
    # Fails when `as_of` serves a relation of a deleted row, holds a relation with a
    # recorded end to a row that states it now, or serves a relation with no recorded
    # end that no row states now.
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app import after_write
    from server.memory.app.update import handle_memory_update_by_id

    yesterday = naive_utc_now() - timedelta(days=1)
    team = await _set(
        org,
        "team",
        "Alice pairs with Bob and manages Cara",
        ("alice", "pairs_with", "bob"),
        ("alice", "manages", "cara"),
    )
    await _set(org, "coaching", "Alice coaches Dana on Mondays", ("alice", "coaches", "dana"))
    await _set(org, "lunch", "Alice lunches with Erin", ("alice", "lunches_with", "erin"))
    coaches, lunches = ("alice", "coach", "dana"), ("alice", "lunch_with", "erin")
    assert await _listed(org) == {PAIRS_WITH, MANAGES, coaches, lunches}

    # The revision drops one relation, which ends now; the row stays live.
    out = await handle_memory_update_by_id(
        MemoryUpdateByIdInput(
            org=org,
            namespace=NS,
            memory_id=team.memory_id,
            value="Alice pairs with Bob",
            relations=[("alice", "pairs_with", "bob")],
        )
    )
    assert out.updated
    await after_write.drain()
    # A second revision drops the coaching relation, and its row is then deleted.
    await _set(org, "coaching", "Mondays are for planning")
    await _delete(org, "coaching")
    await _delete(org, "lunch")
    assert await _listed(org) == {PAIRS_WITH}

    async def then() -> set[tuple[str, str, str]]:
        return await _listed(org, as_of=yesterday)

    # The ended relation of the live row is served at a time inside its interval once
    # its end is recorded; neither relation of a deleted row is served at any time.
    assert await _until(then, lambda got: MANAGES in got) == {PAIRS_WITH, MANAGES}
    assert await _related(org, as_of=yesterday) == {"bob", "cara"}
    assert await _walked(org, as_of=yesterday) == {"bob", "cara"}


async def test_a_redacted_versions_relation_is_not_served_at_a_past_time(org) -> None:
    # Fails when a relation only a redacted version stated is served at a past time:
    # the row is live and was not deleted, and its redacted text stated the relation.
    from server.memory.api.models_crud import MemoryRedactInput, MemoryUpdateByIdInput
    from server.memory.app import after_write
    from server.memory.app.curation import handle_memory_redact
    from server.memory.app.update import handle_memory_update_by_id

    yesterday = naive_utc_now() - timedelta(days=1)
    first = await _set(
        org,
        "team",
        "Alice pairs with Bob and manages Cara",
        ("alice", "pairs_with", "bob"),
        ("alice", "manages", "cara"),
    )
    out = await handle_memory_update_by_id(
        MemoryUpdateByIdInput(
            org=org,
            namespace=NS,
            memory_id=first.memory_id,
            value="Alice pairs with Bob",
            relations=[("alice", "pairs_with", "bob")],
        )
    )
    assert out.updated
    await after_write.drain()

    async def then() -> set[tuple[str, str, str]]:
        return await _listed(org, as_of=yesterday)

    assert await _until(then, lambda got: MANAGES in got) == {PAIRS_WITH, MANAGES}

    redacted = await handle_memory_redact(
        MemoryRedactInput(
            org=org, memory_id=first.memory_id, version=str(first.version), reason="a leak"
        )
    )
    assert redacted.redacted
    assert await _listed(org, as_of=yesterday) == {PAIRS_WITH}
    assert await _related(org, as_of=yesterday) == {"bob"}
    assert await _walked(org, as_of=yesterday) == {"bob"}


async def test_a_deleted_source_is_reported_deleted_where_the_rule_does_not_yet_apply(
    org, swept
) -> None:
    # Fails when a namespace whose older values are not linked yet is read by row
    # links, or when its deleted source reads as active and its relation as current.
    from server.memory.app import graph_support

    await _team(org)
    await _delete(org, "mentoring")
    assert await _listed(org) == {PAIRS_WITH}

    # The first sweep stands at this namespace: it has not gone past it.
    swept["cursor"] = Cursor(0, org, NS).text()
    graph_support.forget()
    rows = {
        (r.subject, r.relation, r.object): r
        for r in (await _list(org, include_sources=True, include_source_status=True)).rows
    }
    assert set(rows) == {PAIRS_WITH, MENTORS}
    gone, kept = rows[MENTORS], rows[PAIRS_WITH]
    assert ([(s.memory_key, s.status) for s in gone.sources], gone.stale) == (
        [("mentoring", "deleted")],
        True,
    )
    assert ([(s.memory_key, s.status) for s in kept.sources], kept.stale) == (
        [("pairing", "active")],
        False,
    )
    assert await _related(org) == {"bob", "cara"}
    assert await _walked(org) == {"bob", "cara"}


async def test_a_fact_of_a_legacy_row_and_a_deleted_row_is_served_once_relinked(org, ch) -> None:
    # Fails when a relation a row written before rows were linked still states is lost
    # with the deleted row that also stated it, after the relink pass linked the
    # older row.
    from server.memory.app.graph_relink import relink_namespace

    knows = ("alice", "know", "bob")
    await _legacy_stated(ch, org, "Alice knows Bob", knows, "legacy")
    await _stated(ch, org, "s2", "Alice knows Bob well", knows)
    assert await _listed(org) == {knows}
    await _delete(org, KEY, user_id=USER, session_id="s2")
    # Only the deleted row is linked to the relation until the pass reaches the other.
    assert await _listed(org) == set()

    await relink_namespace(ch, Cursor(0, org, NS))
    (row,) = (await _list(org, include_sources=True)).rows
    assert ((row.subject, row.relation, row.object), row.source_keys) == (knows, ["legacy"])


async def test_a_restored_rows_relations_are_listed_again(org) -> None:
    # Fails when a retirement ends a relation for good, or a restore leaves it unserved.
    from server.memory.api.models_crud import MemoryDeleteInput, MemoryRestoreInput
    from server.memory.app import after_write
    from server.memory.app.restore import handle_memory_restore

    await _set(org, "pairing", "Alice pairs with Bob on reviews", ("alice", "pairs_with", "bob"))
    await retire_reversibly(
        MemoryDeleteInput(org=org, namespace=NS, agent="bot", memory_key="pairing")
    )
    assert await _listed(org) == set()

    undone = await handle_memory_restore(
        MemoryRestoreInput(org=org, namespace=NS, agent="bot", memory_key="pairing")
    )
    assert undone.restored
    await after_write.drain()
    assert await _listed(org) == {PAIRS_WITH}


async def test_a_facet_relation_is_listed_without_a_row(org) -> None:
    # Fails when a relation stored only as facet edges, which no row is linked to, is
    # held to a row: every facet would leave the reads.
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app import after_write
    from server.memory.app.bulk_set import handle_memory_bulk_set

    entry = {"memory_key": "fix", "value": "Fixed the retry loop", "files": ["server/retry.py"]}
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=NS, agent="bot", entries=[entry])
    )
    await after_write.drain()
    facets = (await _list(org, provenance=["facet"])).rows
    assert facets and {r.provenance for r in facets} == {"facet"}
    listed = {(r.subject, r.relation, r.object) for r in facets}
    assert await _listed(org) == listed
    assert await _walked(org, facets[0].subject) == {r.object for r in facets}


async def test_a_list_right_after_a_write_on_another_process_reads_it(
    org, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a list or a neighbour read made inside the replication window after a
    # graph write another process served is not sequential: on a replica behind that
    # write it would miss the relation.
    import server.core.ch as ch_mod
    from server.memory.app import facts

    base_url = os.environ.get("LOOM_BASE_URL") or pytest.skip("needs LOOM_BASE_URL")
    sequential: list[bool] = []
    listed, neighbours = facts._facts_list, facts._facts_related

    async def list_read(input: Any) -> Any:
        sequential.append(ch_mod.sequential_reads_active())
        return await listed(input)

    async def related_read(input: Any) -> Any:
        sequential.append(ch_mod.sequential_reads_active())
        return await neighbours(input)

    monkeypatch.setattr(facts, "_facts_list", list_read)
    monkeypatch.setattr(facts, "_facts_related", related_read)
    assert await _listed(org) == set()
    assert sequential == [False]  # no graph write in this namespace yet

    body = {
        "org": org,
        "namespace": NS,
        "agent": "bot",
        "memory_key": "pairing",
        "value": "Alice pairs with Bob on reviews",
        "relations": [["alice", "pairs_with", "bob"]],
    }
    async with httpx.AsyncClient(base_url=base_url, timeout=60.0) as http:
        answer = await past_rate_limit(lambda: http.post("/v1/memory.set", json=body))
    assert answer.status_code == 200, answer.text

    assert await _listed(org) == {PAIRS_WITH}
    assert await _related(org) == {"bob"}
    assert sequential[1:] == [True, True]


async def test_no_list_returns_a_relation_whose_only_row_was_deleted_before_it_began(org) -> None:
    # Fails when a list that begins after a delete answered still returns the deleted
    # row's relation.
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app import after_write
    from server.memory.app.bulk_set import handle_memory_bulk_set

    spokes = [f"spoke{i:02d}" for i in range(40)]
    entries = [
        {
            "memory_key": f"k-{spoke}",
            "value": f"Alice files report {spoke}",
            "relations": [("alice", "files", spoke)],
        }
        for spoke in spokes
    ]
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=NS, agent="bot", entries=entries)
    )
    await after_write.drain()

    async def objects(**args: Any) -> set[str]:
        return {t[2] for t in await _listed(org, limit=100, **args)}

    assert await objects() == set(spokes)
    deleted: set[str] = set()

    async def delete(spoke: str) -> set[str]:
        await _delete(org, f"k-{spoke}")
        deleted.add(spoke)
        return set()

    async def read(**args: Any) -> set[str]:
        gone = set(deleted)  # answered before this list began
        return gone & await objects(**args)

    # Forty deletes and forty lists of one namespace, eight calls at a time, the lists
    # by turns of the whole namespace and by subject.
    served: set[str] = set()
    for at in range(0, len(spokes), 4):
        calls = [
            call
            for n, spoke in enumerate(spokes[at : at + 4])
            for call in (delete(spoke), read(**({"subject": "alice"} if n % 2 else {})))
        ]
        served = served.union(*await asyncio.gather(*calls))
    assert served == set()
    out = await _list(org, limit=100)
    assert (out.rows, out.truncated) == ([], False)


# One part of `loom.memory`: a version row of each (key, id, hash, deleted) given, under
# the agent `bot`, the user `-` and the session `-`.
_VERSIONS_SQL = """
    INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,
                             memory_type, value, version, memory_id, content_sha256,
                             tombstoned_at)
    SELECT {org:String}, {ns:String}, 'bot', '-', '-', r.1, 'semantic', '"x"', 1, r.2, r.3,
           if(r.4, now(), NULL)
    FROM (SELECT arrayJoin({rows:Array(Tuple(String, UUID, String, UInt8))}) AS r)"""


async def _rows_stating(
    ch: Any,
    org: str,
    namespace: str,
    stated: list[tuple[str, str, int, bool]],
    *,
    every: int = 1,
    linked: bool = True,
    to_alice: tuple[str, ...] = (),
) -> None:
    """One row a relation of `alice`: its (other end, relation, `co_occur`, whether the
    row is tombstoned). `alice` is the subject, or the object of a relation named in
    `to_alice`. The i-th row's id is the number `i * every + 1` and its hash the number
    `i * every`. With `linked` each relation is linked to its row at the row's value."""
    now = naive_utc_now()
    scope = {"org": org, "namespace": namespace}
    rows = [
        (f"k/{i:03d}", str(uuid.UUID(int=i * every + 1)), f"{i * every:064x}", int(gone))
        for i, (*_, gone) in enumerate(stated)
    ]
    await ch.execute(_VERSIONS_SQL, params={"org": org, "ns": namespace, "rows": rows})
    fact = [
        {"subject": thing, "relation": verb, "object": "alice"}
        if verb in to_alice
        else {"subject": "alice", "relation": verb, "object": thing}
        for thing, verb, *_ in stated
    ]
    if linked:
        await ch.insert(
            "loom.entity_triple_rows",
            [
                scope
                | named
                | {"memory_id": mid, "user_id": "-", "content_sha256": sha, "inferred": False}
                | {"agent": "bot", "session_id": "-", "memory_key": key}
                for named, (key, mid, sha, _) in zip(fact, rows, strict=True)
            ],
        )
    await ch.insert(
        "loom.entity_triples",
        [
            scope | named | {"co_occur": weight, "last_seen": now, "seen_at": now}
            for named, (_, _, weight, _) in zip(fact, stated, strict=True)
        ],
    )


async def _ranked(
    ch: Any, org: str, namespace: str, deleted: list[bool], *, every: int = 1, linked: bool = True
) -> list[str]:
    """One relation of `alice` a row (`_rows_stating`), strongest first; `deleted[i]`
    says the i-th row is tombstoned. Returns the objects."""
    objects = [f"thing{i:03d}" for i in range(len(deleted))]
    stated = [
        (thing, "own", len(deleted) - i, gone)
        for i, (thing, gone) in enumerate(zip(objects, deleted, strict=True))
    ]
    await _rows_stating(ch, org, namespace, stated, every=every, linked=linked)
    return objects


async def test_a_list_of_the_whole_namespace_tests_a_bounded_run_of_candidates(org, ch) -> None:
    # Fails when a list with no filter answers a page from fewer candidates than it
    # may test, tests the whole namespace, or reports a cut-off answer as complete;
    # and when a list by subject is not exact past that bound.
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app.facts import handle_facts_list

    async def page(namespace: str, **args: Any) -> tuple[list[str], bool]:
        out = await handle_facts_list(FactsListInput(org=org, namespace=namespace, limit=1, **args))
        return [r.object for r in out.rows], out.truncated

    # A page of one tests the first 8 candidates, then the first 100. Here the only
    # supported relation is the 21st of 21: the second read finds it and no more.
    near = await _ranked(ch, org, "near", [True] * 20 + [False])
    assert await page("near") == ([near[20]], False)
    # Here it is the 115th of 120: the second read stops at the 100th candidate.
    far = await _ranked(ch, org, "far", [True] * 114 + [False] + [True] * 5)
    assert await page("far") == ([], True)
    assert await page("far", subject="alice") == ([far[114]], False)
    assert await page("far", relation="owns") == ([far[114]], False)


async def test_the_neighbours_of_an_entity_are_tested_from_its_strongest(
    org, ch, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when `facts.related` tests the relations of every neighbour an entity has,
    # so the read of a hub grows with the hub, or answers from its strongest neighbours
    # while a neighbour past them could outrank one it keeps.
    from server.memory.api.models_facts import FactsRelatedInput
    from server.memory.app.facts import handle_facts_related
    from server.observability import metrics

    again: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: again.append(op))

    async def strongest(namespace: str) -> tuple[list[tuple[str, int]], list[str]]:
        again.clear()
        out = await handle_facts_related(
            FactsRelatedInput(org=org, namespace=namespace, entity="alice", top_k=1)
        )
        return [(r.entity, r.co_occur) for r in out.related], list(again)

    def stated(n: int, weight: int, gone: bool, verb: str = "own") -> tuple[str, str, int, bool]:
        return (f"thing{n:02d}", verb, weight, gone)

    # One neighbour is asked for, so the read tests the relations of the four strongest
    # neighbours. Here the two strongest lost their rows and the two after them are
    # live: one read.
    await _rows_stating(ch, org, "near", [stated(n, 20 - n, n < 2) for n in range(12)])
    assert await strongest("near") == ([("thing02", 18)], [])
    # Equal weights rank by name, in the window and in the answer.
    await _rows_stating(ch, org, "level", [stated(n, 1, n < 2) for n in range(12)])
    assert await strongest("level") == ([("thing02", 1)], [])
    # Every neighbour of the window lost its row: the read is made again with every
    # relation tested and finds the ninth.
    await _rows_stating(ch, org, "far", [stated(n, 20 - n, n < 8) for n in range(12)])
    assert await strongest("far") == ([("thing08", 12)], ["facts.related"])
    # The two strongest neighbours each keep a weak relation and lost a strong one.
    # What they keep weighs less than the ninth neighbour, so the window is no answer.
    weakened = [
        stated(0, 30, True),
        stated(0, 1, False, "like"),
        stated(1, 29, True),
        stated(1, 1, False, "like"),
    ]
    rest = [stated(n, 20 - n, n < 8) for n in range(2, 12)]
    await _rows_stating(ch, org, "weakened", [*weakened, *rest])
    assert await strongest("weakened") == ([("thing08", 12)], ["facts.related"])


async def _neighbours(org: str, namespace: str, top_k: int = 1) -> list[tuple[str, int, str]]:
    """The (neighbour, `co_occur`, `role`) rows `facts.related` answers for `alice`."""
    from server.memory.api.models_facts import FactsRelatedInput
    from server.memory.app.facts import handle_facts_related

    out = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=namespace, entity="alice", top_k=top_k)
    )
    return [(r.entity, r.co_occur, r.role) for r in out.related]


def _before_the_sweep(swept: dict[str, str], org: str, namespace: str) -> None:
    """The relink worker's first sweep stands at `namespace`: it has not gone past it."""
    from server.memory.app import graph_support

    swept["cursor"] = Cursor(0, org, namespace).text()
    graph_support.forget()


async def test_a_neighbour_on_both_sides_is_ranked_by_the_sum_of_both(
    org, ch, swept, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when `facts.related` ranks each side of a neighbour apart and cuts the rows
    # before it sums the two: bob, whose one side outweighs either side of ann, is
    # answered in place of ann, whose two sides outweigh bob.
    from server.observability import metrics

    again: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: again.append(op))

    async def strongest(namespace: str) -> tuple[list[tuple[str, int, str]], list[str]]:
        again.clear()
        return await _neighbours(org, namespace), list(again)

    # `alice own bob` 5, `alice like ann` 4, `ann know alice` 3.
    three = [("bob", "own", 5, False), ("ann", "like", 4, False), ("ann", "know", 3, False)]
    ann = [("ann", 7, "both")]

    # Every row is live: the window answers.
    await _rows_stating(ch, org, "live", three, to_alice=("know",))
    assert await strongest("live") == (ann, [])
    # Eight stronger neighbours lost their rows, so none of the window's four keeps its
    # place: the read is made again, once, with every relation tested.
    gone = [(f"thing{n:02d}", "own", 20 - n, True) for n in range(8)]
    await _rows_stating(ch, org, "retired", [*gone, *three], to_alice=("know",))
    assert await strongest("retired") == (ann, ["facts.related"])
    # The sweep has not gone past this namespace, whose relations no link names: the
    # read tests none.
    await _rows_stating(ch, org, "unswept", three, to_alice=("know",), linked=False)
    _before_the_sweep(swept, org, "unswept")
    assert await strongest("unswept") == (ann, [])


async def test_the_first_neighbour_is_the_first_of_a_longer_answer(org, ch, swept) -> None:
    # Fails when the cut falls between the two sides of a neighbour: a read of one
    # neighbour answers ann with the sum and the `role` of its stronger side, which is
    # not the first row of a read of three.
    stated = [
        ("ann", "like", 5, False),
        ("ann", "know", 1, False),
        ("bob", "own", 3, False),
        ("cara", "own", 2, False),
    ]
    three = [("ann", 6, "both"), ("bob", 3, "object"), ("cara", 2, "object")]
    await _rows_stating(ch, org, "linked", stated, to_alice=("know",))
    assert await _neighbours(org, "linked", 3) == three
    assert await _neighbours(org, "linked", 1) == three[:1]
    await _rows_stating(ch, org, "unlinked", stated, to_alice=("know",), linked=False)
    _before_the_sweep(swept, org, "unlinked")
    assert await _neighbours(org, "unlinked", 3) == three
    assert await _neighbours(org, "unlinked", 1) == three[:1]


async def test_a_neighbour_one_side_of_which_lost_its_row_keeps_the_other_alone(org, ch) -> None:
    # Fails when a neighbour is given the sum or the `both` of a relation no live row
    # states: `alice like ann` lost its row, so ann is the subject of what is left.
    stated = [("ann", "like", 4, True), ("ann", "know", 3, False), ("bob", "own", 2, False)]
    await _rows_stating(ch, org, "one-side", stated, to_alice=("know",))
    assert await _neighbours(org, "one-side", 2) == [("ann", 3, "subject"), ("bob", 2, "object")]


async def test_a_list_by_subject_reads_no_more_link_rows_as_the_namespace_grows(org, ch) -> None:
    # Fails when the support test of a list filtered by a name reads the namespace's
    # links and not those of the relations the name has.
    from server.core.ch import query_tag
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app.facts import handle_facts_list

    async def fill(namespace: str, links: int) -> None:
        # One part of `links` links in the order the table stores them, by row id:
        # alice's twenty spread evenly among those of relations no read asks for.
        every = links // 20
        await _ranked(ch, org, namespace, [False] * 20, every=every, linked=False)
        await ch.execute(
            """
            INSERT INTO loom.entity_triple_rows
                (org, namespace, memory_id, user_id, content_sha256, subject, relation,
                 object, inferred, agent, session_id, memory_key)
            SELECT {org:String}, {ns:String},
                   toUUID(concat('00000000-0000-0000-0000-',
                                 leftPad(lower(hex(number + 1)), 12, '0'))),
                   '-', leftPad(lower(hex(number)), 64, '0'),
                   if(hers, 'alice', concat('m', toString(number))), 'own',
                   if(hers, concat('thing', leftPad(toString(nth), 3, '0')),
                      concat('n', toString(number))),
                   false, 'bot', '-',
                   if(hers, concat('k/', leftPad(toString(nth), 3, '0')),
                      concat('other/', toString(number)))
            FROM (
                SELECT number, intDiv(number, {every:UInt64}) AS nth,
                       number % {every:UInt64} = 0 AS hers
                FROM numbers({links:UInt64})
            )""",
            params={"org": org, "ns": namespace, "links": links, "every": every},
        )

    async def read(namespace: str) -> tuple[int, int]:
        tag = f"relation-support {namespace} {org}"
        with query_tag(tag):
            out = await handle_facts_list(
                FactsListInput(org=org, namespace=namespace, subject="alice")
            )
        return await _rows_read(ch, tag), len(out.rows)

    await fill("small", 40_000)
    await fill("large", 400_000)
    small, small_listed = await read("small")
    large, large_listed = await read("large")
    assert (small_listed, large_listed) == (20, 20)
    # One index granule is the least a read can read; the bar is twice the small read.
    assert large <= 2 * max(small, 8192), (small, large)
