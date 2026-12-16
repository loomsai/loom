"""Every table that names a document by its address is purged by a privacy removal or
says why not: a table added with a `source_uri` column and in neither map fails here, so
a removed document's text cannot outlive its purge in it."""

from __future__ import annotations

from server.knowledge.store import document_purge
from tests.unit.schema_ddl import columns, tables

_CH = {t for t in document_purge.PURGED_TABLES if not t.startswith("pg:")}


def test_every_table_with_an_address_is_purged_or_says_why_not() -> None:
    addressed = {f"loom.{t}" for t in tables() if "source_uri" in columns(t)}
    assert addressed - _CH - set(document_purge.NOT_DOCUMENT_CONTENT) == set()
    assert not _CH & set(document_purge.NOT_DOCUMENT_CONTENT)
    assert all(len(why) >= 20 for why in document_purge.NOT_DOCUMENT_CONTENT.values())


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


def test_the_tables_with_no_revision_are_purged_whole_only() -> None:
    # An ingestion written before ingestions carried a revision reads 0: only a whole
    # purge may delete them.
    for table in document_purge.WHOLE_ONLY:
        assert table in document_purge.PURGED_TABLES
        if table != "loom.knowledge_ingestions":
            assert "revision" not in columns(table.removeprefix("loom.")), table


def test_the_authority_goes_first_and_the_documents_last() -> None:
    order = list(document_purge.PURGED_TABLES)
    assert all(t.startswith("pg:") for t in order[:4])
    assert order[-1] == "loom.documents"
    assert order.index("loom.chunks") < order.index("loom.chunk_supersessions")
