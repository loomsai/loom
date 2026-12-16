"""What a release or a target removal lets run (`legal_holds.would_run`): the deferred
records the removed targets let go, counted exactly by group whatever their number, the
decisions their deletion acts on over the first 1,000 addresses, what another hold still
keeps, and the hash a confirm sends."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.app import legal_holds
from server.knowledge.domain.legal_holds import Target, hold_from_row, target_key
from tests.unit.legal_holds_fake import NS, ORG, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture


def _would_run(w: HoldsWorld, no: int = 7, *removed: tuple[str, str]) -> Any:
    hold = hold_from_row(w.head(no))
    gone = [t for t in hold.targets if not removed or (t.kind, t.value) in removed]
    return asyncio.run(legal_holds.would_run(ORG, NS, hold, gone))


@pytest.fixture
def held(world: HoldsWorld) -> HoldsWorld:
    world.source("a")
    for n in range(4):
        world.doc(f"u{n}", "a")
    world.seed(7, ("source", "a"), ("document", "u9"))
    world.seed(9, ("document", "u3"))
    world.defer("u0", "a", "source_retired")
    world.defer("u1", "a", "retention", removal_id="r-1")
    world.defer("u2", "a", "store_retired")
    world.defer("u3", "a", "source_retired")  # H-9 keeps it
    return world


def test_a_release_counts_what_it_lets_run_by_cause(held: HoldsWorld) -> None:
    held.effects = {"u0": (2, 1), "u1": (3, 0)}
    wr, digest = _would_run(held)
    # retention has no evaluator on this build: its record waits, so it is not counted
    assert wr.deferred_deletions == {"source_retired": 1, "store_retired": 1}
    assert [s.model_dump() for s in wr.still_held] == [{"hold_id": "H-9", "documents": 1}]
    assert (wr.decisions_retired, wr.decisions_deleted, wr.decisions_kept) == (2, 0, 1)
    assert not wr.truncated and len(digest) == 64
    assert held.effects_reads == [["u0", "u2"]]


def test_a_group_with_an_evaluator_counts_its_privacy_decisions(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import hold_release

    real = hold_release.evaluator_for

    def every_cause(src: Any, cause: str) -> Any:
        return real(src, cause) or real(src, "store_retired")

    monkeypatch.setattr(hold_release, "evaluator_for", every_cause)
    held.effects = {"u1": (3, 0)}
    wr, _ = _would_run(held)
    assert wr.deferred_deletions == {"retention": 1, "source_retired": 1, "store_retired": 1}
    assert wr.decisions_deleted == 3


def test_nothing_waiting_needs_no_hash(world: HoldsWorld) -> None:
    world.doc("u0")
    world.seed(7, ("document", "u0"))
    wr, digest = _would_run(world)
    assert wr.empty() and digest == "" and wr.documents_let_go == 1


def test_removing_one_target_binds_its_key(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[int, list[str]]] = []
    real = legal_holds.store.would_run_counts

    async def counts(org: str, ns: str, no: int, gone: list[str]) -> Any:
        seen.append((no, list(gone)))
        return await real(org, ns, no, gone)

    monkeypatch.setattr(legal_holds.store, "would_run_counts", counts)
    held.doc("u9")
    held.defer("u9", "", "store_retired")
    wr, _ = _would_run(held, 7, ("document", "u9"))
    assert seen == [(7, [target_key(Target("document", "u9"))])]
    assert wr.deferred_deletions == {"store_retired": 1}


def test_fifty_thousand_records_take_a_fixed_number_of_statements(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def grouped(*_: Any) -> list[tuple[str, str, str, int, int]]:
        return [("a", "source_retired", "restorable", 50_000, 12345)]

    async def addresses(*_: Any, limit: int) -> list[tuple[str, bool]]:
        return [(f"u{n:05}", False) for n in range(limit)]

    async def still(*_: Any, limit: int) -> list[str]:
        return []

    monkeypatch.setattr(legal_holds.store, "would_run_counts", grouped)
    monkeypatch.setattr(legal_holds.store, "would_run_addresses", addresses)
    monkeypatch.setattr(legal_holds.store, "still_held_addresses", still)
    held.statements.clear()
    wr, digest = _would_run(held)
    assert wr.deferred_deletions == {"source_retired": 50_000} and wr.truncated and digest
    assert [len(r) for r in held.effects_reads] == [1000]
    assert len(held.statements) <= 12


def _digest(w: HoldsWorld) -> str:
    return _would_run(w)[1]


def test_the_hash_moves_with_what_runs_and_not_with_what_is_let_go(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _digest(held)
    held.doc("u5", "a")
    assert _digest(held) == first  # a document let go with nothing waiting on it
    held.defer("u5", "a", "store_retired")
    second = _digest(held)
    assert second != first
    held.waiting[-1].removal_id = "hold:other"  # the same counts, another record
    assert _digest(held) != second
    held.waiting.pop()
    held.seed(9, ("document", "u3"), ("document", "u0"), version=2)  # still_held moves
    assert _digest(held) != first
