"""Every table that names a document by its address is purged by a privacy removal or
says why not: a table added with a `source_uri` or `owner_uri` column and in neither map
fails here, so a removed document's text cannot outlive its purge in it."""

from __future__ import annotations

from collections.abc import Callable, Collection

import pytest

from server.core import authority_copy
from server.knowledge.store import document_purge
from tests.unit.schema_ddl import columns, tables

_CH = {t for t in document_purge.PURGED_TABLES if not t.startswith(("pg:", "copy:"))}
# The columns naming the document a row is of, or the item that owns it.
_ADDRESS_COLUMNS = ("source_uri", "owner_uri")


def _unpurged(
    names: Collection[str], cols: Callable[[str], Collection[str]], purged: Collection[str]
) -> set[str]:
    addressed = {f"loom.{t}" for t in names if any(c in cols(t) for c in _ADDRESS_COLUMNS)}
    return addressed - set(purged) - set(document_purge.NOT_DOCUMENT_CONTENT)


def test_every_table_with_an_address_is_purged_or_says_why_not() -> None:
    assert _unpurged(tables(), columns, _CH) == set()
    assert not _CH & set(document_purge.NOT_DOCUMENT_CONTENT)
    assert all(len(why) >= 20 for why in document_purge.NOT_DOCUMENT_CONTENT.values())


def test_a_table_owned_by_an_item_in_neither_map_fails() -> None:
    def cols(name: str) -> Collection[str]:
        return ("org", "owner_uri") if name == "item_notes" else columns(name)

    assert _unpurged([*tables(), "item_notes"], cols, _CH) == {"loom.item_notes"}


def test_whole_only_tables_name_their_owner_column() -> None:
    owner = document_purge._OWNER_COLUMN
    for table in document_purge.WHOLE_ONLY:
        assert owner.get(table, "source_uri") in columns(table.removeprefix("loom.")), table
    assert set(owner) <= set(document_purge.WHOLE_ONLY)
    for owned in document_purge.RETRACTED_BELOW:
        for table in (owned.table, *(t for t, _ in owned.partners)):
            assert table in document_purge.WHOLE_ONLY, table
            assert owned.owner == owner.get(table, "source_uri"), table
            assert {"removed", "version"} <= set(columns(table.removeprefix("loom."))), table
    audit = columns(document_purge.AUDIT_TABLE.removeprefix("loom."))
    assert {"owner_namespace", "owner_uri", "owner_revision"} <= set(audit)


@pytest.mark.parametrize("owned", document_purge.RETRACTED_BELOW, ids=lambda o: o.table)
def test_a_retracted_pair_reads_its_key_from_the_owner_keyed_table(
    owned: document_purge._Owned,
) -> None:
    assert set(owned.key.columns) <= set(columns(owned.table.removeprefix("loom.")))
    for table, _expr in owned.partners:
        assert {owned.owner, "namespace"} <= set(columns(table.removeprefix("loom."))), table


def test_every_purged_table_exists() -> None:
    assert {t.removeprefix("loom.") for t in _CH} <= tables()


def test_the_transcript_and_mark_tables_are_purged() -> None:
    for table in (
        "loom.discussion_turns",
        "loom.document_open_marks",
        "loom.document_marks",
        "loom.document_mark_events",
        "loom.chunk_vectors",
    ):
        assert table in document_purge.PURGED_TABLES


def test_every_table_of_the_tombstone_purge_is_purged_too() -> None:
    for table in document_purge.DOCUMENT_KEYS:
        assert table in document_purge.PURGED_TABLES


# WHOLE_ONLY tables that carry a revision: an ingestion written before ingestions
# carried one reads 0; a derivation record and a facet value are of the revision derived,
# and a purge below a head keeps the record and drops the retracted values by key.
_WHOLE_WITH_REVISION = frozenset(
    {
        "loom.knowledge_ingestions",
        "loom.item_derivations",
        "loom.document_facets",
        "loom.document_facet_items",
    }
)


def test_the_tables_with_no_revision_are_purged_whole_only() -> None:
    for table in document_purge.WHOLE_ONLY:
        assert table in document_purge.PURGED_TABLES
        if table not in _WHOLE_WITH_REVISION:
            assert "revision" not in columns(table.removeprefix("loom.")), table


def test_the_authority_goes_first_and_the_documents_last() -> None:
    order = list(document_purge.PURGED_TABLES)
    assert all(t.startswith("pg:") for t in order[:4])
    # `loom.documents` the last ClickHouse delete, then a pre-copy loses the namespace
    after = order[order.index("loom.documents") + 1 :]
    assert after == [t for t in order if t.startswith("copy:")]
    assert order.index("loom.chunks") < order.index("loom.chunk_supersessions")


def test_every_copied_table_with_an_address_is_purged_from_a_pre_copy() -> None:
    copied = [t for t in document_purge.PURGED_TABLES if t.startswith("copy:")]
    assert copied == [f"copy:loom.{t}" for t in authority_copy.ADDRESS_TABLES]
