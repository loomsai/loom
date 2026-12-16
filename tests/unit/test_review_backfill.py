"""The review leg of the decision_cascade worker (`decision_review.review_records_leg`):
it rewrites the attestation of every decision whose records moved since its cursor,
keeps a decision it could not repair pending under its own namespace, pages by keyset
across passes, and stores an upgrade record for each attestation no record explains."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from server.memory.app import decision_review as dr
from server.memory.app import verify as mv
from server.memory.domain.lineage import LineageEdge
from server.memory.store import MemoryRow
from tests.unit.test_decision_review import MID, SHA, T0, _decision, _World

OTHER = "33333333-3333-4333-8333-333333333333"


class _Clock:
    def __init__(self) -> None:
        self.mono = 0.0

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return T0.timestamp()


class _Leg:
    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.state: dict[str, Any] = {}
        self.saved: list[dict[str, Any]] = []
        self.heads: dict[tuple[str, str], MemoryRow] = {}
        self.head_reads: list[tuple[str, list[str]]] = []
        self.pages: list[tuple[Any, ...]] = []
        self.reviewed: list[tuple[str, str]] = []
        self.attested: dict[str, list[str]] = {}
        self.writes: list[dict[str, Any]] = []
        self.clock = _Clock()
        self.stop_after_pages = 0
        # The reject sweep's candidates and the pages it read; the edges of each key, and
        # the status and edge writes.
        self.rejected: list[tuple[str, str]] = []
        self.reject_pages: list[tuple[Any, int]] = []
        self.stop_after_reject_pages = 0
        self.edges: dict[Any, list[LineageEdge]] = {}
        self.edge_writes: list[tuple[str, list[str]]] = []
        self.status_writes: list[tuple[str, str]] = []
        self.status_error: Exception | None = None
        leg = self

        async def leg_state(org: str, **kw: Any) -> dict[str, Any]:
            return dict(leg.state)

        async def save_leg_state(org: str, detail: Any, **kw: Any) -> None:
            leg.state = dict(detail)
            leg.saved.append(dict(detail))

        async def reviewed_since(org: str, since: Any, *, after: Any, limit: int, **kw: Any) -> Any:
            leg.pages.append((since, after, limit))
            if leg.stop_after_pages and len(leg.pages) >= leg.stop_after_pages:
                leg.clock.mono = 1e9
            rest = [p for p in sorted(leg.reviewed) if after is None or p > tuple(after)]
            return rest[:limit]

        async def heads_by_ids(org: str, ns: str, ids: Any, **kw: Any) -> Any:
            leg.head_reads.append((ns, sorted(ids)))
            return {i: leg.heads[(ns, i)] for i in ids if (ns, i) in leg.heads}

        async def namespaces(org: str, **kw: Any) -> list[str]:
            return sorted(leg.attested)

        async def attested_without_records(org: str, ns: str, *, limit: int, **kw: Any) -> Any:
            have = {r.memory_id for r in world.records}
            return [{"mid": m} for m in leg.attested.get(ns, []) if m not in have][:limit]

        async def write(row: MemoryRow, *, actor: str, verified_at: Any, sha: str) -> int:
            leg.writes.append(
                {"id": str(row.memory_id), "actor": actor, "verified_at": verified_at}
            )
            return int(row.version) + 1

        async def decisions_with_rejects(org: str, *, after: Any, limit: int, **kw: Any) -> Any:
            leg.reject_pages.append((after, limit))
            if leg.stop_after_reject_pages and len(leg.reject_pages) >= leg.stop_after_reject_pages:
                leg.clock.mono = 1e9
            rest = [p for p in sorted(leg.rejected) if after is None or p > tuple(after)]
            return rest[:limit]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            return {k: list(leg.edges[k]) for k in keys if k in leg.edges}

        async def set_edge_state(edges: Any, *, state: str, **kw: Any) -> int:
            leg.edge_writes.append((state, [e.source_uri for e in edges]))
            moved = {e.source_uri for e in edges}
            for k, es in leg.edges.items():
                leg.edges[k] = [
                    replace(e, state=state, cause="") if e.source_uri in moved else e for e in es
                ]
            return len(edges)

        def _status(ns: str, mid: str, status: str, reason: str) -> None:
            if leg.status_error is not None:
                raise leg.status_error
            leg.status_writes.append((mid, status))
            head = leg.heads[(ns, mid)]
            leg.heads[(ns, mid)] = head.model_copy(
                update={
                    "status": status,
                    "rejection_reason": reason,
                    "version": int(head.version) + 1,
                    "updated_at": leg.written_at,
                }
            )

        async def reject_by_identity(org, ns, agent, user_id, key, reason, *, skip=None, **kw):
            for (n, mid), head in list(leg.heads.items()):
                if n == ns and head.memory_key == key and not (skip and skip(head)):
                    _status(ns, mid, "rejected", reason)
                    return [head]
            return []

        async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
            if leg.heads[(ns, mid)].status != "rejected":
                return False
            _status(ns, mid, "active", "")
            return True

        monkeypatch.setattr(dr.store, "decisions_with_rejects", decisions_with_rejects)
        monkeypatch.setattr(dr.decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(dr.decision_sources, "set_edge_state", set_edge_state)
        monkeypatch.setattr(dr, "reject_by_identity", reject_by_identity)
        monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
        monkeypatch.setattr(dr.store, "leg_state", leg_state)
        monkeypatch.setattr(dr.store, "save_leg_state", save_leg_state)
        monkeypatch.setattr(dr.store, "reviewed_since", reviewed_since)
        monkeypatch.setattr(dr.store, "namespaces_with_attested_decisions", namespaces)
        monkeypatch.setattr(dr.store, "attested_without_records", attested_without_records)
        monkeypatch.setattr(dr, "heads_by_ids", heads_by_ids)
        monkeypatch.setattr(dr, "time", self.clock)
        monkeypatch.setattr(dr, "_now", lambda: T0)
        monkeypatch.setattr(dr.org_registry, "takes_work", lambda org, refused: org not in refused)
        monkeypatch.setattr(mv, "write_attestation", write)

    # When the fake status writes land: after every record the tests seed.
    written_at = T0 + timedelta(hours=2)

    async def run(self, org: str = "o", refused: tuple[str, ...] = ()) -> dr.LegCounts:
        return await dr.review_records_leg(org, refused, stop_at=100.0)


@pytest.fixture
def leg(monkeypatch: pytest.MonkeyPatch) -> _Leg:
    world = _World(monkeypatch)
    return _Leg(world, monkeypatch)


def _mid(n: int) -> str:
    return f"{n:08d}-0000-4000-8000-000000000000"


async def test_a_decision_whose_columns_disagree_is_rewritten(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision()
    leg.reviewed = [("ns", MID)]
    counts = await leg.run()
    assert counts.reconciled == 1
    assert leg.writes == [
        {
            "id": MID,
            "actor": "human:alice",
            "verified_at": (T0 + timedelta(seconds=1)).replace(tzinfo=None),
        }
    ]
    names = [(n, kw["actor"]) for n, kw in leg.world.audits]
    assert names == [
        ("decision.review.projection", dr.RECONCILE_ACTOR),
        ("decision.review.reconcile", dr.RECONCILE_ACTOR),
    ]
    assert (
        leg.state["reconciled_through"]
        == (T0 - timedelta(seconds=dr.RECONCILE_MARGIN_S)).isoformat()
    )


async def test_an_agreeing_decision_takes_no_lease(leg: _Leg) -> None:
    alice = leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at
    )
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 0
    assert leg.world.leases == [] and leg.writes == []


async def test_a_busy_decision_stays_pending_under_its_namespace(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("B", MID)] = _decision(namespace="B")
    leg.reviewed = [("B", MID)]
    leg.world.busy = True
    await leg.run()
    assert leg.state["pending"] == [["B", MID]] and leg.writes == []
    leg.world.busy = False
    leg.reviewed = []
    leg.head_reads.clear()
    leg.world.reads.clear()
    assert (await leg.run()).reconciled == 1
    assert leg.head_reads[0] == ("B", [MID]) and leg.world.reads[0] == [("B", MID)]
    assert leg.state["pending"] == []


async def test_a_row_another_write_fixed_or_removed_is_neither_audited_nor_counted(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read outside the lease disagrees; the read under it finds the attestation a
    concurrent verify wrote, then no head at all: nothing is written, audited or kept."""
    alice = leg.world.add("confirm", "human:alice", 1)
    fixed = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    leg.reviewed = [("ns", MID)]
    reads: list[dict[str, MemoryRow]] = []

    async def heads_by_ids(org: str, ns: str, ids: Any, **kw: Any) -> Any:
        return reads.pop(0)

    monkeypatch.setattr(dr, "heads_by_ids", heads_by_ids)
    for under_lease in ({MID: fixed}, {}):
        reads[:] = [{MID: _decision()}, under_lease]
        leg.state.pop("reconciled_through", None)
        assert (await leg.run()).reconciled == 0
        assert reads == [] and leg.writes == [] and leg.world.audits == []
        assert leg.state["pending"] == []


async def test_a_pair_that_fails_again_is_pending_once(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("B", MID)] = _decision(namespace="B")
    leg.state = {"converges": list(dr.CONVERGES), "pending": [["B", MID]]}
    leg.reviewed = [("B", MID)]
    leg.world.busy = True
    await leg.run()
    assert leg.state["pending"] == [["B", MID]]


async def test_an_idle_pass_stores_no_state(leg: _Leg) -> None:
    through = (T0 - timedelta(hours=1)).isoformat()
    leg.state = {
        "converges": list(dr.CONVERGES),
        "pending": [],
        "reconciled_through": through,
        "backfill_completed_at": T0.isoformat(),
        "rejects_completed_at": T0.isoformat(),
    }
    await leg.run()
    assert leg.saved == [] and len(leg.pages) == 1 and leg.reject_pages == []
    # A record since moves the cursor.
    alice = leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at
    )
    leg.reviewed = [("ns", MID)]
    await leg.run()
    assert len(leg.saved) == 1 and leg.state["reconciled_through"] != through


async def test_a_decision_past_the_record_limit_is_neither_repaired_nor_pending(leg: _Leg) -> None:
    leg.world.over_cap.add(MID)
    leg.heads[("ns", MID)] = _decision()
    leg.reviewed = [("ns", MID)]
    await leg.run()
    assert leg.writes == [] and leg.state["pending"] == []


async def test_the_reconcile_pages_by_keyset_across_passes(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dr, "BACKFILL_ROWS", 2)
    leg.reviewed = [("a", _mid(i)) for i in range(3)] + [("b", _mid(i)) for i in range(2)]
    leg.stop_after_pages = 1
    await leg.run()
    assert leg.state["after"] == ["a", _mid(1)] and leg.state["run_started_at"] == T0.isoformat()
    assert "reconciled_through" not in leg.state
    leg.stop_after_pages = 0
    leg.clock.mono = 0.0
    await leg.run()
    afters = [p[1] for p in leg.pages]
    assert afters == [None, ("a", _mid(1)), ("b", _mid(0))]
    examined = [ids for _ns, ids in leg.head_reads]
    assert sorted(i for ids in examined for i in ids) == sorted(m for _n, m in leg.reviewed)
    assert "after" not in leg.state
    assert (
        leg.state["reconciled_through"]
        == (T0 - timedelta(seconds=dr.RECONCILE_MARGIN_S)).isoformat()
    )


async def test_the_backfill_stores_one_upgrade_record_per_attestation(leg: _Leg) -> None:
    at = T0.replace(tzinfo=None)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:carol", verified_sha256=SHA, verified_at=at
    )
    leg.heads[("ns", OTHER)] = _decision(
        memory_id=OTHER, verified_by="process:ci", verified_sha256=SHA, verified_at=at
    )
    leg.attested = {"ns": [MID, OTHER]}
    assert (await leg.run()).backfilled == 2
    assert sorted(leg.world.actions()) == [
        ("confirm", "human:carol", "upgrade"),
        ("process_checked", "process:ci", "upgrade"),
    ]
    assert "backfill_completed_at" not in leg.state
    # The next run finds none, and says the backfill is done.
    leg.state.pop("backfill_completed_at", None)
    assert (await leg.run()).backfilled == 0
    assert len(leg.world.records) == 2 and leg.state["backfill_completed_at"] == T0.isoformat()


async def test_a_busy_backfill_candidate_is_left_for_the_next_run(leg: _Leg) -> None:
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:carol", verified_sha256=SHA, verified_at=T0
    )
    leg.attested = {"ns": [MID]}
    leg.world.busy = True
    assert (await leg.run()).backfilled == 0 and leg.world.records == []


async def test_a_refused_org_and_a_fleet_behind_read_nothing(leg: _Leg) -> None:
    leg.reviewed = [("ns", MID)]
    assert await leg.run(refused=("o",)) == dr.LegCounts()
    leg.world.fleet = False
    assert await leg.run() == dr.LegCounts()
    assert leg.pages == [] and leg.saved == []


def test_the_leg_reads_its_state_through_the_store_only() -> None:
    from pathlib import Path

    assert "code_index_state" not in Path(dr.__file__).read_text()


# The status and edge steps, and the reject sweep

S2 = "b" * 64
KEY = ("ns", "loom-decisions", "-", "-", "decision:redis")


def _edge(state: str, uri: str, cause: str = "") -> LineageEdge:
    return LineageEdge(
        org="o",
        key=KEY,
        doc_namespace="ns",
        source_uri=uri,
        memory_id=MID,
        section="Weekly",
        doc_revision=2,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause=cause,
        kept_by="",
        pass_id="p",
    )


def _reconciles(leg: _Leg) -> list[dict[str, Any]]:
    return [
        kw["subject"]
        for name, kw in leg.world.audits
        if name == "decision.review.reconcile" and kw["actor"] == dr.RECONCILE_ACTOR
    ]


def _states(leg: _Leg) -> dict[str, tuple[str, str]]:
    return {e.source_uri: (e.state, e.cause) for e in leg.edges[KEY]}


async def test_a_standing_mark_on_an_active_decision_is_applied_with_its_edges(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(updated_at=T0)
    leg.edges[KEY] = [_edge("live", "zoom://a"), _edge("retired", "zoom://b")]
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 1
    assert leg.status_writes == [(MID, "rejected")]
    assert leg.heads[("ns", MID)].rejection_reason == f"marked wrong in review {mark.review_id}"
    assert _states(leg) == {"zoom://a": ("refused", ""), "zoom://b": ("retired", "")}
    assert _reconciles(leg) == [
        {
            "memory_id": MID,
            "status": "rejected",
            "review_id": mark.review_id,
            "cause": "reject_unapplied",
        },
        {
            "memory_id": MID,
            "status": "rejected",
            "review_id": mark.review_id,
            "cause": "edges_refused",
        },
    ]
    assert leg.state["converges"] == ["status", "edges", "projection"]


async def test_a_withdrawn_mark_on_a_rejected_decision_reopens_it_with_its_edges(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    undo = leg.world.add("withdraw", "human:alice", 2, withdraws=mark.review_id)
    leg.heads[("ns", MID)] = _decision(status="rejected", updated_at=T0 + timedelta(seconds=1))
    leg.edges[KEY] = [_edge("refused", "zoom://a")]
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 1
    assert leg.status_writes == [(MID, "active")]
    assert _states(leg) == {"zoom://a": ("live", "")}
    assert [(s["status"], s["review_id"], s["cause"]) for s in _reconciles(leg)] == [
        ("active", undo.review_id, "reopen_unapplied"),
        ("active", "", "edges_live"),
    ]


async def test_a_reopen_whose_projection_moves_too_names_the_legs_cause(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.world.add("withdraw", "human:alice", 2, withdraws=mark.review_id)
    leg.world.add("confirm", "human:bob", 3)
    leg.heads[("ns", MID)] = _decision(status="rejected", updated_at=T0 + timedelta(seconds=1))
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 1
    assert leg.status_writes == [(MID, "active")] and len(leg.writes) == 1
    causes = [
        kw["subject"]["cause"] for name, kw in leg.world.audits if name.startswith("decision.")
    ]
    assert causes == ["reopen_unapplied", "reconcile", "projection"]


async def test_a_status_write_its_guard_skipped_is_neither_audited_nor_counted(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(updated_at=T0)
    leg.edges[KEY] = [_edge("live", "zoom://a")]
    leg.reviewed = [("ns", MID)]

    async def moved(*args: Any, **kw: Any) -> list[str]:
        return []  # the head moved since `converge` read it

    monkeypatch.setattr(dr, "reject_by_identity", moved)
    assert (await leg.run()).reconciled == 0
    assert _reconciles(leg) == [] and leg.edge_writes == []
    assert leg.state["pending"] == []


async def test_a_persons_write_after_the_mark_is_left(leg: _Leg) -> None:
    leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        actor="human:b@x", value="Decided Keep both caches.", updated_at=T0 + timedelta(minutes=5)
    )
    leg.edges[KEY] = [_edge("live", "zoom://a")]
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 0
    assert leg.world.leases == [] and leg.status_writes == [] and _reconciles(leg) == []


@pytest.mark.parametrize(
    ("head_actor", "rejected"), [("worker:knowledge-source-sync", True), ("human:b@x", False)]
)
async def test_the_reject_sweep_rejects_a_mined_decision_a_build_without_the_guards_revived(
    leg: _Leg, head_actor: str, rejected: bool
) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        actor=head_actor,
        value="Decided Drop the Redis cache now.",
        updated_at=T0 + timedelta(minutes=5),
    )
    leg.edges[KEY] = [_edge("live", "zoom://a")]
    leg.rejected = [("ns", MID)]  # no record since the cursor: not among reviewed_since's
    await leg.run()
    if not rejected:
        assert leg.status_writes == [] and leg.world.leases == []
        return
    assert leg.status_writes == [(MID, "rejected")]
    assert _states(leg) == {"zoom://a": ("refused", "")}
    assert [(s["review_id"], s["cause"]) for s in _reconciles(leg)] == [
        (mark.review_id, "reject_unapplied"),
        (mark.review_id, "edges_refused"),
    ]
    assert "rejects_after" not in leg.state and leg.state["rejects_completed_at"] == T0.isoformat()


async def test_a_reopened_decision_and_a_gone_head_take_no_lease(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.world.add("withdraw", "human:alice", 2, withdraws=mark.review_id)
    leg.heads[("ns", MID)] = _decision(updated_at=T0 + timedelta(seconds=3))
    leg.rejected = [("ns", MID), ("ns", OTHER)]
    await leg.run()
    assert leg.world.leases == [] and leg.status_writes == []


async def test_a_reopened_decision_whose_refused_edge_carries_an_erasure_agrees(leg: _Leg) -> None:
    mark = leg.world.add("reject", "human:alice", 1)
    leg.world.add("withdraw", "human:alice", 2, withdraws=mark.review_id)
    leg.heads[("ns", MID)] = _decision(updated_at=T0 + timedelta(seconds=3))
    leg.edges[KEY] = [_edge("refused", "zoom://a", cause="erasure")]
    leg.rejected = [("ns", MID)]
    await leg.run()
    assert leg.world.leases == [] and leg.edge_writes == [] and _reconciles(leg) == []


async def test_a_locked_decision_stays_pending(leg: _Leg) -> None:
    from fastapi import HTTPException

    leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(updated_at=T0)
    leg.reviewed = [("ns", MID)]
    leg.status_error = HTTPException(status_code=423, detail={"code": "LOCKED"})
    assert (await leg.run()).reconciled == 0
    assert leg.state["pending"] == [["ns", MID]]


async def test_the_reject_sweep_pages_by_keyset_and_waits_its_period(leg: _Leg) -> None:
    leg.rejected = [("ns", _mid(n)) for n in range(1200)]
    leg.stop_after_reject_pages = 1
    leg.state = {"converges": list(dr.CONVERGES), "backfill_completed_at": T0.isoformat()}
    await leg.run()
    assert leg.state["rejects_after"] == ["ns", _mid(499)]
    assert "rejects_completed_at" not in leg.state
    leg.stop_after_reject_pages = 0
    leg.clock.mono = 0.0
    await leg.run()
    assert [a for a, _limit in leg.reject_pages] == [None, ("ns", _mid(499)), ("ns", _mid(999))]
    assert "rejects_after" not in leg.state and leg.state["rejects_completed_at"] == T0.isoformat()
    await leg.run()
    assert len(leg.reject_pages) == 3  # the next sweep waits BACKFILL_EVERY_S


def test_the_sweep_reads_reject_records_by_the_reconcile_keyset() -> None:
    from server.memory.store import decision_reviews as store

    sql = store._WITH_REJECTS_SQL
    assert "action = 'reject'" in sql
    assert "(namespace, memory_id) > ({after_ns:String}, {after_id:UUID})" in sql
    assert "ORDER BY namespace, memory_id" in sql and "LIMIT {limit:UInt32}" in sql
    assert "toUUID(" not in sql and "AS memory_id" not in sql
    assert sql.replace("action = 'reject'", "") == store._REVIEWED_SINCE_SQL.replace(
        "at >= {since:DateTime64(3)}", ""
    )


async def test_a_state_of_a_build_that_repaired_only_the_projection_is_no_cursor(leg: _Leg) -> None:
    leg.state = {
        "converges": ["projection"],
        "reconciled_through": T0.isoformat(),
        "backfill_completed_at": T0.isoformat(),
        "rejects_completed_at": T0.isoformat(),
    }
    leg.world.add("reject", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(updated_at=T0)
    leg.reviewed = [("ns", MID)]
    await leg.run()
    assert leg.pages[0][0].year == 1970  # from the first record
    assert leg.status_writes == [(MID, "rejected")]
    assert leg.state["converges"] == ["status", "edges", "projection"]
