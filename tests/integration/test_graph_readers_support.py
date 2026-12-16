"""The readers of the entity graph other than the `facts` operations read a pair or a
relation only while a live row's current value names it, against ClickHouse: the
expansion and the triple match of graph-mode search, the top entities of
`namespace.summary`, the hubs of `memory.outline`, the communities pass, the graph
export and the related memories of `memory.backlinks`. Each test writes in its own org
and reads what the handlers return; the relink pass is reported as having gone past
every namespace unless a test says otherwise."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from typing import Any

import pytest

from server.memory.domain.graph_relink import Cursor
from tests.integration._resources import unique_org

NS = "readers"
OTHER = "readers-other"


@pytest.fixture
async def ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST unset")
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("graph-readers")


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
def fresh_marks(swept: dict[str, str], ch: Any) -> None:
    from server.memory.app import graph_write_marks

    graph_write_marks._reset_for_tests()


async def _set(
    org: str,
    key: str,
    value: str,
    entities: list[str],
    *relations: tuple[str, str, str],
    namespace: str = NS,
) -> Any:
    """One `memory.set` naming `entities` and stating `relations`, its graph projection
    landed."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import after_write
    from server.memory.app.write import handle_memory_set

    out = await handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=namespace,
            agent="bot",
            memory_key=key,
            value=value,
            entities=entities,
            relations=list(relations),
        )
    )
    await after_write.drain()
    return out


async def _delete(org: str, key: str, *, namespace: str = NS) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    out = await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=namespace, agent="bot", memory_key=key)
    )
    assert out.tombstoned


async def _team(org: str) -> None:
    """Two rows that name alice with one colleague each, and state one relation each."""
    await _set(
        org,
        "pairing",
        "Alice pairs with Bob on reviews",
        ["alice", "bob"],
        ("alice", "pairs_with", "bob"),
    )
    await _set(
        org,
        "mentoring",
        "Alice mentors Cara every Friday",
        ["alice", "cara"],
        ("alice", "mentors", "cara"),
    )


async def _neighbours(ch: Any, org: str, *, namespaces: list[str] | None = None) -> set[str]:
    """The entities graph-mode search expands `alice` to."""
    from server.memory.app.retrieval import fetch_graph_neighbors

    found = await fetch_graph_neighbors(
        ch, org=org, namespace=NS, seed_entities=["alice"], accessible_namespaces=namespaces
    )
    return set(found)


async def test_a_search_does_not_expand_through_a_deleted_rows_pair(org, ch) -> None:
    # Fails when the expansion follows a pair whose only row was deleted: the deleted
    # memory's entity widens the neighbour set and boosts other rows.
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.handler import handle_memory_search

    await _team(org)
    assert await _neighbours(ch, org) == {"bob", "cara"}

    await _delete(org, "mentoring")
    assert await _neighbours(ch, org) == {"bob"}
    search = MemorySearchInput(
        org=org, namespace=NS, query="Alice reviews", search_mode="graph", entity_filter=["alice"]
    )
    found = await handle_memory_search(search)
    assert found.graph_neighbors_added == 1
    assert [hit.memory_key for hit in found.results] == ["pairing"]

    # No supported pair is an empty graph: the search answers from its other legs.
    await _set(org, "office", "Alice reviews happen in the office", ["office"])
    await _delete(org, "pairing")
    assert await _neighbours(ch, org) == set()
    alone = await handle_memory_search(search)
    assert alone.graph_neighbors_added == 0
    assert [hit.memory_key for hit in alone.results] == ["office"]


async def test_an_expansion_over_two_namespaces_tests_each_pair_where_it_is_stored(
    org, ch, swept
) -> None:
    # Fails when a pair of one namespace is held by a row of another, when a namespace
    # the relink pass has not reached is tested by row links, or when the test of one
    # namespace hides the pairs of the other.
    from server.memory.app import graph_support

    both = [NS, OTHER]
    await _team(org)
    await _set(org, "lunch", "Alice has lunch with Dev", ["alice", "dev"], namespace=OTHER)
    await _set(org, "rota", "Alice shares a rota with Erin", ["alice", "erin"], namespace=OTHER)
    assert await _neighbours(ch, org, namespaces=both) == {"bob", "cara", "dev", "erin"}

    await _delete(org, "mentoring")
    await _delete(org, "rota", namespace=OTHER)
    assert await _neighbours(ch, org, namespaces=both) == {"bob", "dev"}

    # The first sweep stands at the second namespace: only the first is past it.
    swept["cursor"] = Cursor(0, org, OTHER).text()
    graph_support.forget()
    assert await _neighbours(ch, org, namespaces=both) == {"bob", "dev", "erin"}


async def test_an_expansion_reads_no_more_link_rows_as_the_namespace_grows(org, ch) -> None:
    # Fails when the hop's support test reads the namespace's links and not those of
    # the seeds' pairs: the expansion of every graph-mode search would then cost the
    # namespace.
    import uuid

    from server.core.ch import query_tag
    from server.core.datetimes import naive_utc_now
    from server.memory.app.retrieval import fetch_graph_neighbors
    from tests.integration.test_graph_walk_support import _SPOKES, _hub, _rows_read

    read: dict[str, int] = {}
    sizes = {"small": 40_000, "large": 400_000}
    for namespace, others in sizes.items():
        # Twenty pairs of `alice`, each named by a live row, among the links of
        # `others` pairs no search asks for.
        await _hub(ch, org, namespace)
        await ch.insert(
            "loom.entity_edges",
            [
                {
                    "org": org,
                    "namespace": namespace,
                    "entity_a": "alice",
                    "entity_b": spoke,
                    "co_occur": 1,
                    "last_seen": naive_utc_now(),
                }
                for spoke in _SPOKES
            ],
        )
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
        tag = f"expansion {namespace} {org}"
        with query_tag(tag):
            found = await fetch_graph_neighbors(
                ch, org=org, namespace=namespace, seed_entities=["alice"]
            )
        assert set(found) == set(_SPOKES)
        read[namespace] = await _rows_read(ch, tag)
    # A read of the seeds' pairs reads a few index granules of each part, whatever the
    # namespace holds; a read of the namespace's links reads them all.
    assert read["large"] - read["small"] < (sizes["large"] - sizes["small"]) // 5, read


async def _matched(ch: Any, org: str, triple: tuple[str, str, str]) -> list[str]:
    """The keys the triple match of graph-mode search boosts for `triple`."""
    from server.memory.app.retrieval import fetch_triple_matched_memories

    return await fetch_triple_matched_memories(ch, org=org, namespace=NS, query_triples=[triple])


async def test_a_row_is_not_boosted_for_a_relation_its_value_no_longer_states(
    org, ch, swept
) -> None:
    # Fails when the match reads a relation's keys by name: a key stays linked to a
    # relation its row was revised away from, and to one its deleted row stated.
    from server.memory.app import graph_support

    pairs = ("alice", "pair_with", "bob")
    await _team(org)
    await _set(
        org,
        "standup",
        "Alice pairs with Bob at the standup",
        ["alice", "bob"],
        ("alice", "pairs_with", "bob"),
    )
    assert await _matched(ch, org, pairs) == ["pairing", "standup"]
    assert await _matched(ch, org, ("alice", "mentor", "?")) == ["mentoring"]

    await _set(
        org,
        "pairing",
        "Alice coaches Dana on Mondays",
        ["alice", "dana"],
        ("alice", "coaches", "dana"),
    )
    assert await _matched(ch, org, pairs) == ["standup"]
    assert await _matched(ch, org, ("alice", "coach", "dana")) == ["pairing"]

    await _delete(org, "standup")
    assert await _matched(ch, org, pairs) == []
    assert await _matched(ch, org, ("alice", "mentor", "?")) == ["mentoring"]

    # A relation stored only as facet edges is the agent's: no row states it, so it
    # boosts no row. A namespace the relink pass has not reached boosts its keys.
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.app import after_write
    from server.memory.app.bulk_set import handle_memory_bulk_set

    entry = _BulkSetEntry(
        memory_key="handbook", value="Alice wrote a handbook", topics=["handbook"]
    )
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=NS, agent="bot", entries=[entry])
    )
    await after_write.drain()
    facet = ("bot", "about", "handbook")
    assert await _matched(ch, org, facet) == []
    swept["cursor"] = Cursor(0, org, NS).text()
    graph_support.forget()
    assert await _matched(ch, org, facet) == ["handbook"]


async def _top_entities(org: str, **args: Any) -> list[str]:
    from server.identity.api.models_namespace_catalog import NamespaceSummaryInput
    from server.identity.app.namespace_summary import handle_namespace_summary

    out = await handle_namespace_summary(NamespaceSummaryInput(org=org, namespace=NS, **args))
    return sorted(e.entity for e in out.top_entities)


async def test_the_summary_lists_no_entity_only_a_deleted_row_named(org) -> None:
    # Fails when the summary lists an entity from the ranking alone: the ranking counts
    # a deleted row's pairs.
    await _team(org)
    assert await _top_entities(org) == ["alice", "bob", "cara"]

    await _delete(org, "mentoring")
    assert await _top_entities(org) == ["alice", "bob"]

    await _delete(org, "pairing")
    assert await _top_entities(org) == []


async def _hubs(org: str, **args: Any) -> list[str]:
    from server.memory.api.models_temporal import MemoryOutlineInput
    from server.memory.app.curation import handle_memory_outline

    out = await handle_memory_outline(
        MemoryOutlineInput(org=org, namespace=NS, agent="bot", sessions_limit=0, **args)
    )
    return [hub.entity for hub in out.hubs]


async def test_the_outline_lists_no_hub_only_deleted_rows_named(org) -> None:
    # Fails when the outline lists a hub from `loom.entity_degree` alone, which never
    # forgets a pair, or stops at the first candidates when none of them is named.
    await _team(org)
    assert sorted(await _hubs(org)) == ["alice", "bob", "cara"]

    await _delete(org, "mentoring")
    assert sorted(await _hubs(org)) == ["alice", "bob"]

    # Six entities of deleted rows rank before the live ones: a list of one tests its
    # first candidates, finds none named, and reads further down the ranking.
    for i in range(3):
        await _set(org, f"gone{i}", f"Aa{i} met Ab{i}", [f"aa{i}", f"ab{i}"])
        await _set(org, f"gone{i}", f"Aa{i} met Ab{i} again", [f"aa{i}", f"ab{i}"])
        await _delete(org, f"gone{i}")
    assert await _hubs(org, hubs_limit=1) == ["alice"]


# The pairs of the hub `alice` in `_hub_beside_a_dead_entity`, one live row each.
_HUB_PAIRS = 40_000
_GONE = ["zed", *(f"zone{i}" for i in range(5))]


async def _hub_beside_a_dead_entity(ch: Any, org: str) -> None:
    """A hub of `_HUB_PAIRS` pairs, each named by a live row, and `zed` with five pairs
    that only a deleted row named, each heavier than the hub: `zed` and its five
    neighbours rank before the hub."""
    import uuid

    from server.core.datetimes import naive_utc_now

    now = naive_utc_now()
    scope = {"org": org, "namespace": NS}
    row = scope | {"agent": "bot", "user_id": "-", "session_id": "-"}
    ids = ("memory_key", "memory_id", "content_sha256")
    pair = ("entity_a", "entity_b")
    spokes = [
        {
            "entity_a": "alice",
            "entity_b": f"spoke{i:05d}",
            "memory_key": f"spoke/{i:05d}",
            "memory_id": str(uuid.UUID(int=i + 1)),
            "content_sha256": f"{i:064x}",
        }
        for i in range(_HUB_PAIRS)
    ]
    deleted = {
        "memory_key": "gone",
        "memory_id": str(uuid.UUID(int=_HUB_PAIRS + 1)),
        "content_sha256": f"{_HUB_PAIRS:064x}",
    }
    gone = [{"entity_a": "zed", "entity_b": name} | deleted for name in _GONE[1:]]
    links = spokes + gone
    stored = row | {"memory_type": "semantic", "value": '"x"', "version": 1}
    await ch.insert(
        "loom.memory",
        [stored | {k: link[k] for k in ids} | {"tombstoned_at": None} for link in spokes]
        + [stored | deleted | {"tombstoned_at": now}],
    )
    await ch.insert("loom.entity_edge_rows", [row | link for link in links])
    await ch.insert(
        "loom.entity_edge_memories",
        [scope | {k: link[k] for k in (*pair, "memory_key")} | {"seen_at": now} for link in links],
    )
    await ch.insert(
        "loom.entity_edges",
        [
            scope
            | {k: link[k] for k in pair}
            | {"co_occur": 2 * _HUB_PAIRS if link["memory_key"] == "gone" else 1, "last_seen": now}
            for link in links
        ],
    )


async def test_an_entity_the_first_read_cannot_decide_is_read_again_alone(
    org, ch, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when one candidate whose strongest pairs lost their rows sends every
    # candidate to the read that tests every pair: beside a hub, each call of the
    # summary and of the outline would read the hub's pairs, their links and their rows.
    from server.core.ch import query_tag
    from tests.integration.test_graph_walk_support import _rows_read

    await _hub_beside_a_dead_entity(ch, org)
    tested: list[list[str]] = []
    query_all = ch.query_all

    async def tagged(sql: str, params: Any = None, **kwargs: Any) -> Any:
        """Each statement of the entity test under a tag of its own."""
        if "frontier" not in (params or {}):
            return await query_all(sql, params, **kwargs)
        tested.append(list(params["frontier"]))
        with query_tag(f"entity test {len(tested)} {org}"):
            return await query_all(sql, params, **kwargs)

    monkeypatch.setattr(ch, "query_all", tagged)
    read: dict[str, int] = {}
    for op, listed in (("namespace.summary", _top_entities), ("memory.outline", _hubs)):
        names = await listed(org)
        assert "alice" in names and not set(names) & set(_GONE), names
        # The first read tests every candidate, and decides each but `zed`: it has
        # more pairs than the read tests and no live row names one of those.
        first, second = tested[-2:]
        assert {"alice", *_GONE} <= set(first) and second == ["zed"]
        read[op] = await _rows_read(ch, f"entity test {len(tested)} {org}")
    assert len(tested) == 4
    # The second read's reverse half scans the namespace's pairs once. It reads no
    # link and no row of the hub, each of which is as many rows again.
    assert max(read.values()) < 2 * _HUB_PAIRS, read


async def _opt_in(ch: Any, org: str) -> None:
    """The namespace as one that asked for consolidation, which the communities pass
    covers."""
    await ch.insert(
        "loom.namespaces",
        [{"org": org, "namespace": NS, "active": True, "consolidation_enabled": True}],
    )


async def _communities(ch: Any, org: str, **config: Any) -> set[str]:
    """The entities of the namespace's latest communities pass, after one more pass
    under `config`."""
    from server.memory.app.entity_communities import (
        EntityCommunitiesConfig,
        run_entity_communities,
    )

    result = await run_entity_communities(
        EntityCommunitiesConfig(org_filter=org, namespace_filter=NS, walked_days=0, **config), ch
    )
    assert result.failed == []
    rows = await ch.query_all(
        "SELECT entity FROM loom.entity_communities"
        " WHERE org = {org:String} AND namespace = {ns:String} AND computed_at = ("
        "   SELECT max(computed_at) FROM loom.entity_communities"
        "   WHERE org = {org:String} AND namespace = {ns:String})"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    return {str(r["entity"]) for r in rows}


async def _outline_communities(org: str) -> list[str]:
    """The labels of the communities `memory.outline` lists."""
    from server.memory.api.models_temporal import MemoryOutlineInput
    from server.memory.app.curation import handle_memory_outline

    out = await handle_memory_outline(
        MemoryOutlineInput(org=org, namespace=NS, agent="bot", sessions_limit=0, hubs_limit=0)
    )
    return [community.label for community in out.communities]


async def test_a_community_loses_an_entity_no_live_row_names_at_the_next_pass(
    org, ch, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the pass partitions the pairs of deleted rows: their entities keep a
    # community, which the outline and the graph view then show.
    from datetime import timedelta

    from server.memory.app import entity_communities

    await _opt_in(ch, org)
    await _team(org)
    await _set(org, "lunch", "Bob has lunch with Cara", ["bob", "cara"])
    assert await _communities(ch, org) == {"alice", "bob", "cara"}

    await _delete(org, "mentoring")
    await _delete(org, "lunch")
    # A pass is dated to the second: the next one is a second later.
    first = entity_communities.naive_utc_now()
    monkeypatch.setattr(entity_communities, "naive_utc_now", lambda: first + timedelta(seconds=1))
    assert await _communities(ch, org) == {"alice", "bob"}

    # No live row names a pair: the pass has nothing to write, and the communities of
    # the pass before it do not stay.
    await _delete(org, "pairing")
    monkeypatch.setattr(entity_communities, "naive_utc_now", lambda: first + timedelta(seconds=2))
    assert await _communities(ch, org) == set()
    assert await _outline_communities(org) == []

    # A later pass that finds a pair writes its communities.
    await _set(org, "retro", "Bob runs the retro with Alice", ["alice", "bob"])
    monkeypatch.setattr(entity_communities, "naive_utc_now", lambda: first + timedelta(seconds=3))
    assert await _communities(ch, org) == {"alice", "bob"}
    assert await _outline_communities(org) == ["alice"]


async def test_a_pass_whose_read_was_cut_removes_no_community(
    org, ch, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a pass that found no live pair among the strongest it read removes the
    # namespace's communities: a weaker pair past the cut can still be named by a live
    # row, and the pass has not tested it.
    from datetime import timedelta

    from server.memory.app import entity_communities

    await _opt_in(ch, org)
    for i in range(3):  # three pairs observed twice: the strongest of the namespace
        await _set(org, f"gone{i}", f"Aa{i} met Ab{i}", [f"aa{i}", f"ab{i}"])
        await _set(org, f"gone{i}", f"Aa{i} met Ab{i} again", [f"aa{i}", f"ab{i}"])
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    # A pass that reads two pairs and one more: the two strongest are partitioned.
    assert await _communities(ch, org, max_edges_per_namespace=2) == {"aa0", "ab0", "aa1", "ab1"}

    # The three strongest pairs lose their rows. The read is cut at them and finds
    # none a live row names: it has not shown that the namespace holds none.
    for i in range(3):
        await _delete(org, f"gone{i}")
    first = entity_communities.naive_utc_now()
    monkeypatch.setattr(entity_communities, "naive_utc_now", lambda: first + timedelta(seconds=1))
    assert await _communities(ch, org, max_edges_per_namespace=2) == {"aa0", "ab0", "aa1", "ab1"}

    # A pass that reads every pair of the namespace finds the one a live row names.
    monkeypatch.setattr(entity_communities, "naive_utc_now", lambda: first + timedelta(seconds=2))
    assert await _communities(ch, org) == {"alice", "bob"}

    # With no live pair in a read that held every pair, the communities are removed.
    await _delete(org, "pairing")
    monkeypatch.setattr(entity_communities, "naive_utc_now", lambda: first + timedelta(seconds=3))
    assert await _communities(ch, org) == set()


async def _exported(ch: Any, org: str, *, live_only: bool = True) -> dict[str, Any]:
    from server.memory.app.entity_export import export_entity_graph

    doc = json.loads(
        await export_entity_graph(ch, org=org, namespace=NS, fmt="jsonld", live_only=live_only)
    )
    label = {item["@id"]: item["label"] for item in doc["@graph"] if item["@type"] == "loom:Entity"}
    return {
        "note": doc["loom:note"],
        "entities": set(label.values()),
        "pairs": {
            (label[item["source"]], label[item["target"]])
            for item in doc["@graph"]
            if item["@type"] == "loom:CoOccurrence"
        },
        "relations": {
            (label[item["subject"]], item["loom:relation"], label[item["object"]])
            for item in doc["@graph"]
            if item["@type"] == "loom:Statement"
        },
    }


async def test_the_live_export_holds_no_fact_of_a_deleted_row(org, ch) -> None:
    # Fails when the live export writes out a deleted memory's pairs or relations, or
    # when the export of the stored rows does not say that it holds them.
    await _team(org)
    whole = await _exported(ch, org)
    assert whole["pairs"] == {("alice", "bob"), ("alice", "cara")}
    assert whole["relations"] == {("alice", "pair_with", "bob"), ("alice", "mentor", "cara")}

    await _delete(org, "mentoring")
    live = await _exported(ch, org)
    assert live["entities"] == {"alice", "bob"}
    assert live["pairs"] == {("alice", "bob")}
    assert live["relations"] == {("alice", "pair_with", "bob")}
    assert "every stored fact" not in live["note"]

    stored = await _exported(ch, org, live_only=False)
    assert stored["pairs"] == whole["pairs"]
    assert stored["relations"] == whole["relations"]
    assert "every stored fact" in stored["note"]


async def _related(org: str, key: str, *, namespace: str = NS) -> dict[str, list[str]]:
    """The memories a default `memory.backlinks` of `key` lists as sharing its entities,
    in the order listed, each with the entities shared."""
    from server.memory.api.models_temporal import MemoryBacklinksInput
    from server.memory.app.curation import handle_memory_backlinks

    out = await handle_memory_backlinks(
        MemoryBacklinksInput(org=org, namespace=namespace, agent="bot", memory_key=key)
    )
    return {r.memory_key: sorted(r.shared_entities) for r in out.related}


async def _named(
    ch: Any, org: str, names: dict[str, list[tuple[str, str]]], *, namespace: str = NS
) -> None:
    """A live row under each key of `names`, linked by row and by key name to the pairs
    listed for it, each link observed once."""
    import uuid

    from server.core.datetimes import naive_utc_now

    now = naive_utc_now()
    scope = {"org": org, "namespace": namespace}
    row = scope | {"agent": "bot", "user_id": "-", "session_id": "-"}
    rows, links = [], []
    for at, (key, pairs) in enumerate(names.items()):
        ids = {"memory_key": key, "memory_id": str(uuid.uuid4()), "content_sha256": f"{at:064x}"}
        stored = {"memory_type": "semantic", "value": '"x"', "version": 1, "tombstoned_at": None}
        rows.append(row | ids | stored)
        links += [ids | {"entity_a": a, "entity_b": b} for a, b in pairs]
    pair = ("entity_a", "entity_b")
    await ch.insert("loom.memory", rows)
    await ch.insert("loom.entity_edge_rows", [row | link for link in links])
    await ch.insert(
        "loom.entity_edge_memories",
        [scope | {k: link[k] for k in (*pair, "memory_key")} | {"seen_at": now} for link in links],
    )
    await ch.insert(
        "loom.entity_edges",
        [scope | {k: link[k] for k in pair} | {"co_occur": 1, "last_seen": now} for link in links],
    )


async def test_backlinks_do_not_follow_a_deleted_rows_link(org) -> None:
    # Fails when the related memories are read by the pairs a key name is linked to: a
    # deleted memory, and one revised away from the shared entity, stay listed.
    await _team(org)
    await _set(org, "standup", "Alice pairs with Bob at the standup", ["alice", "bob"])
    assert await _related(org, "pairing") == {"mentoring": ["alice"], "standup": ["alice"]}

    await _delete(org, "mentoring")
    assert await _related(org, "pairing") == {"standup": ["alice"]}

    await _set(org, "standup", "Dana runs the standup with Erin", ["dana", "erin"])
    assert await _related(org, "pairing") == {}

    # The asked memory's own link is tested too.
    await _set(org, "standup", "Alice pairs with Bob at the standup", ["alice", "bob"])
    assert await _related(org, "pairing") == {"standup": ["alice"]}
    await _set(org, "pairing", "Dana reviews with Erin", ["dana", "erin"])
    assert await _related(org, "pairing") == {}
    await _set(org, "pairing", "Alice pairs with Bob on reviews", ["alice", "bob"])
    await _delete(org, "pairing")
    assert await _related(org, "pairing") == {}


async def test_backlinks_rank_every_memory_that_holds_a_popular_pair(org, ch) -> None:
    # Fails when the keys of a pair are cut before the memories are ranked: a memory
    # that shares two entities falls off the list of a pair more memories hold than
    # the cut keeps, and is listed after the ones that share one, or not at all.
    crowd = {f"crowd/{i:03d}": [("bob", "zoe")] for i in range(205)}
    both = [("alice", "bob"), ("alice", "zoe"), ("bob", "zoe")]
    await _named(ch, org, {"asked": [("alice", "bob")], **crowd, "zz-both": both})

    related = await _related(org, "asked")
    assert list(related) == ["zz-both", *list(crowd)[:19]]
    assert related["zz-both"] == ["alice", "bob"]
    assert related["crowd/000"] == ["bob"]


async def test_backlinks_follow_no_pair_of_a_hub(
    org, ch, swept, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the read tests the pairs of an entity most memories name: a default
    # call of a memory that names such an entity would read the links and the rows of
    # a large share of the namespace. Also fails when a memory that holds the asked
    # memory's pair of a hub and another entity is not listed for that other entity.
    from server.core.ch import query_tag
    from server.memory.app import graph_support
    from tests.integration.test_graph_walk_support import _rows_read

    query_all = ch.query_all
    tag = {"now": ""}

    async def tagged(sql: str, params: Any = None, **kwargs: Any) -> Any:
        """The statement of the related memories under the tag of the call."""
        if "loom.entity_edge_memories" not in sql:
            return await query_all(sql, params, **kwargs)
        with query_tag(tag["now"]):
            return await query_all(sql, params, **kwargs)

    monkeypatch.setattr(ch, "query_all", tagged)
    sizes = {"small": 4_000, "large": 40_000}
    read: dict[str, int] = {}
    for namespace, spokes in sizes.items():
        # `alice` is named with one entity each by `spokes` memories; `bob` by three,
        # of which `twin` names him second, in the pair the asked memory holds.
        hub = {f"spoke/{i:05d}": [("alice", f"spoke{i:05d}")] for i in range(spokes)}
        beside = {"pairing": [("bob", "cara")], "twin": [("alice", "bob")]}
        await _named(ch, org, {"asked": [("alice", "bob")]} | beside | hub, namespace=namespace)

        swept["cursor"] = Cursor(1, keyed=1).text()
        graph_support.forget()
        tag["now"] = f"backlinks tested {namespace} {org}"
        shared = {"pairing": ["bob"], "twin": ["bob"]}
        assert await _related(org, "asked", namespace=namespace) == shared
        read[f"tested {namespace}"] = await _rows_read(ch, tag["now"])

        # Read without the test, the memories that share the hub are listed too.
        swept["cursor"] = Cursor(0, org, namespace).text()
        graph_support.forget()
        tag["now"] = f"backlinks stored {namespace} {org}"
        stored = await _related(org, "asked", namespace=namespace)
        assert list(stored) == ["pairing", *list(hub)[:19]]
        read[f"stored {namespace}"] = await _rows_read(ch, tag["now"])
    # The tested read finds the links of the asked key by name, which reads each link
    # of the namespace once (`own`): a row a pair, plus the whole granules each part
    # adds to each of its reads. A read that follows the hub also reads its pairs by
    # name, their links by row and their rows: four rows a pair. The bar is between.
    grown = read["tested large"] - read["tested small"]
    assert grown < 3 * (sizes["large"] - sizes["small"]), read


async def test_a_namespace_the_backfill_has_not_reached_is_read_as_before(org, ch, swept) -> None:
    # Fails when a namespace whose older values are not linked yet is read by row
    # links: every fact a value written before the links stated would be hidden.
    from server.memory.app import graph_support

    await _team(org)
    await _delete(org, "mentoring")
    assert await _neighbours(ch, org) == {"bob"}

    # The first sweep stands at this namespace: it has not gone past it.
    swept["cursor"] = Cursor(0, org, NS).text()
    graph_support.forget()
    assert await _neighbours(ch, org) == {"bob", "cara"}
    assert await _matched(ch, org, ("alice", "mentor", "cara")) == ["mentoring"]
    assert await _top_entities(org) == ["alice", "bob", "cara"]
    assert sorted(await _hubs(org)) == ["alice", "bob", "cara"]
    assert await _related(org, "pairing") == {"mentoring": ["alice"]}
    assert (await _exported(ch, org))["pairs"] == {("alice", "bob"), ("alice", "cara")}
