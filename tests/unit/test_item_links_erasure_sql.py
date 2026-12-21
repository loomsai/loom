"""The erasure of the tables derived from one item, on clickhouse-local over the
production tables and views: a namespace's rows go and another's stay; a user's go by
whole key, the rows naming their person entity and the `person:` assertions they made
too, whoever owns them; a run that stopped between two deletes finds what it left; a
held owner keeps its rows; and the census predicates count what the steps leave."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.erasure.domain.held_scope import DocFilter
from server.erasure.store import census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_item_links as steps
from server.erasure.store.mutations import doc_filter_scope
from server.erasure.store.predicates import NS_EQ, person_ends
from server.knowledge.domain.addresses import ENTITY_KEY_CHARS_MAX, key, person_address
from tests.unit import clickhouse_local
from tests.unit.item_link_rows import (
    ORG,
    TABLES,
    alias,
    audit,
    count,
    derivation,
    facet,
    insert,
    kept,
    link,
)

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

BO = person_address("bo")
SPELLINGS = ["bo"]


@pytest.fixture(autouse=True)
def direct_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each delete runs at once on the local database, with no system.mutations poll."""

    async def lightweight(
        table: str, *, where: str, params: dict[str, Any], ch: Any, **_: Any
    ) -> None:
        await ch.execute(
            f"DELETE FROM {table} WHERE {where} SETTINGS lightweight_deletes_sync = 2", params
        )

    async def mutation(
        table: str, *, mutation: str, where: str, params: dict[str, Any], ch: Any, **kw: Any
    ) -> None:
        await ch.execute(
            f"ALTER TABLE {table} {mutation} WHERE {where} SETTINGS mutations_sync = 2",
            {**params, **(kw.get("stamp") or {})},
        )

    monkeypatch.setattr(erasure_mutations, "run_lightweight_delete", lightweight)
    monkeypatch.setattr(erasure_mutations, "run_mutation", mutation)


async def _seed(ch: Any) -> None:
    """bo's rows, rows naming bo's person entity or asserted by bo, and ana's rows that
    stay; `team` holds one of bo's links."""
    await insert(
        ch,
        "loom.item_links",
        [
            # bo's link, rewritten by ana: the key goes whole
            link("kb://a.md", "kb://b.md", user="bo", version=1),
            link("kb://a.md", "kb://b.md", user="ana", version=2),
            # an end at bo's person entity, and bo's person assertion on another's item
            link("kb://a.md", BO, asserter="field:owner"),
            link("kb://c.md", "kb://d.md", asserter="person:human:bo", user="sync"),
            # ana's link to the address bo wrote: the owner's own text states it
            link("kb://c.md", "kb://a.md"),
            link("kb://x.md", "kb://b.md", ns="team", user="bo"),
        ],
    )
    # an end row a stopped run left: its link row is gone
    await insert(
        ch,
        "loom.item_link_ends",
        [
            {
                **{
                    c: v
                    for c, v in link("kb://e.md", "kb://b.md", user="bo").items()
                    if c not in ("from_address", "to_address", "from_key", "to_key")
                },
                "end_key": key(ORG, "kb://e.md"),
                "direction": "out",
                "other_key": key(ORG, "kb://b.md"),
                "end_address": "kb://e.md",
                "other_address": "kb://b.md",
            }
        ],
    )
    await insert(
        ch,
        "loom.address_aliases",
        [
            alias("kb://a.md", "kb://old-a.md", "kb://a.md", user="bo", version=1),
            alias("kb://a.md", "kb://old-a.md", "kb://a.md", user="ana", version=2),
            alias("kb://c.md", "entity:account/b-17", BO),
            alias("kb://c.md", "kb://old-c.md", "kb://c.md"),
        ],
    )
    await insert(
        ch,
        "loom.document_facets",
        [
            facet("kb://a.md", "owner", BO, value_type="person"),
            facet("kb://a.md", "priority", "high", user="bo"),
            facet("kb://c.md", "priority", "low"),
            # a keyword that spells bo's address is no person value
            facet("kb://c.md", "label", BO),
        ],
    )
    await insert(
        ch,
        "loom.item_derivations",
        [derivation("kb://a.md", user="bo"), derivation("kb://c.md")],
    )
    await insert(
        ch,
        "loom.link_audit_labels",
        [
            audit("s1", "kb://a.md", user="bo"),
            audit("s2", "kb://c.md", to=BO),
            audit("s3", "kb://c.md"),
            # a sample of a pub item, held by a team source
            audit("s4", "kb://c.md", ns="team"),
        ],
    )


async def _owners(ch: Any, table: str) -> list[tuple[Any, ...]]:
    owner = (
        "source_uri"
        if table in ("document_facets", "document_facet_items", "item_derivations")
        else "owner_uri"
    )
    rows = await ch.query_all(
        f"SELECT namespace, {owner} AS o, user_id FROM loom.{table} ORDER BY ALL"
    )
    return [(r["namespace"], r["o"], r["user_id"]) for r in rows]


async def _erase_user(ch: Any) -> int:
    n = await steps.delete_links_by_user(ORG, SPELLINGS, ch=ch)
    n += await steps.delete_facets_by_user(ORG, SPELLINGS, ch=ch)
    return n + await steps.delete_audits_by_user(ORG, SPELLINGS, ch=ch)


async def test_a_user_erasure_deletes_by_whole_key(tmp_path: Path) -> None:
    ch = kept(tmp_path)
    await _seed(ch)
    assert await _erase_user(ch) > 0
    assert await _owners(ch, "item_links") == [("pub", "kb://c.md", "ana")]
    assert await _owners(ch, "item_link_ends") == [("pub", "kb://c.md", "ana")] * 2
    assert await _owners(ch, "address_aliases") == [("pub", "kb://c.md", "ana")]
    assert await _owners(ch, "address_alias_owners") == [("pub", "kb://c.md", "ana")]
    left = await ch.query_all("SELECT field, value FROM loom.document_facets ORDER BY ALL")
    assert left == [{"field": "label", "value": BO}, {"field": "priority", "value": "low"}]
    assert await count(ch, "loom.document_facet_items") == 2
    assert await _owners(ch, "item_derivations") == [("pub", "kb://c.md", "ana")]
    samples = await ch.query_all("SELECT sample_id FROM loom.link_audit_labels ORDER BY ALL")
    assert [r["sample_id"] for r in samples] == ["s3", "s4"]
    # a second run finds nothing
    assert await _erase_user(ch) == 0


async def test_the_census_counts_the_user_rows_until_the_steps_ran(tmp_path: Path) -> None:
    """The census predicates bind the same parameters as the steps and see every row
    the steps delete, and none after."""
    ch = kept(tmp_path)
    await _seed(ch)
    subs = [s for s in census._CENSUS if s.table.removeprefix("loom.") in TABLES]
    assert {s.table.removeprefix("loom.") for s in subs} == set(TABLES)
    params = {"org": ORG, "spellings": SPELLINGS, **person_ends(ORG, SPELLINGS)}

    async def residue() -> dict[str, int]:
        out = {}
        for s in subs:
            [row] = await ch.query_all(
                f"SELECT count() AS n FROM {s.table} WHERE org = {{org:String}} AND {s.user_pred}",
                params,
            )
            out[s.table] = int(row["n"])
        return out

    before = await residue()
    assert all(before.values()), before
    await _erase_user(ch)
    assert set((await residue()).values()) == {0}


async def test_a_namespace_erasure_leaves_other_namespaces(tmp_path: Path) -> None:
    ch = kept(tmp_path)
    await _seed(ch)
    for step in (
        steps.delete_links_by_namespace,
        steps.delete_facets_by_namespace,
        steps.delete_audits_by_namespace,
    ):
        assert await step(ORG, "pub", ch=ch) > 0
    assert await _owners(ch, "item_links") == [("team", "kb://x.md", "bo")]
    assert await _owners(ch, "item_link_ends") == [("team", "kb://x.md", "bo")] * 2
    for table in TABLES[2:]:
        assert await count(ch, f"loom.{table}") == 0, table
    # the census's namespace predicates agree
    for s in census._CENSUS:
        if s.table.removeprefix("loom.") in TABLES:
            [row] = await ch.query_all(
                f"SELECT count() AS n FROM {s.table} WHERE org = {{org:String}} "
                f"AND {s.ns_pred or NS_EQ}",
                {"org": ORG, "ns": "pub"},
            )
            assert int(row["n"]) == 0, s.table


async def test_a_run_stopped_between_two_deletes_finds_the_rest(tmp_path: Path) -> None:
    """The source table's rows are gone and the view target's stay (or the other way
    round): the next run reads its keys from both tables."""
    ch = kept(tmp_path)
    await _seed(ch)
    await ch.execute(
        "DELETE FROM loom.item_links WHERE user_id = 'bo' SETTINGS lightweight_deletes_sync = 2"
    )
    await ch.execute(
        "DELETE FROM loom.address_alias_owners WHERE user_id = 'bo' SETTINGS lightweight_deletes_sync = 2"
    )
    await ch.execute(
        "DELETE FROM loom.document_facets WHERE user_id = 'bo' SETTINGS lightweight_deletes_sync = 2"
    )
    await _erase_user(ch)
    assert await ch.query_all("SELECT 1 FROM loom.item_link_ends WHERE user_id = 'bo'") == []
    assert (
        await ch.query_all("SELECT 1 FROM loom.address_aliases WHERE owner_uri = 'kb://a.md'") == []
    )
    assert await ch.query_all("SELECT 1 FROM loom.document_facet_items WHERE user_id = 'bo'") == []


async def test_a_held_owner_keeps_its_rows(tmp_path: Path) -> None:
    """Under a hold on kb://a.md, its links, aliases, facet values and record stay; the
    `person:` assertion bo made on kb://c.md still goes, and so do bo's audit samples,
    which no hold keeps."""
    ch = kept(tmp_path)
    await _seed(ch)
    [row] = await ch.query_all("SELECT cityHash64('pub', 'kb://a.md') AS h")
    held = DocFilter("exclude", doc_keys=((int(row["h"]),),), namespaces=("pub",))
    with doc_filter_scope(held):
        await _erase_user(ch)
    assert await _owners(ch, "item_links") == [
        ("pub", "kb://a.md", "ana"),
        ("pub", "kb://a.md", "ana"),
        ("pub", "kb://a.md", "bo"),
        ("pub", "kb://c.md", "ana"),
    ]
    assert await _owners(ch, "address_alias_owners") == [
        ("pub", "kb://a.md", "ana"),
        ("pub", "kb://a.md", "bo"),
        ("pub", "kb://c.md", "ana"),
    ]
    assert await count(ch, "loom.document_facet_items") == 4
    assert await _owners(ch, "item_derivations") == [
        ("pub", "kb://a.md", "bo"),
        ("pub", "kb://c.md", "ana"),
    ]
    samples = await ch.query_all("SELECT sample_id FROM loom.link_audit_labels ORDER BY ALL")
    assert [r["sample_id"] for r in samples] == ["s3", "s4"]
    # under a release's include filter, only the held owner's rows go
    release = DocFilter("include", doc_keys=((int(row["h"]),),), docs=(("pub", "kb://a.md"),))
    with doc_filter_scope(release):
        await _erase_user(ch)
    assert await _owners(ch, "item_links") == [("pub", "kb://c.md", "ana")]
    assert await _owners(ch, "item_derivations") == [("pub", "kb://c.md", "ana")]
    assert await count(ch, "loom.document_facet_items") == 2
    assert await count(ch, "loom.link_audit_labels") == 2


def test_person_ends_binds_each_spelling() -> None:
    grows = "ß" * (ENTITY_KEY_CHARS_MAX - 1)
    ends = person_ends(ORG, ["Bo", "bo", "bo@example.com", " ", "x/", grows])
    # a contact has no person address, a blank spelling binds nothing, and neither does
    # one over the bound once folded
    assert ends["person_addresses"] == ["entity:person/bo", "entity:person/x/"]
    assert ends["person_keys"] == sorted({key(ORG, a) for a in ends["person_addresses"]})
    # an asserter ending in `/` would read as a prefix: it binds nothing
    assert ends["person_asserters"] == [
        f"person:{kind}{s}"
        for kind in ("human:", "human:user:", "process:")
        for s in ("bo", "bo@example.com")
    ]
