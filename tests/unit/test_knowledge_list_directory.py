"""The folder statements of knowledge.list `delimiter`, run on clickhouse-local against the
real `loom.documents` table: the entries of a folder in path order with their counts, the
cursor bound after an entry, the filters, and the keyed read of a page's rows. Also the
list statement by time, which shares their filter terms, kept as it was written."""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.tag_sql import list_tag_filter
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain import list_order
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.list_order import PathBound
from server.knowledge.store import documents as documents_repo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

TABLES = ("SET enable_quantized_codec = 1", ddl("documents"), ddl("chunks"))
TREE = (
    "docs/adr/0001.md",
    "docs/adr/0002.md",
    "docs/adr/drafts/a.md",
    "docs/adr/drafts/b.md",
    "docs/adr0.md",
    "docs/other.md",
)
SID = "11111111-1111-4111-8111-111111111111"
OTHER_SID = "00000000-0000-4000-8000-000000000000"


def _doc(
    uri: str,
    *,
    ns: str = "team",
    version: int = 1,
    deleted: bool = False,
    tags: tuple[str, ...] = (),
    source_date: str = "",
) -> str:
    metadata = f'{{"source_modified_at": "{source_date}"}}' if source_date else "{}"
    superseded = "toDateTime('2025-02-01 00:00:00', 'UTC')" if deleted else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags, "
        "metadata, version, superseded_at, ingested_at) VALUES "
        f"('o', '{ns}', '{uri}', '{uri}', 'text', {list(tags)!r}, '{metadata}', {version}, "
        f"{superseded}, toDateTime('2025-01-01 00:00:00', 'UTC'))"
    )


def _entries(*inserts: str, namespaces: tuple[str, ...] = ("team",), **kw: Any) -> list[Any]:
    """`directory_entries` over these documents as (namespace, entry, is_prefix, count)."""
    kw.setdefault("limit", 500)
    found = asyncio.run(
        documents_repo.directory_entries("o", list(namespaces), ch=LocalCH(*TABLES, *inserts), **kw)
    )
    return [tuple(e) for e in found]


@needs_clickhouse
def test_folder_lists_documents_directly_under_and_next_segments_with_counts() -> None:
    tree = [_doc(uri) for uri in TREE]
    assert _entries(*tree, prefix="docs/adr/") == [
        ("team", "docs/adr/0001.md", False, 1),
        ("team", "docs/adr/0002.md", False, 1),
        ("team", "docs/adr/drafts/", True, 2),
    ]
    # '/' (0x2F) sorts before '0' (0x30): the prefix entry comes first.
    assert _entries(*tree, prefix="docs/", limit=3) == [
        ("team", "docs/adr/", True, 4),
        ("team", "docs/adr0.md", False, 1),
        ("team", "docs/other.md", False, 1),
    ]


@needs_clickhouse
def test_a_prefix_without_a_slash_lists_as_a_key_prefix() -> None:
    tree = [_doc(u) for u in ("docs/adr/0001.md", "docs/adr.md", "docs/adrs/x.md", "docs/b.md")]
    assert _entries(*tree, prefix="docs/adr") == [
        ("team", "docs/adr.md", False, 1),
        ("team", "docs/adr/", True, 1),
        ("team", "docs/adrs/", True, 1),
    ]


@needs_clickhouse
def test_the_top_is_listed_without_a_prefix() -> None:
    tree = [_doc(u) for u in (*TREE, "README.md", "notes/a.md")]
    assert _entries(*tree, prefix="") == [
        ("team", "README.md", False, 1),
        ("team", "docs/", True, 6),
        ("team", "notes/", True, 1),
    ]


@needs_clickhouse
def test_a_document_at_the_prefix_itself_is_an_entry_of_that_folder() -> None:
    tree = [_doc(u) for u in ("docs/adr/", "docs/adr/a.md")]
    assert _entries(*tree, prefix="docs/adr/") == [
        ("team", "docs/adr/", False, 1),
        ("team", "docs/adr/a.md", False, 1),
    ]
    assert _entries(*tree, prefix="docs/") == [("team", "docs/adr/", True, 2)]


@needs_clickhouse
def test_a_cursor_after_a_prefix_skips_its_subtree_and_keeps_the_next_address() -> None:
    after = list_order.after_path_entry("team", "docs/adr/", True)
    assert after == ("team", "docs/adr0", True)
    assert list_order.after_path_entry("team", "docs/adr0.md", False) == (
        "team",
        "docs/adr0.md",
        False,
    )
    tree = [_doc(uri) for uri in TREE]
    assert _entries(*tree, prefix="docs/", after=after) == [
        ("team", "docs/adr0.md", False, 1),
        ("team", "docs/other.md", False, 1),
    ]
    # An address equal to the bound is read once, on the page after the prefix entry.
    exact = [*tree, _doc("docs/adr0")]
    assert _entries(*exact, prefix="docs/", after=after)[0] == ("team", "docs/adr0", False, 1)


@needs_clickhouse
def test_pages_cover_every_entry_once() -> None:
    """Pages of 1 to 5 entries, each after the bound of the last, over two namespaces:
    their entries in order are one page of 500. Fails when a bound skips or repeats an
    entry, or splits a prefix's count."""
    uris = ["a.md", "b/1.md", "b/2.md", "b0.md", "b/c/1.md", "c/1.md", "c/2/3.md", "d.md"]
    tree = [_doc(u, ns=ns) for ns, u in itertools.product(("n1", "n2"), uris)]
    whole = _entries(*tree, namespaces=("n1", "n2"), prefix="")
    assert len(whole) == 10
    for size in range(1, 6):
        paged: list[Any] = []
        after: PathBound | None = None
        while True:
            page = _entries(*tree, namespaces=("n1", "n2"), prefix="", after=after, limit=size)
            paged += page
            if len(page) < size:
                break
            ns, entry, is_prefix, _ = page[-1]
            after = list_order.after_path_entry(ns, entry, is_prefix)
        assert paged == whole, size


@needs_clickhouse
def test_the_latest_version_decides_and_deleted_documents_count_only_with_include_superseded() -> (
    None
):
    tree = [
        _doc("docs/a.md"),
        _doc("docs/a.md", version=2, deleted=True),
        _doc("docs/sub/b.md", deleted=True),
        _doc("docs/sub/c.md"),
        _doc("docs/back.md", deleted=True),
        _doc("docs/back.md", version=2),
    ]
    assert _entries(*tree, prefix="docs/") == [
        ("team", "docs/back.md", False, 1),
        ("team", "docs/sub/", True, 1),
    ]
    assert _entries(*tree, prefix="docs/", include_superseded=True) == [
        ("team", "docs/a.md", False, 1),
        ("team", "docs/back.md", False, 1),
        ("team", "docs/sub/", True, 2),
    ]


@needs_clickhouse
def test_withheld_copies_are_neither_listed_nor_counted() -> None:
    held, served = assigned_prefix(SID), assigned_prefix(OTHER_SID)
    tree = [_doc(f"{held}a.md"), _doc(f"{held}sub/b.md"), _doc(f"{served}sub/c.md")]
    assert _entries(*tree, prefix="") == [
        ("team", f"{served}sub/", True, 1),
        ("team", f"{held}a.md", False, 1),
        ("team", f"{held}sub/", True, 1),
    ]
    withheld = Withheld(pairs=frozenset({("team", SID)}))
    assert _entries(*tree, prefix="", exclude=withheld.sql) == [
        ("team", f"{served}sub/", True, 1),
    ]


@needs_clickhouse
def test_tags_and_dates_narrow_entries_and_counts() -> None:
    tree = [
        _doc("docs/a.md", tags=("Keep",), source_date="2024-03-10T00:00:00+00:00"),
        _doc("docs/sub/b.md", tags=("keep",), source_date="2024-03-10T00:00:00+00:00"),
        _doc("docs/sub/c.md", tags=("keep", "draft"), source_date="2024-03-10T00:00:00+00:00"),
        _doc("docs/sub/d.md", tags=("keep",), source_date="2021-01-01T00:00:00+00:00"),
        _doc("docs/e.md"),
    ]
    dated = DateRange(datetime(2024, 3, 1), datetime(2024, 3, 31))
    assert _entries(
        *tree,
        prefix="docs/",
        tag_filter=list_tag_filter(["keep"], every=False),
        tags_none=["draft"],
        dated=dated,
    ) == [("team", "docs/a.md", False, 1), ("team", "docs/sub/", True, 1)]


@needs_clickhouse
def test_a_non_ascii_prefix_is_cut_on_bytes() -> None:
    uris = ("доки/план.md", "доки/ёлка/а.md", "доки/яма.md", "доки/z.md", "доки/日本/x.md")
    tree = [_doc(u) for u in uris]
    entries = _entries(*tree, prefix="доки/")
    assert [e[1] for e in entries] == sorted(
        ["доки/план.md", "доки/ёлка/", "доки/яма.md", "доки/z.md", "доки/日本/"]
    )
    assert [e[3] for e in entries if e[2]] == [1, 1]


@needs_clickhouse
def test_rows_at_read_the_addresses_asked_with_their_chunk_counts() -> None:
    tree = [_doc("docs/a.md"), _doc("docs/b.md", deleted=True), _doc("docs/c.md")]
    chunks = [
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, doc_version, content, "
        f"embedding_dim, embedding) VALUES ('o', 'team', 'docs/a.md', {idx}, 1, 'text', 3072, "
        "arrayWithConstant(3072, toBFloat16(0.1)))"
        for idx in (0, 1)
    ]
    ch = LocalCH(*TABLES, ddl("chunk_supersessions"), *tree, *chunks)
    wanted = [("team", "docs/a.md"), ("team", "docs/b.md"), ("team", "docs/none.md")]
    rows = asyncio.run(documents_repo.list_rows_at("o", wanted, ch=ch))
    assert [(r["source_uri"], r["chunk_count"]) for r in rows] == [("docs/a.md", 2)]
    rows = asyncio.run(documents_repo.list_rows_at("o", wanted, include_superseded=True, ch=ch))
    assert sorted(r["source_uri"] for r in rows) == ["docs/a.md", "docs/b.md"]
    # The source listing adds the storage address, format and source id when it serves a copy.
    copy_fields = {"stored_at", "stored_format", "source_id"}
    assert set(rows[0]) == set(documents_repo.DocumentListRow.__annotations__) - copy_fields
    owners = asyncio.run(documents_repo.owner_rows_at("o", wanted, ch=ch))
    assert [r["source_uri"] for r in owners] == ["docs/a.md"]
    owner_copy_fields = {"stored_at", "source_id"}
    assert (
        set(owners[0]) == set(documents_repo.DocumentOwnerRow.__annotations__) - owner_copy_fields
    )


class _Capture:
    """A client that keeps each statement and answers no row."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sql.append(sql)
        return []


# The list statement by time with every term, as `list_with_chunk_counts` writes it.
_LIST_STATEMENT = (
    "\n"
    "        SELECT namespace, source_uri, superseded_at, tags, source_link,\n"
    "               JSONExtractString(metadata, 'source_modified_at') AS source_modified_at,\n"
    "               actor, toString(format) AS format, ingestion_id,\n"
    "               JSONExtractString(metadata, 'source_name') AS source_name,\n"
    "               JSONExtractString(metadata, 'repo_path') AS repo_path,\n"
    "               JSONExtractRaw(metadata, 'loom_code_doc') AS code_doc_meta, content_sha256,\n"
    "               protected_by,\n"
    "               title, description, ingested_at, dated_at, blob_path, blob_size,\n"
    "               toString(blob_content_type) AS blob_content_type, original_filename,\n"
    "               content_preview, hidden_json,\n"
    "               hidden_checked, hidden_visible, hidden_visible_by, hidden_reviewed,\n"
    "               JSONExtractString(metadata, 'ingested_format') AS ingested_format,\n"
    "               version, protected_at, revision\n"
    "        FROM loom.documents FINAL\n"
    "        WHERE org = {org:String} AND namespace IN {ns:Array(String)}\n"
    "               AND hasAll(arrayMap(t -> lowerUTF8(t), tags), arrayMap(t -> lowerUTF8(t), "
    "{tags:Array(String)})) AND NOT hasAny(tags, {tags_none:Array(String)}) AND dated_at >= "
    "{dated_since:DateTime} AND dated_at <= {dated_until:DateTime} AND (startsWith(source_uri,"
    " {pfx0:String}) OR startsWith(source_uri, {pfx1:String})) AND (dated_at, namespace, "
    "source_uri) < (toDateTime({cur_ts:String}, 'UTC'), {cur_ns:String}, {cur_uri:String}) "
    "AND source_uri NOT IN {wx:Array(String)}\n"
    "        ORDER BY dated_at DESC, namespace DESC, source_uri DESC\n"
    "        LIMIT {lim:UInt32}\n"
    "        "
)


def test_list_with_chunk_counts_statement_is_unchanged() -> None:
    """Fails when the filter terms the folder statement shares change the list statement
    by time: its text, term order included, is the one the list tests run."""

    def exclude(params: dict[str, Any]) -> str:
        params["wx"] = ["x"]
        return "source_uri NOT IN {wx:Array(String)}"

    ch = _Capture()
    asyncio.run(
        documents_repo.list_with_chunk_counts(
            "o",
            ["ns"],
            include_superseded=True,
            tag_filter=list_tag_filter(["a", "b"], every=True),
            tags_none=["t"],
            dated=DateRange(datetime(2024, 1, 1), datetime(2024, 2, 1)),
            uri_prefixes=["docs/", "x/"],
            order="recent",
            cursor=(datetime(2024, 1, 5, tzinfo=UTC), "ns", "u"),
            limit=7,
            exclude=exclude,
            ch=ch,
        )
    )
    assert ch.sql == [_LIST_STATEMENT]


def test_owner_rows_read_no_preview_and_count_no_chunk() -> None:
    """Fails when the owner read of knowledge.inspect's listed documents reads the list
    row's preview or counts chunks: it needs only what decides where the text is changed."""
    ch = _Capture()
    asyncio.run(documents_repo.owner_rows_at("o", [("ns", "doc://a.md")], ch=ch))
    (sql,) = ch.sql
    assert "content_preview" not in sql and "superseded_at IS NULL" in sql
    assert "JSONExtractString(metadata, 'repo_path') AS repo_path" in sql
