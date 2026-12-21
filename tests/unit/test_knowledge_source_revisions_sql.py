"""The stored-revision read of a document source, run on clickhouse-local against the
real `loom.documents`: on a full listing it says which stored copies still hold a
picture's bytes as a reference definition, the shapes a native document's raw export
writes, and not a definition of a link; it reads every copy once, a page of addresses at
a time, or the copies at named addresses alone, and says which are searchable as the
live-chunk predicate does."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.core import ch
from server.core.hashing import sha256_text
from server.knowledge.domain.convert import _DATA_DEFINITION
from server.knowledge.domain.live_chunks import has_live_chunks_sql, live_chunk_sql
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tag
from server.knowledge.store import sources as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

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


_CHUNK_TABLES = ("SET enable_quantized_codec = 1", ddl("chunks"), ddl("chunk_supersessions"))


@pytest.mark.asyncio
@pytest.mark.parametrize("pictures", [True, False])
async def test_a_full_listing_learns_which_stored_copies_hold_pictures_bytes(
    pictures: bool,
) -> None:
    ch = LocalCH(ddl("documents"), *_CHUNK_TABLES, *(_row(n, c) for n, c in DOCS.items()))
    rows = await store.every_copy("o", "ns", source_tag("drive"), pictures=pictures, ch=ch)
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


# Each read of a source's copies, by what it answers: the searchable copies, every copy,
# and every copy flagged, without and with the picture check.
READS = {
    "searchable": lambda ch: store.source_revisions("o", "ns", source_tag("drive"), ch=ch),
    "every": lambda ch: store.source_revisions(
        "o", "ns", source_tag("drive"), searchable_only=False, ch=ch
    ),
    "flagged": lambda ch: store.every_copy("o", "ns", source_tag("drive"), ch=ch),
    "pictures": lambda ch: store.every_copy("o", "ns", source_tag("drive"), pictures=True, ch=ch),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("read", list(READS))
async def test_the_read_pages_by_address_to_the_last_document(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    monkeypatch.setattr(store, "REVISIONS_PAGE", 2)
    # Every document but "link" has live chunks, so four of five are searchable.
    searchable = [n for n in DOCS if n != "link"]
    ch = LocalCH(
        ddl("documents"),
        *_CHUNK_TABLES,
        *(_row(n, c) for n, c in DOCS.items()),
        *(_chunk(n) for n in searchable),
    )
    rows = await READS[read](ch)
    assert sorted(r["file_id"] for r in rows) == sorted(
        searchable if read == "searchable" else DOCS
    )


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
        "source_import_job": "ai_" + "c" * 24,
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
        # A Slack turn's archive guard reads it: no absence answer removes an imported copy.
        assert thread["import_job"] == slack["source_import_job"]
        keys = ("message_count", "reply_count", "last_message_ts", "first_message_at")
        assert [doc[k] for k in (*keys, "listing_sha256")] == ["0", "0", "", "", ""]
        assert doc["import_job"] == ""


def _uri(name: str) -> str:
    return f"https://docs.example.com/document/d/{name}/edit"


def _tagged(name: str, tag: str) -> str:
    meta = json.dumps({"ingested_from": name, "source_revision": "r1"})
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata,"
        f" version, revision, actor) VALUES ('o', 'ns', '{_uri(name)}', 'x', ['{tag}'],"
        f" '{meta}', 1, 1, '{SYNC_WORKER_ACTOR}')"
    )


def _retired(name: str, version: int) -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri,"
        f" doc_version, superseded_at) VALUES ('o', 'ns', 'm', '{_uri(name)}', {version}, now())"
    )


class _Recorded(KeptCH):
    """KeptCH that keeps each read's text, parameters and external tables, and the
    settings the server's client would send with it."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.reads: list[tuple[str, dict[str, Any], dict[str, Any], Any]] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: Any = None,
        external_data: Any = None,
    ) -> list[Any]:
        sent = ch.statement_settings(sql, settings)
        self.reads.append((sql, dict(params or {}), sent, external_data))
        return await super().query_all(sql, params, settings=settings, external_data=external_data)

    def copy_reads(self) -> list[str]:
        """The reads of the copies themselves (not their addresses or chunk keys)."""
        return [sql for sql, *_ in self.reads if "FROM loom.documents FINAL" in sql]


@pytest.mark.asyncio
async def test_pages_cover_every_copy_once_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a page boundary drops or repeats a copy, when the read stops before the
    last page, or when another source's copies in the namespace come back."""
    monkeypatch.setattr(store, "REVISIONS_PAGE", 3)
    names = [f"d{i:02}" for i in range(10)]
    kept = _Recorded(
        tmp_path,
        ddl("documents"),
        *_CHUNK_TABLES,
        *(_tagged(n, source_tag("drive")) for n in names),
        *(_tagged(f"other{i}", source_tag("decks")) for i in range(5)),
        # An older version under the tag of a copy that left it: its row only moves a
        # page's end, and the copy is not the source's.
        _tagged("d03x", source_tag("drive")),
        _version("d03x", 2, 2).replace(source_tag("drive"), source_tag("decks")),
    )
    rows = await store.every_copy("o", "ns", source_tag("drive"), ch=kept)  # type: ignore[arg-type]
    assert [r["file_id"] for r in rows] == names
    assert len(kept.copy_reads()) == 4  # four pages: d03x's older row fills a place in one


@pytest.mark.asyncio
async def test_a_picture_check_reads_the_text_of_a_few_copies_a_statement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a statement that reads the copies' text for the picture check covers
    more than PICTURES_PAGE addresses, when its ranges drop or repeat a copy, or when the
    chunk keys are read for each such range rather than once a page."""
    monkeypatch.setattr(store, "REVISIONS_PAGE", 5)
    monkeypatch.setattr(store, "PICTURES_PAGE", 2)
    names = sorted(DOCS) + ["more1", "more2"]
    kept = _Recorded(
        tmp_path,
        ddl("documents"),
        *_CHUNK_TABLES,
        *(_row(n, DOCS.get(n, "# F\n")) for n in names),
        *(_chunk(n) for n in names),
    )
    rows = await store.every_copy("o", "ns", source_tag("drive"), pictures=True, ch=kept)  # type: ignore[arg-type]
    assert [r["file_id"] for r in rows] == names
    assert {r["file_id"] for r in rows if r["inline_pictures"]} == {"angle", "bare", "indented"}
    # Seven copies in pages of five and two: ranges of two, two and one, then two.
    covered = [
        sum(p["after"] < _uri(n) <= p["last"] for n in names)
        for sql, p, *_ in kept.reads
        if "FROM loom.documents FINAL" in sql
    ]
    assert covered == [2, 2, 1, 2]
    assert len([sql for sql, *_ in kept.reads if "FROM loom.chunks" in sql]) == 2


@pytest.mark.asyncio
async def test_the_flag_is_what_has_live_chunks_answers(tmp_path: Path) -> None:
    """Fails when the Python test of the page's live chunk keys answers otherwise than the
    predicate every other copy read states in SQL, for a copy with chunks of its version,
    of its revision only, with its chunks retired, and with none."""
    kept = _Recorded(
        tmp_path,
        ddl("documents"),
        *_CHUNK_TABLES,
        _version("of_version", 1, 1),
        _chunk_of("of_version", 1, None),
        _version("of_revision", 2, 1),
        _chunk_of("of_revision", 1, 1),
        _version("retired", 1, 1),
        _chunk_of("retired", 1, 1),
        _retired("retired", 1),
        _version("none", 1, 1),
    )
    flagged = {
        r["file_id"]: bool(r["searchable"])
        for r in await store.every_copy("o", "ns", source_tag("drive"), ch=kept)  # type: ignore[arg-type]
    }
    predicate = has_live_chunks_sql(
        "org = {org:String} AND namespace = {ns:String}", live_chunk_sql(namespace="ns")
    )
    answered = await kept.query_all(
        "SELECT JSONExtractString(metadata, 'ingested_from') AS file_id, "
        f"{predicate} AS live FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": "o", "ns": "ns"},
    )
    assert flagged == {r["file_id"]: bool(r["live"]) for r in answered}
    assert flagged == {"of_version": True, "of_revision": True, "retired": False, "none": False}


@pytest.mark.asyncio
async def test_a_keyed_read_answers_the_named_copies_in_batches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a keyed read answers a copy it was not asked for, misses one it was,
    or sends more addresses in one statement than a page holds."""
    monkeypatch.setattr(store, "REVISIONS_PAGE", 2)
    kept = _Recorded(
        tmp_path,
        ddl("documents"),
        *_CHUNK_TABLES,
        *(_version(n, 1, 1) for n in ("a", "b", "c", "d")),
        *(_chunk_of(n, 1, 1) for n in ("a", "b", "c")),
    )
    asked = [_uri("c"), _uri("a"), _uri("d"), _uri("absent"), _uri("a")]
    only = await store.revisions_at("o", "ns", source_tag("drive"), asked, ch=kept)  # type: ignore[arg-type]
    assert [r["file_id"] for r in only] == ["a", "c"]  # "d" has no live chunks
    assert len(kept.copy_reads()) == 2  # four distinct addresses, two a statement
    assert await store.revisions_at("o", "ns", source_tag("drive"), [], ch=kept) == []  # type: ignore[arg-type]
    assert len(kept.copy_reads()) == 2  # the empty read sent nothing


@pytest.mark.asyncio
async def test_a_keyed_read_sends_its_addresses_outside_the_statement(tmp_path: Path) -> None:
    """Fails when an address reaches a statement's text or a bound parameter, which
    system.query_log records and a form field bounds."""
    kept = _Recorded(tmp_path, ddl("documents"), *_CHUNK_TABLES, _version("a", 1, 1))
    await store.revisions_at("o", "ns", source_tag("drive"), [_uri("a")], ch=kept)  # type: ignore[arg-type]
    assert kept.reads
    for sql, params, _sent, listed in kept.reads:
        assert "docs.example.com" not in sql + json.dumps(params)
        assert [f.name for f in listed.files] == ["listed"]


@pytest.mark.asyncio
async def test_copy_reads_are_decision_reads_narrowed_to_their_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a statement of a copy read keeps the query condition cache on, when the
    address read is not in key order, or when the chunk read's side table is read past
    the page's range."""
    monkeypatch.setattr(store, "REVISIONS_PAGE", 2)
    kept = _Recorded(
        tmp_path,
        ddl("documents"),
        *_CHUNK_TABLES,
        *(_version(n, 1, 1) for n in ("a", "b", "c")),
        *(_chunk_of(n, 1, 1) for n in ("a", "b", "c")),
    )
    await store.every_copy("o", "ns", source_tag("drive"), ch=kept)  # type: ignore[arg-type]
    await store.revisions_at("o", "ns", source_tag("drive"), [_uri("b")], ch=kept)  # type: ignore[arg-type]
    assert [sent.get("use_query_condition_cache") for *_, sent, _ in kept.reads] == [0] * 8
    addresses = [
        (sql, sent) for sql, _p, sent, _l in kept.reads if "SELECT DISTINCT source_uri" in sql
    ]
    assert addresses and all(sent["read_in_order_use_buffering"] == 0 for _, sent in addresses)
    chunk_reads = [sql for sql, *_ in kept.reads if "FROM loom.chunks" in sql]
    side = [sql.split("FROM loom.chunk_supersessions", 1)[1] for sql in chunk_reads]
    assert len(side) == 3
    assert all("source_uri <= {last:String}" in s for s in side[:2])
    assert "SELECT source_uri FROM listed" in side[2]
