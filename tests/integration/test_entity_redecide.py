"""The one-time identity pass against ClickHouse, step by step on one namespace: keys
every stored name, re-derives an edge and a triple link written under a join from their
value's text, copies the old name's type vote and deletes the old rows, counts the
residue, then flattens a chain, heals a join the gate refuses with an entry, joins two
spelling variants, and a second sweep writes no map row. `memory.health` then reads the
namespace as swept. The repair judges links by every join version stored by its start,
a flipped and a lazily healed one included, and none written after it; the residue
counts a key by its served head, whichever of its versions is still stored. A link
written without its row's key is judged by its value, read by id. A value a
later value of a single-valued relation superseded stays superseded under the name the
repair gives it, also when that close is still queued as the pass reads, and a value the
settle stated again after its close stays current under it."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from server.core.ch_writes import async_insert_settings
from server.core.hashing import sha256_value
from server.memory.app import entity_redecide as app
from server.memory.app.projections import triple_row_link
from server.memory.domain.entity_redecide import Cursor, Summary
from server.memory.domain.triples_follow_rows import SortKey
from server.memory.store import entity_identity as names
from server.memory.store import entity_repair as repair
from server.memory.store import entity_type_rows
from tests.integration._resources import unique_org
from tests.integration.same_key._rows import NS, _mentions, _mutations_done, _row, _stated
from tests.integration.test_graph_relations_support import _delete, _related, _set, _until
from tests.integration.test_graph_single_valued_settle import _homes, _settled

VALUE = "Alpha met gamma at the fair"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


class _MapInserts:
    """A client that counts the alias-map rows it is sent."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.map_rows = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> Any:
        if table == names.MAP:
            self.map_rows += len(rows)
        return await self._ch.insert(table, rows, **kw)


def _pass(ch: Any, org: str, t0: int) -> app._Pass:
    at = Cursor(t0=t0, org=org, namespace=NS, orgs_at="2026-01-01T00:00:00")
    return app._Pass(ch, at, time.monotonic() + 900)


async def _seed(ch: Any, org: str) -> dict[str, Any]:
    """An older build's namespace: `beta` joined to `alpha`, a value naming alpha linked
    under beta, a chain, a join the gate refuses and two spellings of one name."""
    from server.memory import store as M

    joins = {
        "beta": "alpha",
        "alpha": "alpha",
        "gamma": "gamma",
        "a1": "b1",
        "b1": "c1",
        "c1": "c1",
        "issue-123": "issue-124",
        "issue-124": "issue-124",
        "github actions": "github actions",
        "github-actions": "github-actions",
    }
    await names.insert_map_rows(
        ch,
        [
            names.map_row(org, NS, m, c, strategy="self" if m == c else "fuzzy")
            for m, c in joins.items()
        ],
    )
    row = _row(
        org,
        "s1",
        VALUE,
        datetime(2026, 5, 1),
        content_sha256=sha256_value(VALUE),
        entities=["beta", "gamma"],
    )
    await M.insert_memory_versions([row], ch=ch)
    await _mentions(ch, org, row, "beta", "gamma")
    mid, sha = str(row["memory_id"]), str(row["content_sha256"])
    key = SortKey(row["agent"], row["user_id"], row["session_id"], row["memory_key"])
    await ch.insert(
        "loom.entity_triple_rows",
        [triple_row_link(org, NS, mid, sha, ("beta", "meet", "gamma"), key=key)],
        settings=async_insert_settings(),
    )
    await entity_type_rows.insert_rows(
        ch,
        [
            {
                "org": org,
                "namespace": NS,
                "entity": "beta",
                "entity_type": "person",
                "memory_id": mid,
                "user_id": key.user_id,
                "content_sha256": sha,
                "agent": key.agent,
                "session_id": key.session_id,
                "memory_key": key.memory_key,
            }
        ],
    )
    return row


async def _links(ch: Any, org: str) -> set[tuple[str, str]]:
    rows = await ch.query_all(
        "SELECT entity_a, entity_b FROM loom.entity_edge_rows FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": NS},
    )
    return {(r["entity_a"], r["entity_b"]) for r in rows}


async def _triples(ch: Any, org: str) -> set[tuple[str, str, str]]:
    rows = await ch.query_all(
        "SELECT subject, relation, object FROM loom.entity_triple_rows FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": NS},
    )
    return {(r["subject"], r["relation"], r["object"]) for r in rows}


async def _types(ch: Any, org: str) -> set[tuple[str, str]]:
    rows = await ch.query_all(
        "SELECT entity, entity_type FROM loom.entity_type_rows FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": NS},
    )
    return {(r["entity"], r["entity_type"]) for r in rows}


@pytest.mark.asyncio
async def test_the_pass_keys_repairs_and_sweeps_a_namespace(ch: Any, monkeypatch) -> None:
    from server.memory.app import health

    async def keyed(org: str, namespace: str) -> bool:
        return True

    monkeypatch.setattr(app.graph_support, "applies", keyed)
    org = unique_org("redecide")
    await _seed(ch, org)
    assert await _links(ch, org) == {("beta", "gamma")}
    assert await _triples(ch, org) == {("beta", "meet", "gamma")}
    t0 = await repair.clock_ns(ch)

    await _pass(ch, org, t0)._keys(org, NS)
    filed = await names.candidates_by_point(
        ch, org=org, namespace=NS, windowed=(), plain=[("c", "githubactions")]
    )
    assert {name for *_, name in filed} == {"github actions", "github-actions"}

    work = _pass(ch, org, t0)
    await work._repair(org, NS)
    # An edge and a triple link re-derived; one head still served.
    assert work.cursor.counts == (2, 0, 1)
    assert work.pending  # its summary waits for the flush
    await work.end("")
    assert work.progress.waiting == ""
    assert await _links(ch, org) == {("alpha", "gamma")}
    assert await _triples(ch, org) == {("alpha", "meet", "gamma")}
    # The type vote is copied to the re-derived name; the old name's vote stays.
    assert await _types(ch, org) == {("alpha", "person"), ("beta", "person")}
    summary = await names.pass_summary(ch, org=org, namespace=NS)
    assert summary is not None and Summary.parse(summary.reason) == Summary(2, 0, 1)

    await _pass(ch, org, t0)._sweep(org, NS)
    joins = await names.namespace_joins(ch, org=org, namespace=NS)
    assert {m: r.canonical for m, r in joins.items()} == {
        "beta": "alpha",
        "a1": "c1",
        "b1": "c1",
        "github-actions": "github actions",
    }
    assert joins["github-actions"].strategy == "variant"
    entries = await ch.query_all(
        "SELECT entity, other, gate_reason FROM loom.entity_decisions FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'upgrade_separated' "
        "AND name = entity",
        params={"org": org, "ns": NS},
    )
    assert [(e["entity"], e["other"], e["gate_reason"]) for e in entries] == [
        ("issue-123", "issue-124", "digit_runs")
    ]
    swept = Summary.parse((await names.pass_summary(ch, org=org, namespace=NS)).reason)
    assert (swept.repaired_rows, swept.residue_rows, swept.healed, swept.variant_groups) == (
        2,
        1,
        1,
        1,
    )
    assert swept.swept_at

    counted = _MapInserts(ch)
    again = _pass(counted, org, t0)
    await again._sweep(org, NS)
    assert counted.map_rows == 0
    assert (again.progress.flattened, again.progress.healed, again.progress.rejoined) == (0, 0, 0)

    state = await health._identity(org, NS)
    assert state is not None and (state.pass_state, state.healed) == ("swept", 1)


async def _keyed(org: str, namespace: str) -> bool:
    return True


async def _linked(ch: Any, org: str, session: str, text: str, *ends: str) -> None:
    """A value of `text` from `session`, linked to `ends` as a write stores them."""
    from server.memory import store as M

    row = _row(org, session, text, datetime(2026, 5, 1), content_sha256=sha256_value(text))
    await M.insert_memory_versions([row], ch=ch)
    await _mentions(ch, org, row, *ends)


@pytest.mark.asyncio
async def test_the_repair_judges_every_join_version_stored_by_its_start(
    ch: Any, monkeypatch
) -> None:
    monkeypatch.setattr(app.graph_support, "applies", _keyed)
    org = unique_org("redecide-history")

    async def mapped(*rows: tuple[str, str]) -> None:
        await names.insert_map_rows(
            ch,
            [names.map_row(org, NS, m, c, strategy="self" if m == c else "fuzzy") for m, c in rows],
        )

    # No merge may remove an older join version while the test reads them.
    await ch.execute(f"SYSTEM STOP MERGES {names.MAP}")
    try:
        await mapped(("mira", "cobalt"), ("pax", "quill"))
        # A flip: mira becomes the head of cobalt and of a new name. A lazy heal: pax's
        # join becomes a self row.
        await mapped(("mira", "mira"), ("cobalt", "mira"), ("nolan", "mira"), ("pax", "pax"))
        await _linked(ch, org, "s1", "Nolan met Wren", "cobalt", "wren")
        await _linked(ch, org, "s2", "Pax met Wren", "quill", "wren")
        await _linked(ch, org, "s3", "Rook met Wren", "sable", "wren")
        t0 = await repair.clock_ns(ch)
        # Joins written after the pass began: no name joins a group by them.
        await mapped(("rook", "sable"), ("wren", "nolan"))
        stored = await ch.query_all(
            f"SELECT canonical_text FROM {names.MAP} "
            "WHERE org = {org:String} AND namespace = {ns:String} AND mention_text = 'pax'",
            params={"org": org, "ns": NS},
        )
        assert sorted(r["canonical_text"] for r in stored) == ["pax", "quill"]

        work = _pass(ch, org, t0)
        await work._repair(org, NS)
    finally:
        await ch.execute(f"SYSTEM START MERGES {names.MAP}")
    assert work.cursor.counts == (2, 0, 0)
    await work.end("")
    assert await _links(ch, org) == {("nolan", "wren"), ("pax", "wren"), ("sable", "wren")}


@pytest.mark.asyncio
async def test_the_residue_counts_each_key_by_its_served_head(ch: Any, monkeypatch) -> None:
    from server.memory import store as M

    monkeypatch.setattr(app.graph_support, "applies", _keyed)
    monkeypatch.setattr(app, "PAGE", 2)  # the walk pages through the keys
    org = unique_org("redecide-residue")
    await names.insert_map_rows(ch, [names.map_row(org, NS, "beta", "alpha", strategy="fuzzy")])
    t0 = await repair.clock_ns(ch)
    before, after = t0 - 10**9, t0 + 10**9

    def held(session: str, version: int) -> dict[str, Any]:
        """A value whose text names alpha while its entities hold beta."""
        return _row(
            org, session, "Alpha shipped", datetime(2026, 5, 1), entities=["beta"], version=version
        )

    kept, deleted, retired, touched, renamed = (
        held(s, before) for s in ("kept", "deleted", "retired", "touched", "renamed")
    )
    # A key touched after the pass began whose older version a merge already removed.
    merged = held("merged", after)
    await M.insert_memory_versions([kept, deleted, retired, touched, renamed, merged], ch=ch)
    await M.insert_memory_versions(
        [
            {**deleted, "version": before + 1, "tombstoned_at": datetime(2026, 5, 2)},
            {**retired, "version": before + 1, "status": "superseded"},
            {**renamed, "version": before + 1, "entities": ["alpha"]},
            # A write after the pass began that carries the row's names forward.
            {**touched, "version": after},
        ],
        ch=ch,
    )

    work = _pass(ch, org, t0)
    await work._repair(org, NS)
    # The served heads that still hold beta count: kept, touched and merged.
    assert work.cursor.counts == (0, 0, 3)


@pytest.mark.asyncio
async def test_a_link_with_no_key_is_judged_by_its_value_read_by_id(ch: Any, monkeypatch) -> None:
    from server.memory import store as M

    monkeypatch.setattr(app.graph_support, "applies", _keyed)
    org = unique_org("redecide-unkeyed")
    await names.insert_map_rows(ch, [names.map_row(org, NS, "beta", "alpha", strategy="fuzzy")])
    row = _row(org, "s1", VALUE, datetime(2026, 5, 1), content_sha256=sha256_value(VALUE))
    await M.insert_memory_versions([row], ch=ch)
    # Written before links named their row's key, and not yet keyed by the relink worker.
    unkeyed = SortKey("", row["user_id"], "", "")
    link = triple_row_link(
        org,
        NS,
        str(row["memory_id"]),
        row["content_sha256"],
        ("beta", "meet", "gamma"),
        key=unkeyed,
    )
    await ch.insert("loom.entity_triple_rows", [link], settings=async_insert_settings())

    work = _pass(ch, org, await repair.clock_ns(ch))
    await work._repair(org, NS)
    assert work.cursor.counts == (1, 0, 0)
    await work.end("")
    assert await _triples(ch, org) == {("alpha", "meet", "gamma")}


async def _facts_of(ch: Any, org: str, obj: str) -> list[tuple[Any, ...]]:
    """How each stored observation of `alice lives_in <obj>` stands, and who wrote it."""
    rows = await ch.query_all(
        "SELECT valid_from, valid_to, invalid_at, seen_at, last_seen, confidence, adapter_name"
        " FROM loom.entity_triples "
        "WHERE org = {org:String} AND namespace = {ns:String} AND object = {o:String} "
        "ORDER BY seen_at SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "o": obj},
    )
    return [tuple(r.values()) for r in rows]


async def _closes_queued(ch: Any, org: str) -> int:
    """How many of the org's triple closes are still queued."""
    (row,) = await ch.query_all(
        "SELECT count() AS n FROM system.mutations WHERE database = 'loom'"
        " AND table = 'entity_triples' AND NOT is_done AND position(command, {org:String}) > 0",
        params={"org": org},
    )
    return int(row["n"])


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["landed", "queued"])
async def test_a_superseded_value_stays_superseded_under_its_rederived_name(
    ch: Any, monkeypatch, queued: bool
) -> None:
    # Fails when the re-derived row comes out open: with `queued`, the later value's
    # close is still a queued mutation when the pass reads the old rows.
    monkeypatch.setattr(app.graph_support, "applies", _keyed)
    org = unique_org("redecide-closed")
    await names.insert_map_rows(ch, [names.map_row(org, NS, "porto", "oporto", strategy="fuzzy")])
    # An older build stored the join's canonical; a later value of the single-valued
    # relation closed it.
    await _stated(ch, org, "s1", "Alice lives in Porto", ("alice", "lives_in", "oporto"))
    if queued:
        await ch.execute("SYSTEM STOP MERGES loom.entity_triples")  # holds the close
    try:
        await _stated(ch, org, "s2", "Alice lives in London", ("alice", "lives_in", "london"))
        if queued:
            assert await _closes_queued(ch, org)
        else:
            await _mutations_done(ch, org)
        work = _pass(ch, org, await repair.clock_ns(ch))
        await work._repair(org, NS)
    finally:
        if queued:
            await ch.execute("SYSTEM START MERGES loom.entity_triples")
    assert work.cursor.counts[0] == 1
    await work.end("")
    await _mutations_done(ch, org)
    old = await _facts_of(ch, org, "oporto")
    assert old and all(valid_to is not None for _, valid_to, *_ in old)
    assert {o for _, _, o in await _triples(ch, org)} == {"porto", "london"}
    # Closed as the old row was, and seen when it was: London is still the value seen last.
    # Its extractor still owns it, so expiring that extractor's triples removes it.
    assert await _facts_of(ch, org, "porto") == old


@pytest.fixture
def supported(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The relink worker's cursor as this process reads it: one finished sweep that
    keyed links, so the relation reads apply the support test and the repair runs."""
    from server.memory.app import facts, graph_write_marks
    from server.memory.domain.graph_relink import Cursor as RelinkCursor
    from server.workers import status_store

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        return [RelinkCursor(1, keyed=1).text()] if worker == "graph_relink" else []

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    monkeypatch.setattr(app.graph_support, "_REFRESH_SECONDS", 0.0)
    app.graph_support.forget()
    graph_write_marks._reset_for_tests()
    facts.reset_traverse_cache()
    yield
    app.graph_support.forget()
    facts.reset_traverse_cache()


@pytest.mark.asyncio
async def test_a_value_stated_again_after_its_close_stays_current_under_its_rederived_name(
    ch: Any, supported: None
) -> None:
    # Fails when the repair leaves the value's re-derived fact closed and the settle's
    # marker that made the fact current again under the old name, which no row links
    # once the old link is deleted: the relation then has no current value.
    org = unique_org("redecide-restated")
    await names.insert_map_rows(ch, [names.map_row(org, NS, "porto", "oporto", strategy="fuzzy")])
    await _set(org, "home-a", "I live in Porto", ("user", "lives_in", "oporto"))
    await _set(org, "home-b", "I live in London", ("user", "lives_in", "london"))
    # The closing value is deleted: the settle states Porto again with a marker row.
    await _delete(org, "home-b")
    await _settled()
    assert await _homes(org) == {"oporto"}
    await _mutations_done(ch, org)

    work = _pass(ch, org, await repair.clock_ns(ch))
    await work._repair(org, NS)
    await work.end("")
    assert await _until(lambda: _homes(org), lambda got: got == {"porto"}) == {"porto"}
    assert await _related(org, "user") == {"porto"}
