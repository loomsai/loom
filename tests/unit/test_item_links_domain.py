"""`server.knowledge.domain.item_links`: the asserter grammar, which writer owns which
asserter, the table keys the erasure and the purge bind, and the migration the tables
are in."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.knowledge.domain import item_links
from server.knowledge.domain.item_links import (
    ASSERTER_CHARS_MAX,
    Authority,
    Basis,
    LinkAssertion,
    TableKey,
    agent_asserter,
    asserter_kind,
    block_asserter,
    board_asserter,
    extractor_asserter,
    field_asserter,
    owns,
    person_asserter,
)
from tests.unit import clickhouse_local
from tests.unit.schema_ddl import columns, ddl

ROOT = Path(__file__).resolve().parents[2]


def test_the_migration_named_creates_every_table() -> None:
    [path] = (ROOT / "schemas" / "migrations").glob(f"{item_links.LINK_STORE_MIGRATION:03d}_*.sql")
    created = set(re.findall(r"CREATE TABLE IF NOT EXISTS (loom\.\w+)", path.read_text()))
    assert created == {
        item_links.LINK_TABLE,
        item_links.ENDS_TABLE,
        item_links.ALIAS_TABLE,
        item_links.ALIAS_OWNERS_TABLE,
        item_links.DERIVATION_TABLE,
        item_links.FACET_TABLE,
        item_links.FACET_ITEMS_TABLE,
        item_links.AUDIT_TABLE,
    }


@pytest.mark.parametrize(
    ("tables", "key"),
    [
        ((item_links.LINK_TABLE,), item_links.LINK_KEY),
        ((item_links.ALIAS_TABLE, item_links.ALIAS_OWNERS_TABLE), item_links.ALIAS_KEY),
        ((item_links.FACET_TABLE, item_links.FACET_ITEMS_TABLE), item_links.FACET_KEY),
        ((item_links.DERIVATION_TABLE,), item_links.DERIVATION_KEY),
        ((item_links.AUDIT_TABLE,), item_links.AUDIT_KEY),
    ],
)
def test_a_key_is_the_sort_key_after_org_with_its_types(
    tables: tuple[str, ...], key: TableKey
) -> None:
    """Every version of a key shares these columns, so a whole-key delete binds them: the
    first table's sort key after org, in its order, and the same columns of a view's
    target in another; the types are the columns' own, LowCardinality aside."""
    sort_keys = []
    for table in tables:
        name = table.removeprefix("loom.")
        cols = columns(name)
        for column, typ in zip(key.columns, key.types, strict=True):
            assert typ in cols[column], (table, column)
        order = re.search(r"\nORDER BY \((.*)\)", ddl(name))
        assert order, table
        sort_keys.append(order.group(1).split(", ")[1:])
    assert sort_keys[0] == list(key.columns)
    assert all(sorted(k) == sorted(key.columns) for k in sort_keys[1:])


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_end_as_link_reads_a_link_key_off_both_end_rows() -> None:
    """An `out` row's end is the link's from-end, an `in` row's its to-end: both give the
    link's `(…, to_key, from_key)`."""
    rows = clickhouse_local.run(
        [],
        f"SELECT toJSONString({item_links.END_AS_LINK}) AS k FROM values("
        "'namespace String, owner_uri String, asserter String, relation String, "
        "direction String, end_key UInt64, other_key UInt64', "
        "('n', 'o', 'a', 'r', 'out', 1, 2), ('n', 'o', 'a', 'r', 'in', 2, 1))",
    )
    assert [r["k"] for r in rows] == ['["n","o","a","r",2,1]'] * 2


def test_link_ends_are_both_address_keys_of_each_link() -> None:
    keys = [("n", "o", "a", "r", 2, 1), ("n", "o", "a", "s", 3, 2)]  # (..., to_key, from_key)
    assert item_links.link_ends(keys) == [1, 2, 3]
    assert item_links.link_ends([]) == []


def test_typed_binds_a_key_as_read() -> None:
    assert item_links.LINK_KEY.typed(["n", "o", "a", "r", "18446744073709551615", 7]) == (
        "n",
        "o",
        "a",
        "r",
        2**64 - 1,
        7,
    )
    assert item_links.AUDIT_KEY.array_type == (
        "Array(Tuple(String, String, String, UInt32, String))"
    )
    with pytest.raises(ValueError):
        item_links.DERIVATION_KEY.typed(["n"])


def test_asserters() -> None:
    assert field_asserter("closes") == "field:closes"
    assert extractor_asserter("tracker", "issue-ref", 3) == "extractor:tracker/issue-ref@3"
    assert block_asserter("0b6f3a52", "deps", 1) == "block:0b6f3a52/deps@1"
    assert board_asserter("o/7") == "board:o/7"
    assert board_asserter("o/") == "board:o/"
    assert person_asserter("Human:Ada") == "person:human:ada"
    assert agent_asserter("process:Planner") == "agent:process:Planner"


@pytest.mark.parametrize(
    "build",
    [
        lambda: field_asserter(""),
        lambda: extractor_asserter("", "x", 1),
        lambda: extractor_asserter("s", "x\ny", 1),
        lambda: board_asserter("b" * ASSERTER_CHARS_MAX),
        # an exact asserter never reads as a prefix of others
        lambda: person_asserter("human:"),
        lambda: agent_asserter("process:x/"),
        lambda: agent_asserter("process:x@"),
    ],
)
def test_an_asserter_is_refused(build: object) -> None:
    with pytest.raises(ValueError, match="^asserter_invalid$"):
        build()  # type: ignore[operator]


@pytest.mark.parametrize(
    ("asserter", "kind"),
    [
        ("field:closes", "source"),
        ("stated:text", "source"),
        ("extractor:s/x@1", "source"),
        ("block:s/x@1", "source"),
        ("board:o/7", "source"),
        ("person:human:ada", "person"),
        ("agent:process:planner", "agent"),
    ],
)
def test_asserter_kind(asserter: str, kind: str) -> None:
    assert asserter_kind(asserter) == kind


@pytest.mark.parametrize("asserter", ["", "stated", "robot:x", "Field:x", "fieldx"])
def test_an_unknown_asserter_has_no_kind(asserter: str) -> None:
    with pytest.raises(ValueError, match="^asserter_invalid$"):
        asserter_kind(asserter)


@pytest.mark.parametrize(
    ("asserter", "cls", "owned"),
    [
        ("board:o/7", "board:o/7", True),
        ("board:o/70", "board:o/7", False),
        ("board:o/70", "board:o/", True),
        ("person:alice2", "person:alice", False),
        ("person:alice", ("agent:", "person:alice"), True),
        ("extractor:s/x@1", "extractor:s/x@", True),
        ("extractor:s/x@1", "extractor:s/", True),
        ("extractor:s/xy@1", "extractor:s/x@", False),
        ("stated:text", "stated:", True),
        ("stated:text", (), False),
    ],
)
def test_owns(asserter: str, cls: str | tuple[str, ...], owned: bool) -> None:
    assert owns(asserter, cls) is owned


def test_an_assertion_is_a_value_whatever_its_attributes() -> None:
    def link(**attributes: str) -> LinkAssertion:
        return LinkAssertion(
            relation="closes",
            from_address="kb://a.md",
            to_address="kb://b.md",
            basis=Basis.DECLARED,
            authority=Authority.STRONG,
            asserter="field:closes",
            attributes=attributes,
        )

    assert link(since="2026") == link(since="2026")
    assert link(since="2026") != link(since="2027")
    assert hash(link(since="2026")) == hash(link(since="2027"))
    assert len({link(), link()}) == 1
