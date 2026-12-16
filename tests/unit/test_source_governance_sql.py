"""The SQL twins of a document's item time and type, run on clickhouse-local: over one
metadata corpus they answer what `lineage.item_time_of` and `lineage.item_type_of`
answer in Python, so the retention page selects what the head check and the sync gate
judge, and a preview counts what the pass removes. The retention page walks its keyset
oldest first, every eligible address once, and leaves a deferred one out. The preview's
row bound is the per-source document bound's ceiling."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.source_controls import Item, epoch_after, utc_instant
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import source_governance as gov
from server.memory.domain import lineage
from server.settings import Settings
from tests.unit import clickhouse_local

local = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

# Each source kind's stored forms, offsets and naive times, the bounds of the range
# either side, and what neither side reads as a time: a number among them. A text
# `parseDateTime64BestEffortOrNull` reads and `fromisoformat` does not ("Nov 4 2026") is
# left out: no sync writer stores one, and the head check drops what the page selects.
METADATA: list[dict[str, Any]] = [
    {"ingested_format": "transcript", "source_modified_at": "2026-11-04T11:15:00+00:00"},
    {"ingested_format": "transcript", "source_modified_at": "2026-11-04T11:15:00.123456+00:00"},
    {"source_item_type": "slack_thread", "source_modified_at": "2026-11-04T11:15:00Z"},
    {"source_item_type": "slack_channel_day", "source_modified_at": "2026-11-04"},
    {"source_item_type": "other_document", "ingested_format": "transcript"},
    {"source_item_type": "podcast", "ingested_format": "transcript"},
    {"source_modified_at": "2026-11-04T13:15:00+02:00"},  # a pdf, with an offset
    {"source_modified_at": "2026-11-04T11:15:00"},  # naive: UTC
    {"source_modified_at": "1969-12-31T23:59:59+00:00"},
    {"source_modified_at": "1970-01-01T00:00:00+00:00"},
    {"source_modified_at": "2099-12-31T23:59:59.999+00:00"},
    {"source_modified_at": "2100-01-01T00:00:00+00:00"},
    {"source_modified_at": "2100-01-01T01:00:00+02:00"},  # 2099 in UTC
    {"source_modified_at": "1970-01-01T01:00:00+02:00"},  # 1969 in UTC
    {"source_modified_at": ""},
    {"source_modified_at": "not a date"},
    {"source_modified_at": 1762254900},
    {"ingested_format": ""},
    {},
]


def _sql_twins(metadata: list[dict[str, Any]]) -> list[tuple[datetime | None, str]]:
    sql = (
        f"SELECT n, {gov.ITEM_TIME_SQL} AS item_time, {gov.ITEM_TYPE_SQL} AS item_type FROM "
        "(SELECT n, {mds:Array(String)}[n] AS metadata "
        "FROM (SELECT arrayJoin(arrayEnumerate({mds:Array(String)})) AS n)) ORDER BY n"
    )
    rows = clickhouse_local.run([], sql, {"mds": [json.dumps(m) for m in metadata]})
    return [
        (
            None
            if r["item_time"] is None
            else datetime.fromisoformat(r["item_time"]).replace(tzinfo=UTC),
            r["item_type"],
        )
        for r in rows
    ]


def _python_twins(metadata: list[dict[str, Any]]) -> list[tuple[datetime | None, str]]:
    return [
        (
            None if (at := lineage.item_time_of(m)) is None else utc_instant(at),
            lineage.item_type_of(m),
        )
        for m in metadata
    ]


@local
def test_the_sql_twins_read_every_form_as_python_reads_it() -> None:
    """Fails when the page or a count selects by a time or type the head check reads
    otherwise: retention would remove less than its preview said, or select more."""
    assert _sql_twins(METADATA) == _python_twins(METADATA)


def test_the_sql_type_list_is_the_item_types() -> None:
    listed = gov.ITEM_TYPE_SQL.split(" IN (", 1)[1].split(")", 1)[0]
    assert tuple(t.strip(" '") for t in listed.split(",")) == lineage.ITEM_TYPES


def test_a_preview_reads_up_to_the_document_bounds_ceiling() -> None:
    bounds = Settings.model_fields["knowledge_source_max_documents"].metadata
    assert gov.PLAN_ROWS == next(b.le for b in bounds if hasattr(b, "le"))


# ---- the retention page ----

ORG, NS, NAME = "acme", "legal", "board-calls"
TAG = f"source:{NAME}"
CUTOFF = datetime(2026, 11, 13, 0, 0, tzinfo=UTC)


def _document(uri: str, at: datetime | None, **over: Any) -> dict[str, Any]:
    metadata = {"ingested_format": "transcript"}
    if at is not None:
        metadata["source_modified_at"] = at.isoformat()
    return {
        "org": ORG,
        "namespace": NS,
        "source_uri": uri,
        "content": "x",
        "tags": [TAG],
        "metadata": json.dumps(metadata),
        "version": 1,
        "actor": SYNC_WORKER_ACTOR,
        **over,
    }


async def _pages(ch: clickhouse_local.KeptCH, limit: int) -> list[list[Item]]:
    pages: list[list[Item]] = []
    after = epoch_after()
    while True:
        page = await gov.retention_page(
            ORG,
            NS,
            TAG,
            NAME,
            types=["meeting_transcript"],
            cutoff=CUTOFF,
            after=after,
            limit=limit,
            ch=ch,  # type: ignore[arg-type]
        )
        pages.append(page)
        if len(page) < limit:
            return pages
        assert page[-1].item_time is not None
        after = (page[-1].item_time, page[-1].uri)


@local
@pytest.mark.source_controls  # the real page statement, not the unit stub
def test_the_retention_page_walks_every_eligible_address_once_oldest_first(
    tmp_path: Path,
) -> None:
    old = CUTOFF - timedelta(days=40)
    eligible = [
        ("zoom://b", old),
        ("zoom://a", old),  # the same time: the address breaks the tie
        ("zoom://c", old + timedelta(seconds=1)),
        ("zoom://d", old + timedelta(days=1)),
        ("zoom://e", CUTOFF - timedelta(milliseconds=1)),
    ]
    others = [
        _document("zoom://inside", CUTOFF),  # at the cut-off: not past it
        _document("zoom://untimed", None),
        _document("zoom://deferred", old),
        _document("zoom://other-source", old, tags=["source:other"]),
        _document("zoom://user", old, actor="human:ana"),
        _document("zoom://gone", old, superseded_at="2026-12-01 00:00:00"),
        _document("zoom://pdf", old, metadata=json.dumps({"source_modified_at": old.isoformat()})),
    ]
    removal = {
        "org": ORG,
        "namespace": NS,
        "source_uri": "zoom://deferred",
        "source_name": NAME,
        "state": "deferred",
        "cause": "retention",
        "address_sha256": "a" * 64,
        "removal_id": "r_1",
        "doc_id": "00000000-0000-0000-0000-000000000001",
        "kind": "recording",
        "item_type": "meeting_transcript",
        "version": 1,
    }

    async def scenario() -> list[list[Item]]:
        ch = clickhouse_local.KeptCH(
            tmp_path, clickhouse_local.ddl("documents"), clickhouse_local.ddl("document_removals")
        )
        await ch.insert("loom.documents", [_document(u, t) for u, t in eligible] + others)
        await ch.insert("loom.document_removals", [removal])
        return await _pages(ch, limit=2)

    pages = asyncio.run(scenario())
    assert [len(p) for p in pages] == [2, 2, 1]
    walked = [i.uri for p in pages for i in p]
    assert walked == ["zoom://a", "zoom://b", "zoom://c", "zoom://d", "zoom://e"]
    times = {i.uri: i.item_time for p in pages for i in p}
    assert times == {u: utc_instant(t) for u, t in eligible}
