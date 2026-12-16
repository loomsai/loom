"""The ready-session scan, run on clickhouse-local, interleaves the sessions with the
fewest pending observations and those waiting longest: sessions that write faster than a
pass distils never take every slot, and none of them waits forever either."""

from __future__ import annotations

import pytest

from server.llm import customer
from server.memory.workers import observe_extract
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _observations(session: str, n: int, first: str, last: str) -> str:
    """`n` ready observations of `session`, the first written at `first`, the rest at `last`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        "memory_key, memory_type, tags, created_at) SELECT 'o', 'ns', 'a', '-', "
        f"'{session}', generateUUIDv4(), concat('obs:{session}:', toString(number)), "
        f"'episodic', ['observation', 'crystallize:ready'], if(number = 0, {first}, {last}) "
        f"FROM numbers({n})"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("slots", "taken"), [(1, ["quiet"]), (2, ["quiet", "busy"])])
async def test_the_scan_takes_the_shortest_and_the_longest_waiting_sessions(
    monkeypatch, slots: int, taken: list[str]
) -> None:
    async def no_switched_off_orgs() -> set[str]:
        return set()

    monkeypatch.setattr(customer, "switched_off_orgs", no_switched_off_orgs)
    ch = LocalCH(
        ddl("memory"),
        # the largest and waiting longest: only the age rank reaches it
        _observations("busy", 50, "now() - INTERVAL 3 DAY", "now()"),
        _observations("mid", 20, "now() - INTERVAL 2 DAY", "now() - INTERVAL 2 DAY"),
        _observations("quiet", 3, "now() - INTERVAL 1 DAY", "now() - INTERVAL 1 DAY"),
    )
    cfg = observe_extract.ObserveExtractConfig(max_sessions_per_pass=slots)
    got = await observe_extract.find_ready_sessions(cfg, ch=ch, refused=[])
    assert [s["session_id"] for s in got] == taken
