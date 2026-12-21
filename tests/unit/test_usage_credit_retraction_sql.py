"""run.retract_credit's statements on clickhouse-local, over the events table as
migration 120 leaves it and the totals view that sums it: a retraction nets a run's
labels to zero in the totals, leaves every other label, and a second one writes nothing.
The usage fold reads a retracted memory back to its base without counting the
compensation as activity, and the erasure steps reach the labels' principal."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import lease_writes, leases, rmt_carry
from server.core.ch import sequential_reads_active
from server.erasure.store import steps_ledgers
from server.erasure.store.predicates import LABEL_ACTOR, label_actors
from server.memory.app import run_feedback
from server.memory.store import usage_credit
from server.memory.workers import usage_fold
from tests.unit.claims_fake import FakeLockTable
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, migration, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

M1 = "6b47c9b7-0000-0000-0000-0000000000a1"
M2 = "6b47c9b7-0000-0000-0000-0000000000a2"
STARTED = datetime(2026, 1, 5, 9, 0, 0)
NOW = datetime(2026, 2, 1, 12, 0, 0)
# When M1 and M2 were written, before any label.
WRITTEN = datetime(2026, 1, 2, 0, 0, 0)
ALICE, BOB = "user:alice", "user:bob"


class _BlockingLockTable:
    """The blocking client a lease's renewal thread sends from, over the same table."""

    def __init__(self, table: FakeLockTable) -> None:
        self.table = table

    def command(self, sql: str, parameters: dict[str, Any]) -> None:
        asyncio.run(self.table.execute(sql, parameters))

    def query(self, sql: str, parameters: dict[str, Any]) -> Any:
        rows = asyncio.run(self.table.query_all(sql, parameters))
        return SimpleNamespace(result_rows=[tuple(r.values()) for r in rows])

    def close(self) -> None:
        pass


@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    monkeypatch.setattr(run_feedback, "naive_utc_now", lambda: NOW)
    # Every claim on the lease table as Keeper keeps it (clickhouse-local has no Keeper),
    # renewed from each lease's thread as the deployment's own client is.
    table = FakeLockTable()
    monkeypatch.setattr(leases, "_client", lambda ch: table)
    monkeypatch.setattr("server.core.schema.migrate.client", lambda **_: _BlockingLockTable(table))
    return KeptCH(
        tmp_path,
        ddl("memory_usage_events"),
        *migration("120_usage_label_provenance.sql"),
        ddl("memory_usage_totals"),
        view("memory_usage_totals_mv"),
    )


async def _labels(kept: KeptCH, *rows: tuple[str, str, int, str, str, str]) -> None:
    """(memory_id, event_type, count, run_id, actor, ts) labels, as the closer ops write them."""
    values = ", ".join(
        f"('{m}', 'o', 'n', '{kind}', {n}, '{run}', '{actor}', 'bot', 'pr-review', '{ts}')"
        for m, kind, n, run, actor, ts in rows
    )
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count, run_id, actor, agent, consumer, ts) VALUES {values}"
    )


async def _memories(kept: KeptCH) -> None:
    kept.create(ddl("memory"))
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, reinforcement_count, last_reinforced_at) VALUES "
        + ", ".join(
            f"('o', 'n', 'bot', '-', '-', '{key}', '{mid}', 'v', 1, 1, '{WRITTEN}')"
            for key, mid in (("k1", M1), ("k2", M2))
        )
    )


async def _totals(kept: KeptCH) -> dict[str, tuple[int, int, int, int]]:
    rows = await kept.query_all(
        "SELECT toString(memory_id) AS mid, sum(used_count) AS u, sum(evidence_count) AS e, "
        "sum(harm_count) AS h, sum(recall_count) AS r "
        "FROM loom.memory_usage_totals GROUP BY memory_id"
    )
    return {r["mid"]: (int(r["u"]), int(r["e"]), int(r["h"]), int(r["r"])) for r in rows}


async def _retract(kept: KeptCH, **scope: Any) -> run_feedback.CreditRetraction:
    return await run_feedback.retract_credit(
        "o", "n", dry_run=scope.pop("dry_run", False), limit=100, ch=kept, **scope
    )


async def _seed_run(kept: KeptCH) -> None:
    """Run r1 relied on M1 and M2 and succeeded, posted by alice; bob posted one label on
    r1 too; r2 is another of alice's runs; M1 also has a recall and the server's evidence."""
    await _labels(
        kept,
        (M1, "used", 1, "r1", ALICE, "2026-01-05 10:00:00"),
        (M1, "evidence", 1, "r1", ALICE, "2026-01-05 10:00:00"),
        (M2, "used", 3, "r1", ALICE, "2026-01-05 10:00:00"),
        (M2, "evidence", 3, "r1", ALICE, "2026-01-05 10:00:00"),
        (M1, "harm", 1, "r1", BOB, "2026-01-06 10:00:00"),
        (M1, "used", 1, "r2", ALICE, "2026-01-07 10:00:00"),
        (M1, "evidence", 1, "", "", "2026-01-05 10:00:01"),
        (M1, "recall", 4, "", "", "2026-01-05 09:59:00"),
    )


async def test_a_writer_cancels_its_own_labels_on_the_run_and_nothing_else(kept: KeptCH) -> None:
    await _seed_run(kept)
    assert await _totals(kept) == {M1: (2, 2, 1, 4), M2: (3, 3, 0, 0)}
    done = await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    assert (done.used, done.evidence, done.harm, done.events_written, done.more) == (
        2,
        2,
        0,
        4,
        False,
    )
    # r1's labels by alice are gone from the totals; bob's harm, r2 and the server's stay.
    assert await _totals(kept) == {M1: (1, 1, 1, 4), M2: (0, 0, 0, 0)}
    # Every compensation keeps the label's run, principal, agent, consumer and credit time.
    rows = await kept.query_all(
        "SELECT toString(memory_id) AS mid, event_type, event_count, run_id, actor, agent, "
        "consumer, credited_at, ts FROM loom.memory_usage_events WHERE event_count < 0 "
        "ORDER BY mid, event_type"
    )
    assert [
        (r["mid"], r["event_type"], r["event_count"], r["run_id"], r["actor"]) for r in rows
    ] == [
        (M1, "evidence", -1, "r1", ALICE),
        (M1, "used", -1, "r1", ALICE),
        (M2, "evidence", -3, "r1", ALICE),
        (M2, "used", -3, "r1", ALICE),
    ]
    assert {(r["agent"], r["consumer"]) for r in rows} == {("bot", "pr-review")}
    assert {(r["credited_at"], r["ts"]) for r in rows} == {(datetime(2026, 1, 5, 10), NOW)}
    again = await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    assert (again.used, again.evidence, again.events_written) == (0, 0, 0)
    assert await _totals(kept) == {M1: (1, 1, 1, 4), M2: (0, 0, 0, 0)}


async def test_an_admin_cancels_every_principals_labels_on_the_run(kept: KeptCH) -> None:
    await _seed_run(kept)
    done = await _retract(kept, run_id="r1", ts_from=STARTED, actors=None)
    assert (done.used, done.evidence, done.harm, done.events_written) == (2, 2, 1, 5)
    assert await _totals(kept) == {M1: (1, 1, 0, 4), M2: (0, 0, 0, 0)}


async def test_a_read_that_leaves_out_a_label_never_puts_its_credit_back(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A label is credited to run r9 before r9 has a ledger row; an admin retracts it from
    the epoch (NOW); then r9 begins. A read from a day before that start sees only the
    compensation: its group is dropped rather than netted to -1, and the run's read from
    the epoch finds the label at zero. Neither writes, and the credit stays retracted."""
    await _labels(kept, (M1, "used", 1, "r9", ALICE, "2026-01-30 12:00:00"))
    first = await _retract(kept, run_id="r9", ts_from=datetime(1970, 1, 1), actors=None)
    assert (first.used, first.events_written) == (1, 1)
    monkeypatch.setattr(run_feedback, "naive_utc_now", lambda: datetime(2026, 2, 2, 1, 0, 0))
    for ts_from in (datetime(2026, 2, 1, 0, 0, 0), datetime(1970, 1, 1)):
        again = await _retract(kept, run_id="r9", ts_from=ts_from, actors=None)
        assert (again.used, again.events_written, again.more) == (0, 0, False)
    assert await _totals(kept) == {M1: (0, 0, 0, 0)}


async def test_a_dry_run_reports_and_writes_nothing(kept: KeptCH) -> None:
    await _seed_run(kept)
    done = await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE], dry_run=True)
    assert (done.used, done.evidence, done.events_written) == (2, 2, 0)
    assert await _totals(kept) == {M1: (2, 2, 1, 4), M2: (3, 3, 0, 0)}


async def test_a_window_holds_a_credit_and_its_cancellation_together(kept: KeptCH) -> None:
    """A window covering r1's credit, after r1 was retracted, finds r1 already at zero:
    the compensations were written later, but carry r1's credit time. It cancels the
    rest of alice's labels credited in it, in any run or none, and nobody else's."""
    await _seed_run(kept)
    await _labels(kept, (M2, "used", 1, "", ALICE, "2026-01-08 10:00:00"))
    await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    since, until = datetime(2026, 1, 5), datetime(2026, 1, 8)
    done = await _retract(kept, since=since, until=until, ts_from=since, actors=[ALICE])
    # r2's label (Jan 7) only; the Jan 8 label is past `until`, bob's is bob's.
    assert (done.used, done.evidence, done.events_written) == (1, 0, 1)
    assert await _totals(kept) == {M1: (0, 1, 1, 4), M2: (1, 0, 0, 0)}


async def test_a_window_reaches_the_callers_own_labels_on_a_run_named_erased(
    kept: KeptCH,
) -> None:
    """A client may name a run `<erased>`, the run a user erasure writes on the labels it
    scrubs. The window form matches by principal, so it cancels the caller's own label on
    that run and leaves a scrubbed label alone: its principal is `<erased>` too."""
    from server.erasure.domain.scopes import ERASED

    await _labels(
        kept,
        (M1, "used", 1, ERASED, ALICE, "2026-01-05 10:00:00"),
        (M2, "used", 1, ERASED, ERASED, "2026-01-05 10:00:00"),
    )
    since, until = datetime(2026, 1, 5), datetime(2026, 1, 6)
    done = await _retract(kept, since=since, until=until, ts_from=since, actors=[ALICE])
    assert (done.used, done.events_written) == (1, 1)
    assert await _totals(kept) == {M1: (0, 0, 0, 0), M2: (1, 0, 0, 0)}


async def test_a_run_has_labels_while_any_names_it_netted_or_not(kept: KeptCH) -> None:
    await _seed_run(kept)
    assert await usage_credit.run_has_labels("o", "n", "r1", ch=kept)
    assert not await usage_credit.run_has_labels("o", "n", "r9", ch=kept)
    assert not await usage_credit.run_has_labels("o", "n2", "r1", ch=kept)
    await _retract(kept, run_id="r2", ts_from=STARTED, actors=[ALICE])
    assert await usage_credit.run_has_labels("o", "n", "r2", ch=kept)


async def test_a_window_nets_a_compensation_a_clock_behind_wrote(kept: KeptCH) -> None:
    """A replica whose clock runs behind writes a compensation whose `ts` is before its
    label's credit time. The window reads `ts` from a day before `since`, so it nets that
    compensation and cancels nothing again; read from `since` alone, it would."""
    from server.tasks.app.run import RETRACT_CLOCK_SLACK

    since, until = datetime(2026, 1, 5), datetime(2026, 1, 8)
    await _labels(kept, (M2, "used", 1, "", ALICE, "2026-01-05 00:10:00"))
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        "event_count, run_id, actor, agent, consumer, ts, credited_at) VALUES "
        f"('{M2}', 'o', 'n', 'used', -1, '', '{ALICE}', 'bot', 'pr-review', "
        "'2026-01-04 23:50:00', '2026-01-05 00:10:00')"
    )
    window = {"since": since, "until": until, "actors": [ALICE]}
    missed = await _retract(kept, ts_from=since, dry_run=True, **window)
    assert missed.used == 1
    done = await _retract(kept, ts_from=since - RETRACT_CLOCK_SLACK, **window)
    assert (done.used, done.events_written) == (0, 0)
    assert (await _totals(kept))[M2] == (0, 0, 0, 0)


async def test_more_says_credit_is_left_and_the_next_call_continues(kept: KeptCH) -> None:
    await _seed_run(kept)
    first = await run_feedback.retract_credit(
        "o", "n", run_id="r1", ts_from=STARTED, actors=[ALICE], dry_run=False, limit=3, ch=kept
    )
    assert (first.events_written, first.more) == (3, True)
    rest = await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    assert (rest.events_written, rest.more) == (1, False)
    assert await _totals(kept) == {M1: (1, 1, 1, 4), M2: (0, 0, 0, 0)}


async def test_an_admin_and_a_writer_retracting_one_run_at_once_cancel_each_label_once(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each read yields before its insert, where the other call would read the same nets;
    the namespace's claim holds the second until the first's compensations landed."""
    await _seed_run(kept)
    read = kept.query_all

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        rows = await read(sql, params, **kw)
        await asyncio.sleep(0)
        return rows

    monkeypatch.setattr(kept, "query_all", query_all)
    # clickhouse-local answers synchronously, so on a loaded runner the first call can
    # hold the claim past the 10 s the second waits for it, though never past its work
    # share of the TTL, where `holding` cuts it: the second waits that long.
    held_at_most = lease_writes.lease_ttl_s(rmt_carry.send_bound_s()) * leases._WORK_SHARE
    take = leases.take
    monkeypatch.setattr(
        leases, "take", lambda name, **kw: take(name, **{**kw, "wait_s": held_at_most})
    )
    admin, writer = await asyncio.gather(
        _retract(kept, run_id="r1", ts_from=STARTED),
        _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE]),
    )
    assert await _totals(kept) == {M1: (1, 1, 0, 4), M2: (0, 0, 0, 0)}
    assert admin.events_written + writer.events_written == 5


async def test_a_double_cancel_is_repaired_by_the_next_retraction(kept: KeptCH) -> None:
    """A label cancelled twice (a claim cut off after its insert was sent) nets below
    zero; the next retraction puts it back to exactly zero."""
    await _seed_run(kept)
    cancel = (
        f"('{M2}', 'o', 'n', 'used', -3, 'r1', '{ALICE}', 'bot', 'pr-review', "
        "'{ts}', '2026-01-05 10:00:00')"
    )
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        "event_count, run_id, actor, agent, consumer, ts, credited_at) VALUES "
        + ", ".join(cancel.format(ts=ts) for ts in ("2026-01-20 00:00:00", "2026-01-20 00:00:01"))
    )
    assert (await _totals(kept))[M2] == (-3, 3, 0, 0)
    done = await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    # M1's used and both evidence labels are retracted; M2's used is put back, not retracted.
    assert (done.used, done.evidence, done.events_written) == (1, 2, 4)
    assert (await _totals(kept))[M2] == (0, 0, 0, 0)


async def test_the_fold_counts_a_memory_with_compensations_as_reinforcing(kept: KeptCH) -> None:
    """M2's every total is zero after the retraction; its compensations make the fold
    write its base back instead of leaving the boost it last folded."""
    await _memories(kept)
    await _seed_run(kept)
    await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    keys = [("o", "n", M2)]
    idents = await kept.query_all(
        usage_fold.IDENTITY_STATEMENT, params=usage_fold._scope_params(keys)
    )
    assert [(r["memory_key"], int(r["retractions"])) for r in idents] == [("k2", 2)]
    totals = [
        {
            "org": "o",
            "namespace": "n",
            "mid": M2,
            "recall_total": 0,
            "evidence_total": 0,
            "used_total": 0,
            "harm_total": 0,
            "last_recalled": None,
            "bumped": NOW,
        }
    ]
    by_id = {("o", "n", M2): idents}
    (target,) = usage_fold._targets(totals, by_id)
    # No credit of M2 still counts and it was never recalled: its clock is its own write.
    assert target.reinforcement == 1 and target.last_activity.replace(tzinfo=None) == WRITTEN
    idents[0]["retractions"] = 0
    (untouched,) = usage_fold._targets(totals, by_id)
    assert untouched.reinforcement is None


async def _fold_totals(kept: KeptCH, mid: str) -> dict[str, Any]:
    """The fold's totals row of one memory, as its pass reads it."""
    (row,) = await kept.query_all(
        "SELECT org, namespace, toString(memory_id) AS mid, "
        "sum(recall_count) AS recall_total, sum(evidence_count) AS evidence_total, "
        "sum(used_count) AS used_total, sum(harm_count) AS harm_total, "
        "max(last_recalled_at) AS last_recalled, max(bumped_at) AS bumped "
        f"FROM loom.memory_usage_totals WHERE memory_id = '{mid}' "
        "GROUP BY org, namespace, memory_id"
    )
    return row


async def _target(kept: KeptCH, mid: str) -> usage_fold._Target:
    keys = [("o", "n", mid)]
    idents = await kept.query_all(
        usage_fold.IDENTITY_STATEMENT, params=usage_fold._scope_params(keys)
    )
    (target,) = usage_fold._targets([await _fold_totals(kept, mid)], {keys[0]: idents})
    return target


async def test_a_retraction_never_moves_the_decay_clock(kept: KeptCH) -> None:
    """M1 keeps r2's credit after r1 is retracted: its boost is refolded lower, and its
    last activity stays r2's label, not the compensation written at NOW."""
    await _memories(kept)
    await _seed_run(kept)
    before = await _target(kept, M1)
    retracted_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    # The compensation's arrival moves the totals past the fold's watermark.
    assert (await _fold_totals(kept, M1))["bumped"] >= retracted_at
    after = await _target(kept, M1)
    assert before.last_activity == after.last_activity
    assert after.last_activity.replace(tzinfo=None) == datetime(2026, 1, 7, 10, 0, 0)
    assert after.reinforcement is not None and before.reinforcement is not None
    assert after.reinforcement < before.reinforcement


async def test_putting_back_a_double_cancel_never_moves_the_decay_clock(kept: KeptCH) -> None:
    """The row that puts back an over-cancel is positive and written at NOW, but carries
    the cancelled label's credit time: M1's last activity stays r2's label."""
    await _memories(kept)
    await _seed_run(kept)
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        "event_count, run_id, actor, agent, consumer, ts, credited_at) VALUES "
        + ", ".join(
            f"('{M1}', 'o', 'n', 'used', -1, 'r1', '{ALICE}', 'bot', 'pr-review', '{ts}', "
            "'2026-01-05 10:00:00')"
            for ts in ("2026-01-20 00:00:00", "2026-01-20 00:00:01")
        )
    )
    done = await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    # M2's used and both evidence labels are retracted; M1's used is put back.
    assert (done.used, done.evidence) == (1, 2)
    after = await _target(kept, M1)
    assert after.last_activity.replace(tzinfo=None) == datetime(2026, 1, 7, 10, 0, 0)


async def test_retracting_the_newest_credit_moves_the_clock_back_to_the_one_before(
    kept: KeptCH,
) -> None:
    """r2's label is M1's newest credit. Once it is retracted, M1's last activity is the
    newest credit left (bob's harm on r1), not the time of the label it cancelled."""
    await _memories(kept)
    await _seed_run(kept)
    before = await _target(kept, M1)
    assert before.last_activity.replace(tzinfo=None) == datetime(2026, 1, 7, 10, 0, 0)
    await _retract(kept, run_id="r2", ts_from=STARTED, actors=[ALICE])
    after = await _target(kept, M1)
    assert after.last_activity.replace(tzinfo=None) == datetime(2026, 1, 6, 10, 0, 0)
    assert after.reinforcement is not None and before.reinforcement is not None
    assert after.reinforcement < before.reinforcement


async def test_an_answers_citations_keep_their_newest_time_once_summed(kept: KeptCH) -> None:
    """The server's citations carry no run and no principal, so the identity read sums
    them once rather than per second: their count is whole and, once r2's newer label is
    retracted, M1's last activity is the newest of them."""
    await _memories(kept)
    await _seed_run(kept)
    await _labels(
        kept,
        (M1, "used_cited", 1, "", "", "2026-01-06 12:00:00"),
        (M1, "used_cited", 2, "", "", "2026-01-06 18:00:00"),
        (M1, "used_cited", 1, "", "", "2026-01-06 15:00:00"),
    )
    await _retract(kept, run_id="r2", ts_from=STARTED, actors=[ALICE])
    (ident,) = await kept.query_all(
        usage_fold.IDENTITY_STATEMENT, params=usage_fold._scope_params([("o", "n", M1)])
    )
    assert (int(ident["used_cited_total"]), int(ident["retractions"])) == (4, 1)
    after = await _target(kept, M1)
    assert after.last_activity.replace(tzinfo=None) == datetime(2026, 1, 6, 18, 0, 0)


async def test_a_later_recall_stays_a_retracted_memorys_last_activity(kept: KeptCH) -> None:
    """The identity read leaves recalls out; their time comes from the totals'
    `last_recalled`, so a retraction never moves the clock back past a later recall."""
    await _memories(kept)
    await _seed_run(kept)
    await _labels(kept, (M1, "recall", 1, "", "", "2026-01-10 08:00:00"))
    await _retract(kept, run_id="r1", ts_from=STARTED, actors=[ALICE])
    after = await _target(kept, M1)
    assert after.last_activity.replace(tzinfo=None) == datetime(2026, 1, 10, 8, 0, 0)


async def test_a_namespace_erasure_deletes_its_usage_events(kept: KeptCH) -> None:
    await _seed_run(kept)
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count, run_id, actor) VALUES ('{M1}', 'o', 'n2', 'used', 1, 'r3', '{BOB}')"
    )
    n = await steps_ledgers.delete_usage_events_by_namespace("o", "n", ch=kept)
    assert n == 8
    rows = await kept.query_all("SELECT namespace, run_id FROM loom.memory_usage_events")
    assert [(r["namespace"], r["run_id"]) for r in rows] == [("n2", "r3")]


async def test_a_scrubbed_label_and_its_compensation_still_net_in_the_fold(
    kept: KeptCH,
) -> None:
    """A user erasure rewrites a retracted label and its compensation alike, so they
    keep one set of keys: the fold still nets them, and the memory's clock stays at the
    credit that counts, not the cancelled label's."""
    await _memories(kept)
    await _labels(
        kept,
        (M1, "used", 1, "r8", "process:sa-bot", "2026-01-04 10:00:00"),
        (M1, "used", 1, "r7", "human:user:u42", "2026-01-05 10:00:00"),
    )
    await _retract(kept, run_id="r7", ts_from=STARTED, actors=["human:user:u42"])
    before = await _target(kept, M1)
    assert await steps_ledgers.scrub_usage_labels_by_user("o", ["u42"], ["n"], ch=kept) == 2
    after = await _target(kept, M1)
    assert after.last_activity == before.last_activity
    assert after.last_activity.replace(tzinfo=None) == datetime(2026, 1, 4, 10, 0, 0)
    (ident,) = await kept.query_all(
        usage_fold.IDENTITY_STATEMENT, params=usage_fold._scope_params([("o", "n", M1)])
    )
    assert int(ident["retractions"]) == 1


@pytest.mark.parametrize(
    "rewritten", ["event_count > 0", "event_count < 0"], ids=["label", "compensation"]
)
async def test_a_half_scrubbed_label_and_its_compensation_still_net_in_the_fold(
    kept: KeptCH, rewritten: str
) -> None:
    """The scrub rewrites one part at a time, so a fold pass can read the retracted label
    rewritten and its compensation not yet, or the other way round. They still net on
    their kind and credit time, and the memory's clock stays at the credit that counts
    (with the run and principal in the match, the label summed on its own and the clock
    took its time)."""
    await _memories(kept)
    await _labels(
        kept,
        (M1, "used", 1, "r8", "process:sa-bot", "2026-01-04 10:00:00"),
        (M1, "used", 1, "r7", "human:user:u42", "2026-01-05 10:00:00"),
    )
    await _retract(kept, run_id="r7", ts_from=STARTED, actors=["human:user:u42"])
    await kept.execute(
        f"ALTER TABLE loom.memory_usage_events {steps_ledgers.USAGE_LABEL_SCRUB} "
        f"WHERE actor = 'human:user:u42' AND {rewritten} SETTINGS mutations_sync = 2"
    )
    rows = await kept.query_all(
        "SELECT event_count, actor FROM loom.memory_usage_events WHERE run_id != 'r8' "
        "ORDER BY event_count"
    )
    assert len({r["actor"] for r in rows}) == 2  # half scrubbed
    after = await _target(kept, M1)
    assert after.last_activity.replace(tzinfo=None) == datetime(2026, 1, 4, 10, 0, 0)
    (ident,) = await kept.query_all(
        usage_fold.IDENTITY_STATEMENT, params=usage_fold._scope_params([("o", "n", M1)])
    )
    assert int(ident["retractions"]) == 1
    assert ident["last_credited"] == datetime(2026, 1, 4, 10, 0, 0)


async def test_a_user_erasure_scrubs_the_labels_the_user_posted(kept: KeptCH) -> None:
    """An end user's labels (`human:user:<id>`) and a person's under another spelling
    lose their principal and run id and keep their counts; nobody else's change."""
    await _labels(
        kept,
        (M1, "used", 2, "r7", "human:user:u42", "2026-01-05 10:00:00"),
        (M1, "harm", 1, "", "human:alice@example.com", "2026-01-05 10:00:00"),
        (M2, "used", 1, "r8", "process:sa-bot", "2026-01-05 10:00:00"),
        (M2, "evidence", 1, "", "", "2026-01-05 10:00:00"),
    )
    spellings = ["u42", "alice@example.com"]
    residue = f"SELECT count() AS n FROM loom.memory_usage_events WHERE org = 'o' AND {LABEL_ACTOR}"
    assert (await kept.query_all(residue, params={"label_actors": label_actors(spellings)}))[0][
        "n"
    ] == 2
    totals = await _totals(kept)
    n = await steps_ledgers.scrub_usage_labels_by_user("o", spellings, ["n"], ch=kept)
    assert n == 2
    assert (await kept.query_all(residue, params={"label_actors": label_actors(spellings)}))[0][
        "n"
    ] == 0
    rows = await kept.query_all(
        "SELECT event_type, event_count, run_id, actor FROM loom.memory_usage_events "
        "ORDER BY event_type, actor"
    )
    assert [(r["event_type"], r["event_count"], r["run_id"], r["actor"]) for r in rows] == [
        ("evidence", 1, "", ""),
        ("harm", 1, "", "<erased>"),
        ("used", 2, "<erased>", "<erased>"),
        ("used", 1, "r8", "process:sa-bot"),
    ]
    assert await _totals(kept) == totals


async def test_a_user_erasure_reaches_a_label_a_trusted_caller_posted_for_the_user(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trusted caller acting for a person (`X-Loom-On-Behalf-Of`) keeps the bearer's
    kind, so its label carries `process:<the person's spelling>`. The census counts it
    under the user, the namespace read finds it, the scrub reaches it, and the census then
    counts none; a service account's own label stays."""
    from server.erasure.store import census

    usage = next(s for s in census._CENSUS if s.table == "loom.memory_usage_events")
    monkeypatch.setattr(census, "_CENSUS", (usage,))

    async def no_copies(*args: Any, **kwargs: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(census, "copy_residue", no_copies)
    await _labels(
        kept,
        (M1, "used", 1, "r7", "process:alice@example.com", "2026-01-05 10:00:00"),
        (M2, "used", 1, "r8", "process:sa:review-bot", "2026-01-05 10:00:00"),
    )
    spellings = ["alice@example.com"]

    async def residue() -> int:
        counts = await census.table_residue(
            "o", "user_id", "alice@example.com", ch=kept, spellings=spellings
        )
        return counts["loom.memory_usage_events"]

    assert await residue() == 1
    assert await steps_ledgers.usage_label_namespaces("o", spellings, ch=kept) == ["n"]
    assert await steps_ledgers.scrub_usage_labels_by_user("o", spellings, ["n"], ch=kept) == 1
    assert await residue() == 0
    rows = await kept.query_all(
        "SELECT run_id, actor FROM loom.memory_usage_events ORDER BY memory_id"
    )
    assert [(r["run_id"], r["actor"]) for r in rows] == [
        ("<erased>", "<erased>"),
        ("r8", "process:sa:review-bot"),
    ]


async def test_the_user_steps_label_read_is_served_by_the_actor_index(kept: KeptCH) -> None:
    """The user step's reads match a label's principal exactly, so `actor_bloom_idx`
    skips the granules that hold none of the user's labels."""
    await _labels(kept, (M1, "used", 1, "r7", "human:user:u42", "2026-01-05 10:00:00"))
    plan = await kept.query_all(
        "EXPLAIN indexes = 1 SELECT count() FROM loom.memory_usage_events "
        f"WHERE org = 'o' AND {LABEL_ACTOR}",
        params={"label_actors": label_actors(["u42"])},
    )
    assert "Name: actor_bloom_idx" in "\n".join(r["explain"] for r in plan)


@pytest.mark.parametrize("scope", ["namespace", "user"])
async def test_an_erasure_step_waits_for_a_retraction_and_takes_its_compensation(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """A retraction holds the namespace's claim from its read until its compensation has
    landed. The erasure step takes that claim first, so it runs only then, and deletes
    (a namespace) or scrubs (a user) the compensation with the label it cancels."""
    from server.erasure.app import saga_steps
    from server.erasure.store import mutations

    monkeypatch.setattr(mutations, "_default_client", lambda: kept)
    monkeypatch.setattr(steps_ledgers, "_default_client", lambda: kept)

    async def spellings(org: str, user_id: str) -> list[str]:
        return ["u42"]

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    claimed: list[str] = []
    take = leases.take

    async def recorded(name: str, **kw: Any) -> leases.Lease | None:
        claimed.append(name)
        return await take(name, **kw)

    monkeypatch.setattr(leases, "take", recorded)
    await _labels(kept, (M1, "used", 1, "r7", "human:user:u42", "2026-01-05 10:00:00"))
    sending, answer = asyncio.Event(), asyncio.Event()
    insert = kept.insert

    async def held_insert(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        sending.set()
        await answer.wait()
        await insert(table, rows, **kw)

    monkeypatch.setattr(kept, "insert", held_insert)
    retraction = asyncio.create_task(_retract(kept, run_id="r7", ts_from=STARTED))
    await sending.wait()
    step = asyncio.create_task(
        saga_steps._step_delete_usage_events_by_ns("o", "n")
        if scope == "namespace"
        else saga_steps._step_scrub_usage_labels_by_user("o", "U42")
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert claimed == ["run.retract_credit/o/n"] * 2 and not step.done()
    answer.set()
    assert (await retraction).events_written == 1
    await step
    left = await kept.query_all(
        "SELECT event_count, run_id, actor FROM loom.memory_usage_events ORDER BY event_count"
    )
    if scope == "namespace":
        assert left == []
    else:
        assert [(r["event_count"], r["run_id"], r["actor"]) for r in left] == [
            (-1, "<erased>", "<erased>"),
            (1, "<erased>", "<erased>"),
        ]


@pytest.mark.parametrize("scope", ["namespace", "user"])
async def test_an_erasure_step_that_finds_a_claim_held_fails_uncounted_and_frees_its_claims(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """Another erasure's step holds a namespace's claim for as long as its mutation runs.
    A step waits 30 s for each claim, in namespace order, then fails with ClaimBusyError
    naming another erasure's hold (an attempt the saga gives back) before it writes
    anything, and the claims it took first are released."""
    from server.erasure.app import saga_steps
    from server.erasure.store import mutations
    from server.memory.app.run_feedback import ClaimBusyError

    monkeypatch.setattr(mutations, "_default_client", lambda: kept)
    monkeypatch.setattr(steps_ledgers, "_default_client", lambda: kept)

    async def spellings(org: str, user_id: str) -> list[str]:
        return ["u42"]

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    await _labels(kept, (M1, "used", 1, "r7", "human:user:u42", "2026-01-05 10:00:00"))
    await kept.execute(
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count, run_id, actor, agent, ts) VALUES ('{M2}', 'o', 'n2', 'used', 1, "
        "'r9', 'human:user:u42', 'bot', '2026-01-06 10:00:00')"
    )
    take = leases.take
    # the other erasure's step's claim
    other = await take("run.retract_credit/o/n2", ttl_s=60, holder="erasure/e9/host-b:2:0b1c")
    assert other is not None
    waits: list[tuple[str, float]] = []

    async def recorded(name: str, **kw: Any) -> leases.Lease | None:
        waits.append((name, kw["wait_s"]))
        return await take(name, **{**kw, "wait_s": 0.1})  # the 30 s, cut short

    monkeypatch.setattr(leases, "take", recorded)
    with pytest.raises(ClaimBusyError) as busy:
        if scope == "namespace":
            await saga_steps._step_delete_usage_events_by_ns("o", ["n2", "n"])
        else:
            await saga_steps._step_scrub_usage_labels_by_user("o", "U42")
    assert busy.value.message == (
        "namespace n2: a credit retraction or another erasure holds its claim; recovery retries"
    )
    assert busy.value.code == "BACKEND_UNAVAILABLE"
    assert busy.value.by_erasure and not busy.value.same_saga
    assert waits == [("run.retract_credit/o/n", 30), ("run.retract_credit/o/n2", 30)]
    freed = await take("run.retract_credit/o/n", ttl_s=60)  # n's, taken first, released
    assert freed is not None
    await freed.release()
    await other.release()
    left = await kept.query_all(
        "SELECT namespace, event_count, run_id, actor FROM loom.memory_usage_events "
        "ORDER BY namespace"
    )
    assert [(r["namespace"], r["event_count"], r["run_id"], r["actor"]) for r in left] == [
        ("n", 1, "r7", "human:user:u42"),
        ("n2", 1, "r9", "human:user:u42"),
    ]


@pytest.mark.parametrize(
    ("holder", "by_erasure", "same_saga"),
    [("e1", True, True), ("e2", True, False), ("retraction", False, False)],
    ids=["same-erasure", "another-erasure", "retraction"],
)
async def test_a_step_judges_a_held_claim_by_the_holder_its_last_attempt_read(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch, holder: str, by_erasure: bool, same_saga: bool
) -> None:
    """A step's claim names its erasure in the holder (`erasure/<id>/<process>`); a
    retraction's names its process alone. A step of erasure e1 that finds the claim held
    judges it by the holder its last take attempt read, here one that lets go before the
    step gives up: another run of e1 (a recovery copy beside a first run still in its
    mutation) is `same_saga`, erasure e2's step `by_erasure` alone (an attempt the saga
    gives back), and a retraction neither (an attempt that counts)."""
    from server.erasure.app import saga_steps
    from server.erasure.store import mutations
    from server.memory.app.run_feedback import ClaimBusyError

    name = "run.retract_credit/o/n"
    process = leases.default_holder()
    who = process if holder == "retraction" else f"erasure/{holder}/{process}"
    first = await leases.take(name, ttl_s=60, holder=who)
    assert first is not None
    take, attempt = leases.take, leases.Lease.attempt
    holders: list[str] = []

    async def once(name: str, **kw: Any) -> leases.Lease | None:
        holders.append(kw["holder"])
        return await take(name, **{**kw, "wait_s": 0})  # one attempt, then the step gives up

    async def then_let_go(self: leases.Lease) -> bool:
        won = await attempt(self)
        if not won:
            await first.release()  # the holder lets go after the step's last attempt
        return won

    monkeypatch.setattr(leases, "take", once)
    monkeypatch.setattr(leases.Lease, "attempt", then_let_go)
    with mutations.saga_scope("e1"), pytest.raises(ClaimBusyError) as busy:
        await saga_steps._step_delete_usage_events_by_ns("o", "n")
    assert leases._client(None).holder(name) is None  # free when the step decided
    (mine,) = holders
    assert mine.startswith("erasure/e1/") and mine != who
    assert (busy.value.by_erasure, busy.value.same_saga) == (by_erasure, same_saga)


@pytest.mark.parametrize("earlier", [True, False], ids=["one-namespace", "none"])
async def test_a_label_posted_after_the_users_namespaces_were_read_waits_for_the_rerun(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch, earlier: bool
) -> None:
    """The user step scrubs only in the namespaces its read named and it claimed, and
    with none named it claims and scrubs nothing. A label posted in another namespace
    after that read is left alone; the census, which counts the user's labels across the
    org, re-opens the step, and the rerun claims that namespace and scrubs it."""
    from server.erasure.app import saga_steps
    from server.erasure.store import census, mutations

    monkeypatch.setattr(mutations, "_default_client", lambda: kept)
    monkeypatch.setattr(steps_ledgers, "_default_client", lambda: kept)

    async def spellings(org: str, user_id: str) -> list[str]:
        return ["u42"]

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    claimed: list[str] = []
    take = leases.take

    async def recorded(name: str, **kw: Any) -> leases.Lease | None:
        claimed.append(name)
        return await take(name, **kw)

    monkeypatch.setattr(leases, "take", recorded)
    if earlier:
        await _labels(kept, (M1, "used", 1, "r7", "human:user:u42", "2026-01-05 10:00:00"))
    read = steps_ledgers.usage_label_namespaces

    async def then_a_label_in_n2(org: str, spellings: Any, **kw: Any) -> list[str]:
        names = await read(org, spellings, **kw)
        await kept.execute(
            "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
            f"event_count, run_id, actor, agent, ts) VALUES ('{M2}', 'o', 'n2', 'used', 1, "
            "'r9', 'human:user:u42', 'bot', '2026-01-06 10:00:00')"
        )
        return names

    monkeypatch.setattr(steps_ledgers, "usage_label_namespaces", then_a_label_in_n2)
    assert await saga_steps._step_scrub_usage_labels_by_user("o", "U42") == int(earlier)
    assert claimed == ["run.retract_credit/o/n"] * earlier
    labels = "SELECT namespace, run_id, actor FROM loom.memory_usage_events ORDER BY namespace"
    assert [(r["namespace"], r["run_id"], r["actor"]) for r in await kept.query_all(labels)] == [
        *[("n", "<erased>", "<erased>")] * earlier,
        ("n2", "r9", "human:user:u42"),
    ]
    (left,) = await kept.query_all(
        f"SELECT count() AS n FROM loom.memory_usage_events WHERE org = 'o' AND {LABEL_ACTOR}",
        params={"label_actors": label_actors(["u42"])},
    )
    assert left["n"] == 1
    reopened = census.steps_to_reopen({"loom.memory_usage_events": left["n"]}, "user_id")
    assert "memory_usage_events.scrub" in reopened
    monkeypatch.setattr(steps_ledgers, "usage_label_namespaces", read)
    assert await saga_steps._step_scrub_usage_labels_by_user("o", "U42") == 1
    assert claimed[-1] == "run.retract_credit/o/n2"
    assert [(r["namespace"], r["run_id"], r["actor"]) for r in await kept.query_all(labels)] == [
        *[("n", "<erased>", "<erased>")] * earlier,
        ("n2", "<erased>", "<erased>"),
    ]


# Each kind of mutation, left pending: merges are stopped, and a mutation runs as a merge.
_SCRUB = f"ALTER TABLE loom.memory_usage_events {steps_ledgers.USAGE_LABEL_SCRUB} WHERE 1"


@pytest.mark.parametrize(
    ("statement", "running"),
    [
        (f"{_SCRUB} SETTINGS mutations_sync = 0", True),
        ("ALTER TABLE loom.memory_usage_events DELETE WHERE 1 SETTINGS mutations_sync = 0", True),
        (
            "DELETE FROM loom.memory_usage_events WHERE 1 SETTINGS lightweight_deletes_sync = 0",
            True,
        ),
        (
            "ALTER TABLE loom.memory_usage_events MATERIALIZE INDEX credited_at_minmax "
            "SETTINGS mutations_sync = 0",
            False,
        ),
        (None, False),
    ],
    ids=["update", "delete", "lightweight-delete", "materialize-index", "none"],
)
async def test_only_a_mutation_that_rewrites_or_removes_rows_holds_a_retraction(
    statement: str | None, running: bool
) -> None:
    """`system.mutations` spells an update `(UPDATE …)`, a delete `(DELETE …)` and a
    lightweight delete `(UPDATE _row_exists = 0 …)`: each can rewrite a label, so each
    holds a retraction while it runs. An index rebuild changes no label and does not."""
    setup = [
        ddl("memory_usage_events"),
        *migration("120_usage_label_provenance.sql"),
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count, run_id, actor) VALUES ('{M1}', 'o', 'n', 'used', 1, 'r7', 'human:user:u42')",
        "SYSTEM STOP MERGES loom.memory_usage_events",
        *([statement] if statement else []),
    ]
    assert await usage_credit.mutation_running(LocalCH(*setup)) is running


async def test_a_finished_mutation_holds_no_retraction() -> None:
    """A mutation that has run (`is_done`) is over, whatever its kind."""
    setup = [
        ddl("memory_usage_events"),
        *migration("120_usage_label_provenance.sql"),
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count, run_id, actor) VALUES ('{M1}', 'o', 'n', 'used', 1, 'r7', 'human:user:u42')",
        f"{_SCRUB} SETTINGS mutations_sync = 2",
    ]
    assert await usage_credit.mutation_running(LocalCH(*setup)) is False


async def test_an_erasure_step_keeps_the_claim_while_its_mutation_runs_long(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step's claim is renewed for as long as its mutation runs: past the share of
    the TTL that bounds a retraction's block, and past the TTL itself. A retraction
    started meanwhile waits, and sends its compensation only once the step has finished."""
    from server.erasure.app import saga_steps

    lease = leases.cluster_lease

    def short(name: str, *, ttl_s: float, **kw: Any) -> Any:
        # A 1 s TTL: a `holding` claim's block ends at 0.4 s, an unrenewed key at 1 s.
        return lease(name, ttl_s=1.0, **kw)

    monkeypatch.setattr(leases, "cluster_lease", short)
    await _labels(kept, (M1, "used", 1, "r7", "human:user:u42", "2026-01-05 10:00:00"))
    mutating, settled = asyncio.Event(), asyncio.Event()

    async def long_mutation(org: str, namespace: Any) -> int:
        mutating.set()
        await settled.wait()
        return 1

    monkeypatch.setattr(steps_ledgers, "delete_usage_events_by_namespace", long_mutation)
    sent_after_step: list[bool] = []
    insert = kept.insert

    async def recorded(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        sent_after_step.append(step.done())
        await insert(table, rows, **kw)

    monkeypatch.setattr(kept, "insert", recorded)
    # A first retraction loads the op registry (about a second, as a server does at boot):
    # a dry run does it here, so the load does not stall the step's renewals below.
    assert (await _retract(kept, run_id="r7", ts_from=STARTED, dry_run=True)).events_written == 0
    step = asyncio.create_task(saga_steps._step_delete_usage_events_by_ns("o", "n"))
    await mutating.wait()
    await asyncio.sleep(0.5)
    retraction = asyncio.create_task(_retract(kept, run_id="r7", ts_from=STARTED))
    await asyncio.sleep(1.5)
    assert (sent_after_step, retraction.done(), step.done()) == ([], False, False)
    settled.set()
    assert await step == 1
    assert (await retraction).events_written == 1
    assert sent_after_step == [True]


async def test_the_user_step_reads_its_namespaces_in_sequence(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scrub claims the namespaces this read names, so a replica behind the latest
    label must not answer it."""
    await _labels(kept, (M1, "used", 1, "r7", "human:user:u42", "2026-01-05 10:00:00"))
    read = kept.query_all
    sequential: list[bool] = []

    async def recorded(sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        sequential.append(sequential_reads_active())
        return await read(sql, params)

    monkeypatch.setattr(kept, "query_all", recorded)
    assert await steps_ledgers.usage_label_namespaces("o", ["u42"], ch=kept) == ["n"]
    assert sequential == [True]


async def test_a_dry_run_counts_the_first_page_and_says_more_is_left(kept: KeptCH) -> None:
    """A dry run reads the same first page a retraction would cancel and answers `more`;
    it cancels nothing, so a second one counts the same labels."""
    await _seed_run(kept)
    totals = await _totals(kept)

    async def preview() -> run_feedback.CreditRetraction:
        return await run_feedback.retract_credit(
            "o", "n", run_id="r1", ts_from=STARTED, actors=[ALICE], dry_run=True, limit=3, ch=kept
        )

    first = await preview()
    assert (first.events_written, first.more) == (0, True)
    assert await preview() == first
    assert await _totals(kept) == totals
