"""The stored-revision read of a document source, run on clickhouse-local against the
real `loom.documents`: on a full listing it says which stored copies still hold a
picture's bytes as a reference definition, the shapes a native document's raw export
writes, and not a definition of a link."""

from __future__ import annotations

import json

import pytest

from server.core.hashing import sha256_text
from server.knowledge.domain.convert import _DATA_DEFINITION
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tag
from server.knowledge.store import sources as store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

DOCS = {
    "angle": "# A\n\n![][image1]\n\n[image1]: <data:image/png;base64,AAAA>\n",
    "bare": "# B\n\n[image1]: data:image/png;base64,AAAA\n",
    "indented": "# C\n\n   [image2]: <data:image/jpeg;base64,BBBB>\n",
    "link": "# D\n\nSee [the spec][spec].\n\n[spec]: https://example.com/spec\n",
    "inline": "# E\n\nThe [image1]: <data:image/png;base64,AAAA> sits inside a line.\n",
}


def _row(name: str, content: str) -> str:
    meta = json.dumps({"ingested_from": name, "source_revision": "r1"}).replace("'", "\\'")
    text = content.replace("'", "\\'")
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags,"
        " metadata, version, actor) VALUES ('o', 'ns',"
        f" 'https://docs.example.com/document/d/{name}/edit', '{text}',"
        f" ['{source_tag('drive')}'], '{meta}', 1, '{SYNC_WORKER_ACTOR}')"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pictures", [True, False])
async def test_a_full_listing_learns_which_stored_copies_hold_pictures_bytes(
    pictures: bool,
) -> None:
    ch = LocalCH(ddl("documents"), *(_row(n, c) for n, c in DOCS.items()))
    rows = await store.source_revisions(
        "o", "ns", source_tag("drive"), searchable_only=False, pictures=pictures, ch=ch
    )
    flagged = {r["file_id"] for r in rows if r["inline_pictures"]}
    assert len(rows) == len(DOCS)
    assert flagged == ({"angle", "bare", "indented"} if pictures else set())
    hashes = {r["file_id"]: r["stored_content_sha256"] for r in rows}
    expected = {n: sha256_text(c) if n in flagged else "" for n, c in DOCS.items()}
    assert hashes == expected


def _chunk(name: str) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, doc_version,"
        " embedding_model, embedding_dim, embedding, tags) VALUES ('o', 'ns',"
        f" 'https://docs.example.com/document/d/{name}/edit', 0, 'x', 1, 'm', 3072,"
        f" arrayWithConstant(3072, toBFloat16(0)), ['{source_tag('drive')}'])"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pictures", [True, False])
@pytest.mark.parametrize("searchable_only", [True, False])
async def test_the_read_pages_by_address_to_the_last_document(
    monkeypatch: pytest.MonkeyPatch, pictures: bool, searchable_only: bool
) -> None:
    monkeypatch.setattr(store, "REVISIONS_PAGE", 2)
    # Every document but "link" has live chunks, so four of five are searchable.
    searchable = [n for n in DOCS if n != "link"]
    ch = LocalCH(
        ddl("documents"),
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        *(_row(n, c) for n, c in DOCS.items()),
        *(_chunk(n) for n in searchable),
    )
    rows = await store.source_revisions(
        "o", "ns", source_tag("drive"), searchable_only=searchable_only, pictures=pictures, ch=ch
    )
    assert sorted(r["file_id"] for r in rows) == sorted(searchable if searchable_only else DOCS)


# Each line, whether the stored check flags it and whether the conversion drops it: the
# check flags every line the conversion drops, and a line that only starts like a
# definition too, which the stored-copy comparison then finds unchanged.
LINES = [
    ("[image1]: <data:image/png;base64,AAAA>", True, True),
    ("[image1]: data:image/png;base64,AAAA", True, True),
    ("   [image2]: <data:image/jpeg;base64,BBBB>  ", True, True),
    ('[image3]: <data:image/png;base64,CCCC> "Figure 1"', True, True),
    ("[image5]: <data:image/png;base64,EEEE> (Figure 2)", True, True),
    ("[image4]: <data:image/png;base64,DDDD>\r", True, False),
    ("[Step 1]: data: the raw input", True, False),
    ("[spec]: https://example.com/spec", False, False),
    ("The [image1]: <data:image/png;base64,AAAA> sits inside a line.", False, False),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("line", "flagged", "dropped"), LINES)
async def test_the_stored_check_flags_every_line_the_conversion_drops(
    line: str, flagged: bool, dropped: bool
) -> None:
    rows = await LocalCH().query_all(
        "SELECT match({t:String}, {pic:String}) AS m", {"t": line, "pic": store._INLINE_PICTURE}
    )
    assert bool(rows[0]["m"]) is flagged
    assert (_DATA_DEFINITION.fullmatch(line) is not None) is dropped


def _version(name: str, version: int, revision: int) -> str:
    meta = json.dumps({"ingested_from": name, "source_revision": f"r{revision}"})
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata,"
        " version, revision, actor) VALUES ('o', 'ns',"
        f" 'https://docs.example.com/document/d/{name}/edit', 'x', ['{source_tag('drive')}'],"
        f" '{meta}', {version}, {revision}, '{SYNC_WORKER_ACTOR}')"
    )


def _chunk_of(name: str, version: int, revision: int | None) -> str:
    meta = "{}" if revision is None else json.dumps({"revision": revision})
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, doc_version,"
        " chunk_metadata, embedding_model, embedding_dim, embedding, tags) VALUES ('o', 'ns',"
        f" 'https://docs.example.com/document/d/{name}/edit', 0, 'x', {version}, '{meta}',"
        f" 'm', 3072, arrayWithConstant(3072, toBFloat16(0)), ['{source_tag('drive')}'])"
    )


@pytest.mark.asyncio
async def test_a_row_only_rewrite_stays_searchable_and_a_cut_write_does_not() -> None:
    ch = LocalCH(
        ddl("documents"),
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        # A new list or a metadata edit: a new version over the revision's chunks.
        _version("relisted", 1, 1),
        _chunk_of("relisted", 1, 1),
        _version("relisted", 2, 1),
        # A write cut between its row and its chunks: a new revision with none.
        _version("cut", 1, 1),
        _chunk_of("cut", 1, 1),
        _version("cut", 2, 2),
        # Chunks written before chunks recorded their revision count by version alone.
        _version("old", 1, 1),
        _chunk_of("old", 1, None),
        _version("old_rewritten", 1, 1),
        _chunk_of("old_rewritten", 1, None),
        _version("old_rewritten", 2, 1),
    )
    rows = await store.source_revisions("o", "ns", source_tag("drive"), ch=ch)
    assert sorted(r["file_id"] for r in rows) == ["old", "relisted"]


@pytest.mark.asyncio
async def test_a_read_of_every_copy_flags_which_are_searchable() -> None:
    ch = LocalCH(
        ddl("documents"),
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _version("relisted", 1, 1),
        _chunk_of("relisted", 1, 1),
        _version("relisted", 2, 1),
        _version("cut", 1, 1),
        _chunk_of("cut", 1, 1),
        _version("cut", 2, 2),
    )
    rows = await store.every_copy("o", "ns", source_tag("drive"), ch=ch)
    assert {r["file_id"]: r["searchable"] for r in rows} == {"cut": "", "relisted": "1"}


def _slack_row(name: str, metadata: dict[str, object]) -> str:
    meta = json.dumps({"ingested_from": name, "source_revision": "r1", **metadata})
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags,"
        " metadata, version, actor) VALUES ('o', 'ns',"
        f" 'slack://T1/C1/{name}', 'x', ['{source_tag('drive')}'], '{meta}', 1,"
        f" '{SYNC_WORKER_ACTOR}')"
    )


@pytest.mark.asyncio
async def test_a_slack_copy_reads_back_its_counts_and_keys() -> None:
    slack = {
        "source_message_count": 3,
        "source_reply_count": 2,
        "source_last_message_ts": "1733234600.000200",
        "source_first_message_at": "2026-12-03T14:02:00+00:00",
        "source_listing_sha256": "ab" * 32,
    }
    ch = LocalCH(
        ddl("documents"),
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _slack_row("thread", slack),
        _row("angle", DOCS["angle"]),
    )
    for rows in (
        await store.source_revisions("o", "ns", source_tag("drive"), searchable_only=False, ch=ch),
        await store.every_copy("o", "ns", source_tag("drive"), ch=ch),
    ):
        by_id = {r["file_id"]: r for r in rows}
        thread, doc = by_id["thread"], by_id["angle"]
        assert (thread["message_count"], thread["reply_count"]) == ("3", "2")
        assert thread["last_message_ts"] == "1733234600.000200"
        assert thread["first_message_at"] == slack["source_first_message_at"]
        assert thread["listing_sha256"] == "ab" * 32
        keys = ("message_count", "reply_count", "last_message_ts", "first_message_at")
        assert [doc[k] for k in (*keys, "listing_sha256")] == ["0", "0", "", "", ""]
