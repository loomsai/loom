"""Row links against ClickHouse: every relation a live row holds has a link at the
row's current value (`loom.entity_triple_rows`), whichever write gave it that value."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.hashing import sha256_value
from server.operations.base import Role
from tests.integration._resources import unique_org
from tests.integration.same_key._rows import (
    KEY,
    NS,
    USER,
    _bulk_in,
    _follow_retirement,
    _mutations_done,
    _open_cities,
    _open_facts,
    _past,
    _recorded_reconcile,
    _retire,
    _retry_one,
    _revise,
    _stated,
)

# What the triple writer stores for "favourite_city" and "work_at".
PARIS = ("user", "favourit_city", "paris")
ACME = ("user", "work_at", "acme")
JAZZ = ("alice", "like", "jazz")
# A value, and the same statement with a full stop: a revision that still states it.
SAID = "My favourite city is Paris"
SAID_AGAIN = "My favourite city is Paris."


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("row-links")


async def _links(ch: Any, org: str, memory_id: Any) -> list[dict[str, Any]]:
    """Every link of the row, as stored, in the table's order."""
    rows = await ch.query_all(
        "SELECT org, namespace, toString(memory_id) AS id, user_id,"
        " toString(content_sha256) AS sha, subject, relation, object, inferred"
        " FROM loom.entity_triple_rows FINAL"
        " WHERE org = {org:String} AND memory_id = {id:UUID}"
        " ORDER BY sha, subject, relation, object, inferred"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "id": str(memory_id)},
    )
    return [
        {
            "org": r["org"],
            "namespace": r["namespace"],
            "memory_id": r["id"],
            "user_id": r["user_id"],
            "content_sha256": r["sha"],
            "subject": r["subject"],
            "relation": r["relation"],
            "object": r["object"],
            "inferred": bool(r["inferred"]),
        }
        for r in rows
    ]


async def _linked_at(ch: Any, org: str, memory_id: Any, value: str) -> set[tuple]:
    """(triple, inferred) of the row's links at the value `value`."""
    return {
        ((r["subject"], r["relation"], r["object"]), bool(r["inferred"]))
        for r in await _links(ch, org, memory_id)
        if r["content_sha256"] == sha256_value(value)
    }


async def _head(ch: Any, org: str, memory_id: Any) -> dict[str, Any]:
    (row,) = await ch.query_all(
        "SELECT toString(content_sha256) AS sha, status FROM loom.memory FINAL"
        " WHERE org = {org:String} AND memory_id = {id:UUID}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "id": str(memory_id)},
    )
    return row


async def _revised_to(path: str, org: str, row: dict[str, Any], value: str) -> None:
    """`value` written over `row` by the op `path`, naming no relation, its projections
    drained."""
    from server.memory.app import after_write

    if path == "memory.bulk_set":
        await _bulk_in(org, row["session_id"], {"memory_key": KEY, "value": value})
    else:
        await _revise(path, org, row, value)
    await after_write.drain()


_REVISIONS = ["memory.set", "memory.update", "memory.update_by_id", "memory.bulk_set"]


@pytest.mark.parametrize("path", _REVISIONS)
async def test_a_relation_a_revision_carries_is_linked_at_the_new_value(ch, org, path) -> None:
    # Fails when the reconcile judges the relation carried and leaves its only link at
    # the replaced value, or writes the carried link with another writer or kind.
    row = await _stated(ch, org, "s1", SAID)
    await _revised_to(path, org, row, SAID_AGAIN)
    assert (await _head(ch, org, row["memory_id"]))["sha"] == sha256_value(SAID_AGAIN)
    link = {
        "org": org,
        "namespace": NS,
        "memory_id": str(row["memory_id"]),
        "user_id": USER,
        "subject": PARIS[0],
        "relation": PARIS[1],
        "object": PARIS[2],
        "inferred": False,
    }
    assert await _links(ch, org, row["memory_id"]) == sorted(
        ({**link, "content_sha256": sha256_value(v)} for v in (SAID, SAID_AGAIN)),
        key=lambda r: r["content_sha256"],
    )
    assert await _open_cities(ch, org, {"paris"}) == {"paris"}


async def test_a_carried_inferred_link_stays_inferred(ch, org) -> None:
    # Fails when a link the follow wrote for the row is carried as one its extractor stated.
    paris = await _stated(ch, org, "s1", "I currently live in Paris")
    london = await _stated(ch, org, "s2", "I currently live in London", extracted=False)
    await _follow_retirement(ch, org, paris, london)
    successor = (("user", "favourit_city", "london"), True)
    assert await _linked_at(ch, org, london["memory_id"], "I currently live in London") == {
        successor
    }
    await _revised_to("memory.update_by_id", org, london, "I currently live in London.")
    assert await _linked_at(ch, org, london["memory_id"], "I currently live in London.") == {
        successor
    }


async def test_a_relation_a_revision_drops_is_not_linked_at_the_new_value(ch, org) -> None:
    # Fails when a revision links at its new value a relation that value no longer
    # states. The relation it still states is linked there, so the reconcile ran.
    both = "My favourite city is Paris. I work at Acme."
    row = await _stated(ch, org, "s1", both, PARIS, also=(ACME,))
    assert await _linked_at(ch, org, row["memory_id"], both) == {(PARIS, False), (ACME, False)}
    await _revised_to("memory.update_by_id", org, row, "I work at Acme.")
    assert await _linked_at(ch, org, row["memory_id"], "I work at Acme.") == {(ACME, False)}
    assert await _open_cities(ch, org, {"acme"}) == {"acme"}
    # Nothing is deleted: the replaced value keeps the links it was written with.
    assert await _linked_at(ch, org, row["memory_id"], both) == {(PARIS, False), (ACME, False)}


async def test_a_relation_the_new_text_denies_is_not_carried(ch, org) -> None:
    # Fails when a value that names the object in a denial is linked to the relation.
    row = await _stated(ch, org, "s1", SAID)
    denied = "My favourite city is not Paris."
    await _revised_to("memory.update_by_id", org, row, denied)
    # The close of the relation is the reconcile's: once it landed, the links are final.
    await _mutations_done(ch, org)
    assert await _open_cities(ch, org, set()) == set()
    assert await _linked_at(ch, org, row["memory_id"], denied) == set()
    assert await _linked_at(ch, org, row["memory_id"], SAID) == {(PARIS, False)}


async def test_a_revision_that_carries_nothing_inserts_no_link(ch, org, monkeypatch) -> None:
    # Fails when a revision with nothing to carry issues an insert of links.
    row = await _stated(ch, org, "s1", SAID)
    insert, tables = ch.insert, []

    async def counted(table: str, rows: Any, **kw: Any) -> Any:
        tables.append(table)
        return await insert(table, rows, **kw)

    monkeypatch.setattr(ch, "insert", counted)
    await _revised_to("memory.update_by_id", org, row, "My favourite city is Rome now")
    assert "loom.memory" in tables  # the revision's own row went through this client
    assert "loom.entity_triple_rows" not in tables


async def test_a_triple_the_winner_still_says_is_linked_to_the_winner(ch, org) -> None:
    # Fails when the follow keeps a triple open for the winner's text and leaves it
    # linked only to the retired row.
    lives, works = ("user", "live_in", "london"), ("user", "work_in", "london")
    loser = await _stated(
        ch, org, "s1", "I live in London and work in London", lives, also=(works,)
    )
    said = "I live in Rome and work in London"
    winner = await _stated(ch, org, "s2", said, extracted=False)
    await _follow_retirement(ch, org, loser, winner)
    stored = await _links(ch, org, winner["memory_id"])
    assert {
        "org": org,
        "namespace": NS,
        "memory_id": str(winner["memory_id"]),
        "user_id": USER,
        "content_sha256": sha256_value(said),
        "subject": "user",
        "relation": "work_in",
        "object": "london",
        "inferred": True,
    } in stored
    # The value it replaced is not the winner's: only the successor and the kept triple.
    assert await _linked_at(ch, org, winner["memory_id"], said) == {
        (works, True),
        (("user", "live_in", "rome"), True),
    }
    want = {("live_in", "rome"), ("work_in", "london")}
    assert await _open_facts(ch, org, want) == want


async def test_a_follow_that_keeps_nothing_links_nothing_to_the_winner(ch, org) -> None:
    # Fails when a winner gets a link to a triple of the loser's that it does not keep.
    paris = await _stated(ch, org, "s1", "My favourite city is Paris")
    london = await _stated(ch, org, "s2", "My favourite city is London")
    await _follow_retirement(ch, org, paris, london)
    assert await _open_cities(ch, org, {"london"}) == {"london"}  # the follow ran
    # Its own fact, as its extractor stated it and as the follow's successor.
    stated = ("user", "favourit_city", "london")
    assert await _linked_at(ch, org, london["memory_id"], "My favourite city is London") == {
        (stated, False),
        (stated, True),
    }


async def _facet_rows(ch: Any, org: str) -> dict[str, dict[str, Any]]:
    rows = await ch.query_all(
        "SELECT memory_key, toString(memory_id) AS id, toString(content_sha256) AS sha"
        " FROM loom.memory FINAL WHERE org = {org:String}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org},
    )
    return {r["memory_key"]: r for r in rows}


async def test_a_facet_link_closes_no_facet_edge(ch, org) -> None:
    # Fails when this build links a facet edge to a row, or when a row linked to one
    # (as a later build links it) closes the edge by a revision that stops naming it.
    from server.memory.app.projections import triple_row_link
    from server.memory.domain.triples_follow_rows import SortKey

    facet = ("bot", "about", "travel")
    await _bulk_in(
        org, "s1", {"memory_key": "trip", "value": "Notes on the spring trip", "topics": ["travel"]}
    )
    await _bulk_in(
        org,
        "s2",
        {"memory_key": "visa", "value": "Visa rules for the autumn", "topics": ["travel"]},
    )
    rows = await _facet_rows(ch, org)
    for key in ("trip", "visa"):
        assert await _links(ch, org, rows[key]["id"]) == []
    trip = rows["trip"]
    link = triple_row_link(
        org, NS, trip["id"], trip["sha"], facet, key=SortKey("bot", USER, "s1", "trip")
    )
    await ch.insert("loom.entity_triple_rows", [link])
    assert await _linked_at(ch, org, trip["id"], "Notes on the spring trip") == {(facet, False)}
    # The linked row is revised to a value that names no topic.
    revised = "Notes on the spring budget"
    await _bulk_in(org, "s1", {"memory_key": "trip", "value": revised})
    await _mutations_done(ch, org)
    assert (await _facet_rows(ch, org))["trip"]["sha"] == sha256_value(revised)
    assert await _linked_at(ch, org, trip["id"], revised) == set()
    assert await _open_cities(ch, org, {"travel"}) == {"travel"}


async def test_a_revision_links_only_the_rows_it_revised(ch, org, monkeypatch) -> None:
    # Fails when the reconcile of one row's revision writes the link another row lacks
    # for a relation both hold.
    from server.memory.app import triple_projections

    async def no_links(*a: Any, **k: Any) -> None:
        return None

    other = await _stated(ch, org, "s1", SAID)
    row = await _stated(ch, org, "s2", SAID)
    with monkeypatch.context() as unlinked:
        unlinked.setattr(triple_projections, "link_rows", no_links)
        await _revised_to("memory.update_by_id", org, other, SAID_AGAIN)
    await _revised_to("memory.update_by_id", org, row, SAID_AGAIN)
    assert await _linked_at(ch, org, row["memory_id"], SAID_AGAIN) == {(PARIS, False)}
    assert await _linked_at(ch, org, other["memory_id"], SAID_AGAIN) == set()
    # The other row still holds the relation, by its link at the value it replaced.
    assert PARIS in await _held_by(ch, org, other["memory_id"])


async def _restored(org: str, session: str, superseded_by: Any) -> Any:
    from server.memory.api.models_crud import MemoryRestoreInput
    from server.memory.app import after_write
    from server.memory.app.restore import handle_memory_restore

    out = await handle_memory_restore(
        MemoryRestoreInput(
            org=org,
            namespace=NS,
            agent="bot",
            user_id=USER,
            session_id=session,
            memory_key=KEY,
            if_superseded_by=str(superseded_by),
        )
    )
    await after_write.drain()
    return out


async def _retired_holding_a_carried_fact(ch: Any, org: str, monkeypatch: Any) -> tuple[str, str]:
    """A row that states `JAZZ`, revised to the same statement by a write that linked
    nothing at the new value (as a build that links no carried relation writes it),
    then retired behind a row that says otherwise. Returns its id and its winner's."""
    from server.memory.app import triple_projections
    from server.memory.app.triple_follow import follow_row_supersessions

    async def no_links(*a: Any, **k: Any) -> None:
        return None

    await _revise("memory.set", org, {"session_id": "s1"}, "Alice likes jazz", (JAZZ,))
    (row,) = await ch.query_all(
        "SELECT toString(memory_id) AS memory_id, session_id FROM loom.memory FINAL"
        " WHERE org = {org:String} SETTINGS select_sequential_consistency = 1",
        params={"org": org},
    )
    with monkeypatch.context() as unlinked:
        unlinked.setattr(triple_projections, "link_rows", no_links)
        await _revised_to("memory.update_by_id", org, row, "Alice likes jazz.")
    assert await _linked_at(ch, org, row["memory_id"], "Alice likes jazz") == {(JAZZ, False)}
    assert await _linked_at(ch, org, row["memory_id"], "Alice likes jazz.") == set()
    winner = await _retire(ch, org, "Alice likes rock", _past(), "s2")
    scope = SimpleNamespace(org=org, namespace=NS)
    await follow_row_supersessions(scope, [(row["memory_id"], winner)], ch=ch)
    await _mutations_done(ch, org)
    # The follow closed jazz and wrote rock in its place.
    assert await _open_facts(ch, org, {("like", "rock")}) == {("like", "rock")}
    return row["memory_id"], winner


async def test_a_restore_links_what_it_restates(ch, org, monkeypatch) -> None:
    # Fails when a restore opens a relation again for a row whose restored value has
    # no link to it.
    memory_id, winner = await _retired_holding_a_carried_fact(ch, org, monkeypatch)
    out = await _restored(org, "s1", winner)
    assert out.restored
    await _mutations_done(ch, org)
    assert await _linked_at(ch, org, memory_id, "Alice likes jazz.") == {(JAZZ, False)}
    want = {("like", "jazz"), ("like", "rock")}
    assert await _open_facts(ch, org, want) == want


async def _held_by(ch: Any, org: str, memory_id: Any) -> set[tuple]:
    """The relations the row holds now, by the rule every close reads."""
    from server.memory.app import graph_holders
    from server.memory.app.triple_projections import linked_triples

    scope = SimpleNamespace(org=org, namespace=NS)
    linked = await linked_triples(scope, [str(memory_id)], ch=ch)
    return set(
        await graph_holders.stated_by_live_rows(org, NS, linked, ch=ch, rows=[str(memory_id)])
    )


def _sign_in(org: str, subject: str = "row-links", role: Role = Role.ADMIN) -> None:
    set_current_auth(
        AuthInfo(
            subject=subject, org=org, namespaces=(NS,), roles=(role,), is_service_account=False
        )
    )


async def _rolled_back(ch: Any, org: str) -> str:
    """A row that states `PARIS`, revised to a value that drops it, then rolled back by
    `namespace.rollback` to the value that states it. Returns its id."""
    from server.identity.api.models import NamespaceRollbackInput
    from server.identity.app.namespace_rollback import handle_namespace_rollback

    await _revise("memory.set", org, {"session_id": "s1"}, SAID, (PARIS,))
    (row,) = await ch.query_all(
        "SELECT toString(memory_id) AS memory_id, session_id FROM loom.memory FINAL"
        " WHERE org = {org:String} SETTINGS select_sequential_consistency = 1",
        params={"org": org},
    )
    # Versions are dated to the nanosecond; the rollback's `as_of` to the second.
    await asyncio.sleep(1.1)
    as_of = datetime.now(UTC)
    await asyncio.sleep(1.1)
    await _revised_to("memory.update_by_id", org, row, "My favourite city is Rome now")
    assert await _linked_at(ch, org, row["memory_id"], "My favourite city is Rome now") == set()
    _sign_in(org)  # the rollback names its caller in the audit row
    try:
        await handle_namespace_rollback(
            NamespaceRollbackInput(
                org=org, namespace=NS, as_of=as_of, dry_run=False, memory_keys=[KEY]
            )
        )
    finally:
        set_current_auth(None)
    return row["memory_id"]


async def _consolidated(ch: Any, org: str) -> str:
    """A row at the canonical session that states `JAZZ`, merged with another row into a
    summary written over it that still says so. Returns its id."""
    from server.embedding import get_embedder
    from server.memory.api.models_admin import MemoryConsolidateInput
    from server.memory.app import consolidate

    member = await _stated(ch, org, "-", "Alice likes jazz", JAZZ)
    await _stated(ch, org, "s2", "Alice likes jazz a lot", extracted=False)
    cluster = await ch.query_all(
        "SELECT * REPLACE (toString(memory_id) AS memory_id) FROM loom.memory FINAL"
        " WHERE org = {org:String} ORDER BY created_at, session_id"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org},
    )
    written = await consolidate._write_canonical(
        ch,
        MemoryConsolidateInput(org=org, namespace=NS, agent="bot", user_id=USER),
        get_embedder(),
        cluster,
        canonical_key=KEY,
        canonical_value="Alice likes jazz.",
        now_naive=datetime.now(UTC).replace(tzinfo=None),
        claimed=set(),
    )
    assert str(written["memory_id"]) == str(member["memory_id"])
    return str(member["memory_id"])


async def _accepted_proposal(ch: Any, org: str) -> str:
    """A proposal that names `PARIS`, accepted as it was read. Returns its id."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_proposals import MemoryProposalDecideInput
    from server.memory.app import after_write
    from server.memory.app.proposals_ops import handle_memory_proposal_decide
    from server.memory.app.write import handle_memory_set

    _sign_in(org, "row-links-proposer", Role.WRITER)  # a proposal names its proposer
    try:
        await handle_memory_set(
            MemorySetInput(
                org=org,
                namespace=NS,
                agent="bot",
                user_id=USER,
                session_id="s1",
                memory_key=KEY,
                value=SAID,
                relations=[PARIS],
                proposed=True,
            )
        )
    finally:
        set_current_auth(None)
    await after_write.drain()
    (row,) = await ch.query_all(
        "SELECT toString(memory_id) AS memory_id FROM loom.memory FINAL"
        " WHERE org = {org:String} SETTINGS select_sequential_consistency = 1",
        params={"org": org},
    )
    _sign_in(org)  # a person administering the namespace accepts
    try:
        out = await handle_memory_proposal_decide(
            MemoryProposalDecideInput(
                org=org,
                namespace=NS,
                memory_keys=[KEY],
                decision="accept",
                approved_sha256={KEY: sha256_value(SAID)},
            )
        )
    finally:
        set_current_auth(None)
    assert out.decided == 1, out.results
    await after_write.drain()
    return row["memory_id"]


_VALUE_CHANGES = [
    *_REVISIONS,
    "memory.restore",
    "namespace.rollback",
    "memory.proposal_decide",
    "memory.consolidate",
]


@pytest.mark.parametrize("op", _VALUE_CHANGES)
async def test_every_value_changing_op_links_the_relations_its_new_value_states(
    ch, org, op, monkeypatch
) -> None:
    # Fails when an op gives a row a value that holds a relation the row does not link
    # at that value: each case but proposal acceptance leaves the row holding one it did
    # not name again; an accepted proposal holds none and has no link.
    if op == "memory.restore":
        memory_id, winner = await _retired_holding_a_carried_fact(ch, org, monkeypatch)
        assert (await _restored(org, "s1", winner)).restored
        value, holds = "Alice likes jazz.", JAZZ
    elif op == "namespace.rollback":
        memory_id, value, holds = await _rolled_back(ch, org), SAID, PARIS
    elif op == "memory.consolidate":
        memory_id, value, holds = await _consolidated(ch, org), "Alice likes jazz.", JAZZ
    elif op == "memory.proposal_decide":
        # Accepting keeps the value and states nothing: the row holds no relation.
        memory_id, value, holds = await _accepted_proposal(ch, org), SAID, None
    else:
        row = await _stated(ch, org, "s1", SAID)
        await _revised_to(op, org, row, SAID_AGAIN)
        memory_id, value, holds = row["memory_id"], SAID_AGAIN, PARIS
    head = await _head(ch, org, memory_id)
    assert head == {"sha": sha256_value(value), "status": "active"}
    held = await _held_by(ch, org, memory_id)
    assert held == ({holds} if holds else set())
    assert {t for t, _ in await _linked_at(ch, org, memory_id, value)} == held


async def test_a_replayed_reconcile_writes_the_same_links(ch, org, monkeypatch) -> None:
    # Fails when the replay of a revision's failed reconcile links nothing, or links
    # what the first attempt would not have: a repeat is the same row of the link table.
    from server.memory.app import graph_holders

    row = await _stated(ch, org, "s1", SAID)
    read = graph_holders.live_holders

    async def down(*a: Any, **k: Any) -> Any:
        raise ConnectionError("transient")

    monkeypatch.setattr(graph_holders, "live_holders", down)
    await _revised_to("memory.update_by_id", org, row, SAID_AGAIN)
    # The row is written, and its reconcile is owed.
    assert (await _head(ch, org, row["memory_id"]))["sha"] == sha256_value(SAID_AGAIN)
    assert await _linked_at(ch, org, row["memory_id"], SAID_AGAIN) == set()
    failure = await _recorded_reconcile(ch, org)
    monkeypatch.setattr(graph_holders, "live_holders", read)
    assert (await _retry_one(failure, ch)).resolved
    once = await _links(ch, org, row["memory_id"])
    assert {r["content_sha256"] for r in once} == {sha256_value(SAID), sha256_value(SAID_AGAIN)}
    # Replayed again, as a repair that failed to mark the failure resolved would.
    assert (await _retry_one(failure, ch)).resolved
    assert await _links(ch, org, row["memory_id"]) == once
    assert await _open_cities(ch, org, {"paris"}) == {"paris"}
