"""The usage fold's statements on clickhouse-local: the identity read, and passes that
page through ties, resume across leaders and fold retractions into the reinforcement."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import UNIX_EPOCH
from server.memory.workers import usage_fold
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, migration

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

MID = "6b47c9b7-0000-0000-0000-000000000001"
MID2 = "6b47c9b7-0000-0000-0000-000000000002"
SEEN = datetime(2026, 1, 1, tzinfo=UTC)
# The events table as N's migrations leave it (the identity read sums its credit columns).
EVENTS = (ddl("memory_usage_events"), *migration("120_usage_label_provenance.sql"))


async def _memory(kept: KeptCH, *rows: tuple[str, str, str, str]) -> None:
    """loom.memory rows (org, namespace, key, memory_id), never folded."""
    values = ", ".join(
        f"('{o}', '{ns}', 'x', '-', '-', '{k}', '{m}', 'v', 1)" for o, ns, k, m in rows
    )
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, version) VALUES {values}"
    )


async def _reinforced(kept: KeptCH) -> dict[tuple[str, str, str], int]:
    """The folded reinforcement_count of each (org, namespace, key)."""
    rows = await kept.query_all(
        "SELECT org, namespace, memory_key, reinforcement_count "
        "FROM loom.memory_reinforcement FINAL"
    )
    return {
        (r["org"], r["namespace"], r["memory_key"]): int(r["reinforcement_count"]) for r in rows
    }


async def test_the_identity_read_returns_only_the_memories_of_the_batch(tmp_path: Path) -> None:
    """The pairs and ids of a batch also match other copies; only the batch's own
    memories come back, each with the `used_cited` sum of its own events."""
    kept = KeptCH(tmp_path, ddl("memory"), *EVENTS)
    await _memory(
        kept,
        ("o1", "a", "ka", MID),
        ("o1", "b", "kd", MID2),
        ("o1", "a", "kf", MID2),  # (o1, a) and MID2 are both in the batch, this copy is not
    )
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count) VALUES ('{MID2}', 'o1', 'b', 'used_cited', 2), "
        f"('{MID2}', 'o1', 'a', 'used_cited', 5)"
    )
    keys = [("o1", "a", MID), ("o1", "b", MID2)]
    rows = await kept.query_all(
        usage_fold.IDENTITY_STATEMENT, params=usage_fold._scope_params(keys)
    )
    assert sorted((r["memory_key"], int(r["used_cited_total"])) for r in rows) == [
        ("ka", 0),
        ("kd", 2),
    ]


@pytest.fixture
def fold_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def _no_acted(_ch: Any, _result: Any, **_kw: Any) -> None:
        pass

    usage_fold.reset_watermark()
    monkeypatch.setattr(usage_fold, "acted_pass", _no_acted)
    kept = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_usage_totals"),
        *EVENTS,
        ddl("memory_reinforcement"),
    )
    yield kept
    usage_fold.reset_watermark()


async def _usage(
    kept: KeptCH,
    *,
    mid: str = MID,
    recall: int = 0,
    evidence: int = 0,
    at: datetime = SEEN,
    org: str = "o",
    namespace: str = "a",
) -> None:
    await kept.insert(
        "loom.memory_usage_totals",
        [
            {
                "org": org,
                "namespace": namespace,
                "memory_id": mid,
                "recall_count": recall,
                "evidence_count": evidence,
                "last_recalled_at": at if recall else datetime(1970, 1, 1),
                "bumped_at": at,
            }
        ],
    )


async def test_late_same_second_totals_are_folded_on_the_next_pass(fold_db: KeptCH) -> None:
    kept = fold_db
    await _memory(kept, ("o", "a", "k", MID))
    await _usage(kept, recall=1, evidence=1)
    await usage_fold.run_pass(ch=kept)
    assert (await _reinforced(kept))[("o", "a", "k")] == 1 + 1 + 1

    await _usage(kept, recall=2, evidence=3)  # Same bumped_at, a later visible part.
    await usage_fold.run_pass(ch=kept)
    assert (await _reinforced(kept))[("o", "a", "k")] == 1 + 3 + 4
    await usage_fold.run_pass(ch=kept)  # Absolute targets never double-count.
    assert (await _reinforced(kept))[("o", "a", "k")] == 1 + 3 + 4


@pytest.mark.parametrize("handover", [False, True], ids=["one-pass", "handover-between-batches"])
async def test_timestamp_ties_larger_than_the_cap_are_not_skipped(
    fold_db: KeptCH, handover: bool
) -> None:
    from server.workers import pass_context

    kept = fold_db
    mids = [f"6b47c9b7-0000-0000-0000-{i:012d}" for i in range(1, 6)]
    await _memory(kept, *(("o", "a", mid, mid) for mid in mids))
    for mid in mids:
        await _usage(kept, mid=mid, recall=1)
    cfg = usage_fold.UsageFoldConfig(
        max_memories_per_pass=2, pass_time_budget_seconds=0 if handover else 120
    )
    folded = batches = 0
    cursor = ""
    for _ in range(3 if handover else 1):
        usage_fold.reset_watermark()
        ctx = pass_context.begin("usage_fold", resume_cursor=cursor)
        try:
            result = await usage_fold.run_pass(ch=kept, cfg=cfg)
            folded += result.folded
            batches += result.batches
            cursor = ctx.cursor
        finally:
            pass_context.clear()
    assert folded == 5
    assert batches == 3
    assert cursor
    assert set((await _reinforced(kept)).values()) == {1 + 1}


async def _supervised_fold(kept: KeptCH, cfg: Any = None) -> Any:
    import time

    from server.workers import pass_context, status_store, supervisor

    saved = await status_store.resume_cursor("usage_fold", ch=kept)
    state = supervisor.LoopState(cursor=saved)
    ctx = pass_context.begin("usage_fold", resume_cursor=saved)
    started = time.monotonic()
    try:
        result = await usage_fold.run_pass(ch=kept, cfg=cfg)
        supervisor._record_status_row(
            "usage_fold", started=started, success=True, partial=ctx, state=state
        )
        await status_store.flush()
        return result
    finally:
        pass_context.clear()


async def test_completed_scan_persists_its_reset_before_same_second_repairs(
    fold_db: KeptCH,
) -> None:
    from server.workers import status_store

    kept = fold_db
    kept.create(ddl("worker_status"))
    mids = [f"6b47c9b7-0000-0000-0000-{i:012d}" for i in range(1, 4)]
    await _memory(kept, *(("o", "a", mid, mid) for mid in mids))
    for mid in mids:
        await _usage(kept, mid=mid, recall=1)
    status_store.reset_for_tests(client=kept)
    try:
        first = await _supervised_fold(
            kept, usage_fold.UsageFoldConfig(max_memories_per_pass=2, pass_time_budget_seconds=0)
        )
        assert first.folded == 2
        assert (await _supervised_fold(kept)).folded == 1
        await _usage(kept, mid=mids[0], recall=1)
        usage_fold.reset_watermark()  # A restarted supervisor reads the stored reset.
        await _supervised_fold(kept)
        assert (await _reinforced(kept))[("o", "a", mids[0])] == 1 + 2
    finally:
        status_store.reset_for_tests()


@pytest.mark.parametrize(
    "org,namespace", [("o" * 500, "a"), ("o", "n" * 500)], ids=["long-org", "long-namespace"]
)
async def test_long_identity_ties_resume_through_the_bounded_status_cursor(
    fold_db: KeptCH, org: str, namespace: str
) -> None:
    from server.workers import status_store

    kept = fold_db
    kept.create(ddl("worker_status"))
    mids = [f"6b47c9b7-0000-0000-0000-{i:012d}" for i in range(1, 6)]
    await _memory(kept, *((org, namespace, mid, mid) for mid in mids))
    for mid in mids:
        await _usage(kept, mid=mid, recall=1, org=org, namespace=namespace)
    cfg = usage_fold.UsageFoldConfig(max_memories_per_pass=2, pass_time_budget_seconds=0)
    status_store.reset_for_tests(client=kept)
    try:
        for _ in range(3):
            usage_fold.reset_watermark()
            await _supervised_fold(kept, cfg)
        assert set((await _reinforced(kept)).values()) == {1 + 1}
    finally:
        status_store.reset_for_tests()


async def _used(kept: KeptCH, mid: str, n: int, ts: datetime) -> None:
    """One `used` label of `n` on `mid`, credited at SEEN, written at `ts`, and the totals
    row the view sums it into."""
    seen, at = SEEN.replace(tzinfo=None), ts.replace(tzinfo=None)
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        "event_count, ts, credited_at, run_id, actor) VALUES "
        f"('{mid}', 'o', 'a', 'used', {n}, '{at}', '{seen}', 'r1', 'process:sa:bot')"
    )
    await kept.insert(
        "loom.memory_usage_totals",
        [{"org": "o", "namespace": "a", "memory_id": mid, "used_count": n, "bumped_at": at}],
    )


async def test_a_cold_start_folds_a_retraction_the_last_leader_had_not_reached(
    fold_db: KeptCH,
) -> None:
    """A retraction lowers totals, so no counter reads behind. A leader that starts cold
    after it, once another memory was bumped later, resumes from the watermark the last
    complete pass saved and writes the retracted memory's base back."""
    from datetime import timedelta

    from server.workers import status_store

    kept = fold_db
    kept.create(ddl("worker_status"))
    await _memory(kept, ("o", "a", "k1", MID), ("o", "a", "k2", MID2))
    await _used(kept, MID, 1, SEEN)
    status_store.reset_for_tests(client=kept)
    try:
        assert (await _supervised_fold(kept)).folded == 1
        boosted = await kept.query_all(
            "SELECT reinforcement_count FROM loom.memory_reinforcement FINAL"
        )
        assert [int(r["reinforcement_count"]) for r in boosted] != [1]
        await _used(kept, MID, -1, SEEN + timedelta(days=1))
        await _usage(kept, mid=MID2, recall=1, at=SEEN + timedelta(days=2))
        usage_fold.reset_watermark()  # The fold's leader moves to a new process.
        await _supervised_fold(kept)
        rows = await kept.query_all(
            "SELECT memory_key, reinforcement_count FROM loom.memory_reinforcement FINAL"
        )
        assert {r["memory_key"]: int(r["reinforcement_count"]) for r in rows} == {
            "k1": 1,
            "k2": 2,
        }
    finally:
        status_store.reset_for_tests()


async def test_a_full_retraction_still_folds_after_the_totals_merge(fold_db: KeptCH) -> None:
    """Once a retraction cancels a memory's every credit, its totals sum to zero. The fold
    finds the memory by the totals' `bumped_at`, so it relies on the merged row staying:
    `bumped_at` and `last_recalled_at` are SimpleAggregateFunction(max) columns, which
    keep the row with every count at zero, and the next pass writes the memory's base
    back from it."""
    from datetime import timedelta

    kept = fold_db
    await _memory(kept, ("o", "a", "k1", MID))
    await _used(kept, MID, 1, SEEN)
    await usage_fold.run_pass(ch=kept)
    boosted = await kept.query_all(
        "SELECT reinforcement_count FROM loom.memory_reinforcement FINAL"
    )
    assert [int(r["reinforcement_count"]) for r in boosted] != [1]
    retracted = SEEN + timedelta(days=1)
    await _used(kept, MID, -1, retracted)
    await kept.execute("OPTIMIZE TABLE loom.memory_usage_totals FINAL")
    merged = await kept.query_all(
        "SELECT used_count, bumped_at FROM loom.memory_usage_totals WHERE memory_id = {m:UUID}",
        params={"m": MID},
    )
    assert [(int(r["used_count"]), r["bumped_at"]) for r in merged] == [
        (0, retracted.replace(tzinfo=None))
    ]
    await usage_fold.run_pass(ch=kept)
    rows = await kept.query_all("SELECT reinforcement_count FROM loom.memory_reinforcement FINAL")
    assert [int(r["reinforcement_count"]) for r in rows] == [1]


async def _walk(kept: KeptCH, lim: int) -> list[dict[str, Any]]:
    """Every row the cut and totals statements return from the start of the totals, the
    next batch going on from the cursor each batch leaves, as `_fold_batch` does."""
    from datetime import timedelta

    after: tuple[datetime, str, str, str] = (UNIX_EPOCH, "", "", "")
    pick_from = UNIX_EPOCH + timedelta(seconds=1)
    seen: list[dict[str, Any]] = []
    while True:
        cut, read_at = await usage_fold._batch_cut(kept, pick_from, lim)
        assert read_at > SEEN
        rows = await kept.query_all(
            usage_fold.TOTALS_STATEMENT,
            params={"pick_from": pick_from, "cut": cut, "after": after, "lim": lim},
        )
        seen += rows
        if len(rows) >= lim:
            last = rows[-1]
            identity = usage_fold._cursor_identity(last["org"], last["namespace"], last["mid"])
            after = (last["bumped"].replace(tzinfo=UTC), *identity)
        elif cut < usage_fold.NO_CUT:
            after = (cut, "", "", "")
        else:
            return seen
        pick_from = after[0]


async def test_the_bounded_read_matches_the_whole_table(fold_db: KeptCH) -> None:
    """Memories with several part rows, one bumped again past a batch's cut, and a second
    holding more rows than a batch: walking the bounded statements returns every memory
    once, with the absolute sums of the unbounded aggregation."""
    from datetime import timedelta

    kept = fold_db
    mids = [f"6b47c9b7-0000-0000-0000-{i:012d}" for i in range(1, 9)]
    at = [SEEN + timedelta(seconds=s) for s in range(10)]
    for mid, second, recall in (
        (mids[0], 0, 1),
        (mids[0], 5, 2),  # a second part row, newer
        *((mid, 1, 1) for mid in mids[1:5]),  # four rows in one second, more than lim
        (mids[5], 2, 3),
        (mids[5], 9, 4),  # bumped again past the cut of the batch its first row is in
        (mids[6], 3, 1),
        (mids[7], 4, 1),
    ):
        await _usage(kept, mid=mid, recall=recall, at=at[second])
    whole = await kept.query_all(
        "SELECT toString(memory_id) AS mid, sum(recall_count) AS recall_total, "
        "max(bumped_at) AS bumped FROM loom.memory_usage_totals GROUP BY memory_id"
    )
    walked = await _walk(kept, lim=3)
    assert sorted(r["mid"] for r in walked) == mids  # each memory once
    assert {(r["mid"], int(r["recall_total"]), r["bumped"]) for r in walked} == {
        (r["mid"], int(r["recall_total"]), r["bumped"]) for r in whole
    }


async def test_the_bounded_read_uses_the_projection_and_the_key(fold_db: KeptCH) -> None:
    """The cut and the totals statement's pick read the by_bumped projection; the outer
    read prunes the table's key to the picked memories' granules. EXPLAIN leaves out an
    IN subquery's plan, so the pick is checked by the rows the whole statement reads."""
    kept = fold_db
    await kept.execute(
        "INSERT INTO loom.memory_usage_totals (org, namespace, memory_id, recall_count, "
        "last_recalled_at, bumped_at) SELECT 'o', concat('ns', toString(number % 50)), "
        "generateUUIDv4(), 1, toDateTime('2026-01-01 00:00:00') + number, "
        "toDateTime('2026-01-01 00:00:00') + number FROM numbers(200000)"
    )
    pick_from = datetime(2026, 1, 3, tzinfo=UTC)
    lim = 20
    plan = await kept.query_all(
        f"EXPLAIN indexes = 1 {usage_fold.CUT_STATEMENT}", {"pick_from": pick_from, "lim": lim}
    )
    assert "ReadFromMergeTree (by_bumped)" in "\n".join(r["explain"] for r in plan)
    cut, _ = await usage_fold._batch_cut(kept, pick_from, lim)
    params = {"pick_from": pick_from, "cut": cut, "after": (UNIX_EPOCH, "", "", ""), "lim": lim}
    text = "\n".join(
        r["explain"]
        for r in await kept.query_all(f"EXPLAIN indexes = 1 {usage_fold.TOTALS_STATEMENT}", params)
    )
    assert "Condition: ((org, namespace, memory_id) in" in text
    granules = [
        line.split("Granules:")[1].strip() for line in text.splitlines() if "Granules:" in line
    ]
    selected, total = (int(n) for n in granules[-1].split("/"))
    assert selected < total
    assert len(await kept.query_all(usage_fold.TOTALS_STATEMENT, params)) == lim
    # Without the projection the pick reads all 200,000 rows; with it, about a granule.
    unprojected = f"{usage_fold.TOTALS_STATEMENT} SETTINGS optimize_use_projections = 0"
    saved = kept.rows_read(unprojected, params) - kept.rows_read(
        usage_fold.TOTALS_STATEMENT, params
    )
    assert saved > 200_000 - 2 * 8192
