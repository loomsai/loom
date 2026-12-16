"""The relink pass against ClickHouse: a fact a row holds by its memory key's link alone
gets a row link (`loom.entity_triple_rows`, `loom.entity_edge_rows`), and a row link
written without its row's sort key gets it, by inserts only. Each test drives the pass on
its own namespace by calling it."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_value
from server.memory.domain.graph_relink import Cursor
from tests.integration._resources import unique_org
from tests.integration.same_key._rows import (
    NS,
    USER,
    _bulk_in,
    _legacy_stated,
    _mentions,
    _mutations_done,
    _revise,
    _row,
    _stated,
)

JAZZ = ("user", "like", "jazz")
ROCK = ("user", "like", "rock")
FOLK = ("user", "like", "folk")
PARIS = ("user", "favourit_city", "paris")
# A value, and the same statement with a full stop: a revision that still states it.
SAID = "My favourite city is Paris"
SAID_AGAIN = "My favourite city is Paris."
# A link at no value: the row's key named the fact and the row does not hold it now.
NO_VALUE = ""


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("relink")


class _Inserts:
    """A client that counts the rows each table is sent, the rows of each insert, and
    the statements that insert what they select (under "statements")."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.rows: dict[str, int] = {}
        self.sizes: list[int] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> Any:
        self.rows[table] = self.rows.get(table, 0) + len(rows)
        self.sizes.append(len(rows))
        return await self._ch.insert(table, rows, **kw)

    async def execute(self, sql: str, **kw: Any) -> Any:
        if "INSERT INTO" in sql:
            self.rows["statements"] = self.rows.get("statements", 0) + 1
        return await self._ch.execute(sql, **kw)


class _Reads:
    """A client that keeps the text of each statement it is asked to read."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.statements: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def query_all(self, sql: str, **kw: Any) -> Any:
        self.statements.append(sql)
        return await self._ch.query_all(sql, **kw)

    def naming(self, text: str) -> int:
        return sum(text in sql for sql in self.statements)


async def _pass(ch: Any, org: str, **budget: Any) -> Any:
    """One pass over the test's namespace, from its first key."""
    from server.memory.app.graph_relink import relink_namespace

    return await relink_namespace(ch, Cursor(0, org, NS), **budget)


async def _triple_links(ch: Any, org: str) -> list[tuple]:
    """Every triple link of the namespace, in a fixed order: every column but those of
    its row's key (`_link_keys`)."""
    rows = await ch.query_all(
        "SELECT org, namespace, toString(memory_id) AS id, user_id,"
        " toString(content_sha256) AS sha, subject, relation, object, inferred"
        " FROM loom.entity_triple_rows FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    return sorted(
        (
            r["org"],
            r["namespace"],
            r["id"],
            r["user_id"],
            r["sha"],
            (r["subject"], r["relation"], r["object"]),
            bool(r["inferred"]),
        )
        for r in rows
    )


async def _pair_links(ch: Any, org: str) -> list[tuple]:
    """Every pair link of the namespace, in a fixed order: every column but those of
    its row's key (`_link_keys`)."""
    rows = await ch.query_all(
        "SELECT org, namespace, toString(memory_id) AS id, user_id,"
        " toString(content_sha256) AS sha, entity_a, entity_b"
        " FROM loom.entity_edge_rows FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    return sorted(
        (r["org"], r["namespace"], r["id"], r["user_id"], r["sha"], (r["entity_a"], r["entity_b"]))
        for r in rows
    )


def _sha(row: dict[str, Any]) -> str:
    return str(row["content_sha256"])


async def _rewritten(ch: Any, org: str, row: dict[str, Any], **changes: Any) -> None:
    """A new version of `row` with the same value and `changes`, as a delete or a
    restore writes one."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory import store as M

    head = await M.get_by_id(
        str(row["memory_id"]), org=org, ch=ch, scope=WHOLE_NAMESPACE, namespace=NS,
        include_tombstoned=True,
    )  # fmt: skip
    again = M.build_memory_version_row(
        head, version=M.next_version(), updated_at=naive_utc_now(), **changes
    )
    await M.insert_memory_versions([again], ch=ch)


async def _legacy_naming(ch: Any, org: str, value: str, key: str, *entities: str) -> dict[str, Any]:
    """A row written before rows were linked whose key links the pairs of `entities`."""
    row = await _legacy_stated(ch, org, value, (entities[0], "know", entities[1]), key)
    await _mentions(ch, org, {**row, "memory_id": ""}, *entities)
    return row


async def test_a_fact_only_a_key_link_holds_gets_a_row_link_at_the_rows_current_value(
    ch, org
) -> None:
    # Fails when the pass leaves a held fact with its key link alone, links it at
    # another value, or writes the link with another writer or kind.
    row = await _legacy_naming(ch, org, "Alice knows Bob", "legacy", "alice", "bob")
    assert await _triple_links(ch, org) == [] and await _pair_links(ch, org) == []

    done = await _pass(ch, org)

    mid = str(row["memory_id"])
    assert await _triple_links(ch, org) == [
        (org, NS, mid, USER, _sha(row), ("alice", "know", "bob"), True)
    ]
    assert await _pair_links(ch, org) == [(org, NS, mid, USER, _sha(row), ("alice", "bob"))]
    assert done.found == 2


async def test_a_fact_the_row_no_longer_states_is_linked_at_the_empty_hash(ch, org) -> None:
    # Fails when a fact the row's text denies, or a fact of a deleted row, is linked at
    # the row's current value, where a read by links would serve it.
    denied = await _legacy_stated(ch, org, "I no longer like jazz", JAZZ, "denied")
    gone = await _legacy_naming(ch, org, "Alice knows Bob", "gone", "alice", "bob")
    await _rewritten(ch, org, gone, tombstoned_at=naive_utc_now(), status="tombstoned")

    await _pass(ch, org)

    assert await _triple_links(ch, org) == sorted(
        [
            (org, NS, str(denied["memory_id"]), USER, NO_VALUE, JAZZ, False),
            (org, NS, str(gone["memory_id"]), USER, NO_VALUE, ("alice", "know", "bob"), False),
        ]
    )
    assert await _pair_links(ch, org) == [
        (org, NS, str(gone["memory_id"]), USER, NO_VALUE, ("alice", "bob"))
    ]


async def test_an_erased_rows_key_link_gets_no_link(ch, org) -> None:
    # Fails when the pass links a fact to a row that is no longer stored. The sentinel
    # row's link shows the pass ran.
    from server.memory.app.projections import entity_triple_row

    now = naive_utc_now()
    await ch.insert(
        "loom.entity_triples",
        [
            entity_triple_row(
                org, NS, *ROCK, provenance="", confidence=1.0, adapter_name="legacy",
                last_seen=now, seen_at=now,
            )
        ],
    )  # fmt: skip
    link = dict(zip(("subject", "relation", "object"), ROCK, strict=True))
    await ch.insert(
        "loom.entity_triple_memories",
        [{"org": org, "namespace": NS, **link, "memory_key": "erased", "seen_at": now}],
    )
    sentinel = await _legacy_stated(ch, org, "I like jazz", JAZZ, "kept")

    await _pass(ch, org)

    assert await _triple_links(ch, org) == [
        (org, NS, str(sentinel["memory_id"]), USER, _sha(sentinel), JAZZ, True)
    ]


async def test_a_carried_relation_of_an_older_revision_is_linked_at_the_current_value(
    ch, org, monkeypatch
) -> None:
    # Fails when a relation a row carries from a value it was revised from, by a build
    # that links no carried relation, keeps its only link at the replaced value.
    from server.memory.app import after_write, triple_projections

    async def no_links(*a: Any, **k: Any) -> None:
        return None

    row = await _stated(ch, org, "s1", SAID)
    with monkeypatch.context() as previous_build:
        previous_build.setattr(triple_projections, "link_rows", no_links)
        await _revise("memory.update_by_id", org, row, SAID_AGAIN)
        await after_write.drain()
    mid = str(row["memory_id"])
    at_first = (org, NS, mid, USER, sha256_value(SAID), PARIS, False)
    assert await _triple_links(ch, org) == [at_first]

    done = await _pass(ch, org)

    assert await _triple_links(ch, org) == sorted(
        [at_first, (org, NS, mid, USER, sha256_value(SAID_AGAIN), PARIS, False)]
    )
    assert done.found == 1


async def test_a_relation_a_revision_dropped_is_not_linked_at_the_current_value(ch, org) -> None:
    # Fails when the pass links every older link of a live row to its current value,
    # carried or not. The legacy row's link shows the pass ran.
    row = await _stated(ch, org, "s1", "I like jazz", JAZZ)
    await _revise("memory.update_by_id", org, row, "I like rock", (ROCK,))
    await _mutations_done(ch, org)
    legacy = await _legacy_stated(ch, org, "I like folk", FOLK, "legacy")

    await _pass(ch, org)

    mid = str(row["memory_id"])
    assert await _triple_links(ch, org) == sorted(
        [
            (org, NS, mid, USER, sha256_value("I like jazz"), JAZZ, False),
            (org, NS, mid, USER, sha256_value("I like rock"), ROCK, False),
            (org, NS, str(legacy["memory_id"]), USER, _sha(legacy), FOLK, True),
        ]
    )


async def test_a_row_linked_at_no_value_that_lives_again_is_linked_at_its_value(ch, org) -> None:
    # Fails when a row deleted at the time of one pass and restored before the next
    # keeps only its link at no value: a read by links would never serve its fact.
    row = await _legacy_stated(ch, org, "I like jazz", JAZZ, "legacy")
    await _rewritten(ch, org, row, tombstoned_at=naive_utc_now(), status="tombstoned")
    await _pass(ch, org)
    mid = str(row["memory_id"])
    assert await _triple_links(ch, org) == [(org, NS, mid, USER, NO_VALUE, JAZZ, False)]
    await _rewritten(ch, org, row, tombstoned_at=None, status="active")

    await _pass(ch, org)

    assert await _triple_links(ch, org) == sorted(
        [
            (org, NS, mid, USER, NO_VALUE, JAZZ, False),
            (org, NS, mid, USER, _sha(row), JAZZ, True),
        ]
    )


async def test_every_pair_a_row_holds_is_linked_with_its_first(ch, org) -> None:
    # A row's first link at its current value makes it a row that holds only what it
    # links. Fails when a page links one of the row's pairs and leaves the others to a
    # later page, which would judge them not held and link them at no value.
    row = await _legacy_naming(
        ch, org, "Alice knows Bob, Cara and Dan", "legacy", "alice", "bob", "cara", "dan"
    )
    inserts = _Inserts(ch)

    # Five pages: one of each leg that keys links, two of triples, one of pairs.
    await _pass(inserts, org, page=1, pages=5)

    mid = str(row["memory_id"])
    pairs = [(a, b) for a, b in _pairs_of("alice", "bob", "cara", "dan")]
    assert await _pair_links(ch, org) == [(org, NS, mid, USER, _sha(row), p) for p in pairs]
    assert inserts.rows["loom.entity_edge_rows"] == len(pairs) == 6


def _pairs_of(*names: str) -> list[tuple[str, str]]:
    ordered = sorted(names)
    return [(a, b) for i, a in enumerate(ordered) for b in ordered[i + 1 :]]


async def test_a_second_pass_writes_nothing(ch, org) -> None:
    # Fails when a pass links again what the pass before linked, or judges again a
    # fact it linked at no value. The first pass's links are the sentinel.
    await _legacy_naming(ch, org, "Alice knows Bob", "held", "alice", "bob")
    await _legacy_stated(ch, org, "I no longer like jazz", JAZZ, "denied")
    first = await _pass(ch, org)
    assert first.found == 3
    before = (await _triple_links(ch, org), await _pair_links(ch, org))
    inserts = _Inserts(ch)

    second = await _pass(inserts, org)

    assert (second.found, second.keyed, inserts.rows) == (0, 0, {})
    assert (await _triple_links(ch, org), await _pair_links(ch, org)) == before


async def test_a_pass_resumes_from_its_cursor_after_the_worker_stops(ch, org) -> None:
    # Fails when a pass stopped after any page reads the namespace from its start
    # again and never ends, or skips a page: the links of ten stopped passes are those
    # of one that ran through.
    from server.memory.app.graph_relink import relink_namespace

    rows = []
    for i, genre in enumerate(("blues", "folk", "jazz", "rock", "soul")):
        triple = ("user", "like", genre)
        value = f"I like {genre}" if i % 2 == 0 else f"I no longer like {genre}"
        rows.append((await _legacy_stated(ch, org, value, triple, f"k{i}"), triple, i % 2 == 0))
    await _mentions(ch, org, {**rows[0][0], "memory_id": ""}, "alice", "bob", "cara")

    cursor, stops, finished = Cursor(0, org, NS), 0, False
    while not finished:
        done = await relink_namespace(ch, cursor, page=1, pages=1)
        assert done.cursor != cursor or done.finished, "a stopped pass must move its cursor"
        # The cursor crosses a restart as the text the status row stores.
        cursor, finished = Cursor.parse(done.cursor.text()), done.finished
        stops += not finished
    assert stops >= 10

    assert await _triple_links(ch, org) == sorted(
        (org, NS, str(row["memory_id"]), USER, _sha(row) if held else NO_VALUE, triple, held)
        for row, triple, held in rows
    )
    first = rows[0][0]
    assert await _pair_links(ch, org) == [
        (org, NS, str(first["memory_id"]), USER, _sha(first), pair)
        for pair in _pairs_of("alice", "bob", "cara")
    ]


async def test_the_rule_applies_only_after_a_sweep_that_keys_links_reached_the_namespace(
    ch, org, monkeypatch
) -> None:
    # Fails when a namespace reads by row links before a sweep that keys them linked
    # it, a sweep of the build before among those that do not count, or when a
    # namespace that switched goes back after a later read of the cursor.
    from server.memory.app import graph_relink, graph_support
    from server.workers import status_store

    other = f"{org}-z"  # sorts after `org`
    await _legacy_stated(ch, org, "I like jazz", JAZZ, "legacy")
    stored = {"cursor": ""}

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        assert worker == "graph_relink"
        return [stored["cursor"]] if stored["cursor"] else []

    async def these_namespaces(ch: Any, *, org: str, namespace: str, limit: int) -> list:
        return [n for n in [(mine, NS), (other, NS)] if n >= (org, namespace)][:limit]

    mine = org
    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    monkeypatch.setattr(graph_relink.store, "namespaces_from", these_namespaces)
    monkeypatch.setattr(graph_support, "_REFRESH_SECONDS", 0.0)
    graph_support.forget()
    assert not await graph_support.applies(org, NS)

    # Three sweeps the build before finished, as it stores them: it keyed no link.
    stored["cursor"] = '[3,"","","","","",[]]'
    assert not await graph_support.applies(org, NS)
    assert Cursor.parse(stored["cursor"]) == Cursor(3)

    # Stopped inside the first namespace: neither has switched.
    done = await graph_relink.relink(ch, Cursor.parse(stored["cursor"]), pages=1)
    stored["cursor"] = done.cursor.text()
    assert not done.swept
    assert not await graph_support.applies(org, NS) and not await graph_support.applies(other, NS)

    # Stopped inside the second: the first has switched, the second has not. Six
    # pages end the first namespace's other legs.
    done = await graph_relink.relink(ch, done.cursor, pages=7)
    stored["cursor"] = done.cursor.text()
    assert (done.cursor.org, done.swept) == (other, False)
    assert await graph_support.applies(org, NS) and not await graph_support.applies(other, NS)

    done = await graph_relink.relink(ch, done.cursor)
    stored["cursor"] = done.cursor.text()
    assert done.swept
    assert (done.cursor.sweeps, done.cursor.keyed, done.cursor.org) == (4, 1, "")
    assert await graph_support.applies(org, NS) and await graph_support.applies(other, NS)

    # A cursor row that is lost, or older, switches nothing back.
    stored["cursor"] = ""
    assert await graph_support.applies(org, NS) and await graph_support.applies(other, NS)
    graph_support.forget()


async def test_a_pass_after_one_that_linked_everything_finds_nothing(ch, org) -> None:
    # The gauge is the facts a pass found without a link at their row's current value
    # (`tests/unit/test_graph_relink_plan.py` checks the count the gauge reads).
    # Fails when a pass that linked them all still finds some on the next pass.
    row = await _stated(ch, org, "s1", SAID)
    await _legacy_naming(ch, org, "Alice knows Bob", "held", "alice", "bob")
    await _legacy_stated(ch, org, "I no longer like jazz", JAZZ, "denied")
    assert row["memory_id"]

    first = await _pass(ch, org)
    second = await _pass(ch, org)

    assert (first.found, first.finished) == (3, True)
    assert (second.found, second.finished) == (0, True)


async def test_a_facet_of_a_row_gets_no_link_from_a_pass(ch, org) -> None:
    # Fails when the pass links a row to a facet edge its key names: the build before
    # this one reads such a link as a stated triple's and closes the edge at the row's
    # next revision. The legacy row's link shows the pass ran, and the count that the
    # facet was not found.
    await _bulk_in(
        org, "s1", {"memory_key": "trip", "value": "Notes on the spring trip", "topics": ["travel"]}
    )
    keyed = await ch.query_all(
        "SELECT subject, relation, object, memory_key FROM loom.entity_triple_memories FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    assert [tuple(r.values()) for r in keyed] == [("bot", "about", "travel", "trip")]
    legacy = await _legacy_stated(ch, org, "I like folk", FOLK, "legacy")

    done = await _pass(ch, org)
    again = await _pass(ch, org)

    assert await _triple_links(ch, org) == [
        (org, NS, str(legacy["memory_id"]), USER, _sha(legacy), FOLK, True)
    ]
    assert (done.found, again.found) == (1, 0)


async def _retired_behind(
    ch: Any, loser: dict[str, Any], winner: dict[str, Any], *, dated: bool = True
) -> None:
    """`loser` retired behind `winner`, with no follow of the retirement. The new
    version keeps the row's `updated_at`, as the store's retirement does. `dated` is a
    duplicate retired by a verdict reached after its write
    (`supersede_duplicates(judged=True)`): one above the version read, with `invalid_at`
    stamped. Otherwise a value update's, which only draws its version."""
    from server.memory import store as M

    retired = {**loser, "status": "superseded", "superseded_by": str(winner["memory_id"])}
    if dated:
        retired["version"] = int(loser["version"]) + 1
        retired["invalid_at"] = naive_utc_now()
    else:
        retired["version"] = M.next_version()
    await M.insert_memory_versions([retired], ch=ch)


async def test_a_triple_a_past_supersession_kept_is_linked_to_its_winner(ch, org) -> None:
    # Fails when a triple a retirement kept open for the row that replaced its holder
    # has no link at that row's current value: the retired row holds nothing, and the
    # winner's key names no triple, so a read by row links would hide the fact.
    from server.memory import store as M

    knows = ("alice", "know", "bob")
    loser = await _legacy_stated(ch, org, "Alice knows Bob", knows, "old")
    winner = _row(org, "s1", "Alice knows Bob well", naive_utc_now(), memory_key="new")
    await M.insert_memory_versions([winner], ch=ch)
    await _retired_behind(ch, loser, winner)

    done = await _pass(ch, org)
    again = await _pass(ch, org)

    assert await _triple_links(ch, org) == sorted(
        [
            (org, NS, str(loser["memory_id"]), USER, NO_VALUE, knows, False),
            (org, NS, str(winner["memory_id"]), USER, _sha(winner), knows, True),
        ]
    )
    assert (done.found, again.found) == (2, 0)


async def test_a_triple_the_winner_does_not_keep_is_not_linked_to_it(ch, org) -> None:
    # Fails when the pass links every triple of a retired row to the row it was
    # retired behind, kept or not. The retired row's link shows the pass ran.
    from server.memory import store as M

    knows = ("alice", "know", "bob")
    loser = await _legacy_stated(ch, org, "Alice knows Bob", knows, "old")
    winner = _row(org, "s1", "Alice moved to Rome", naive_utc_now(), memory_key="new")
    await M.insert_memory_versions([winner], ch=ch)
    await _retired_behind(ch, loser, winner)

    await _pass(ch, org)

    assert await _triple_links(ch, org) == [
        (org, NS, str(loser["memory_id"]), USER, NO_VALUE, knows, False)
    ]


@pytest.mark.parametrize("dated", [True, False], ids=["invalid_at", "version_alone"])
async def test_a_later_sweep_links_what_a_retirement_since_the_sweep_before_kept(
    ch, org, dated
) -> None:
    # Fails when a later sweep finds the retired rows by `updated_at`: a retirement
    # carries it forward, so a row first written two hours ago and retired now would be
    # read by no sweep after the first and its winner would never be linked. The row's
    # first version is two hours old too, so only `invalid_at` dates the retirement a
    # verdict wrote one version above it, and only the version dates a value update's.
    from server.memory import store as M
    from server.memory.app.graph_relink import relink_namespace

    knows = ("alice", "know", "bob")
    two_hours_ago = naive_utc_now() - timedelta(hours=2)
    loser = await _legacy_stated(ch, org, "Alice knows Bob", knows, "old", two_hours_ago)
    # The first sweep, while the row is live and holds the triple.
    await relink_namespace(ch, Cursor(0, org, NS))
    at_value = (org, NS, str(loser["memory_id"]), USER, _sha(loser), knows, True)
    assert await _triple_links(ch, org) == [at_value]
    winner = _row(org, "s1", "Alice knows Bob well", naive_utc_now(), memory_key="new")
    await M.insert_memory_versions([winner], ch=ch)
    await _retired_behind(ch, loser, winner, dated=dated)
    began_after = (naive_utc_now() + timedelta(hours=1)).isoformat()
    began_before = (naive_utc_now() - timedelta(hours=1)).isoformat()

    # A sweep whose predecessor began after the retirement leaves it.
    await relink_namespace(ch, Cursor(1, org, NS, since=began_after))
    assert await _triple_links(ch, org) == [at_value]

    since = await relink_namespace(ch, Cursor(1, org, NS, since=began_before))

    assert await _triple_links(ch, org) == sorted(
        [at_value, (org, NS, str(winner["memory_id"]), USER, _sha(winner), knows, True)]
    )
    assert since.found == 1


async def test_a_triple_kept_at_the_end_of_a_long_chain_is_linked_to_that_row(ch, org) -> None:
    # Fails when the pass follows a retirement only as far as a write does: the row
    # that ends a chain of more retirements than that keeps the triple with no link. A
    # page of one row reads each chain from its own retirement.
    from server.memory import store as M

    knows = ("alice", "know", "bob")
    loser = await _legacy_stated(ch, org, "Alice knows Bob", knows, "old")
    now = naive_utc_now()
    chain = [_row(org, "s1", "Alice moved to Rome", now, memory_key=f"c{i}") for i in range(9)]
    chain.append(_row(org, "s1", "Alice knows Bob well", now, memory_key="c9"))
    await M.insert_memory_versions(chain, ch=ch)
    for behind, ahead in zip([loser, *chain[:-1]], chain, strict=True):
        await _retired_behind(ch, behind, ahead)

    await _pass(ch, org, page=1)

    end = chain[-1]
    assert await _triple_links(ch, org) == sorted(
        [
            (org, NS, str(loser["memory_id"]), USER, NO_VALUE, knows, False),
            (org, NS, str(end["memory_id"]), USER, _sha(end), knows, True),
        ]
    )


async def test_a_triple_another_retirement_would_close_is_linked_to_a_winner_that_attests_it(
    ch, org, monkeypatch
) -> None:
    # Fails when the links of the retirements planned apart are not merged as the
    # follow merges them: a winner that attests a triple another retirement of the page
    # would close is then linked only when both are planned together. One retirement
    # to a plan here.
    from server.memory import store as M
    from server.memory.app import triple_follow

    knows = ("alice", "know", "bob")
    now = naive_utc_now()
    stated = await _legacy_stated(ch, org, "Alice knows Bob", knows, "old")
    moved = _row(org, "s1", "Alice moved to Rome", now, memory_key="moved")
    other = _row(org, "s2", "Cara likes tea", now, memory_key="other")
    attests = _row(org, "s3", "Alice knows Bob too", now, memory_key="attests")
    await M.insert_memory_versions([moved, other, attests], ch=ch)
    await _retired_behind(ch, stated, moved)
    await _retired_behind(ch, other, attests)
    monkeypatch.setattr(triple_follow, "_FOLLOW_CHUNK", 1)

    await _pass(ch, org)

    assert await _triple_links(ch, org) == sorted(
        [
            (org, NS, str(stated["memory_id"]), USER, NO_VALUE, knows, False),
            (org, NS, str(attests["memory_id"]), USER, _sha(attests), knows, True),
        ]
    )


async def test_a_declared_pair_linked_only_at_a_replaced_value_is_linked_at_the_current_one(
    ch, org
) -> None:
    # Fails when the pair of two entities a row stores and its value still names keeps
    # its only link at the value the row was revised from (a revision by a build that
    # paired only the names it mined), or when a pair the new value no longer names is
    # linked to it.
    import json

    from server.memory import store as M

    was, now = "Alice met Bob in Paris", "Alice met Bob in Rome"
    row = _row(
        org,
        "s1",
        was,
        naive_utc_now(),
        content_sha256=sha256_value(was),
        entities=["alice", "bob", "paris"],
    )
    await M.insert_memory_versions([row], ch=ch)
    await _mentions(ch, org, row, "alice", "bob", "paris")
    mid = str(row["memory_id"])
    at_first = [
        (org, NS, mid, USER, sha256_value(was), p) for p in _pairs_of("alice", "bob", "paris")
    ]
    assert await _pair_links(ch, org) == at_first
    revised = {**row, "version": M.next_version(), "value": json.dumps(now)}
    revised["value_json"] = json.dumps({"v": now})
    revised["content_sha256"] = sha256_value(now)
    revised["updated_at"] = naive_utc_now()
    await M.insert_memory_versions([revised], ch=ch)

    done = await _pass(ch, org)
    again = await _pass(ch, org)

    assert await _pair_links(ch, org) == sorted(
        [*at_first, (org, NS, mid, USER, sha256_value(now), ("alice", "bob"))]
    )
    assert (done.found, again.found) == (1, 0)


async def _rows_sharing_a_key(ch: Any, org: str) -> list[dict[str, Any]]:
    """Five rows written before row links that share one memory key, which a triple's
    key link names."""
    from server.memory import store as M
    from server.memory.app.projections import entity_triple_row

    now = naive_utc_now()
    rows = []
    for i in range(5):
        row = _row(org, f"s{i}", "I like jazz", now, memory_key="shared")
        row["created_at"] = row["updated_at"] = datetime(2020, 1, 1)  # before row links
        rows.append(row)
    await M.insert_memory_versions(rows, ch=ch)
    await ch.insert(
        "loom.entity_triples",
        [
            entity_triple_row(
                org, NS, *JAZZ, provenance="", confidence=1.0, adapter_name="legacy",
                last_seen=now, seen_at=now,
            )
        ],
    )  # fmt: skip
    link = dict(zip(("subject", "relation", "object"), JAZZ, strict=True))
    await ch.insert(
        "loom.entity_triple_memories",
        [{"org": org, "namespace": NS, **link, "memory_key": "shared", "seen_at": now}],
    )
    return rows


async def test_a_key_many_rows_share_is_read_a_page_of_rows_at_a_time(ch, org) -> None:
    # Fails when a page returns, judges and inserts every row of its keys: a key that
    # many rows share would give one page all of them. Five rows share the key here and
    # a page is two.
    from server.memory.app.graph_relink import relink_namespace

    rows = await _rows_sharing_a_key(ch, org)
    inserts = _Inserts(ch)

    done = await relink_namespace(inserts, Cursor(0, org, NS), page=2)

    assert await _triple_links(ch, org) == sorted(
        (org, NS, str(row["memory_id"]), USER, _sha(row), JAZZ, True) for row in rows
    )
    assert (done.found, done.finished, inserts.sizes) == (5, True, [2, 2, 1])


async def test_a_linked_key_many_rows_share_is_one_statement(ch, org) -> None:
    # Fails when a page counts the rows of a key that are linked already: a sweep with
    # nothing to link would then run a statement per page of rows, not per page of key
    # links. Five rows share the key here and a page is two.
    from server.memory.app.graph_relink import relink_namespace

    await _rows_sharing_a_key(ch, org)
    await relink_namespace(ch, Cursor(0, org, NS), page=2)
    reads = _Reads(ch)

    again = await relink_namespace(reads, Cursor(0, org, NS), page=2)

    assert (again.found, again.finished) == (0, True)
    assert reads.naming("FROM loom.entity_triple_memories") == 1


async def test_a_later_sweep_judges_only_the_rows_written_since_the_sweep_before_began(
    ch, org, monkeypatch
) -> None:
    # Fails when a sweep after the first reads every row again for the legs that judge
    # a row by its text, or skips a row written since the sweep before it began.
    from server.memory.app import after_write, triple_projections
    from server.memory.app.graph_relink import relink_namespace

    async def no_links(*a: Any, **k: Any) -> None:
        return None

    row = await _stated(ch, org, "s1", SAID)
    with monkeypatch.context() as previous_build:
        previous_build.setattr(triple_projections, "link_rows", no_links)
        await _revise("memory.update_by_id", org, row, SAID_AGAIN)
        await after_write.drain()
    mid = str(row["memory_id"])
    at_first = (org, NS, mid, USER, sha256_value(SAID), PARIS, False)
    began_after = (naive_utc_now() + timedelta(hours=1)).isoformat()
    began_before = (naive_utc_now() - timedelta(hours=1)).isoformat()

    later = await relink_namespace(ch, Cursor(1, org, NS, since=began_after))
    assert (later.found, await _triple_links(ch, org)) == (0, [at_first])

    since = await relink_namespace(ch, Cursor(1, org, NS, since=began_before))
    assert since.found == 1
    assert await _triple_links(ch, org) == sorted(
        [at_first, (org, NS, mid, USER, sha256_value(SAID_AGAIN), PARIS, False)]
    )


def _sweep_only_ours(monkeypatch: pytest.MonkeyPatch, org: str) -> None:
    """A sweep visits the test's namespace alone."""
    from server.memory.app import graph_relink

    ours = (org, NS)

    async def only_ours(ch: Any, *, org: str, namespace: str, limit: int) -> list:
        return [ours][:limit] if ours >= (org, namespace) else []

    monkeypatch.setattr(graph_relink.store, "namespaces_from", only_ours)


async def _sweeps_around(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch, between: Callable[[], Awaitable[None]]
) -> tuple[Any, Any, Any, _Inserts]:
    """The first two sweeps over a graph fixture in the test's namespace, `between` run
    after the first, then a sweep of every key link and row: (first, second, every,
    what the last inserted)."""
    from server.memory.app import graph_relink

    _sweep_only_ours(monkeypatch, org)
    await _legacy_naming(ch, org, "Alice knows Bob", "held", "alice", "bob")
    await _legacy_stated(ch, org, "I no longer like jazz", JAZZ, "denied")
    first = await graph_relink.relink(ch, Cursor())
    await between()
    second = await graph_relink.relink(ch, first.cursor)
    inserts = _Inserts(ch)
    every = await graph_relink.relink_namespace(inserts, Cursor(2, org, NS))
    assert (first.swept, second.swept, every.finished) == (True, True, True)
    return first, second, every, inserts


async def test_a_later_sweep_links_what_a_sweep_of_every_key_link_and_row_would(
    ch, org, monkeypatch
) -> None:
    # A later sweep reads the key links seen and the rows written since the sweep
    # before began. Fails when it leaves a fact a sweep of every key link and row would
    # link: of a key link seen between the two sweeps, of a row restored then, or kept
    # by a row retired then.
    from server.memory import store as M

    deleted = await _legacy_stated(ch, org, "I like folk", FOLK, "deleted")
    await _rewritten(ch, org, deleted, tombstoned_at=naive_utc_now(), status="tombstoned")
    loser = await _legacy_stated(ch, org, "Cara knows Dan", ("cara", "know", "dan"), "old")

    async def between() -> None:
        await _legacy_stated(ch, org, "I like rock", ROCK, "fresh", naive_utc_now())
        await _rewritten(ch, org, deleted, tombstoned_at=None, status="active")
        winner = _row(org, "s1", "Cara knows Dan well", naive_utc_now(), memory_key="new")
        await M.insert_memory_versions([winner], ch=ch)
        await _retired_behind(ch, loser, winner)

    first, second, every, inserts = await _sweeps_around(ch, org, monkeypatch, between)

    assert (first.found, second.found) == (5, 3)
    assert (every.found, every.keyed, inserts.rows) == (0, 0, {})


async def test_a_row_published_after_a_sweep_passed_it_is_linked_by_the_next(
    ch, org, monkeypatch
) -> None:
    # Under Postgres a row committed an hour ago can reach ClickHouse after a sweep
    # passed its namespace, its key link seen at its commit; that sweep began no later
    # than the commit (`_sweep_start`). Fails when the next sweep reads key links from
    # the first one's own clock: the row would be read by no later sweep.
    from server.memory.app import graph_relink

    committed = naive_utc_now() - timedelta(hours=1)

    async def owed_since_commit(refused: list[str]) -> str:
        return committed.replace(microsecond=0).isoformat()

    async def published() -> None:
        await _legacy_stated(ch, org, "I like soul", ("user", "like", "soul"), "late", committed)

    monkeypatch.setattr(graph_relink, "_sweep_start", owed_since_commit)
    first, second, every, inserts = await _sweeps_around(ch, org, monkeypatch, published)

    assert (first.found, second.found) == (3, 1)
    assert (every.found, every.keyed, inserts.rows) == (0, 0, {})


async def test_an_org_active_again_is_read_whole_and_holds_no_window_back(
    ch, org, monkeypatch
) -> None:
    # A key link seen after the first sweep began, then a sweep while the deployment's
    # own directory holds the org suspended, which passes its namespace, then one once
    # it is active again. Fails when that last sweep reads the org from its window: no
    # sweep reads that key link then, and the row it names keeps no link at its value.
    # The sweep that passed the org still moves the window.
    from server.core import org_registry
    from server.memory.app import graph_relink
    from server.settings import settings

    now = naive_utc_now()
    starts = iter([now - timedelta(hours=2), now, now])

    async def sweep_start(refused: list[str]) -> str:
        return next(starts).replace(microsecond=0).isoformat()

    async def directory(state: str, version: int) -> None:
        at = naive_utc_now()
        row = {"org": org, "state": state, "version": version, "created_at": at}
        await ch.insert("loom.org_directory", [row | {"updated_at": at}])
        org_registry.note_local_change()

    monkeypatch.setattr(graph_relink, "_sweep_start", sweep_start)
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)
    _sweep_only_ours(monkeypatch, org)
    org_registry._reset_for_tests()
    try:
        await _legacy_stated(ch, org, "I like jazz", JAZZ, "first")
        first = await graph_relink.relink(ch, Cursor())
        await _legacy_stated(
            ch, org, "I like soul", ("user", "like", "soul"), "late", now - timedelta(hours=1)
        )
        await directory("suspended", 1)
        passed = await graph_relink.relink(ch, first.cursor)
        await directory("active", 2)
        back = await graph_relink.relink(ch, passed.cursor)
    finally:
        org_registry._reset_for_tests()

    assert (first.found, passed.found, back.found) == (1, 0, 1)
    assert passed.cursor.since == now.replace(microsecond=0).isoformat()
    inserts = _Inserts(ch)
    every = await graph_relink.relink_namespace(inserts, Cursor(3, org, NS))
    assert (every.found, every.keyed, inserts.rows) == (0, 0, {})


# The columns the build before names when it writes a link: all but its row's key.
_KEYLESS = {
    "entity_triple_rows": "org, namespace, memory_id, user_id, content_sha256,"
    " subject, relation, object, inferred",
    "entity_edge_rows": "org, namespace, memory_id, user_id, content_sha256, entity_a, entity_b",
}
_OF_NS = "WHERE org = {org:String} AND namespace = {ns:String}"


async def _written_without_a_key(ch: Any, org: str, table: str) -> None:
    """Write each of the namespace's links of `table` again as the build before writes
    it: by an insert that names every column but those of its row's key."""
    await ch.execute(
        f"INSERT INTO loom.{table} ({_KEYLESS[table]})"
        f" SELECT {_KEYLESS[table]} FROM loom.{table} FINAL {_OF_NS}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )


async def _link_keys(ch: Any, org: str, table: str, *, merged: bool = True) -> list[tuple]:
    """(row id, fact, agent, user, session, memory key) of each of the namespace's links
    of `table`: of the copy a merge keeps, or of every stored copy.

    The copy a merge keeps is the one a `FINAL` read keeps. A case cannot ask for the
    merge itself: other cases write and delete rows of these tables, and `OPTIMIZE`
    merges nothing, and raises nothing, while the table's parts differ in their
    projections or a mutation is not done on all of them. A part that a delete of
    another organization's links emptied carries no projection until ClickHouse drops
    it, minutes later."""
    fact = "object" if table == "entity_triple_rows" else "entity_b"
    rows = await ch.query_all(
        f"SELECT toString(memory_id) AS id, {fact} AS fact, agent, user_id, session_id,"
        f" memory_key FROM loom.{table} {'FINAL' if merged else ''} {_OF_NS}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    return sorted(
        (r["id"], r["fact"], r["agent"], r["user_id"], r["session_id"], r["memory_key"])
        for r in rows
    )


def _keyed(row: dict[str, Any], fact: str) -> tuple:
    """The link of `row` to `fact` as `_link_keys` reads it once it names the row."""
    return (str(row["memory_id"]), fact, "bot", USER, row["session_id"], row["memory_key"])


def _unkeyed(row: dict[str, Any], fact: str, user: str = USER) -> tuple:
    return (str(row["memory_id"]), fact, "", user, "", "")


async def _bare_links(ch: Any, org: str, *links: tuple[str, str, str, str]) -> None:
    """A triple link and a pair link with no key for each (row id, user, hash, name):
    of the triple that the user likes `name`, and of the pair of alice and `name`."""
    scope = {"org": org, "namespace": NS}
    await ch.insert(
        "loom.entity_triple_rows",
        [
            scope
            | {"memory_id": mid, "user_id": user, "content_sha256": sha}
            | {"subject": "user", "relation": "like", "object": name, "inferred": 0}
            for mid, user, sha, name in links
        ],
    )
    await ch.insert(
        "loom.entity_edge_rows",
        [
            scope
            | {"memory_id": mid, "user_id": user, "content_sha256": sha}
            | {"entity_a": "alice", "entity_b": name}
            for mid, user, sha, name in links
        ],
    )


async def _stored(ch: Any, org: str, session: str, value: str, **extra: Any) -> dict[str, Any]:
    """A row of `value` under `session`, written with no link."""
    from server.memory import store as M

    row = _row(org, session, value, naive_utc_now(), **extra)
    await M.insert_memory_versions([row], ch=ch)
    return row


_LINK_TABLES = ("entity_triple_rows", "entity_edge_rows")


async def test_a_link_written_without_a_key_gets_its_rows_key(ch, org) -> None:
    # Fails when a pass leaves a link the build before wrote without its row's key, keys
    # it with another row's, changes another column of it, or when a merge keeps the copy
    # with no key over the one the pass wrote.
    row = await _stated(ch, org, "s1", SAID)
    await _mentions(ch, org, row, "alice", "bob")
    facts = {"entity_triple_rows": "paris", "entity_edge_rows": "bob"}
    for table, fact in facts.items():
        assert await _link_keys(ch, org, table) == [_keyed(row, fact)]  # as this build writes
        await _written_without_a_key(ch, org, table)
        # The copy with no key is the newer one: a merge keeps it, and the pass reads it.
        assert await _link_keys(ch, org, table) == [_unkeyed(row, fact)]
    before = (await _triple_links(ch, org), await _pair_links(ch, org))

    done = await _pass(ch, org)

    assert (done.keyed, done.left, done.found) == (2, 0, 0)
    assert (await _triple_links(ch, org), await _pair_links(ch, org)) == before
    for table, fact in facts.items():
        # Of the copies stored now, a merge keeps the one the pass wrote.
        assert await _link_keys(ch, org, table) == [_keyed(row, fact)]


async def test_a_link_written_again_without_a_key_is_keyed_by_the_next_sweep(ch, org) -> None:
    # The build before can write a link again after a sweep keyed it. Fails when a pass
    # takes a link for keyed because an older stored copy has a key: the merge keeps the
    # newest copy, and the link would name no row for good.
    row = await _stated(ch, org, "s1", SAID)
    await _mentions(ch, org, row, "alice", "bob")
    inserts = _Inserts(ch)
    first = await _pass(inserts, org)
    assert (first.keyed, first.left, inserts.rows) == (0, 0, {})  # nothing to key, no write
    for table in _LINK_TABLES:
        # Each table then stores the keyed copy and, in a newer part, one with no key.
        # Nothing is asserted about the older copy: both tables replace by insertion
        # order and have no partition key, so a merge may drop it before the pass
        # starts. The pass reads each link's newest copy and answers the same either
        # way. With both copies stored the case holds the defect named above; once
        # they are merged it holds what the case before this one does.
        await _written_without_a_key(ch, org, table)

    second = await _pass(inserts, org)

    assert (second.keyed, second.left, inserts.rows) == (2, 0, {"statements": 2})
    assert await _link_keys(ch, org, "entity_triple_rows") == [_keyed(row, "paris")]
    assert await _link_keys(ch, org, "entity_edge_rows") == [_keyed(row, "bob")]


async def test_a_link_whose_row_is_gone_or_under_another_user_is_left(ch, org) -> None:
    # Fails when a pass keys a link to a row that is not stored, or keys a link with
    # the key of a row stored under another user. The row's own link shows it ran.
    row = await _stored(ch, org, "s1", "I like jazz", memory_key="mine")
    mid, gone = str(row["memory_id"]), str(uuid.uuid4())
    await _bare_links(
        ch,
        org,
        (mid, USER, _sha(row), "jazz"),
        (mid, "someone-else", _sha(row), "rock"),
        (gone, USER, _sha(row), "folk"),
    )

    done = await _pass(ch, org)

    assert (done.keyed, done.left) == (2, 4)
    for table in _LINK_TABLES:
        assert await _link_keys(ch, org, table) == sorted(
            [
                _keyed(row, "jazz"),
                _unkeyed(row, "rock", "someone-else"),
                (gone, "folk", "", USER, "", ""),
            ]
        )
    again = await _pass(ch, org)
    assert (again.keyed, again.left) == (0, 4)  # counted again, and written by neither


async def test_a_high_rows_link_to_a_pair_it_does_not_name_is_not_keyed(ch, org) -> None:
    # A 'high' row's links to pairs it no longer names are taken to be gone. Fails when
    # a pass keys such a link: a read would follow it to the row and find it held.
    row = await _stored(
        ch, org, "s1", "Alice met Bob", memory_key="high", sensitivity="high",
        entities=["alice", "bob"],
    )  # fmt: skip
    plain = await _stored(ch, org, "s2", "Alice met Dan", memory_key="plain", entities=["alice"])
    await _bare_links(
        ch,
        org,
        (str(row["memory_id"]), USER, _sha(row), "bob"),
        (str(row["memory_id"]), USER, _sha(row), "carol"),
        (str(plain["memory_id"]), USER, _sha(plain), "dan"),
    )

    done = await _pass(ch, org)

    assert await _link_keys(ch, org, "entity_edge_rows") == sorted(
        [_keyed(row, "bob"), _unkeyed(row, "carol"), _keyed(plain, "dan")]
    )
    # Only an erasure deletes a triple link: each names its row.
    assert await _link_keys(ch, org, "entity_triple_rows") == sorted(
        [_keyed(row, "bob"), _keyed(row, "carol"), _keyed(plain, "dan")]
    )
    assert (done.keyed, done.left) == (5, 1)


async def test_a_link_of_an_id_two_keys_hold_takes_the_holders_key(ch, org) -> None:
    # Fails when the link of an id stored under two sort keys is keyed with the first
    # of them and not with the key of the row that holds the link's value: the read
    # would look for the id under a key where it is deleted.
    now = naive_utc_now()
    deleted = await _stored(
        ch, org, "s1", "I like jazz", memory_key="moved", tombstoned_at=now, status="tombstoned"
    )
    holder = await _stored(
        ch, org, "s2", "I like jazz", memory_key="moved", memory_id=deleted["memory_id"]
    )
    assert holder["memory_id"] == deleted["memory_id"]
    await _bare_links(ch, org, (str(holder["memory_id"]), USER, _sha(holder), "jazz"))

    done = await _pass(ch, org)

    assert (done.keyed, done.left) == (2, 0)
    for table in _LINK_TABLES:
        assert await _link_keys(ch, org, table) == [_keyed(holder, "jazz")]


async def test_a_namespace_with_row_links_and_no_key_link_is_swept(ch, org) -> None:
    # Fails when a sweep lists namespaces by their key links alone: a namespace whose
    # rows were all written since rows are linked would never have its links keyed.
    from server.memory.app import graph_relink
    from server.memory.store import graph_relink as store

    row = await _stored(ch, org, "s1", "I like jazz", memory_key="mine")
    await _bare_links(ch, org, (str(row["memory_id"]), USER, _sha(row), "jazz"))
    for table in ("entity_triple_memories", "entity_edge_memories"):
        (links,) = await ch.query_all(
            f"SELECT count() AS n FROM loom.{table} {_OF_NS}", params={"org": org, "ns": NS}
        )
        assert links["n"] == 0
    assert await store.namespaces_from(ch, org=org, namespace="", limit=1) == [(org, NS)]

    # Four pages: each leg that keys links reads its one link, then that none is left.
    done = await graph_relink.relink(ch, Cursor(0, org), pages=4)

    assert done.keyed == 2
    for table in _LINK_TABLES:
        assert await _link_keys(ch, org, table) == [_keyed(row, "jazz")]


async def test_a_key_sweep_stopped_after_every_slice_keys_what_one_that_ran_through_does(
    ch, org, monkeypatch
) -> None:
    # Fails when a pass stopped inside a leg that keys links reads the namespace's
    # links from the first again and never ends, skips a slice, or counts a link twice.
    from server.memory.app import graph_relink

    rows = [
        await _stored(ch, org, f"s{i}", f"I like genre {i}", memory_key=f"k{i}") for i in range(6)
    ]
    await _bare_links(
        ch, org, *[(str(row["memory_id"]), USER, _sha(row), f"g{i}") for i, row in enumerate(rows)]
    )
    # One stored link a slice, so the pass stops after each.
    monkeypatch.setattr(graph_relink, "KEY_ROWS", graph_relink.PAGE)
    cursor, stops, keyed, finished = Cursor(0, org, NS), 0, 0, False
    while not finished:
        done = await graph_relink.relink_namespace(ch, cursor, page=1, pages=1)
        assert done.cursor != cursor or done.finished, "a stopped pass must move its cursor"
        # The cursor crosses a restart as the text the status row stores.
        cursor, finished = Cursor.parse(done.cursor.text()), done.finished
        stops, keyed = stops + (not finished), keyed + done.keyed
    assert stops >= 10 and keyed == 2 * len(rows)

    for table in _LINK_TABLES:
        assert await _link_keys(ch, org, table) == sorted(
            _keyed(row, f"g{i}") for i, row in enumerate(rows)
        )


async def test_an_erasure_counts_and_removes_a_keyed_link_written_after_its_delete(ch, org) -> None:
    # A pass's insert can land after an erasure deleted the links of the user's rows.
    # Fails when the copy the pass wrote is outside the user's residue, which is what
    # runs the step again, or when the step's next run leaves it.
    from server.erasure.store import census
    from server.erasure.store.steps_graph import delete_graph_links_by_user

    row = await _stored(ch, org, "s1", "I like jazz", memory_key="mine")
    await _bare_links(ch, org, (str(row["memory_id"]), USER, _sha(row), "jazz"))
    await delete_graph_links_by_user(org, USER, ch=ch)
    await _mutations_done(ch, org)
    for table in _LINK_TABLES:
        assert await _link_keys(ch, org, table) == []
    # The row's links again, then keyed: what a pass that read them before the delete
    # writes after it.
    await _bare_links(ch, org, (str(row["memory_id"]), USER, _sha(row), "jazz"))
    assert (await _pass(ch, org)).keyed == 2

    residue = await census.table_residue(org, "user_id", USER, ch=ch, spellings=[USER])
    # The copy the pass wrote counts, and the one with no key until a merge removes it.
    assert all(residue.get(f"loom.{table}", 0) >= 1 for table in _LINK_TABLES), residue
    assert "graph_links.delete" in census.steps_to_reopen(residue, "user_id")
    await delete_graph_links_by_user(org, USER, ch=ch)
    await _mutations_done(ch, org)
    residue = await census.table_residue(org, "user_id", USER, ch=ch, spellings=[USER])
    assert [residue.get(f"loom.{table}", 0) for table in _LINK_TABLES] == [0, 0]
    for table in _LINK_TABLES:
        assert await _link_keys(ch, org, table, merged=False) == []


async def test_a_candidate_of_an_id_two_keys_hold_names_one_of_its_rows(ch, org) -> None:
    # The legs that link a fact at a row's current value read the row's sort key and
    # hash with one aggregate over the tuple of them. Fails when its columns come from
    # different rows of an id that is live under two keys: the link would name a key
    # no row has, and no sweep keys a link that has one.
    from server.memory import store as M
    from server.memory.domain.triples_follow_rows import SortKey
    from server.memory.store import graph_relink as store

    now, ids = naive_utc_now(), [str(uuid.uuid4()) for _ in range(300)]
    # Each id under two keys that differ in every column, one insert a key.
    for agent, user, session, name in (("bot-a", USER, "sa", "ka"), ("bot-b", "u2", "sb", "kb")):
        await M.insert_memory_versions(
            [
                _row(org, session, f"I like genre {i}", now, memory_key=f"{name}{i}")
                | {"agent": agent, "user_id": user, "memory_id": mid}
                for i, mid in enumerate(ids)
            ],
            ch=ch,
        )
    # A link of each id at a value neither of its rows holds.
    await _bare_links(ch, org, *[(mid, USER, "f" * 64, f"g{i}") for i, mid in enumerate(ids)])
    rows = {
        mid: {SortKey("bot-a", USER, "sa", f"ka{i}"), SortKey("bot-b", "u2", "sb", f"kb{i}")}
        for i, mid in enumerate(ids)
    }
    (live,) = await ch.query_all(
        f"SELECT count() AS n FROM loom.memory FINAL {_OF_NS} AND memory_id IN {{ids:Array(UUID)}}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "ids": ids},
    )
    assert live["n"] == 2 * len(ids)  # both rows of each id are read

    for tables in (store.TRIPLES, store.PAIRS):
        page = await store.rows_linking_another_value(
            ch, tables, org=org, namespace=NS, after="", limit=2 * len(ids), since=None
        )
        assert sorted(c.memory_id for c in page.candidates) == sorted(ids)
        assert all(c.key in rows[c.memory_id] for c in page.candidates)
