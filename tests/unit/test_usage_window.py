"""The usage events' retention (`retention_memory_usage_events_days`) and the window every
reader of loom.memory_usage_events counts by: with N above 0, credits of the last N - 1
days only, each while it holds its label and never below zero. The statements run on
clickhouse-local."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from server.core import leases
from server.memory.app import run_feedback
from server.memory.app.search import payload
from server.memory.domain.curator import UNPIN_UNUSED_DAYS
from server.memory.store import usage, usage_credit
from server.memory.workers import usage_fold
from server.settings import settings
from server.settings.catalog import StorageSettings
from server.storage import retention_state
from tests.unit.ch_fake import RecordingCH
from tests.unit.claims_fake import FakeLockTable
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, migration, view

M1 = "6b47c9b7-0000-0000-0000-0000000000b1"
M2 = "6b47c9b7-0000-0000-0000-0000000000b2"
ALICE = "user:alice"
NOW = datetime(2026, 6, 1, 12, 0, 0, 250_000)
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _ago(days: int) -> datetime:
    return (usage.naive_utc_now() - timedelta(days=days)).replace(microsecond=0)


@pytest.fixture
def retention(monkeypatch: pytest.MonkeyPatch) -> Any:
    def set_days(days: int) -> None:
        monkeypatch.setattr(settings, "retention_memory_usage_events_days", days)

    set_days(365)
    return set_days


# ---- the window's bound ----


def test_the_window_admits_every_row_with_no_retention(retention: Any) -> None:
    retention(0)
    assert usage.usage_window_params(NOW) == {"usage_from": datetime(1970, 1, 1)}


def test_the_window_starts_n_minus_one_days_back_at_a_whole_second(retention: Any) -> None:
    """Rounded up, so the bound only ever narrows the window."""
    assert usage.usage_window_params(NOW) == {"usage_from": datetime(2025, 6, 2, 12, 0, 1)}
    exact = NOW.replace(microsecond=0)
    assert usage.usage_window_params(exact) == {"usage_from": datetime(2025, 6, 2, 12, 0, 0)}


async def test_each_reader_sends_one_statement_whatever_the_retention(retention: Any) -> None:
    """The window is a bound parameter, so the text a reader sends never changes."""
    assert usage.USAGE_WINDOW in usage_fold.IDENTITY_STATEMENT
    assert usage.USAGE_WINDOW in payload._USAGE_COUNTS_SQL
    sent: dict[int, list[str]] = {}
    for days in (0, 365):
        retention(days)
        ch = RecordingCH(strict=False)
        await usage_credit.run_has_labels("o", "n", "r1", ch=ch)
        await usage_credit.net_credit("o", "n", ts_from=NOW, run_id="r1", limit=1, ch=ch)
        await usage_credit.net_credit("o", "n", ts_from=NOW, since=NOW, until=NOW, limit=1, ch=ch)
        sent[days] = [s.sql for s in ch.calls]
        assert all(s.params["usage_from"] for s in ch.calls)
    assert sent[0] == sent[365]
    assert all(usage.USAGE_WINDOW in sql for sql in sent[0])


@pytest.mark.parametrize("days", [1, UNPIN_UNUSED_DAYS, -1])
def test_a_retention_inside_the_curators_used_read_refuses_to_boot(days: int) -> None:
    """The floor follows the curator's read of `used` labels (`UNPIN_UNUSED_DAYS`)."""
    used_read = f"curator reads {UNPIN_UNUSED_DAYS} days of used labels"
    with pytest.raises(ValidationError, match=used_read):
        StorageSettings(retention_memory_usage_events_days=days)


@pytest.mark.parametrize("days", [0, UNPIN_UNUSED_DAYS + 1])
def test_no_retention_or_one_past_the_used_read_loads(days: int) -> None:
    assert StorageSettings(retention_memory_usage_events_days=days)


# ---- the writers ----


def test_a_compensation_is_stamped_now_and_a_put_back_after_its_credit() -> None:
    """A put-back from a replica whose clock runs behind the label's would be a second
    positive row at or before the credit time; it lands a second after it."""
    credit = datetime(2026, 6, 1, 13, 0, 0)
    group = {"mid": M1, "agent": "bot", "consumer": "", "run_id": "r1", "actor": ALICE}
    rows = usage_credit.compensating_rows(
        "o",
        "n",
        [
            {**group, "event_type": "used", "credited_at": credit, "net": 1},
            {**group, "event_type": "harm", "credited_at": credit, "net": -1},
            {**group, "event_type": "evidence", "credited_at": NOW - timedelta(days=1), "net": -2},
        ],
        now=NOW,
    )
    assert [(r["event_count"], r["ts"], r["credited_at"]) for r in rows] == [
        (-1, NOW, credit),
        (1, credit + timedelta(seconds=1), credit),
        (2, NOW, NOW - timedelta(days=1)),
    ]


# ---- the fold's base row ----


def _target(retracted: int = 0, used_cited: int = 0, mid: str = M1, key: str = "k") -> list[Any]:
    written = datetime(2026, 1, 2)
    rows = [{"org": "o", "namespace": "n", "mid": mid, "last_recalled": None}]
    ident = {
        "org": "o",
        "namespace": "n",
        "mid": mid,
        "agent": "bot",
        "user_id": "-",
        "memory_key": key,
        "reinforcement_count": 3,
        "used_cited_total": used_cited,
        "retractions": retracted,
        "last_credited": None,
        "written_at": written,
    }
    return usage_fold._targets(rows, {("o", "n", mid): [ident]})


def test_a_refold_with_nothing_left_in_the_window_writes_the_write_time_base(
    retention: Any,
) -> None:
    """A memory whose only credits left the window loses the boost they earned at its
    next refold, instead of keeping the last one folded."""
    (target,) = _target()
    assert (target.reinforcement, target.last_activity) == (3, datetime(2026, 1, 2, tzinfo=UTC))
    retention(0)
    (target,) = _target()
    assert target.reinforcement is None


@needs_clickhouse
async def test_a_reset_replaces_only_the_row_folded_for_its_own_memory(
    tmp_path: Path, retention: Any
) -> None:
    """A key written in two sessions is two memories under one fold identity: the one
    with nothing left in the window leaves the other's boost, and an identity with no row
    needs no reset."""
    db = KeptCH(tmp_path, ddl("memory_reinforcement"))
    await db.execute(
        "INSERT INTO loom.memory_reinforcement (org, namespace, agent, user_id, memory_key, "
        f"reinforcement_count, memory_id, version) VALUES ('o', 'n', 'bot', '-', 'k', 9, "
        f"'{M1}', 1)"
    )
    targets = [*_target(), *_target(mid=M2), *_target(mid=M2, key="k2")]
    await usage_fold._keep_own_resets(db, targets)
    assert [t.reinforcement for t in targets] == [3, None, None]


@needs_clickhouse
async def test_a_reset_leaves_the_boost_its_own_batch_folds_for_another_memory(
    tmp_path: Path, retention: Any
) -> None:
    """The row was folded for the memory that resets, but the other session's memory
    earns a boost in the same batch: the reset, written after it, must not replace it."""
    db = KeptCH(tmp_path, ddl("memory_reinforcement"))
    await db.execute(
        "INSERT INTO loom.memory_reinforcement (org, namespace, agent, user_id, memory_key, "
        f"reinforcement_count, memory_id, version) VALUES ('o', 'n', 'bot', '-', 'k', 9, "
        f"'{M2}', 1)"
    )
    earned, reset = targets = [*_target(used_cited=5), *_target(mid=M2)]
    boost = earned.reinforcement
    assert boost is not None and boost > 3 and reset.resets
    await usage_fold._keep_own_resets(db, targets)
    assert (earned.reinforcement, reset.reinforcement) == (boost, None)
    await usage_fold._fold_reinforcement_rows(db, targets, 100)
    rows = await db.query_all(
        "SELECT argMax(reinforcement_count, version) AS rc, "
        "toString(argMax(memory_id, version)) AS mid FROM loom.memory_reinforcement"
    )
    assert [(int(r["rc"]), r["mid"]) for r in rows] == [(boost, M1)]


async def test_with_no_retention_no_reset_reads_the_folded_rows(retention: Any) -> None:
    retention(0)
    ch = RecordingCH(strict=False)
    await usage_fold._keep_own_resets(ch, _target())
    assert not ch.calls


# ---- the readers on clickhouse-local ----


@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retention: Any) -> KeptCH:
    monkeypatch.setattr(leases, "_client", lambda ch: FakeLockTable())
    db = KeptCH(
        tmp_path,
        ddl("memory_usage_events"),
        *migration("120_usage_label_provenance.sql"),
        ddl("memory_usage_totals"),
        view("memory_usage_totals_mv"),
        ddl("memory"),
    )
    return db


async def _rows(kept: KeptCH, *rows: tuple[str, int, datetime, datetime, str]) -> None:
    """(event_type, count, ts, credited_at, run_id) rows of M1, posted by alice."""
    values = ", ".join(
        f"('{M1}', 'o', 'n', '{kind}', {n}, '{run}', '{ALICE}', 'bot', '', '{ts}', '{cred}')"
        for kind, n, ts, cred, run in rows
    )
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count, run_id, actor, agent, consumer, ts, credited_at) VALUES {values}"
    )


async def _memory(kept: KeptCH) -> None:
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, reinforcement_count, last_reinforced_at) VALUES "
        f"('o', 'n', 'bot', '-', '-', 'k', '{M1}', 'v', 1, 1, '2020-01-01 00:00:00')"
    )


async def _counts(kept: KeptCH) -> dict[str, int]:
    rows = await kept.query_all(
        payload._USAGE_COUNTS_SQL,
        {"org": "o", "nss": ["n"], "ids": [M1], **usage.usage_window_params()},
    )
    (row,) = rows or [{}]  # no credit group kept: no row, every counter 0
    return {k: int(row.get(k) or 0) for k in payload._USAGE_COUNTERS}


async def _fold(kept: KeptCH) -> dict[str, Any]:
    await _memory(kept)
    (row,) = await kept.query_all(
        usage_fold.IDENTITY_STATEMENT, params=usage_fold._scope_params([("o", "n", M1)])
    )
    return {
        "used_cited": int(row["used_cited_total"]),
        "retractions": int(row["retractions"]),
        "last_credited": row["last_credited"].replace(tzinfo=None),
    }


async def _delete(kept: KeptCH, where: str) -> None:
    await kept.execute(
        f"DELETE FROM loom.memory_usage_events WHERE {where} SETTINGS lightweight_deletes_sync = 2"
    )


EPOCH = datetime(1970, 1, 1)


@needs_clickhouse
async def test_a_label_out_of_the_window_and_its_compensation_inside_count_nothing(
    kept: KeptCH,
) -> None:
    old, comp = _ago(400), _ago(10)
    await _rows(kept, ("used", 1, old, old, "r1"), ("used", -1, comp, old, "r1"))
    assert (await _counts(kept))["used_count"] == 0
    assert await _fold(kept) == {"used_cited": 0, "retractions": 0, "last_credited": EPOCH}


@needs_clickhouse
async def test_a_compensation_whose_label_is_gone_counts_nothing(kept: KeptCH) -> None:
    """A shorter retention, or a TTL merge after a change, deleted the label."""
    old, comp = _ago(200), _ago(10)
    await _rows(kept, ("used", 1, old, old, "r1"), ("used", -1, comp, old, "r1"))
    await _delete(kept, "event_count > 0")
    assert (await _counts(kept))["used_count"] == 0
    assert await _fold(kept) == {"used_cited": 0, "retractions": 0, "last_credited": EPOCH}
    done = await run_feedback.retract_credit(
        "o", "n", run_id="r1", ts_from=EPOCH, dry_run=False, limit=10, ch=kept
    )
    assert (done.used, done.events_written) == (0, 0)


@needs_clickhouse
async def test_two_compensations_and_a_put_back_without_their_label_count_nothing(
    kept: KeptCH,
) -> None:
    """A put-back from a replica whose clock runs behind lands a second after its credit,
    so it never stands in for the label."""
    old = _ago(200)
    await _rows(
        kept,
        ("used", -1, _ago(12), old, "r1"),
        ("used", -1, _ago(11), old, "r1"),
        ("used", 1, old + timedelta(seconds=1), old, "r1"),
    )
    assert (await _counts(kept))["used_count"] == 0
    assert await _fold(kept) == {"used_cited": 0, "retractions": 0, "last_credited": EPOCH}


@needs_clickhouse
async def test_an_over_cancel_whose_put_back_is_gone_reads_zero(kept: KeptCH) -> None:
    old = _ago(100)
    await _rows(
        kept,
        ("used", 1, old, old, "r1"),
        ("used", -1, _ago(12), old, "r1"),
        ("used", -1, _ago(11), old, "r1"),
        ("used", 1, _ago(10), old, "r1"),
    )
    assert (await _counts(kept))["used_count"] == 0
    await _delete(kept, f"ts = '{_ago(10)}'")
    assert (await _counts(kept))["used_count"] == 0


@needs_clickhouse
async def test_used_cited_counts_only_inside_the_window(kept: KeptCH) -> None:
    old, new = _ago(400), _ago(10)
    await _rows(kept, ("used_cited", 1, old, old, ""), ("used_cited", 1, new, new, ""))
    assert (await _counts(kept))["used_cited_count"] == 1
    assert await _fold(kept) == {"used_cited": 1, "retractions": 0, "last_credited": new}


@needs_clickhouse
async def test_with_no_retention_every_credit_counts(kept: KeptCH, retention: Any) -> None:
    retention(0)
    old = _ago(400)
    await _rows(kept, ("used", 1, old, old, "r1"))
    assert (await _counts(kept))["used_count"] == 1
    assert await usage_credit.run_has_labels("o", "n", "r1", ch=kept)
    assert (await _fold(kept))["last_credited"] == old


@needs_clickhouse
async def test_a_run_whose_labels_left_the_window_has_none(kept: KeptCH) -> None:
    old = _ago(400)
    await _rows(kept, ("used", 1, old, old, "r1"))
    assert not await usage_credit.run_has_labels("o", "n", "r1", ch=kept)
    done = await run_feedback.retract_credit(
        "o", "n", run_id="r1", ts_from=EPOCH, dry_run=False, limit=10, ch=kept
    )
    assert (done.used, done.events_written) == (0, 0)


@needs_clickhouse
async def test_the_quarantine_counts_the_rejections_inside_the_window(
    kept: KeptCH, retention: Any
) -> None:
    """memory.outcome's quarantine gate: rejections 400 days back leave the count at
    N = 365, those of ten days back stay, and with no retention both count."""
    old, new = _ago(400), _ago(10)
    await _rows(kept, ("rejection", 2, old, old, ""), ("rejection", 3, new, new, ""))
    assert await usage.rejection_count("o", "n", M1, ch=kept) == 3
    retention(0)
    assert await usage.rejection_count("o", "n", M1, ch=kept) == 5


# ---- the recalculation after N is set ----


@needs_clickhouse
@pytest.mark.stamp_clauses  # the real note_defaults
async def test_the_first_window_counts_as_a_lowering(tmp_path: Path) -> None:
    """The table never had a TTL, so the migration records forever: setting N starts a
    recalculation of every partition, and the months written before it leave too."""
    table = "loom.memory_usage_events"
    seeded = KeptCH(
        tmp_path / "seeded", ddl("retention_tables"), *migration("210_usage_events_retention.sql")
    )
    await retention_state.note_defaults(seeded, {table: 365})
    assert (await retention_state.table_states(seeded))[table].default_due
    # Unrecorded, the first default would start none.
    bare = KeptCH(tmp_path / "bare", ddl("retention_tables"))
    await retention_state.note_defaults(bare, {table: 365})
    assert not (await retention_state.table_states(bare))[table].default_due


@needs_clickhouse
async def test_the_recalculation_holds_no_retraction() -> None:
    """It records each part's expiry and rewrites no label."""
    setup = [
        ddl("memory_usage_events"),
        *migration("120_usage_label_provenance.sql"),
        "ALTER TABLE loom.memory_usage_events MODIFY SETTING materialize_ttl_recalculate_only = 1",
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count) VALUES ('{M1}', 'o', 'n', 'used', 1)",
        "ALTER TABLE loom.memory_usage_events MODIFY TTL ts + INTERVAL 365 DAY DELETE "
        "SETTINGS materialize_ttl_after_modify = 0",
        "SYSTEM STOP MERGES loom.memory_usage_events",
        "ALTER TABLE loom.memory_usage_events MATERIALIZE TTL IN PARTITION ID "
        f"'{datetime.now():%Y%m}' SETTINGS mutations_sync = 0",
    ]
    assert await usage_credit.mutation_running(LocalCH(*setup)) is False
