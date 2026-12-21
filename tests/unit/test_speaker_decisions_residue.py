"""`speaker_decisions.residue`: every table a decision purge clears answers under its own
census key, so a key the purge missed reopens `speaker.decisions`."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import census
from server.memory.app import speaker_decisions
from server.memory.store import decision_purge as purge_store
from server.memory.store import decision_sources, pg_memory

_A = ("eng", "extractor", "-", "-", "decision:a")
_B = ("eng", "extractor", "-", "-", "decision:b")
_C = ("ops", "extractor", "-", "-", "decision:c")


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"rows_left": [], "pg": []}

    async def rows_left(org: str, ns: str, keys: list[str]) -> dict[str, int]:
        seen["rows_left"].append((org, ns, list(keys)))
        return {"loom.memory": 2, "loom.decision_reviews": 1} if ns == "eng" else {}

    async def edges(org: str, keys: list[Any]) -> dict[Any, list[Any]]:
        return {
            _A: [SimpleNamespace(state="live"), SimpleNamespace(state="deleted")],
            _C: [SimpleNamespace(state="kept")],
        }

    async def key_rows_left(identities: list[Any]) -> dict[str, int]:
        seen["pg"].append(list(identities))
        return {"memory_current": 1, "memory_journal": 2}

    monkeypatch.setattr(purge_store, "rows_left", rows_left)
    monkeypatch.setattr(decision_sources, "edges_of_decisions", edges)
    monkeypatch.setattr(pg_memory, "key_rows_left", key_rows_left)
    return seen


@pytest.mark.asyncio
async def test_clickhouse_rows_and_served_edges_count(
    calls: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    out = await speaker_decisions.residue("o", [_B, _A, _C, _A])
    assert out == {
        "decisions:loom.memory": 2,
        "decisions:loom.decision_reviews": 1,
        "decisions:loom.decision_sources": 2,
    }
    assert calls["rows_left"] == [
        ("o", "eng", ["decision:a", "decision:b"]),
        ("o", "ops", ["decision:c"]),
    ]
    assert calls["pg"] == []


@pytest.mark.asyncio
async def test_the_postgres_authority_counts_heads_and_revisions(
    calls: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    out = await speaker_decisions.residue("o", [_A])
    assert out["decisions:pg:memory_current"] == 1
    assert out["decisions:pg:memory_journal"] == 2
    assert calls["pg"] == [[("o", *_A)]]


@pytest.mark.asyncio
async def test_a_key_with_nothing_left_counts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none_left(org: str, ns: str, keys: list[str]) -> dict[str, int]:
        return {}

    async def no_edges(org: str, keys: list[Any]) -> dict[Any, list[Any]]:
        return {}

    monkeypatch.setattr(purge_store, "rows_left", none_left)
    monkeypatch.setattr(decision_sources, "edges_of_decisions", no_edges)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert await speaker_decisions.residue("o", [_A]) == {}


def test_every_residue_key_reopens_the_decisions_step() -> None:
    keys = {
        f"decisions:{t}": 1
        for t in (*purge_store.RESIDUE_TABLES, "loom.decision_sources", "pg:memory_current")
    }
    assert census.steps_to_reopen(keys, "speaker") == {"speaker.decisions"}


@pytest.mark.asyncio
async def test_rows_left_counts_each_table_with_sequential_reads() -> None:
    sql: list[str] = []

    class _Ch:
        async def query_one(self, q: str, params: Any = None, **_: Any) -> dict[str, int]:
            sql.append(q)
            return {"n": 4 if "decision_reviews" in q else 0}

    out = await purge_store.rows_left("o", "eng", ["decision:a"], ch=_Ch())
    assert out == {"loom.decision_reviews": 4}
    assert [q.split("FROM ")[1].split()[0] for q in sql] == list(purge_store.RESIDUE_TABLES)
    assert all("FINAL" not in q for q in sql)
