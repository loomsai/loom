"""The row builders of `server.knowledge.store.item_links`: every column, the keys of the
canonical addresses, the writer's identity, and a round trip through clickhouse-local
where every column of each row reads back as built and each view's copy holds its
source row's columns (two end rows per link, the alias keyed by owner, a facet value
keyed by item)."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.addresses import key, person_address
from server.knowledge.domain.item_links import (
    ALIAS_OWNERS_TABLE,
    ALIAS_TABLE,
    DERIVATION_TABLE,
    ENDS_TABLE,
    FACET_ITEMS_TABLE,
    FACET_TABLE,
    LINK_TABLE,
    AliasReason,
    Authority,
    Basis,
    DerivationCounts,
    ItemRef,
    LinkAssertion,
    Writer,
    field_asserter,
)
from server.knowledge.store.item_links import (
    ALIAS_COLUMNS,
    DERIVATION_COLUMNS,
    LINK_COLUMNS,
    alias_row,
    derivation_row,
    link_row,
)
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.schema_ddl import columns

SID = "0b6f3a52-9c1e-4d7a-8e21-5f4c3b2a1d09"
ITEM = ItemRef("acme", "pub", f"kb://docs/a.md#{SID}", revision=4, source_name=SID)
WRITER = Writer(
    actor="process:sync", source_class="derived", agent="sync", user_id="ada", session_id="s1"
)
AT = datetime(2026, 12, 1, 12, 0)
LINK = LinkAssertion(
    relation="closes",
    from_address="kb://docs/a.md",
    to_address=person_address("Ada"),
    basis=Basis.DECLARED,
    authority=Authority.STRONG,
    asserter=field_asserter("owner"),
    attributes={"since": "2026-12-01T00:00:00.000Z"},
)


def test_link_row() -> None:
    row = link_row(ITEM, LINK, WRITER, asserted_at=AT, version=10)
    assert tuple(row) == LINK_COLUMNS
    assert row["owner_uri"] == f"kb://docs/a.md#{SID}"
    assert row["from_key"] == key("acme", "kb://docs/a.md")
    assert row["to_key"] == key("acme", "entity:person/ada")
    assert (row["basis"], row["authority"]) == ("declared", "strong")
    assert row["asserted_revision"] == 4 and row["removed"] == 0
    assert row["valid_from"] == row["valid_to"] == row["removed_at"] == datetime(1970, 1, 1)
    assert {c: row[c] for c in ("agent", "user_id", "session_id", "actor", "source_class")} == {
        "agent": "sync",
        "user_id": "ada",
        "session_id": "s1",
        "actor": "process:sync",
        "source_class": "derived",
    }
    gone = link_row(ITEM, LINK, WRITER, asserted_at=AT, version=11, removed_at=AT)
    assert (gone["removed"], gone["removed_at"]) == (1, AT)


@pytest.mark.parametrize(
    "address",
    [f"kb://docs/b.md#{SID}", " kb://docs/b.md", "HTTPS://Example.com/b", "entity:person/Ada"],
)
def test_a_link_end_that_is_not_canonical_is_refused(address: str) -> None:
    for a in (
        LinkAssertion(**{**_fields(LINK), "from_address": address}),
        LinkAssertion(**{**_fields(LINK), "to_address": address}),
    ):
        with pytest.raises(ValueError, match="^address_not_canonical$"):
            link_row(ITEM, a, WRITER, asserted_at=AT, version=1)


def _fields(a: LinkAssertion) -> dict[str, Any]:
    return {name: getattr(a, name) for name in a.__dataclass_fields__}


@pytest.mark.parametrize("address", ["entity:person/Ada", f"kb://docs/a.md#{SID}", " kb://a"])
def test_an_alias_to_an_address_that_is_not_canonical_is_refused(address: str) -> None:
    with pytest.raises(ValueError, match="^address_not_canonical$"):
        alias_row(
            ITEM,
            WRITER,
            alias_address="kb://docs/old-a.md",
            canonical_address=address,
            reason=AliasReason.MOVED,
            asserted_at=AT,
            version=1,
        )


def test_alias_and_derivation_rows() -> None:
    alias = alias_row(
        ITEM,
        WRITER,
        alias_address="kb://docs/old-a.md",
        canonical_address="kb://docs/a.md",
        reason=AliasReason.MOVED,
        asserted_at=AT,
        version=10,
    )
    assert tuple(alias) == ALIAS_COLUMNS
    assert alias["alias_key"] == key("acme", "kb://docs/old-a.md")
    assert (alias["reason"], alias["source_name"], alias["owner_uri"]) == (
        "moved",
        SID,
        ITEM.owner_uri,
    )
    record = derivation_row(
        ITEM,
        WRITER,
        content_sha256="ab" * 32,
        profile_version=2,
        profile_digest="d1",
        state="current",
        counts=DerivationCounts(links_written=3, counts={"self_link": 1}),
        version=10,
    )
    assert tuple(record) == DERIVATION_COLUMNS
    assert (record["source_uri"], record["revision"], record["links_written"]) == (
        ITEM.owner_uri,
        4,
        3,
    )
    assert record["counts"] == {"self_link": 1} and "source_class" not in record


# Every column set apart from its default, to the millisecond a DateTime64(3) keeps.
STAMP = datetime(2026, 12, 1, 12, 0, 5, 250000)
FULL_LINK = dataclasses.replace(
    LINK,
    attributes={"since": "2026-12-01T00:00:00.000Z", "role": "reviewer"},
    valid_from=datetime(2026, 1, 1, 0, 0, 0, 1000),
    valid_to=datetime(2027, 1, 1),
    authority_rule="relation:closes",
)
# A UInt64 read back as a number, not as JSON text.
_UNQUOTED = {"output_format_json_quote_64bit_integers": 0}
# The columns an end row has of its own; it copies the rest from its link.
_END_OWN = ("end_key", "direction", "other_key", "end_address", "other_address")


def _as_read(table: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """`row` as a read answers it: a time given as text is a datetime."""
    types = columns(table.removeprefix("loom."))
    return {
        c: datetime.fromisoformat(v)
        if isinstance(v, str) and types[c].startswith("DateTime")
        else v
        for c, v in row.items()
    }


async def _final(ch: Any, table: str, order: str = "") -> list[dict[str, Any]]:
    return await ch.query_all(f"SELECT * FROM {table} FINAL{order}", settings=_UNQUOTED)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_every_column_reads_back_and_each_view_copies_its_row(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    link = link_row(ITEM, FULL_LINK, WRITER, asserted_at=AT, version=10, removed_at=STAMP)
    alias = alias_row(
        ITEM,
        WRITER,
        alias_address="kb://docs/old-a.md",
        canonical_address="kb://docs/a.md",
        reason=AliasReason.EXTERNAL_KEY,
        asserted_at=STAMP,
        version=11,
        removed_at=STAMP,
    )
    facet = item_link_rows.facet(
        "kb://docs/a.md", "owner", "entity:person/ada", value_type="person", version=12
    )
    record = derivation_row(
        ITEM,
        WRITER,
        content_sha256="ab" * 32,
        profile_version=2,
        profile_digest="d1",
        state="pending",
        counts=DerivationCounts(
            links_written=3,
            links_retracted=1,
            links_invalid=2,
            links_refused=4,
            links_capped=5,
            matches_dropped=6,
            facets_written=7,
            facets_dropped=8,
            counts={"self_link": 1, "contact_dropped": 2},
        ),
        version=13,
    )
    for table, row in (
        (LINK_TABLE, link),
        (ALIAS_TABLE, alias),
        (FACET_TABLE, facet),
        (DERIVATION_TABLE, record),
    ):
        await item_link_rows.insert(ch, table, [row])
        assert await _final(ch, table) == [_as_read(table, row)], table
    stored = _as_read(LINK_TABLE, link)
    ends = await _final(ch, ENDS_TABLE, " ORDER BY direction")
    for end in ends:
        assert {c: v for c, v in end.items() if c not in _END_OWN} == {
            c: stored[c] for c in end if c not in _END_OWN
        }
    assert [tuple(end[c] for c in _END_OWN) for end in ends] == [
        (link["from_key"], "out", link["to_key"], link["from_address"], link["to_address"]),
        (link["to_key"], "in", link["from_key"], link["to_address"], link["from_address"]),
    ]
    # a view target holds its source's columns in another order: the same row
    assert await _final(ch, ALIAS_OWNERS_TABLE) == await _final(ch, ALIAS_TABLE)
    assert await _final(ch, FACET_ITEMS_TABLE) == await _final(ch, FACET_TABLE)
