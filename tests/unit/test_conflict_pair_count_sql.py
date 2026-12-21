"""The Review queue's conflict count on clickhouse-local against the real loom.memory table:
two conflicted rows that name each other are one conflict, a row that several conflicted
rows name back is one conflict with each, and a conflicted row that no conflicted row in
the read scope names back is one conflict on its own. The row count stays beside it."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import conflicts as conflicts_repo
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _LocalCH:
    def __init__(self, *setup: str) -> None:
        self.setup = list(setup)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return run(self.setup, sql, params)


def _id(name: str) -> str:
    """A memory id spelled from a short name, its bytes in hex."""
    return f"00000000-0000-0000-0000-{name.encode().hex().rjust(12, '0')}"


def _row(
    name: str,
    names: list[str],
    *,
    status: str = "conflicted",
    user: str = "-",
    deleted: bool = False,
    captured_by: str | None = None,
) -> str:
    peers = ", ".join(f"'{_id(n)}'" for n in names)
    tombstoned = "now()" if deleted else "NULL"
    # A capture: extracted from a session, written by `captured_by`.
    source, session, actor = ("extracted", "s1", captured_by) if captured_by else ("", "-", "")
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, version, status, conflict_with, tombstoned_at, source_class, actor) VALUES "
        f"('o', 'n', 'a', '{user}', '{session}', 'k-{name}', '{_id(name)}', 1, '{status}', "
        f"[{peers}], {tombstoned}, '{source}', '{actor}')"
    )


async def _counts(
    *rows: str, scope: ReadFilters = WHOLE_NAMESPACE, visible_to: str | None = None
) -> tuple[int, int, int]:
    ch = _LocalCH(ddl("memory"), *rows)
    return await conflicts_repo.count_review(
        "o",
        "n",
        scope=scope,
        visible_to=visible_to,
        ch=ch,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_three_pairs_that_name_each_other_are_three_conflicts() -> None:
    rows = [_row(a, [b]) for a, b in (("a1", "b1"), ("b1", "a1"), ("a2", "b2"), ("b2", "a2"))]
    rows += [_row("a3", ["b3"]), _row("b3", ["a3", "a3"])]
    assert await _counts(*rows) == (6, 0, 3)


@pytest.mark.asyncio
async def test_a_row_no_conflicted_row_names_back_is_a_conflict_of_its_own() -> None:
    assert await _counts(
        # c1 names a row that is no longer conflicted; d1 names e1, which names nobody.
        _row("c1", ["ff"]),
        _row("ff", ["c1"], status="active"),
        _row("d1", ["e1"]),
        _row("e1", []),
        # A row that names itself.
        _row("aa", ["aa"]),
    ) == (4, 0, 4)


@pytest.mark.asyncio
async def test_a_row_named_back_by_two_rows_is_one_conflict_with_each() -> None:
    assert await _counts(_row("p1", ["q1", "r1"]), _row("q1", ["p1"]), _row("r1", ["p1"])) == (
        3,
        0,
        2,
    )


@pytest.mark.asyncio
async def test_deleted_rows_rows_of_another_status_and_proposals_are_not_conflicts() -> None:
    assert await _counts(
        _row("a1", ["b1"]),
        _row("b1", ["a1"], deleted=True),
        _row("c1", ["a1"], status="superseded"),
        _row("p1", [], status="proposed"),
    ) == (1, 1, 1)
    # A proposal is counted as one, never as a side of a conflict, whatever the two name.
    assert await _counts(_row("c2", ["p2"]), _row("p2", ["c2"], status="proposed")) == (1, 1, 1)


@pytest.mark.asyncio
async def test_a_reader_counts_no_proposal_another_actor_captured() -> None:
    rows = (
        _row("a1", ["b1"]),
        _row("b1", ["a1"]),
        _row("p1", [], status="proposed"),
        _row("p2", [], status="proposed", captured_by="ann"),
        _row("p3", [], status="proposed", captured_by="bob"),
    )
    assert await _counts(*rows) == (2, 3, 1)
    assert await _counts(*rows, visible_to="ann") == (2, 2, 1)


@pytest.mark.asyncio
async def test_a_peer_outside_the_read_scope_leaves_its_row_a_conflict_of_its_own() -> None:
    pinned = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    rows = (_row("a1", ["b1"], user="u1"), _row("b1", ["a1"], user="u2"))
    assert await _counts(*rows) == (2, 0, 1)
    assert await _counts(*rows, scope=pinned) == (1, 0, 1)
