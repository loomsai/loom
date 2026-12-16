"""The entities of a revision against ClickHouse: the ones it declares, the row's own
that its new text still names, and the pair links at the value the row holds."""

from __future__ import annotations

import asyncio
from itertools import combinations
from typing import Any

import pytest

from server.memory.domain.entity_sentinels import PARSE_FAILED_SENTINEL, public_entities
from tests.integration._resources import unique_org
from tests.integration.same_key._rows import _open_edge_pairs

NS = "revision-entities"
KEY = "fleet_note"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("revision-entities")


def _pairs(*names: str) -> set[tuple[str, str]]:
    return {(a, b) for a, b in combinations(sorted(names), 2)}


async def _head(ch: Any, org: str, memory_id: str) -> dict[str, Any]:
    (row,) = await ch.query_all(
        "SELECT entities, toString(content_sha256) AS sha, version FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_id = {id:UUID}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "id": memory_id},
    )
    return {
        "entities": list(row["entities"]),
        "sha": str(row["sha"]),
        "version": int(row["version"]),
    }


async def _links(ch: Any, org: str, memory_id: str, sha: str) -> set[tuple[str, str]]:
    from server.memory.store import edge_row_links

    return set(
        await edge_row_links.pairs_at(
            ch, org=org, namespace=NS, memory_id=memory_id, content_sha256=sha
        )
    )


async def _weights(ch: Any, org: str) -> dict[tuple[str, str], int]:
    """Each pair's weight as the graph reads sum it: one per observation written."""
    rows = await ch.query_all(
        "SELECT entity_a, entity_b, sum(co_occur) AS weight FROM loom.entity_edges"
        " WHERE org = {org:String} AND namespace = {ns:String} GROUP BY entity_a, entity_b"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS},
    )
    return {(str(r["entity_a"]), str(r["entity_b"])): int(r["weight"]) for r in rows}


async def _written(
    ch: Any, org: str, value: str, entities: list[str], user_id: str = "u1", **fields: Any
) -> str:
    """A row of `user_id` holding `value` with the declared `entities`, its pair links in."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import after_write
    from server.memory.app.write import handle_memory_set

    out = await handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=NS,
            agent="bot",
            user_id=user_id,
            session_id="s1",
            memory_key=KEY,
            value=value,
            entities=entities,
            **fields,
        )
    )
    await after_write.drain()
    return str(out.memory_id)


async def _tagged(ch: Any, org: str, memory_id: str, entities: list[str]) -> None:
    """The row's head with `entities`, as the `entity_extractor` worker writes its tags."""
    from server.memory.store import entities as entity_store

    head = await _head(ch, org, memory_id)
    written = await entity_store.apply_entities_batch(
        [
            {
                "org": org,
                "namespace": NS,
                "agent": "bot",
                "user_id": "u1",
                "session_id": "s1",
                "memory_key": KEY,
                "version": head["version"],
                "content_sha256": head["sha"],
                "entities": entities,
            }
        ],
        ch=ch,
    )
    assert written["memory"] == 1


async def _revised(org: str, memory_id: str, **fields: Any) -> Any:
    """`memory.update_by_id` with `fields`, and what it left to run after its answer."""
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app import after_write
    from server.memory.app.update import handle_memory_update_by_id

    out = await handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=org, memory_id=memory_id, **fields)
    )
    await after_write.drain()
    return out


async def test_a_revision_keeps_the_pair_of_two_declared_entities_its_text_still_names(
    ch, org
) -> None:
    """A revision that copies the replaced value's entities keeps `lyra` on the row, and
    one that pairs only mined names links `orion` and `vega` by the luck of the text."""
    memory_id = await _written(ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega", "Lyra"])
    first = await _head(ch, org, memory_id)
    assert await _links(ch, org, memory_id, first["sha"]) == _pairs("orion", "vega", "lyra")

    out = await _revised(org, memory_id, value="Orion ships with Vega")

    head = await _head(ch, org, memory_id)
    assert head["sha"] == out.content_sha256 != first["sha"]
    assert head["entities"] == ["orion", "vega"]
    links = await _links(ch, org, memory_id, head["sha"])
    assert _pairs("orion", "vega") <= links
    assert not any("lyra" in pair for pair in links)


async def test_a_revision_that_sends_none_pairs_the_kept_entities_and_the_mined_names(
    ch, org
) -> None:
    """A revision that pairs only the kept entities leaves `panama`, which only the new
    text names, out of the graph; the stored list stays the kept one."""
    memory_id = await _written(
        ch, org, "Billing runs on the ledger", ["Billing Services", "Ledger"]
    )

    await _revised(org, memory_id, value="Billing services moved the ledger to Panama")

    head = await _head(ch, org, memory_id)
    assert head["entities"] == ["billing service", "ledger"]
    links = await _links(ch, org, memory_id, head["sha"])
    assert ("billing service", "ledger") in links
    assert ("ledger", "panama") in links


async def test_a_revision_of_a_row_the_worker_tagged_is_mined(ch, org) -> None:
    """A revision that reads the worker's tags as a writer's list links no pair of the new
    value: `alice` alone is kept, and `lisbon` is never paired."""
    memory_id = await _written(ch, org, "Alice moved to Berlin", [])
    await _tagged(ch, org, memory_id, ["alice", "berlin"])

    await _revised(org, memory_id, value="Alice moved to Lisbon")

    head = await _head(ch, org, memory_id)
    assert head["entities"] == ["alice"]
    links = await _links(ch, org, memory_id, head["sha"])
    assert ("alice", "lisbon") in links
    assert not any("berlin" in pair for pair in links)


async def test_a_revision_that_declares_entities_replaces_the_rows_list(ch, org) -> None:
    """A revision that ignores its `entities` keeps `vega` and never links `panama canal`."""
    memory_id = await _written(ch, org, "Orion ships with Vega", ["Orion", "Vega"])

    await _revised(
        org,
        memory_id,
        value="Orion ships with Vega through the Panama canal",
        entities=["Orion", "Panama Canal"],
    )

    head = await _head(ch, org, memory_id)
    assert head["entities"] == ["orion", "panama canal"]
    assert await _links(ch, org, memory_id, head["sha"]) == _pairs("orion", "panama canal")


async def test_a_revision_of_an_undeclared_row_is_mined_as_before(ch, org) -> None:
    """A revision that mines nothing for a row with no entities leaves its new value
    out of the graph."""
    memory_id = await _written(ch, org, "Orion ships with Vega", [])

    await _revised(org, memory_id, value="Orion ships with Lyra")

    head = await _head(ch, org, memory_id)
    assert head["entities"] == []
    links = await _links(ch, org, memory_id, head["sha"])
    assert ("lyra", "orion") in links
    assert not any("vega" in pair for pair in links)


async def test_redeclaring_entities_for_the_same_value_removes_the_pairs_no_longer_declared(
    ch, org
) -> None:
    """A write that leaves the links of the first declaration keeps `lyra` linked to a
    value whose row no longer names it."""
    memory_id = await _written(ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega", "Lyra"])
    first = await _head(ch, org, memory_id)

    out = await _revised(org, memory_id, entities=["Orion", "Vega"])

    head = await _head(ch, org, memory_id)
    assert head["sha"] == out.content_sha256 == first["sha"]
    assert head["entities"] == ["orion", "vega"]
    assert await _links(ch, org, memory_id, head["sha"]) == _pairs("orion", "vega")
    # No other row names `lyra`, so its two edges ended with their links.
    assert await _open_edge_pairs(ch, org) == _pairs("orion", "vega")


async def test_declaring_the_same_entities_again_for_the_same_value_adds_no_weight(ch, org) -> None:
    """A declaration that writes an observation for a pair its row already links at the
    value raises that pair's weight by one each time the same list is sent."""
    memory_id = await _written(ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega", "Lyra"])
    first = await _head(ch, org, memory_id)
    once = dict.fromkeys(_pairs("orion", "vega", "lyra"), 1)
    assert await _weights(ch, org) == once

    for _ in range(3):
        await _revised(org, memory_id, entities=["Orion", "Vega", "Lyra"])

    head = await _head(ch, org, memory_id)
    assert head["sha"] == first["sha"]
    assert head["entities"] == ["orion", "vega", "lyra"]
    assert await _weights(ch, org) == once
    assert await _links(ch, org, memory_id, head["sha"]) == set(once)
    assert await _open_edge_pairs(ch, org) == set(once)


async def test_declaring_one_more_entity_for_the_same_value_weighs_only_its_pairs(ch, org) -> None:
    """A declaration that projects its whole list counts the pair of `orion` and `vega`,
    which the row linked already, a second time."""
    memory_id = await _written(ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega"])
    assert await _weights(ch, org) == {("orion", "vega"): 1}

    await _revised(org, memory_id, entities=["Orion", "Vega", "Lyra"])

    once = dict.fromkeys(_pairs("orion", "vega", "lyra"), 1)
    assert await _weights(ch, org) == once
    head = await _head(ch, org, memory_id)
    assert await _links(ch, org, memory_id, head["sha"]) == set(once)
    assert await _open_edge_pairs(ch, org) == set(once)


async def test_a_revision_that_changes_the_value_weighs_every_pair_of_its_list(ch, org) -> None:
    """A new value is a new observation of every pair it names: one that skips the pairs
    its row linked at the replaced value leaves the new value with no link to them."""
    memory_id = await _written(ch, org, "Orion ships with Vega", ["Orion", "Vega"])

    out = await _revised(
        org, memory_id, value="Orion ships with Vega and Lyra", entities=["Orion", "Vega", "Lyra"]
    )

    assert await _weights(ch, org) == {
        ("orion", "vega"): 2,
        ("lyra", "orion"): 1,
        ("lyra", "vega"): 1,
    }
    assert await _links(ch, org, memory_id, out.content_sha256) == _pairs("orion", "vega", "lyra")


@pytest.mark.parametrize("entities", [[], ["Orion"]])
async def test_redeclaring_fewer_than_two_entities_for_the_same_value_ends_every_edge(
    ch, org, entities: list[str]
) -> None:
    """A drop that deletes the links first leaves the row with none at its value, so its
    key link holds the three edges open."""
    memory_id = await _written(ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega", "Lyra"])
    first = await _head(ch, org, memory_id)
    assert await _open_edge_pairs(ch, org) == _pairs("orion", "vega", "lyra")

    await _revised(org, memory_id, entities=entities)

    head = await _head(ch, org, memory_id)
    assert head["sha"] == first["sha"]
    assert public_entities(head["entities"]) == [e.lower() for e in entities]
    assert await _links(ch, org, memory_id, head["sha"]) == set()
    assert await _open_edge_pairs(ch, org) == set()


# 25 names: one more than a row pairs. The first sent is the last by spelling.
_STARS = [
    "Zenith", "Altair", "Bellatrix", "Capella", "Deneb", "Electra", "Fomalhaut", "Gacrux",
    "Hadar", "Izar", "Kochab", "Mimosa", "Nunki", "Polaris", "Rigel", "Sirius", "Tarazed",
    "Unukalhai", "Vega", "Wezen", "Alcor", "Betelgeuse", "Castor", "Diphda", "Acrux",
]  # fmt: skip


async def test_redeclaring_more_entities_than_a_row_pairs_keeps_the_links_it_wrote(ch, org) -> None:
    """A drop that caps the row's entities by spelling, where the projection caps them as
    sent, deletes the links of `zenith` that the same revision wrote and ends its edges."""
    memory_id = await _written(ch, org, "Orion ships with Vega", ["Orion", "Vega"])

    await _revised(org, memory_id, entities=_STARS)

    head = await _head(ch, org, memory_id)
    assert head["entities"] == [name.lower() for name in _STARS]
    # The first 24 as sent are paired, up to the most pairs one row links: each is linked.
    paired = set(head["entities"][:24])
    links = await _links(ch, org, memory_id, head["sha"])
    assert {name for pair in links for name in pair} == paired
    assert await _open_edge_pairs(ch, org) == links


async def test_an_unlinked_row_of_the_same_key_holds_no_pair_a_declaration_drops(ch, org) -> None:
    """A drop that hides the row's links from the key's links lets another user's row of
    the same key, which links nothing, hold the three edges open by the key link."""
    await _written(ch, org, "n/a", [], user_id="u2")
    memory_id = await _written(ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega", "Lyra"])
    first = await _head(ch, org, memory_id)
    assert await _open_edge_pairs(ch, org) == _pairs("orion", "vega", "lyra")

    await _revised(org, memory_id, entities=[])

    assert await _links(ch, org, memory_id, first["sha"]) == set()
    assert await _open_edge_pairs(ch, org) == set()


async def test_a_list_declared_while_a_drop_ends_edges_keeps_its_links_and_edges(
    ch, org, monkeypatch
) -> None:
    """A drop that deletes the links it chose before it ended their edges removes the
    links of a list declared meanwhile, and leaves that list's edges ended."""
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app import after_write, projections
    from server.memory.app.update import handle_memory_update_by_id

    memory_id = await _written(ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega", "Lyra"])
    end_edges = projections.end_edges
    later: list[Any] = []

    async def end_after_a_later_write(*args: Any, **kwargs: Any) -> list[str]:
        # The narrowing drop has read the row: the wider list lands before it ends an edge.
        if kwargs.get("dropped_versions") and not later:
            later.append(
                await handle_memory_update_by_id(
                    MemoryUpdateByIdInput(
                        org=org, memory_id=memory_id, entities=["Orion", "Vega", "Lyra"]
                    )
                )
            )
        return await end_edges(*args, **kwargs)

    monkeypatch.setattr(projections, "end_edges", end_after_a_later_write)
    await _revised(org, memory_id, entities=["Orion", "Lyra"])
    await after_write.drain()  # the later write's own drop

    assert [out.updated for out in later] == [True]
    head = await _head(ch, org, memory_id)
    assert head["entities"] == ["orion", "vega", "lyra"]
    assert await _links(ch, org, memory_id, head["sha"]) == _pairs("orion", "vega", "lyra")
    assert await _open_edge_pairs(ch, org) == _pairs("orion", "vega", "lyra")


async def test_a_high_rows_revision_links_the_pairs_of_the_entities_it_declares(ch, org) -> None:
    """A revision that projects nothing for a 'high' row stores `lyra` and links it to
    neither `orion` nor `vega`, where `memory.set` links a 'high' row's declared pairs."""
    memory_id = await _written(
        ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega"], sensitivity="high"
    )
    first = await _head(ch, org, memory_id)
    assert await _links(ch, org, memory_id, first["sha"]) == _pairs("orion", "vega")

    await _revised(org, memory_id, entities=["Orion", "Vega", "Lyra"])

    head = await _head(ch, org, memory_id)
    assert head["sha"] == first["sha"]
    assert head["entities"] == ["orion", "vega", "lyra"]
    assert await _links(ch, org, memory_id, head["sha"]) == _pairs("orion", "vega", "lyra")
    assert await _open_edge_pairs(ch, org) == _pairs("orion", "vega", "lyra")


async def test_an_empty_declaration_leaves_the_row_no_pair(ch, org) -> None:
    """A revision that reads `[]` as "not sent" keeps the pair of `orion` and `vega`."""
    memory_id = await _written(ch, org, "Orion ships with Vega", ["Orion", "Vega"])

    # The revision awaits its projection, so a pair it made would be in once it answers.
    await _revised(org, memory_id, value="Orion ships with Vega and Lyra", entities=[])

    head = await _head(ch, org, memory_id)
    assert public_entities(head["entities"]) == []
    assert await _links(ch, org, memory_id, head["sha"]) == set()


async def test_an_empty_declaration_is_not_left_for_the_worker_to_tag(ch, org) -> None:
    """An empty array is what the `entity_extractor` worker scans for: it would write its
    own names onto a row whose writer said the value names none."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get
    from server.memory.store.entities import find_unentitied_keys

    memory_id = await _written(ch, org, "Orion ships with Vega", ["Orion", "Vega"])

    await _revised(org, memory_id, entities=[])

    assert (
        await find_unentitied_keys(batch_size=10, org_filter=org, ch=ch, exclude_orgs=frozenset())
        == []
    )
    # The mark that keeps the worker away is not an entity a read shows.
    got = await handle_memory_get(
        MemoryGetInput(
            org=org, namespace=NS, agent="bot", user_id="u1", session_id="s1", memory_key=KEY
        )
    )
    assert got.entities == []


async def _mirror_entities(ch: Any, org: str) -> list[list[str]]:
    """The entities of each live search document of the key."""
    rows = await ch.query_all(
        "SELECT entities FROM loom.memory_embeddings FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " AND tombstoned_at IS NULL SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "key": KEY},
    )
    return [list(r["entities"]) for r in rows]


async def _unentitied(ch: Any, org: str) -> list[str]:
    """The keys the `entity_extractor` worker's scan would read."""
    from server.memory.store.entities import find_unentitied_keys

    keys = await find_unentitied_keys(
        batch_size=10, org_filter=org, ch=ch, exclude_orgs=frozenset()
    )
    return [k["memory_key"] for k in keys]


async def test_a_set_of_the_same_value_keeps_the_heads_entities(ch, org) -> None:
    """A set that repeats the value with no entities keeps the head's entities on both
    tables, and the worker's key scan skips it; a set of new text leaves it to the
    worker."""
    memory_id = await _written(ch, org, "Alice moved to Berlin", [])
    await _tagged(ch, org, memory_id, ["alice", "berlin"])
    tagged = await _head(ch, org, memory_id)

    await _written(ch, org, "Alice moved to Berlin", [], tags=["relocation"])

    head = await _head(ch, org, memory_id)
    assert head["sha"] == tagged["sha"] and head["version"] > tagged["version"]
    assert head["entities"] == ["alice", "berlin"]
    assert await _mirror_entities(ch, org) == [["alice", "berlin"]]
    assert await _unentitied(ch, org) == []

    # New text is the worker's to read.
    await _written(ch, org, "Alice moved to Lisbon", [])

    head = await _head(ch, org, memory_id)
    assert head["sha"] != tagged["sha"] and head["entities"] == []
    assert await _mirror_entities(ch, org) == [[]]
    assert await _unentitied(ch, org) == [KEY]


async def test_a_set_of_the_same_value_leaves_a_parse_failure_to_the_worker(ch, org) -> None:
    """The mark is about the model's replies, not the text: the worker tries the row
    again."""
    memory_id = await _written(ch, org, "Alice moved to Berlin", [])
    await _tagged(ch, org, memory_id, [PARSE_FAILED_SENTINEL])

    await _written(ch, org, "Alice moved to Berlin", [], tags=["relocation"])

    assert (await _head(ch, org, memory_id))["entities"] == []
    assert await _unentitied(ch, org) == [KEY]


async def test_a_high_set_of_a_high_rows_value_keeps_its_entities_and_pairs(ch, org) -> None:
    """A 'high' set of a 'high' row's value that sends no entities keeps them, and the drop
    it owes keeps their pair."""
    text = "Orion ships with Vega"
    memory_id = await _written(ch, org, text, ["Orion", "Vega"], sensitivity="high")
    first = await _head(ch, org, memory_id)

    await _written(ch, org, text, [], sensitivity="high", tags=["fleet"])

    head = await _head(ch, org, memory_id)
    assert head["sha"] == first["sha"] and head["version"] > first["version"]
    assert head["entities"] == ["orion", "vega"]
    assert await _links(ch, org, memory_id, head["sha"]) == _pairs("orion", "vega")
    assert await _open_edge_pairs(ch, org) == _pairs("orion", "vega")


async def test_a_set_that_makes_a_row_high_keeps_its_entities_and_drops_the_mined_pairs(
    ch, org
) -> None:
    """As `memory.update` and the sensitivity sweep do: the row keeps the worker's tags,
    and the drop it owes ends the pairs mined from its text and keeps the tags' pair."""
    text = "Orion ships with Vega and Lyra"
    memory_id = await _written(ch, org, text, [])
    await _tagged(ch, org, memory_id, ["orion", "vega"])
    first = await _head(ch, org, memory_id)
    assert ("lyra", "orion") in await _links(ch, org, memory_id, first["sha"])

    await _written(ch, org, text, [], sensitivity="high")

    head = await _head(ch, org, memory_id)
    assert head["sha"] == first["sha"] and head["entities"] == ["orion", "vega"]
    assert await _links(ch, org, memory_id, head["sha"]) == _pairs("orion", "vega")
    assert await _open_edge_pairs(ch, org) == _pairs("orion", "vega")


async def test_a_set_of_the_same_value_keeps_the_entities_it_sends(ch, org) -> None:
    memory_id = await _written(ch, org, "Orion ships with Vega", ["Orion", "Vega"])

    await _written(ch, org, "Orion ships with Vega", ["Vega"])

    assert (await _head(ch, org, memory_id))["entities"] == ["vega"]


async def test_concurrent_revisions_leave_the_links_of_the_heads_entities(ch, org) -> None:
    """Eight writes at once declare one of two lists for the value the row holds. A drop
    that reads the row before a later write lands, or that deletes that write's links,
    leaves links the head's list does not describe."""
    from server.memory.app import after_write
    from server.memory.store.pg_memory import AdmissionContendedError

    memory_id = await _written(ch, org, "Orion ships with Vega and Lyra", ["Orion", "Vega"])
    lists = (["Orion", "Vega", "Lyra"], ["Orion", "Lyra"])

    done = await asyncio.gather(
        *(_revised(org, memory_id, entities=lists[n % 2]) for n in range(8)),
        return_exceptions=True,
    )
    await after_write.drain()

    # A write refused over a head another one moved wrote nothing.
    assert [d for d in done if isinstance(d, BaseException)] == [
        d for d in done if isinstance(d, AdmissionContendedError)
    ]
    assert any(not isinstance(d, BaseException) for d in done)
    head = await _head(ch, org, memory_id)
    assert head["entities"] in (["orion", "vega", "lyra"], ["orion", "lyra"])
    assert await _links(ch, org, memory_id, head["sha"]) == _pairs(*head["entities"])
    assert await _open_edge_pairs(ch, org) == _pairs(*head["entities"])
