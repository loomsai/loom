"""Blacklist precedence and the cross-replica watermark. CH-free.

When patterns of several scopes match one write, the refusal cites the most
specific one: namespace, then org, then global (oldest first within a scope).
Every add/remove moves the watermark, even two that race, so a replica that
refreshed between them still sees the second.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

import server.memory.app.blacklist_guard as bl
from tests.unit.memory_store import MemoryStore, StoreClient


def _pattern(pid: str, scope: str, *, org: str = "o", ns: str = "ns", minute: int = 0) -> dict:
    return {
        "pattern_id": pid,
        "org": "*" if scope == "global" else org,
        "namespace": ns if scope == "namespace" else "*",
        "pattern": "secret",
        "pattern_type": "substring",
        "scope": scope,
        "reason": f"{scope} reason",
        "created_at": datetime(2026, 1, 1, 0, minute),
        "tombstoned_at": None,
    }


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    s = MemoryStore()
    client = StoreClient(s)
    monkeypatch.setattr(bl, "get_client", lambda: client)
    monkeypatch.setattr(bl, "_dirty", True)
    monkeypatch.setattr(bl, "_cache", [])
    monkeypatch.setattr(bl.settings, "blacklist_version_check_interval_seconds", 0.0)
    return s


@pytest.mark.parametrize(
    "rows,expected",
    [
        # Inserted oldest-first in the least specific order: global, org, namespace.
        ([("g", "global", 0), ("org", "org", 1), ("n", "namespace", 2)], "n"),
        ([("org", "org", 0), ("g", "global", 1)], "org"),
        ([("g1", "global", 0), ("g2", "global", 1)], "g1"),
        ([("n2", "namespace", 5), ("g", "global", 0), ("n1", "namespace", 1)], "n1"),
    ],
)
async def test_the_most_specific_scope_wins(
    store: MemoryStore, rows: list[tuple[str, str, int]], expected: str
) -> None:
    ordered = sorted(rows, key=lambda r: r[2])  # the statement orders by created_at
    store.blacklist.extend(_pattern(pid, scope, minute=m) for pid, scope, m in ordered)
    hit = await bl.find_match(org="o", namespace="ns", value="a secret value")
    assert hit is not None and hit.pattern_id == expected


async def test_another_namespace_pattern_does_not_apply(store: MemoryStore) -> None:
    store.blacklist.extend(
        [_pattern("other", "namespace", ns="elsewhere"), _pattern("org", "org", minute=1)]
    )
    hit = await bl.find_match(org="o", namespace="ns", value="secret")
    assert hit is not None and hit.pattern_id == "org"


async def test_two_racing_bumps_both_move_the_watermark(store: MemoryStore) -> None:
    await bl._bump_version("add:a")
    await bl.find_match(org="o", namespace="ns", value="x")  # a replica loads here
    assert await bl._is_stale() is False
    cached = bl._cached_version
    await asyncio.gather(bl._bump_version("add:b"), bl._bump_version("remove:c"))
    assert len(set(store.blacklist_versions)) == 3  # no two bumps wrote the same version
    assert await bl._current_version() != cached
    assert await bl._is_stale() is True


async def test_the_watermark_is_read_before_the_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """add/remove writes its row and then bumps. Reading the watermark first
    means a bump the refresh missed leaves the cache behind (the next check
    refreshes); reading it after the rows could cache the new watermark with
    the old rows."""
    order: list[str] = []

    class _CH:
        async def query_one(self, sql: str, *a: Any, **k: Any) -> dict:
            order.append("watermark")
            return {"n": 1, "s": 1}

        async def query_all(self, sql: str, *a: Any, **k: Any) -> list:
            order.append("rows")
            return []

    monkeypatch.setattr(bl, "get_client", lambda: _CH())
    await bl._refresh_cache()
    assert order == ["watermark", "rows"]


@pytest.fixture
def watermark_reads(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The watermark reads the guard sends, one entry each."""
    reads: list[int] = []
    read = bl._repo.version_watermark

    async def counted(**kwargs: Any) -> tuple[int, int]:
        reads.append(1)
        return await read(**kwargs)

    monkeypatch.setattr(bl._repo, "version_watermark", counted)
    monkeypatch.setattr(bl, "_covered", {})
    monkeypatch.setattr(bl, "_cached_version", (-1, -1))
    return reads


async def test_under_postgres_a_write_with_policy_generations_reads_no_watermark(
    store: MemoryStore, watermark_reads: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The generations a write captured say whether the patterns moved: the rows are read
    again when one is newer than the cache covers, and the watermark never is. A pattern
    added at a generation the write did not see is left to its commit, which refuses a
    moved generation."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    seen = {("o", "*"): 0, ("", "*"): 0}
    assert await bl.find_match(org="o", namespace="ns", value="a secret", policy=seen) is None
    store.blacklist.append(_pattern("n", "namespace"))
    assert await bl.find_match(org="o", namespace="ns", value="a secret", policy=seen) is None
    moved = {**seen, ("o", "*"): 1}
    hit = await bl.find_match(org="o", namespace="ns", value="a secret", policy=moved)
    assert hit is not None and hit.pattern_id == "n"
    assert watermark_reads == []
    # A caller without generations keeps the timed watermark check.
    await bl.find_match(org="o", namespace="ns", value="a secret")
    assert watermark_reads == [1, 1]  # the check, then the refresh it found due


async def test_under_postgres_the_ttl_bounds_a_change_whose_generation_did_not_move(
    store: MemoryStore, watermark_reads: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pattern whose policy bump failed after its row was written moves no generation:
    a write that carries generations still reads it once the cache's TTL passed."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    seen = {("o", "*"): 0, ("", "*"): 0}
    assert await bl.find_match(org="o", namespace="ns", value="a secret", policy=seen) is None
    store.blacklist.append(_pattern("n", "namespace"))
    assert await bl.find_match(org="o", namespace="ns", value="a secret", policy=seen) is None
    monkeypatch.setattr(
        bl, "_loaded_at", bl._loaded_at - bl.settings.blacklist_cache_ttl_seconds - 1
    )
    hit = await bl.find_match(org="o", namespace="ns", value="a secret", policy=seen)
    assert hit is not None and hit.pattern_id == "n"
    assert watermark_reads == []


async def test_under_clickhouse_a_write_reads_the_watermark_once_its_check_is_due(
    store: MemoryStore, watermark_reads: list[int]
) -> None:
    await bl.find_match(org="o", namespace="ns", value="a secret")
    assert watermark_reads == [1]  # a dirty cache: the refresh reads it
    store.blacklist.append(_pattern("n", "namespace"))
    await bl._bump_version("add:n")
    hit = await bl.find_match(org="o", namespace="ns", value="a secret")
    assert hit is not None and hit.pattern_id == "n"
    assert watermark_reads == [1, 1, 1]  # the check found it moved, then the refresh
