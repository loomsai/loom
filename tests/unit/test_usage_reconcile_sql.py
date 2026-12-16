"""The usage reconcile walk's statements on clickhouse-local: slices that cover an org in
the key's UUID order, the window that leaves out what the fold has yet to read, and a
slice read the key prunes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.memory.store import usage
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

T0 = datetime(2026, 1, 1, tzinfo=UTC)
EVER = (datetime(1970, 1, 2, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))
# Ids whose two halves order differently: ClickHouse orders a UUID by its second half
# first, so their key order is not their text order.
ODD = [
    "10000000-0000-0000-0000-000000000000",
    "ffffffff-0000-0000-0000-000000000001",
    "00000000-0000-0000-ffff-000000000000",
]
MIDS = [*ODD, "6b47c9b7-0000-0000-0000-000000000005", "0a47c9b7-1111-0000-8000-000000000003"]


@pytest.fixture
def kept(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("memory_usage_totals"))


async def _usage(
    kept: KeptCH, mid: str, *, at: datetime = T0, recall: int = 1, namespace: str = "n"
) -> None:
    await kept.insert(
        "loom.memory_usage_totals",
        [
            {
                "org": "o",
                "namespace": namespace,
                "memory_id": mid,
                "recall_count": recall,
                "evidence_count": 0,
                "last_recalled_at": at,
                "bumped_at": at,
            }
        ],
    )


class _Recording:
    """Passes each read to clickhouse-local and keeps the last one."""

    def __init__(self, kept: KeptCH) -> None:
        self.kept = kept
        self.last: tuple[str, dict[str, Any]] = ("", {})

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.last = (sql, dict(params or {}))
        return await self.kept.query_all(sql, params)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


async def test_slices_cover_an_org_in_uuid_order(kept: KeptCH) -> None:
    """Slices of one row walk every id once, in the key's order, with its summed totals.
    That order is not the ids' text order, which a text cursor would follow."""
    for mid in MIDS:
        await _usage(kept, mid)
    await _usage(kept, ODD[0], recall=4)  # a second part row of one memory
    walked: list[tuple[str, int]] = []
    after = None
    while True:
        end = await usage.usage_slice_end("o", after, rows=1, ch=kept)
        rows = await usage.usage_slice_totals(
            "o", after, end, since=EVER[0], before=EVER[1], ch=kept
        )
        walked += sorted((r["mid"], int(r["recall_total"])) for r in rows)
        if end is None:
            break
        after = end
    assert sorted(walked) == sorted((mid, 5 if mid == ODD[0] else 1) for mid in MIDS)
    assert [m for m, _ in walked] != sorted(MIDS)
    key_order = await kept.query_all(
        "SELECT DISTINCT toString(memory_id) AS mid FROM loom.memory_usage_totals "
        "ORDER BY memory_id"
    )
    assert [m for m, _ in walked] == [r["mid"] for r in key_order]


async def test_a_memory_past_the_fold_cursor_is_left_out(kept: KeptCH) -> None:
    """M1's rows are all in the window; M2 has a part row at `upto`, still the fold's to
    read; M3's rows are all before `since`."""
    since, upto = T0, T0 + timedelta(hours=1)
    m1, m2, m3 = MIDS[:3]
    await _usage(kept, m1, at=since + timedelta(minutes=1))
    await _usage(kept, m1, at=since + timedelta(minutes=2), recall=2)
    await _usage(kept, m2, at=since + timedelta(minutes=3))
    await _usage(kept, m2, at=upto)
    await _usage(kept, m3, at=since - timedelta(seconds=1))
    rows = await usage.usage_slice_totals("o", None, None, since=since, before=upto, ch=kept)
    assert [(r["mid"], int(r["recall_total"])) for r in rows] == [(m1, 3)]


async def test_a_slice_prunes_the_key(kept: KeptCH) -> None:
    """The slice's bounds are written column by column, so the index reads the slice's
    granules, not the whole org."""
    await kept.execute(
        "INSERT INTO loom.memory_usage_totals (org, namespace, memory_id, recall_count, "
        "last_recalled_at, bumped_at) SELECT 'o', concat('ns', toString(number % 20)), "
        "generateUUIDv4(), 1, toDateTime('2026-01-01 00:00:00'), "
        "toDateTime('2026-01-01 00:00:00') FROM numbers(200000)"
    )
    ch = _Recording(kept)
    after = await usage.usage_slice_end("o", None, rows=30_000, ch=ch)
    upto = await usage.usage_slice_end("o", after, rows=20_000, ch=ch)
    assert after is not None and upto is not None
    rows = await usage.usage_slice_totals("o", after, upto, since=EVER[0], before=EVER[1], ch=ch)
    assert len(rows) == 20_000
    sql, params = ch.last
    plan = "\n".join(
        r["explain"] for r in await kept.query_all(f"EXPLAIN indexes = 1 {sql}", params)
    )
    keys = plan.split("PrimaryKey", 1)[1].split("Condition", 1)[0]
    assert "namespace" in keys and "memory_id" in keys
    granules = [
        line.split("Granules:")[1].strip() for line in plan.splitlines() if "Granules:" in line
    ]
    selected, total = (int(n) for n in next(g for g in granules if "/" in g).split("/"))
    assert selected < total / 2
