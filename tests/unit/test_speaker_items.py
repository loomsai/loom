"""`speaker_items`: a speaker saga's write-ahead lists in both stores. Postgres is written
first under its authority, a failure there writes neither, and a page read takes the
union in (namespace, key) order and writes back what one store lacks, so a replay after a
restore of either finds them. A preview record lives in ClickHouse alone, and a namespace
it did not answer reads as none.

A defect these fail on: a ClickHouse row written ahead of a failed Postgres insert, a
read that trusts one store alone, an older value of a document winning, and a page that
skips an item one store holds past the other's page.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.erasure.store import speaker_items
from server.erasure.store.speaker_items import After, Item
from tests.unit.speaker_world import ERASURE_ID, NS, ORG, WHEN

# Values as the saga writes them: sorted keys, compact.
DOC = ("document", NS, "zoom://m1", '{"rev":2,"turns":1}')
NEWER = ("document", NS, "zoom://m1", '{"rev":3,"turns":2}')
HELD = ("held", NS, "zoom://m2", "")
KEY = ("decision", NS, json.dumps([NS, "extractor", "-", "-", "k1"]), "")


def _page(rows: list[Item], kind: str, ns: str | None, after: After, limit: int) -> list[Item]:
    found = sorted(
        r
        for r in rows
        if r[0] == kind and (ns is None or r[1] == ns) and (after is None or (r[1], r[2]) > after)
    )
    return found[:limit]


class Stores:
    """Both stores of the table, for one erasure id, answering the module's statements."""

    def __init__(self, *, pg_on: bool = True) -> None:
        self.pg_on = pg_on
        self.ch_rows: list[Item] = []
        self.pg_rows: list[Item] = []
        self.stamps: set[Any] = set()  # the requested_at of every ClickHouse row
        self.order: list[str] = []
        self.pg_fails = False

    # ClickHouse
    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.order.append("ch")
        self.ch_rows += [(r["kind"], r["namespace"], r["key"], r["value"]) for r in rows]
        self.stamps.update(r["requested_at"] for r in rows)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FINAL" in sql
        ns = params["ns"] if "namespace = {ns:String}" in sql else None
        if "key IN" in sql:
            rows = [
                r
                for r in self.ch_rows
                if r[0] == params["kind"] and r[1] == ns and r[2] in params["keys"]
            ]
            return [{"key": r[2], "value": r[3]} for r in rows]
        after = (params["an"], params["ak"]) if "(namespace, key) >" in sql else None
        rows = _page(self.ch_rows, params["kind"], ns, after, params["limit"])
        return [{"namespace": r[1], "key": r[2], "value": r[3]} for r in rows]

    # Postgres
    async def execute(self, sql: str, org: str, erasure_id: str, *cols: list[str]) -> None:
        self.order.append("pg")
        if self.pg_fails:
            raise RuntimeError("postgres down")
        self.pg_rows += list(zip(*cols, strict=True))

    async def fetch(self, sql: str, org: str, erasure_id: str, kind: str, *args: Any) -> Any:
        if "ANY(" in sql:
            ns, keys = args
            rows = [r for r in self.pg_rows if r[0] == kind and r[1] == ns and r[2] in keys]
            return [{"key": r[2], "value": r[3]} for r in rows]
        ns, an, ak, limit = args
        rows = _page(self.pg_rows, kind, ns, None if an is None else (an, ak), limit)
        return [{"namespace": r[1], "key": r[2], "value": r[3]} for r in rows]


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Stores:
    s = Stores()
    monkeypatch.setattr(speaker_items.pg, "enabled", lambda: s.pg_on)
    monkeypatch.setattr(speaker_items.pg, "execute", s.execute)
    monkeypatch.setattr(speaker_items.pg, "fetch", s.fetch)
    return s


async def _read_all(stores: Stores, kind: str, ns: str | None, limit: int) -> list[Item]:
    out: list[Item] = []
    after: After = None
    while True:
        rows = await speaker_items.page(
            ORG,
            ERASURE_ID,
            kind,
            ns,
            after,
            limit,
            requested_at=WHEN,
            ch=stores,  # type: ignore[arg-type]
        )
        out += rows
        if len(rows) < limit:
            return out
        after = (rows[-1][1], rows[-1][2])


async def test_postgres_is_written_first_and_its_failure_writes_neither(stores: Stores) -> None:
    await speaker_items.insert_items(ORG, ERASURE_ID, WHEN, [DOC], ch=stores)  # type: ignore[arg-type]
    assert stores.order == ["pg", "ch"]
    stores.pg_fails = True
    with pytest.raises(RuntimeError):
        await speaker_items.insert_items(ORG, ERASURE_ID, WHEN, [HELD], ch=stores)  # type: ignore[arg-type]
    assert HELD not in stores.ch_rows


async def test_a_page_takes_the_union_and_writes_back_what_each_store_lacks(
    stores: Stores,
) -> None:
    stores.pg_rows = [DOC, KEY]
    stores.ch_rows = [NEWER, HELD]
    [doc] = await _read_all(stores, "document", NS, 10)
    assert json.loads(doc[3])["rev"] == 3  # the larger revision, whichever store holds it
    assert await _read_all(stores, "held", NS, 10) == [HELD]
    assert await _read_all(stores, "decision", None, 10) == [KEY]
    assert NEWER in stores.pg_rows and HELD in stores.pg_rows
    assert KEY in stores.ch_rows
    # Read again, nothing is missing: no write.
    stores.order.clear()
    await _read_all(stores, "held", NS, 10)
    assert stores.order == []


async def test_every_item_is_read_once_when_one_store_runs_past_the_others_page(
    stores: Stores,
) -> None:
    held = [("held", ns, f"zoom://m{i}", "") for ns in ("eng", "ops") for i in range(5)]
    # Each store holds an item once (FINAL, a primary key); some items are in both.
    stores.ch_rows = held[::2] + held[1:2]
    stores.pg_rows = held[1::2]
    read = await _read_all(stores, "held", None, 2)
    assert read == sorted(held)
    # Each store holds every item once a read wrote back what it lacked.
    assert set(stores.ch_rows) == set(stores.pg_rows) == set(held)


async def test_values_read_the_keys_of_a_page_in_both_stores(stores: Stores) -> None:
    stores.pg_rows = [NEWER, HELD]
    stores.ch_rows = [DOC]
    found = await speaker_items.values(
        ORG,
        ERASURE_ID,
        "document",
        NS,
        ["zoom://m1", "zoom://m9"],
        ch=stores,  # type: ignore[arg-type]
    )
    assert found == {"zoom://m1": NEWER[3]}
    held = await speaker_items.values(ORG, ERASURE_ID, "held", NS, ["zoom://m2"], ch=stores)  # type: ignore[arg-type]
    assert held == {"zoom://m2": ""}
    assert await speaker_items.values(ORG, ERASURE_ID, "held", NS, [], ch=stores) == {}  # type: ignore[arg-type]


async def test_the_clickhouse_authority_reads_and_writes_only_clickhouse(stores: Stores) -> None:
    stores.pg_on = False
    await speaker_items.insert_items(ORG, ERASURE_ID, WHEN, [DOC], ch=stores)  # type: ignore[arg-type]
    [doc] = await _read_all(stores, "document", NS, 10)
    assert stores.order == ["ch"]
    assert stores.pg_rows == []
    assert json.loads(doc[3])["rev"] == 2


# ---- The preview record ----

PREVIEW_ID = "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20"


def _marker(age: timedelta = timedelta(), ns: str = NS) -> Item:
    at = (naive_utc_now() - age).isoformat()
    return (speaker_items.PREVIEW_NAMESPACE, ns, "", speaker_items.dumps({"at": at}))


def _preview_doc(i: int) -> Item:
    return (speaker_items.PREVIEW_DOC, NS, f"zoom://m{i:04d}", speaker_items.dumps({"rev": i}))


async def test_a_preview_record_is_written_to_clickhouse_alone_page_by_page(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_items, "WRITE_PAGE", 2)
    rows = [_marker(), *(_preview_doc(i) for i in range(4))]
    runs = (
        speaker_items.PREVIEW_RUNS,
        NS,
        "zoom://m0001",
        speaker_items.dumps({"runs": ["0" * 64]}),
    )
    await speaker_items.write_preview(
        ORG,
        PREVIEW_ID,
        [*rows, runs],
        written_at=WHEN,
        ch=stores,  # type: ignore[arg-type]
    )
    assert stores.order == ["ch", "ch", "ch"]
    assert stores.pg_rows == []  # Postgres rows reference a ledger row; a preview has none
    assert stores.stamps == {WHEN}
    # The run hashes are never read with the documents.
    found = await speaker_items.read_preview(ORG, PREVIEW_ID, NS, ch=stores)  # type: ignore[arg-type]
    assert found == {f"zoom://m{i:04d}": {"rev": i} for i in range(4)}


async def test_a_record_without_the_namespace_marker_holds_none_of_it(stores: Stores) -> None:
    stores.ch_rows = [_preview_doc(1)]
    assert await speaker_items.read_preview(ORG, PREVIEW_ID, NS, ch=stores) is None  # type: ignore[arg-type]
    stores.ch_rows = [_marker()]
    assert await speaker_items.read_preview(ORG, PREVIEW_ID, NS, ch=stores) == {}  # type: ignore[arg-type]
    assert await speaker_items.read_preview(ORG, PREVIEW_ID, "ops", ch=stores) is None  # type: ignore[arg-type]


# Fails when a confirmation trusts a record its saga could not copy before the TTL ends it.
async def test_a_record_too_close_to_its_ttl_or_with_no_stamp_holds_none_of_it(
    stores: Stores,
) -> None:
    almost = speaker_items.PREVIEW_CONFIRMABLE - timedelta(minutes=1)
    stores.ch_rows = [_marker(almost), _preview_doc(1)]
    assert await speaker_items.read_preview(ORG, PREVIEW_ID, NS, ch=stores) == {  # type: ignore[arg-type]
        "zoom://m0001": {"rev": 1}
    }
    stores.ch_rows = [_marker(speaker_items.PREVIEW_CONFIRMABLE), _preview_doc(1)]
    assert await speaker_items.read_preview(ORG, PREVIEW_ID, NS, ch=stores) is None  # type: ignore[arg-type]
    stores.ch_rows = [(speaker_items.PREVIEW_NAMESPACE, NS, "", ""), _preview_doc(1)]
    assert await speaker_items.read_preview(ORG, PREVIEW_ID, NS, ch=stores) is None  # type: ignore[arg-type]


# Fails when a saga copies a record whose rows merges may already have removed.
async def test_a_marker_is_answered_only_within_the_age_asked(stores: Stores) -> None:
    copyable = speaker_items.PREVIEW_COPYABLE
    young = _marker(copyable - timedelta(minutes=1))
    stores.ch_rows = [young]
    assert (
        await speaker_items.preview_marker(  # type: ignore[arg-type]
            ORG, PREVIEW_ID, NS, younger_than=copyable, ch=stores
        )
        == young
    )
    assert speaker_items.PREVIEW_KEPT - copyable >= timedelta(hours=1)
    stores.ch_rows = [_marker(copyable)]
    assert (
        await speaker_items.preview_marker(  # type: ignore[arg-type]
            ORG, PREVIEW_ID, NS, younger_than=copyable, ch=stores
        )
        is None
    )


async def test_the_record_writer_gathers_blocks_into_full_inserts_under_one_stamp(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_items, "WRITE_PAGE", 3)
    writes: list[int] = []
    stamps: set[Any] = set()

    async def write_preview(org: str, preview_id: str, rows: list[Item], **kw: Any) -> None:
        writes.append(len(rows))
        stamps.add(kw["written_at"])

    monkeypatch.setattr(speaker_items, "write_preview", write_preview)
    writer = speaker_items.PreviewWriter(ORG, PREVIEW_ID)
    markers = [writer.marker(ns) for ns in ("a", "b", "c", "d")]
    for marker in markers:  # four namespaces answered with nothing listed
        await writer.add([marker])
    await writer.add([])
    assert writes == [3]
    await writer.close()
    await writer.close()
    assert writes == [3, 1]
    # One stamp for every row, the one each marker holds.
    [at] = stamps
    assert {json.loads(m[3])["at"] for m in markers} == {at.isoformat()}


# Fails when the writer holds a namespace's run hashes until WRITE_PAGE rows wait, or hands
# one insert more than WRITE_BYTES of them.
async def test_the_record_writer_bounds_each_insert_by_write_bytes(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_items, "WRITE_BYTES", 100)
    writes: list[list[Item]] = []

    async def write_preview(org: str, preview_id: str, rows: list[Item], **_: Any) -> None:
        writes.append(list(rows))

    monkeypatch.setattr(speaker_items, "write_preview", write_preview)
    writer = speaker_items.PreviewWriter(ORG, PREVIEW_ID)
    runs = [(speaker_items.PREVIEW_RUNS, NS, f"zoom://m{i}", "x" * 60) for i in range(3)]
    await writer.add(runs[:1])
    assert writes == []
    await writer.add(runs[1:])  # one add past the bound is split, in order
    assert writes == [runs[:1], runs[1:2]]
    big = (speaker_items.PREVIEW_RUNS, NS, "zoom://big", "x" * 150)
    await writer.add([big])  # a row past the bound goes alone
    await writer.close()
    assert writes == [runs[:1], runs[1:2], runs[2:], [big]]
