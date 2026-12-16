"""The entity backlog queue takes namespaces in turn, a run of keys at a time, so a large
namespace cannot hold the head of the queue and a run can fill a model call, and a slice
read queues every key of its slice."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory import store as memory_repo
from server.memory.domain.repair_walk import KeySlice
from server.memory.workers.entity_extractor import interleave_by_namespace


def _k(ns: str, key: str) -> dict[str, str]:
    return {
        "org": "o",
        "namespace": ns,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
    }


def test_namespaces_take_turns_and_keep_their_own_order() -> None:
    keys = [_k("big", f"b{i}") for i in range(4)] + [
        _k("small", "s0"),
        _k("small", "s1"),
        _k("tiny", "t0"),
    ]
    out = [(k["namespace"], k["memory_key"]) for k in interleave_by_namespace(keys, 1)]
    assert out[:3] == [("big", "b0"), ("small", "s0"), ("tiny", "t0")]
    assert out[3:5] == [("big", "b1"), ("small", "s1")]
    assert [k for ns, k in out if ns == "big"] == ["b0", "b1", "b2", "b3"]
    assert len(out) == len(keys)
    assert interleave_by_namespace([], 1) == []


def test_a_turn_takes_a_run_of_up_to_the_given_keys() -> None:
    keys = [_k("big", f"b{i}") for i in range(5)] + [_k("small", "s0")]
    out = [k["memory_key"] for k in interleave_by_namespace(keys, 2)]
    assert out == ["b0", "b1", "s0", "b2", "b3", "b4"]


class _CH:
    def __init__(self) -> None:
        self.sql = ""
        self.params: dict[str, Any] = {}

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sql, self.params = sql, params or {}
        return []


@pytest.mark.asyncio
async def test_a_slice_read_takes_every_key_of_the_slice_in_key_order() -> None:
    """The walk moves past a slice once its keys are queued: a share per namespace, or
    a newest-first cut, would drop keys the cursor then passes."""
    ch = _CH()
    key_slice = KeySlice("o", ("n", "a", "-", "-", "k1"), ("n", "a", "-", "-", "k9"))
    await memory_repo.find_unentitied_keys(
        batch_size=50_000, key_slice=key_slice, ch=ch, exclude_orgs=frozenset()
    )
    assert "ORDER BY org, namespace, agent, user_id, session_id, memory_key\n" in ch.sql
    assert " BY org, namespace" not in ch.sql.split("ORDER BY", 1)[1]
    assert "m.org = {slice_org:String}" in ch.sql and ch.params["slice_org"] == "o"
    assert ch.params["lim"] == 50_000


@pytest.mark.asyncio
async def test_the_windowed_read_is_unchanged() -> None:
    ch = _CH()
    await memory_repo.find_unentitied_keys(
        batch_size=25, since_seconds=7200, ch=ch, exclude_orgs=frozenset()
    )
    assert "ORDER BY argMax(m.created_at, version) DESC" in ch.sql
    assert "slice_org" not in ch.sql
