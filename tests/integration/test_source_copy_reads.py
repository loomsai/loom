"""A document source's reads of its stored copies against a real ClickHouse. A full read
pages through every copy once, reads at most three rows of loom.documents per copy and
at most half again the rows of loom.chunks and loom.chunk_supersessions the source
holds; a read of named addresses reads near those addresses alone; and the chunk rows a
full read takes grow with the copies, not with their square.

LOOM_COPY_READS_COPIES sets the copies of the first test (200,000 unless set). At
1,000,000 it reads a source at the scale the pages are built for:

  LOOM_COPY_READS_COPIES=1000000 pytest tests/integration/test_source_copy_reads.py
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest

from server.core.ch import get_client, query_tag
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

COPIES = int(os.environ.get("LOOM_COPY_READS_COPIES") or 200_000)
NS, TAG, MODEL = "team", "source:drive", "test-embedder"
# Rows one insert writes: an insert of a million rows at once outgrows a small server.
BATCH = 200_000
# Chunks one insert writes: each carries a full-width vector of 6 KiB.
CHUNK_BATCH = 20_000
# The rows of loom.documents a full read may read per copy (its address page and its
# copies under FINAL, each with a granule's slack at the page's ends).
PER_COPY = 3
# The rows of loom.chunks and loom.chunk_supersessions a full read may read per row the
# source holds there (each page's range, with a granule's slack at its ends).
PER_CHUNK_ROW = 1.5
# The chunk test's copies: each at VERSION, with RETIRED earlier ingestions retired, so a
# page's retired ingestions span several granules of the side table (8,192 rows).
VERSION, RETIRED = 60, 50
_INSERT = {"max_threads": 2, "max_insert_threads": 1}


def _address(number: str) -> str:
    return f"concat('https://docs.example.com/d/', leftPad(toString({number}), 8, '0'))"


def _write_copies(
    ch: Any, org: str, first: int, count: int, *, version: int = 1, every: int = 1, months: int = 1
) -> None:
    """Copies of the sync's at addresses `first`..`first + count` (each `every`th), at
    `version`, spread over `months` monthly partitions."""
    ch.command(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata, "
        "version, revision, actor, ingested_at) "
        f"SELECT {{org:String}}, {{ns:String}}, {_address('number')}, 'Release notes.', "
        "[{tag:String}], toJSONString(map('ingested_from', concat('f', toString(number)), "
        "'source_revision', concat('r', toString({version:UInt64})))), {version:UInt64}, "
        "{version:UInt64}, {actor:String}, now() - toIntervalMonth(number % {months:UInt64}) "
        "FROM numbers({first:UInt64}, {count:UInt64}) WHERE number % {every:UInt64} = 0",
        parameters={
            "org": org,
            "ns": NS,
            "tag": TAG,
            "version": version,
            "actor": SYNC_WORKER_ACTOR,
            "months": months,
            "first": first,
            "count": count,
            "every": every,
        },
        settings=_INSERT,
    )


def _read_rows(ch: Any, tag: str) -> dict[str, int]:
    """Rows read by the statements tagged `tag`: those that read loom.chunks, and the
    others (loom.documents alone)."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    rows = ch.query(
        "SELECT has(tables, 'loom.chunks') AS chunks, sum(read_rows), count() "
        "FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {tag:String}) GROUP BY chunks",
        parameters={"tag": tag},
    ).result_rows
    out = {"documents": 0, "chunks": 0, "statements": 0}
    for chunks, read, statements in rows:
        out["chunks" if chunks else "documents"] += int(read)
        out["statements"] += int(statements)
    return out


def _parts_holding(ch: Any, org: str) -> int:
    [[parts]] = ch.query(
        "SELECT uniqExact(_part) FROM loom.documents WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    return int(parts)


async def test_a_full_read_reads_each_copy_at_most_three_times(ch_client: Any) -> None:
    """Fails when a full read of a source's copies, as a full folder turn reads them,
    leaves one out, answers one twice, answers an older version or flags one wrongly; or
    reads more than three rows of loom.documents per copy, or more than half again the
    source's rows of loom.chunks and loom.chunk_supersessions, as a read of every page
    over the namespace's whole key range would."""
    org, other = unique_org("copy-reads"), unique_org("copy-reads")
    for first in range(0, COPIES, BATCH):
        _write_copies(ch_client, org, first, min(BATCH, COPIES - first), months=3)
    # A fifth of them rewritten, and another org's copies under the same tag.
    for first in range(0, COPIES, BATCH):
        _write_copies(ch_client, org, first, min(BATCH, COPIES - first), version=2, every=5)
    _write_copies(ch_client, other, 0, 10_000)
    # A chunk of each copy's live version, and of each rewritten copy's first version,
    # which its supersession row retires.
    for first in range(0, COPIES, CHUNK_BATCH):
        count = min(CHUNK_BATCH, COPIES - first)
        live = "if(number % 5 = 0, 2, 1)"
        _write_chunks(ch_client, org, count, version=live, first=first, months=3)
        _write_chunks(ch_client, org, count, version="1", first=first, every=5, months=3)
    _retire_chunks(ch_client, org, COPIES, versions="[1]", every=5)
    chunk_rows = COPIES + 2 * (COPIES // 5)
    full, keyed = f"it-copy-reads-{uuid.uuid4().hex}", f"it-copy-reads-{uuid.uuid4().hex}"
    wanted = [f"https://docs.example.com/d/{n:08d}" for n in range(0, COPIES, COPIES // 100)]
    parts = _parts_holding(ch_client, org)
    client = get_client()
    await client.connect()
    try:
        with query_tag(full):
            copies = await sources.every_copy(org, NS, TAG, pictures=True, ch=client)
        with query_tag(keyed):
            named = await sources.revisions_at(org, NS, TAG, wanted, ch=client)
    finally:
        await client.disconnect()
    uris = [c["source_uri"] for c in copies]
    assert len(uris) == COPIES and uris == sorted(set(uris))
    rewritten = {c["file_id"] for c in copies if c["source_revision"] == "r2"}
    assert rewritten == {f"f{n}" for n in range(0, COPIES, 5)}
    assert all(c["searchable"] for c in copies)
    read = _read_rows(ch_client, full)
    assert read["documents"] <= PER_COPY * COPIES, read
    assert read["chunks"] <= PER_CHUNK_ROW * chunk_rows, read
    assert sorted(c["source_uri"] for c in named) == wanted
    # Two granules of 64 rows of each part per address at most: an address that starts a
    # granule may be read in the one before it too.
    near = _read_rows(ch_client, keyed)["documents"]
    assert near <= len(wanted) * 2 * 64 * parts, near


def _write_chunks(
    ch: Any,
    org: str,
    count: int,
    *,
    version: str,
    first: int = 0,
    every: int = 1,
    months: int = 1,
) -> None:
    """One chunk, with a full-width vector, of the copies at addresses `first`..`first +
    count` (each `every`th), at `version`, an expression of the address's `number`,
    spread over `months` monthly partitions: one part of each, so each source's chunks
    span the same number of parts."""
    ch.command(
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags, "
        "embedding_model, embedding_dim, embedding, doc_version, created_at) "
        f"SELECT {{org:String}}, {{ns:String}}, {_address('number')}, 0, 'Release notes.', "
        "[{tag:String}], {model:String}, 3072, arrayWithConstant(3072, toBFloat16(0.5)), "
        f"{version}, now() - toIntervalMonth(number % {{months:UInt64}}) "
        "FROM numbers({first:UInt64}, {count:UInt64}) WHERE number % {every:UInt64} = 0",
        parameters={
            "org": org,
            "ns": NS,
            "tag": TAG,
            "model": MODEL,
            "first": first,
            "count": count,
            "every": every,
            "months": months,
        },
        settings=_INSERT,
    )


def _retire_chunks(ch: Any, org: str, count: int, *, versions: str, every: int = 1) -> None:
    """A supersession row for each of `versions`, an array expression of the address's
    `number`, of the copies at addresses 0..`count` (each `every`th)."""
    ch.command(
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) SELECT {{org:String}}, {{ns:String}}, {{model:String}}, "
        f"{_address('number')}, arrayJoin({versions}), now() FROM numbers({{count:UInt64}}) "
        "WHERE number % {every:UInt64} = 0",
        parameters={"org": org, "ns": NS, "model": MODEL, "count": count, "every": every},
        settings=_INSERT,
    )


async def test_the_chunk_reads_grow_with_the_copies(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the chunk statements of a full read take far more than twice the rows
    for twice the copies: a page that read the namespace's chunks or retired ingestions,
    not its own range's, grows with the square of the copies. And when a copy whose chunks
    are retired reads as searchable, or one whose chunks are live does not."""
    page, pages = 1_000, 4
    monkeypatch.setattr(sources, "REVISIONS_PAGE", page)
    read: dict[int, int] = {}
    for copies in (pages * page, 2 * pages * page):
        org = unique_org("copy-reads")
        # Every copy is at VERSION with its chunks and its earlier ingestions retired; each
        # fourth copy's chunks are retired too.
        _write_copies(ch_client, org, 0, copies, version=VERSION)
        _write_chunks(ch_client, org, copies, version=str(VERSION))
        earlier = f"range(1, {RETIRED + 1})"
        _retire_chunks(
            ch_client,
            org,
            copies,
            versions=f"if(number % 4 = 0, arrayPushBack({earlier}, {VERSION}), {earlier})",
        )
        tag = f"it-copy-reads-{uuid.uuid4().hex}"
        client = get_client()
        await client.connect()
        try:
            with query_tag(tag):
                found = await sources.every_copy(org, NS, TAG, ch=client)
        finally:
            await client.disconnect()
        assert len(found) == copies
        unsearchable = {c["file_id"] for c in found if not c["searchable"]}
        assert unsearchable == {f"f{n}" for n in range(0, copies, 4)}
        read[copies] = _read_rows(ch_client, tag)["chunks"]
    # About twice, with a granule's slack at each page's ends; a read of the whole
    # namespace's retired ingestions per page would be four times.
    small, large = read[pages * page], read[2 * pages * page]
    assert large <= 3 * small, read
