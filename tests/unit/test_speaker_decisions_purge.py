"""`speaker_decisions.purge`: a decision with history takes more than one purge call (its
history and entity mutations are sent unwaited), so the purge waits for the decision
tables' mutations and calls again with the keys left, within `PURGE_SETTLE_S`, and
answers the keys still unconfirmed for the caller to keep.

A defect these fail on: a first call that leaves a key answered as done, a confirmed key
purged again, a wait past the bound, or a busy mutation table spun on without a pause."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import decision_purge, speaker_decisions
from server.memory.store import decision_purge as purge_store
from server.memory.store import decision_sources

_A = ("eng", "extractor", "-", "-", "decision:a")
_B = ("eng", "extractor", "-", "-", "decision:b")


class Store:
    """Keys a purge call confirms only once `calls_to_confirm` calls named them."""

    def __init__(self, calls_to_confirm: dict[Any, int]) -> None:
        self.left = dict(calls_to_confirm)
        self.calls: list[list[Any]] = []
        self.sleeps: list[float] = []
        self.mutations_running = 0  # reads of system.mutations still answering one

    async def purge_decisions(self, org: str, keys: list[Any], **kw: Any) -> int:
        assert kw == {"cause": "erasure", "pass_id": "e1", "vectors": "now"}
        self.calls.append(list(keys))
        for k in keys:
            self.left[k] -= 1
        return sum(1 for k in keys if self.left[k] <= 0)

    async def edges_of_decisions(self, org: str, keys: list[Any]) -> dict[Any, list[Any]]:
        return {k: [SimpleNamespace(state="live")] for k in keys if self.left[k] > 0}

    async def unfinished_mutations(self) -> dict[str, int]:
        if self.mutations_running:
            self.mutations_running -= 1
            return {"memory_versions": 1}
        return {}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store({_A: 1, _B: 3})
    now = [0.0]

    async def sleep(seconds: float) -> None:
        s.sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(decision_purge, "purge_decisions", s.purge_decisions)
    monkeypatch.setattr(decision_sources, "edges_of_decisions", s.edges_of_decisions)
    monkeypatch.setattr(purge_store, "unfinished_mutations", s.unfinished_mutations)
    monkeypatch.setattr(speaker_decisions.asyncio, "sleep", sleep)
    monkeypatch.setattr(speaker_decisions.time, "monotonic", lambda: now[0])
    return s


async def test_a_key_with_history_is_called_again_until_confirmed(store: Store) -> None:
    store.mutations_running = 2
    assert await speaker_decisions.purge("o", [_B, _A, _B], erasure_id="e1") == []
    # The confirmed key is not purged again; each retry waits for the mutations first.
    assert store.calls == [[_A, _B], [_B], [_B]]
    assert len(store.sleeps) == 4 and all(s == speaker_decisions.PURGE_POLL_S for s in store.sleeps)


async def test_keys_still_unconfirmed_at_the_bound_are_answered(store: Store) -> None:
    store.mutations_running = 10**6  # a backlog that outlasts the wait
    assert await speaker_decisions.purge("o", [_A, _B], erasure_id="e1") == [_B]
    assert store.calls == [[_A, _B]]
    assert sum(store.sleeps) == pytest.approx(speaker_decisions.PURGE_SETTLE_S)


async def test_a_call_that_confirms_every_key_reads_nothing_more(store: Store) -> None:
    store.left[_B] = 1
    assert await speaker_decisions.purge("o", [_A, _B], erasure_id="e1") == []
    assert store.calls == [[_A, _B]] and store.sleeps == []


async def test_no_keys_cost_no_call(store: Store) -> None:
    assert await speaker_decisions.purge("o", [], erasure_id="e1") == []
    assert store.calls == []
