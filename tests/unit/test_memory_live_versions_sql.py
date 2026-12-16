"""The newest live version of memory rows by id, run as real SQL on clickhouse-local:
a row whose newest version is tombstoned, a `high` row past its retention and a row
outside the read scope are absent, as a read by id serves none of them; a restored row
reads at the version that restored it."""

from __future__ import annotations

import uuid

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

LIVE, GONE, BACK, LAPSED, KEPT, THEIRS, ELSEWHERE, ABSENT = (
    str(uuid.UUID(int=n)) for n in range(1, 9)
)
HOUR = "toIntervalHour(1)"

# (id, namespace, user, session, version, tombstoned_at, sensitivity, expires_at)
VERSIONS: list[tuple[str, str, str, str, int, str, str, str]] = [
    (LIVE, "ns", "alice", "s1", 5, "NULL", "", "NULL"),
    (LIVE, "ns", "alice", "s1", 7, "NULL", "", "NULL"),
    # The newest version is the tombstone.
    (GONE, "ns", "alice", "s1", 3, "NULL", "", "NULL"),
    (GONE, "ns", "alice", "s1", 9, "now()", "", "NULL"),
    # Deleted, then restored by a newer version.
    (BACK, "ns", "alice", "s2", 3, "NULL", "", "NULL"),
    (BACK, "ns", "alice", "s2", 5, "now()", "", "NULL"),
    (BACK, "ns", "alice", "s2", 8, "NULL", "", "NULL"),
    # `high` rows: one past its retention, one inside it.
    (LAPSED, "ns", "alice", "s1", 4, "NULL", "high", f"now() - {HOUR}"),
    (KEPT, "ns", "alice", "s1", 6, "NULL", "high", f"now() + {HOUR}"),
    (THEIRS, "ns", "bob", "s1", 2, "NULL", "", "NULL"),
    (ELSEWHERE, "other", "alice", "s1", 2, "NULL", "", "NULL"),
]
IDS = [LIVE, GONE, BACK, LAPSED, KEPT, THEIRS, ELSEWHERE, ABSENT]


def _ch() -> LocalCH:
    """Every version in one part, not folded on insert: the statement reads no FINAL."""
    values = ", ".join(
        f"('o', '{ns}', 'cli', '{user}', '{session}', 'k-{mid}', 'fact', 'v', {version},"
        f" {tombstoned}, {expires}, '{mid}', '{sensitivity}')"
        for mid, ns, user, session, version, tombstoned, sensitivity, expires in VERSIONS
    )
    return LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, tombstoned_at, expires_at, memory_id, sensitivity)"
        f" SETTINGS optimize_on_insert = 0 VALUES {values}",
    )


@pytest.mark.asyncio
async def test_the_whole_namespace_reads_each_live_row_at_its_newest_version() -> None:
    found = await reads.versions_by_ids("o", "ns", IDS, scope=WHOLE_NAMESPACE, ch=_ch())
    assert found == {LIVE: 7, BACK: 8, KEPT: 6, THEIRS: 2}


@pytest.mark.asyncio
async def test_a_narrowed_scope_reads_only_its_own_rows() -> None:
    own_user = ReadFilters(scope="own_user", user_id="alice", session_id=None)
    found = await reads.versions_by_ids("o", "ns", IDS, scope=own_user, ch=_ch())
    assert found == {LIVE: 7, BACK: 8, KEPT: 6}
    own_session = ReadFilters(scope="own_session", user_id="alice", session_id="s1")
    found = await reads.versions_by_ids("o", "ns", IDS, scope=own_session, ch=_ch())
    assert found == {LIVE: 7, KEPT: 6}
    # Another user's scope reaches none of alice's rows, and another org none at all.
    theirs = ReadFilters(scope="own_user", user_id="bob", session_id=None)
    assert await reads.versions_by_ids("o", "ns", IDS, scope=theirs, ch=_ch()) == {THEIRS: 2}
    assert await reads.versions_by_ids("p", "ns", IDS, scope=WHOLE_NAMESPACE, ch=_ch()) == {}
