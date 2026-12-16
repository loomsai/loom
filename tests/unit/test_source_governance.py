"""The per-source legs of the governance worker over in-memory stores
(`tests/unit/source_governance_fake.py`): which sources a pass takes and in what order, a
due change applied once, documents past retention removed only while their heads and the
controls in force still say so, held documents deferred, candidate records settled, the
rows of removed sources emptied, and a source a sync turn holds left for the next pass.
These guard the paths that delete documents for good."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import Any

import pytest

from server.core.errors import OverloadedError
from server.knowledge.app import source_governance as gov
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.source_controls import (
    HOLDS_UNREADABLE,
    StateDelta,
    apply_state_delta,
    epoch_after,
)
from server.knowledge.domain.sources import KnowledgeSource, turn_lease_name
from server.knowledge.store import source_governance as gov_store
from server.workers import pass_context
from tests.unit.source_governance_fake import NOW, ORG, GovWorld, rewritten, sid

NS = "legal"


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> GovWorld:
    return GovWorld().install(monkeypatch)


def _pass(w: GovWorld, *, seconds: float = 300.0) -> tuple[gov.Tally, pass_context.PassContext]:
    """One pass of the per-source legs inside a supervised pass's context."""
    ctx = pass_context.begin(gov.WORKER)
    try:
        tally = asyncio.run(gov.run_once(stop_at=time.monotonic() + seconds))
    finally:
        pass_context.clear()
    return tally, ctx


def _ago(**kw: float) -> str:
    return (NOW - timedelta(**kw)).isoformat()


# ---- a due change ----


def test_a_due_change_is_applied_once_and_its_documents_removed_in_batches(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(src, "pc_1")  # due a minute ago: retention 30 days
    w.docs_of(src, 600, days_old=40)
    w.doc(src, "zoom://young", 10)
    tally, _ = _pass(w)
    assert w.controls_of(src).retention_days == 30
    assert w.change_state("pc_1") == "applied"
    assert [len(call["uris"]) for call in w.removals] == [500, 100]
    assert {(call["cause"], call["pass_id"]) for call in w.removals} == {
        ("retention", w.removals[0]["pass_id"])
    }
    assert w.live(src) == ["zoom://young"]
    assert (tally.removed, tally.sources, tally.behind) == (600, 1, False)
    row = w.detail(src)
    assert row["unsettled"] == ["pc_1"] and row["more"] is False and "pass_at" in row
    # The next pass settles the applied change's candidate records once, and applies
    # nothing again.
    w.candidates["pc_1"] = 7
    tally, _ = _pass(w)
    assert (w.cancelled, tally.candidates_cancelled) == (["pc_1"], 7)
    assert w.detail(src)["unsettled"] == []
    assert w.count("insert controls") == 1 and w.count("insert changes") == 1


def test_a_change_cancelled_after_the_namespace_read_is_not_applied(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(src, "pc_1")
    w.docs_of(src, 3, days_old=40)
    # The cancel lands after the namespace read; the apply re-reads under the lease.
    w.before["held set"] = lambda: w.change(src, "pc_1", state="cancelled")
    tally, _ = _pass(w)
    assert w.change_state("pc_1") == "cancelled" and w.controls == []
    assert w.removals == [] and tally.removed == 0


def test_a_due_drive_change_to_every_document_is_stored_as_all(w: GovWorld) -> None:
    src = w.source("drive", kind="gdrive")
    w.retention(src, 30)  # the kind's default: discussions
    w.change(src, "pc_1", next_={"retention_days": 30, "retention_scope": "all"})
    _pass(w)
    newest = w.newest(w.controls, "source_name")[(ORG, NS, "drive")]
    assert newest["retention_scope"] == "all" and w.controls_of(src).retention_scope == "all"


# ---- the controls in force ----


def test_controls_lengthened_before_the_visit_remove_nothing(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 5, days_old=40)
    # Written under the sources lease after the namespace read: the visit re-reads.
    w.before["held set"] = rewritten(w, src, 365)
    _pass(w)
    assert w.removals == [] and len(w.live(src)) == 5


def test_controls_written_between_two_batches_stop_the_leg_before_the_second(
    w: GovWorld,
) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 600, days_old=40)
    # After the first batch's version check, an admin lengthens the retention.
    w.before["privacy remove"] = lambda: w.before.update(
        {"controls version": rewritten(w, src, 365)}
    )
    tally, _ = _pass(w)
    assert [len(call["uris"]) for call in w.removals] == [500]
    assert tally.behind and w.detail(src)["more"] is True
    assert "retention_after" not in w.detail(src)  # the next visit reads the new controls


def test_a_source_with_no_retention_and_no_due_change_reads_its_controls_once(
    w: GovWorld,
) -> None:
    src = w.source("board-calls")
    w.row(src, pass_at=_ago(hours=7))  # counts six hours old: a recount
    w.docs_of(src, 3, days_old=40)
    tally, _ = _pass(w)
    assert tally.sources == 1 and w.count("read controls") == 1
    assert w.count("controls version") == 0 and w.removals == []


# ---- heads ----


def test_only_documents_their_heads_still_say_are_due_are_removed(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.doc(src, "zoom://a-moved", 2, page_days_old=40)  # the page read an older time
    for uri in ("zoom://b-untagged", "zoom://c-deleted", "zoom://d-due"):
        w.doc(src, uri, 40)

    def heads_change() -> None:
        w.docs["zoom://b-untagged"].tags = ()
        w.docs["zoom://c-deleted"].deleted = True

    w.before["head facts"] = heads_change
    _pass(w)
    assert w.removed() == ["zoom://d-due"]
    assert [call["uris"] for call in w.removals] == [["zoom://d-due"]]


def test_a_drive_head_now_out_of_scope_is_not_removed(w: GovWorld) -> None:
    src = w.source("drive", kind="gdrive")
    w.retention(src, 30)  # discussions: transcripts only
    w.doc(src, "drive://export", 40)
    w.doc(src, "drive://spec", 40)
    w.before["head facts"] = lambda: setattr(w.docs["drive://spec"], "item_type", "other_document")
    _pass(w)
    assert w.removed() == ["drive://export"]


def test_a_page_whose_heads_all_disagree_is_followed_by_the_next(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    for i in range(500):
        w.doc(src, f"zoom://a/{i:04}", 2, page_days_old=41)
    for i in range(100):
        w.doc(src, f"zoom://b/{i:04}", 40)
    _pass(w)
    assert w.removed() == [f"zoom://b/{i:04}" for i in range(100)]
    assert w.pages == [epoch_after(), (NOW - timedelta(days=41), "zoom://a/0499")]


# ---- legal holds ----


def test_a_held_document_is_deferred_once_and_not_paged_again(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    for uri in ("zoom://held", "zoom://x", "zoom://y"):
        w.doc(src, uri, 40)
    w.held[NS] = HeldSet({}, {"zoom://held": (7,)})
    tally, _ = _pass(w)
    assert (tally.removed, tally.deferred) == (2, 1) and w.deferred == {"zoom://held"}
    w.now += timedelta(minutes=15)  # a recheck
    tally, _ = _pass(w)
    assert tally.sources == 1 and w.count("privacy remove") == 1


def test_a_batch_with_held_documents_counts_each_once(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 500, days_old=40)
    held = sorted(w.docs)[:3]
    w.held[NS] = HeldSet({}, {u: (1,) for u in held})
    _pass(w)
    assert w.recorded == [
        {"kind": "recording", "cause": "retention", "removed": 497, "deferred": 3}
    ]


def test_unread_holds_block_the_source_and_remove_nothing(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 3, days_old=40)
    w.held[NS] = None
    key = (ORG, NS, "board-calls")
    w.sync[key] = {"cursor": "c1"}
    # A sync turn writes its state after the namespace read: the block is merged into
    # what is stored when it is written, never into an earlier copy.
    turn = {"cursor": "c2", "kept_out": {"retention": {"m1": "2026-11-01T00:00:00+00:00"}}}
    w.before["read sync state"] = lambda: w.sync.update({key: turn})
    tally, _ = _pass(w)
    assert w.removals == [] and tally.blocked == 1 and tally.removed == 0
    assert w.sync[key] == {**turn, "blocked": [HOLDS_UNREADABLE]}
    row = w.detail(src)
    assert row["blocked"] == [HOLDS_UNREADABLE] and row["pass_at"] == NOW.isoformat()
    # Still unread: the stored reason is not written again. Read again: cleared.
    writes = w.sync_writes
    _pass(w)
    assert w.sync_writes == writes
    w.held[NS] = HeldSet({}, {})
    tally, _ = _pass(w)
    assert w.sync[key]["blocked"] == [] and w.detail(src)["blocked"] == []
    assert tally.removed == 3


# ---- leases ----


def test_a_source_a_sync_turn_holds_is_left_for_the_next_pass(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.row(src, pass_at=_ago(minutes=1), more=True)
    w.docs_of(src, 3, days_old=40)
    w.busy.add(turn_lease_name(ORG, NS, "board-calls"))
    before = dict(w.detail(src))
    tally, _ = _pass(w)
    assert tally.behind and tally.sources == 0 and w.removals == []
    assert w.detail(src) == before
    w.busy.clear()
    tally, _ = _pass(w)
    assert tally.removed == 3 and not tally.behind


def test_a_held_source_with_nothing_due_does_not_make_the_pass_behind(w: GovWorld) -> None:
    w.source("board-calls")  # no row yet: work, but nothing it could remove
    w.busy.add(turn_lease_name(ORG, NS, "board-calls"))
    tally, _ = _pass(w)
    assert not tally.behind and tally.sources == 0


def test_a_busy_sources_lease_leaves_the_source_first_for_the_next_pass(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 3, days_old=40)
    real = source_ops.sources_lease

    def busy(org: str, ns: str, **_: Any) -> Any:
        raise OverloadedError("a change to the document sources of 'legal' is running; retry")

    monkeypatch.setattr(source_ops, "sources_lease", busy)
    tally, ctx = _pass(w)
    assert [f[0] for f in ctx.failures] == ["source governance"]
    assert w.removals == [] and w.detail(src) == {}
    monkeypatch.setattr(source_ops, "sources_lease", real)
    tally, _ = _pass(w)
    assert tally.removed == 3


# ---- settling ----


def test_settle_cancels_by_what_each_change_row_says(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(src, "pc_1", state="applied", changed_ago=timedelta(days=1))
    w.change(src, "pc_2", state="cancelled")
    w.change(src, "pc_3", due_in=timedelta(minutes=30))  # still pending
    w.change(
        src,
        "pc_4",
        state="applied",
        cause="store_check",
        next_={"follow_store": True, "check_id": "sc_1"},
    )
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_1", "pc_2", "pc_3", "pc_4", "pc_old"])
    w.candidates.update({"pc_1": 2, "pc_2": 3, "sc_1": 4})
    tally, _ = _pass(w)
    # A cancelled change, or one whose row is gone, settles by its own id; a Zoom store
    # check by its check id; a pending one waits.
    assert w.cancelled == ["pc_1", "pc_2", "sc_1", "pc_old"]
    assert tally.candidates_cancelled == 9
    assert w.detail(src)["unsettled"] == ["pc_3"]


def test_an_applied_change_waits_for_its_leg_until_it_is_old(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 2)
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 5, days_old=40)
    w.change(src, "pc_1", state="applied", changed_ago=timedelta(days=1))
    w.change(src, "pc_2", state="applied", changed_ago=timedelta(days=8, hours=12))
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_1", "pc_2"])
    tally, _ = _pass(w)
    assert tally.behind and w.cancelled == ["pc_2"]
    assert w.detail(src)["unsettled"] == ["pc_1"]


def test_ids_added_during_a_visit_and_other_writers_fields_survive_it(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(src, "pc_1", state="cancelled")
    w.row(src, unsettled=["pc_1"], swept_rules=["r_1"], rule_removed={"r_1": 3})
    key = (ORG, NS, "board-calls")

    def cancel_elsewhere() -> None:  # a set_retention cancel's _add_unsettled
        stored_id, detail = w.states[key]
        delta = StateDelta(add_unsettled=("pc_9",))
        w.states[key] = (stored_id, apply_state_delta(detail, stored_id, src.source_id, delta))

    w.before["counts"] = cancel_elsewhere
    _pass(w)
    row = w.detail(src)
    assert row["unsettled"] == ["pc_9"] and w.cancelled == ["pc_1"]
    assert row["swept_rules"] == ["r_1"] and row["rule_removed"] == {"r_1": 3}


# ---- removed sources ----


def test_the_rows_of_removed_sources_are_settled_and_emptied(w: GovWorld) -> None:
    for n, name in enumerate(("gone-a", "gone-b", "gone-c"), start=2):
        w.states[(ORG, NS, name)] = (sid(n), {"v": 1, "unsettled": [f"pc_{n}"]})
    w.states[(ORG, "erased", "gone-d")] = (sid(9), {"v": 1, "unsettled": ["pc_9"]})
    w.inactive.add((ORG, "erased"))
    tally, _ = _pass(w)
    assert w.cancelled == ["pc_2", "pc_3", "pc_4"]
    assert all(w.states[(ORG, NS, n)][1]["unsettled"] == [] for n in ("gone-a", "gone-b", "gone-c"))
    assert w.states[(ORG, "erased", "gone-d")][1]["unsettled"] == ["pc_9"]


def test_a_source_added_again_settles_the_old_ids_before_its_first_row(w: GovWorld) -> None:
    src = w.source("board-calls", n=2)
    w.states[(ORG, NS, "board-calls")] = (sid(1), {"v": 1, "unsettled": ["pc_old"], "more": True})
    _pass(w)
    assert w.cancelled == ["pc_old"]
    stored_id, row = w.states[(ORG, NS, "board-calls")]
    assert stored_id == src.source_id and row["unsettled"] == [] and row["more"] is False


# ---- picking ----


def _row(**kw: Any) -> gov_store.OrderRow:
    fields: dict[str, Any] = {
        "source_id": sid(1),
        "pass_at": NOW - timedelta(minutes=1),
        "unsettled": 0,
        "more": False,
        "blocked": 0,
    }
    return gov_store.OrderRow(**(fields | kw))


SRC = KnowledgeSource(org=ORG, namespace=NS, name="calls", kind="recording", source_id=sid(1))
KEY = (ORG, NS, "calls", sid(1))


@pytest.mark.parametrize(
    ("row", "deleting", "due", "why"),
    [
        (None, False, False, gov.WORK),
        (_row(source_id=sid(2)), False, False, gov.WORK),
        (_row(pass_at=None), False, False, gov.WORK),
        (_row(more=True), False, False, gov.WORK),
        (_row(blocked=1), False, False, gov.WORK),
        (_row(unsettled=1), False, False, gov.WORK),
        (_row(), False, True, gov.WORK),
        (_row(pass_at=NOW - timedelta(minutes=10)), True, False, ""),
        (_row(pass_at=NOW - timedelta(minutes=14)), True, False, gov.RECHECK),
        (_row(pass_at=NOW - timedelta(hours=5)), False, False, ""),
        (_row(pass_at=NOW - timedelta(hours=7)), False, False, gov.RECOUNT),
    ],
)
def test_why_a_source_is_governed(
    row: gov_store.OrderRow | None, deleting: bool, due: bool, why: str
) -> None:
    last = {} if row is None else {KEY[:3]: row}
    got = gov._why(SRC, last, {KEY} if deleting else set(), {KEY} if due else set(), NOW)
    assert got == why


def test_work_comes_before_rechecks_and_rechecks_before_recounts() -> None:
    def src(ns: str) -> KnowledgeSource:
        return KnowledgeSource(org=ORG, namespace=ns, name="s", kind="recording", source_id=sid(1))

    picked = [(src("c"), gov.RECOUNT), (src("b"), gov.RECHECK), (src("a"), gov.WORK)]
    last = {(ORG, ns, "s"): _row(pass_at=NOW - timedelta(hours=h)) for ns, h in [("a", 1)]}
    assert [ns for (_, ns), _ in gov._work_first(picked, last)] == ["a", "b", "c"]
    # Among work, a source never governed goes first, then the least recently governed.
    picked = [(src("y"), gov.WORK), (src("x"), gov.WORK), (src("z"), gov.WORK)]
    last = {
        (ORG, "x", "s"): _row(pass_at=NOW - timedelta(hours=1)),
        (ORG, "y", "s"): _row(pass_at=NOW - timedelta(hours=2)),
    }
    assert [ns for (_, ns), _ in gov._work_first(picked, last)] == ["z", "y", "x"]


def test_idle_namespaces_cost_no_statement(w: GovWorld) -> None:
    for i in range(200):
        idle = w.source(f"s{i}", ns=f"ns-{i:03}", n=i + 10)
        w.row(idle, pass_at=_ago(hours=1))
    calls = w.source("calls", ns="busy")
    w.retention(calls, 30)
    w.row(calls, pass_at=_ago(minutes=1), more=True)
    w.docs_of(calls, 3, days_old=40)
    tally, _ = _pass(w)
    assert [s for s, _ in w.sent[:5]] == [
        "sources",
        "pass order",
        "controls in force",
        "due changes",
        "inactive namespaces",
    ]
    reads = ("read controls", "read changes", "read states", "held set")
    assert {what for s, what in w.sent if s in reads} == {"busy"}
    assert w.turn_leases == [turn_lease_name(ORG, "busy", "calls")]
    assert tally.removed == 3 and tally.sources == 1


def test_a_recount_and_a_recheck_are_due_by_age(w: GovWorld) -> None:
    stale = w.source("stale", ns="a")
    w.row(stale, pass_at=_ago(hours=7))
    fresh = w.source("deleting", ns="b", n=2)
    w.retention(fresh, 30)
    w.row(fresh, pass_at=_ago(minutes=10))
    tally, _ = _pass(w)
    assert tally.sources == 1 and w.count("counts") == 1
    assert w.detail(stale)["pass_at"] == NOW.isoformat()
    w.now += timedelta(minutes=4)  # the deleting source's 14 minutes are up
    tally, _ = _pass(w)
    assert w.turn_leases[-1] == turn_lease_name(ORG, "b", "deleting")


def test_a_namespace_whose_reads_fail_is_noted_and_the_next_governed(w: GovWorld) -> None:
    first = w.source("calls", ns="a")
    w.retention(first, 30)
    second = w.source("calls", ns="b", n=2)
    w.retention(second, 30)
    w.docs_of(second, 2, days_old=40)

    def down() -> None:
        raise RuntimeError("the replica did not answer")

    w.before["read controls"] = down
    tally, ctx = _pass(w)
    assert [f[0] for f in ctx.failures] == ["source governance"]
    assert tally.removed == 2 and tally.sources == 1


class _Budget:
    """Room for `n` sources a pass, whatever the clock says."""

    def __init__(self, w: GovWorld, n: int) -> None:
        self.w, self.n, self.base = w, n, 0

    def __call__(self, started: float, stop_at: float) -> _Budget:
        self.base = len(self.w.turn_leases)
        return self

    def exhausted(self) -> bool:
        return len(self.w.turn_leases) - self.base >= self.n


def test_a_pass_out_of_budget_is_behind_and_the_next_starts_where_it_stopped(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["s1", "s2", "s3", "s4"]
    for n, name in enumerate(names, start=1):
        w.source(name, n=n)
    monkeypatch.setattr(gov, "PassBudget", _Budget(w, 2))
    tally, _ = _pass(w)
    assert tally.behind and [t.rsplit("/", 1)[1] for t in w.turn_leases] == ["s1", "s2"]
    tally, _ = _pass(w)
    assert [t.rsplit("/", 1)[1] for t in w.turn_leases] == names


def test_run_once_leaves_the_release_legs_cursor_alone(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any) -> Any:
        raise AssertionError("the per-source legs keep no pass cursor")

    monkeypatch.setattr(pass_context, "set_cursor", refuse)
    monkeypatch.setattr(pass_context, "resume_cursor", refuse)
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 2, days_old=40)
    ctx = pass_context.begin(gov.WORKER, resume_cursor="r" * 2000)
    try:
        tally = asyncio.run(gov.run_once(stop_at=time.monotonic() + 300))
    finally:
        pass_context.clear()
    assert tally.removed == 2 and ctx.failures == []


# ---- draining and the keyset ----


def test_a_backlog_drains_a_thousand_a_pass(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 2500, days_old=40)
    behind = []
    for _ in range(3):
        tally, _ = _pass(w)
        behind.append((tally.removed, tally.behind))
    assert behind == [(1000, True), (1000, True), (500, False)]
    assert w.live(src) == []


@pytest.fixture
def disagreeing(w: GovWorld) -> KnowledgeSource:
    """1,200 oldest addresses whose heads are inside retention, then 100 past it."""
    src = w.source("board-calls")
    w.retention(src, 30)
    for i in range(1200):
        w.doc(src, f"zoom://a/{i:04}", 2, page_days_old=41)
    for i in range(100):
        w.doc(src, f"zoom://b/{i:04}", 40)
    return src


def test_the_keyset_carries_a_visit_past_what_it_considered(
    w: GovWorld, disagreeing: KnowledgeSource
) -> None:
    tally, _ = _pass(w)
    version = w.newest(w.controls, "source_name")[(ORG, NS, "board-calls")]["version"]
    assert tally.removed == 0 and tally.behind
    assert w.detail(disagreeing)["retention_after"] == {
        "time": (NOW - timedelta(days=41)).isoformat(),
        "uri": "zoom://a/0999",
        "version": version,
    }
    w.pages.clear()
    tally, _ = _pass(w)
    assert w.pages[0] == (NOW - timedelta(days=41), "zoom://a/0999")
    assert tally.removed == 100 and not tally.behind
    assert "retention_after" not in w.detail(disagreeing)  # a short page ended the leg


def test_new_controls_start_the_keyset_again(w: GovWorld, disagreeing: KnowledgeSource) -> None:
    _pass(w)
    w.retention(disagreeing, 30)  # saved again: a new version
    w.pages.clear()
    _pass(w)
    assert w.pages[0] == epoch_after()


def test_a_failed_head_read_keeps_the_keyset(w: GovWorld, disagreeing: KnowledgeSource) -> None:
    _pass(w)
    kept = w.detail(disagreeing)["retention_after"]

    def down() -> None:
        raise RuntimeError("the heads did not answer")

    w.before["head facts"] = down
    _, ctx = _pass(w)
    assert ctx.failures and w.detail(disagreeing)["retention_after"] == kept
