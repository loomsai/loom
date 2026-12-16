"""`CodeRepo.branch_states` runs its real statement on clickhouse-local over the PR-history
mirror as schema.sql has it (with `head_ref`): each branch's newest merged PR, matched in
any case and keyed lowercased, no tombstoned row, nothing of another namespace, and no
row written before the column. The rows read as `event_refs.branch_state` expects them.
clickhouse-local answers a DateTime as its text."""

from __future__ import annotations

import pytest

from server.code.store.index import CodeRepo
from server.memory.domain.event_refs import branch_state
from tests.unit import clickhouse_local

local = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)


def _merged(pr: int, head_ref: str, merged_at: str, **cols: str) -> str:
    """A merged PR of `code-widgets` opened from `head_ref`; `cols` overrides any column
    with an SQL literal."""
    row = {
        "org": "'o'",
        "namespace": "'code-widgets'",
        "pr_number": str(pr),
        "title": f"'PR {pr}'",
        "merged_at": f"'{merged_at}'",
        "head_ref": f"'{head_ref}'",
    } | cols
    return f"INSERT INTO loom.code_pr_history ({', '.join(row)}) VALUES ({', '.join(row.values())})"


def _repo() -> CodeRepo:
    """Two PRs merged from `feat/x`, the newer one first in pk order and opened from
    `Feat/X`; a newer, tombstoned PR from `feat/x`; one PR from `fix/y`; another
    namespace's PR from `feat/x`; and a row written before the column."""
    return CodeRepo(
        clickhouse_local.LocalCH(
            clickhouse_local.ddl("code_pr_history"),
            _merged(3, "Feat/X", "2026-12-05 09:00:00"),
            _merged(9, "feat/x", "2026-12-01 09:00:00"),
            _merged(11, "feat/x", "2026-12-07 09:00:00", tombstoned_at="'2026-12-08 00:00:00'"),
            _merged(4, "fix/y", "2026-12-02 09:00:00"),
            _merged(5, "feat/x", "2026-12-09 09:00:00", namespace="'code-gears'"),
            _merged(6, "", "2026-12-03 09:00:00"),
        )
    )


@local
@pytest.mark.asyncio
async def test_newer_pr_on_one_head_ref_wins() -> None:
    out = await _repo().branch_states("o", "code-widgets", ["feat/x", "fix/y", "feat/gone", ""])

    assert sorted(out) == ["feat/x", "fix/y"]
    assert (out["feat/x"]["pr"], out["feat/x"]["last_merged_at"]) == (3, "2026-12-05 09:00:00")
    assert (out["fix/y"]["pr"], out["fix/y"]["last_merged_at"]) == (4, "2026-12-02 09:00:00")
    # `event_refs.branch_state` reads the row by the keys it expects
    state = branch_state(out["feat/x"])
    assert (state.kind, state.state, state.pr) == ("branch", "merged", 3)
    assert await _repo().branch_states("o", "code-widgets", []) == {}
