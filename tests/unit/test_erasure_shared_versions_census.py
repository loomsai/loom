"""A user erasure's census of the history of shared copies counts every row its step
deletes, run as real SQL on clickhouse-local: the copies promoted from the user's own
memories and those promoted from a summary of them, whose `promoted_from` names the
summary's identity and not the user."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from server.core import lease_writes
from server.erasure.store import census as erasure_census
from server.erasure.store import steps_memory as memory_steps
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

HISTORY = "loom.shared_versions"
# alice's memory, a summary a consolidation built from it under its own identity, and
# bob's memory.
_MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, value, tags, version) VALUES"
    " ('o', 'ns', 'a', 'alice', '-', 'trip', 'semantic', '\"Lisbon in May\"', [], 100),"
    " ('o', 'ns', 'curator', '-', '-', 'travel', 'semantic', '\"a summary\"',"
    "  ['consolidated', 'src:trip'], 200),"
    " ('o', 'ns', 'a', 'bob', '-', 'diet', 'semantic', '\"no nuts\"', [], 100)"
)


def _copy(key: str, source: str, version: int) -> str:
    return (
        f"('o', 'ns', '{key}', '\"shared text\"', 'semantic', ['{source}'], 'human:pat',"
        f" now(), {version})"
    )


_SHARED = (
    f"INSERT INTO {HISTORY} (org, namespace, memory_key, value, memory_type,"
    " promoted_from, promoted_by, reversible_until, version) VALUES "
    + ", ".join(
        [
            _copy("from-alice", "o/ns/a/alice/-/trip", 300),
            _copy("from-summary", "o/ns/curator/-/-/travel", 400),
            _copy("from-summary", "o/ns/curator/-/-/travel", 500),
            _copy("from-bob", "o/ns/a/bob/-/diet", 300),
        ]
    )
)


@pytest.fixture
def history_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The census reads the history of shared copies alone, and a step takes no lease."""

    @asynccontextmanager
    async def fenced(name: str, **_: Any) -> AsyncIterator[Callable[[bool], None]]:
        yield lambda _uncertain: None

    async def no_copies(*_a: Any, **_k: Any) -> dict[str, int]:
        return {}

    row = tuple(s for s in erasure_census._CENSUS if s.table == HISTORY)
    monkeypatch.setattr(erasure_census, "_CENSUS", row)
    monkeypatch.setattr(erasure_census, "copy_residue", no_copies)
    monkeypatch.setattr(lease_writes, "fenced", fenced)


async def _left(ch: KeptCH, user: str) -> int:
    residue = await erasure_census.table_residue("o", "user_id", user, ch=ch, spellings=[user])
    return residue[HISTORY]


@pytest.mark.asyncio
@pytest.mark.usefixtures("history_alone")
async def test_the_census_counts_the_copies_promoted_from_a_summary_of_the_users_memories(
    tmp_path: Path,
) -> None:
    """alice's census counts the copy promoted from her memory and both versions of the
    copy promoted from the summary of it; the step deletes the three and the census
    then reads none. bob's copy is counted for bob alone and stays. Fails when the
    census counts by the user's name in `promoted_from` alone: a summary's copy the
    step left would then pass the census, and its step would not run again."""
    ch = KeptCH(
        tmp_path, ddl("memory"), ddl("memory_versions"), ddl("shared_versions"), _MEMORY, _SHARED
    )
    assert await _left(ch, "alice") == 3
    assert await _left(ch, "bob") == 1
    assert erasure_census.steps_to_reopen({HISTORY: 2}, "user_id") == {"memory.retire"}

    assert await memory_steps.delete_shared_versions_by_user("o", "alice", ch=ch) == 3

    assert await _left(ch, "alice") == 0
    kept = await ch.query_all(f"SELECT memory_key, version FROM {HISTORY} ORDER BY memory_key")
    assert [(r["memory_key"], r["version"]) for r in kept] == [("from-bob", 300)]
