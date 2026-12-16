"""`CodeRepo.item_states` runs its real statement on clickhouse-local over the PR-history
mirror as schema.sql has it: each number's items-sync row and ledger row, the newest
version of each, no tombstoned row and nothing of another namespace, whatever the
indexed head. The rows read as `event_refs.item_state` expects them. clickhouse-local
answers a DateTime as its text."""

from __future__ import annotations

import pytest

from server.code.store.index import CodeRepo
from server.memory.domain.event_refs import item_state
from tests.unit import clickhouse_local

local = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)


def _item(number: int, state: str, closed: str = "NULL", **cols: str) -> str:
    """An items-sync row of `code-widgets` opened on 20 November; `cols` overrides any
    column with an SQL literal."""
    row = {
        "org": "'o'",
        "namespace": "'code-widgets'",
        "number": str(number),
        "is_pr": "0",
        "state": f"'{state}'",
        "title": "'Flaky'",
        "opened_at": "'2026-11-20 09:00:00'",
        "closed_at": closed,
        "updated_at": "'2026-12-06 00:00:00'",
    } | cols
    return f"INSERT INTO loom.code_gh_items ({', '.join(row)}) VALUES ({', '.join(row.values())})"


def _repo() -> CodeRepo:
    """PR 1 merged (items sync and ledger), issue 2 closed after an older open row, issue
    3 tombstoned, PR 5 in the ledger alone, and another namespace's number 1."""
    merged = "'2026-12-05 09:00:00'"
    return CodeRepo(
        clickhouse_local.LocalCH(
            clickhouse_local.ddl("code_gh_items"),
            clickhouse_local.ddl("code_pr_history"),
            _item(1, "closed", merged, is_pr="1", merged_at=merged, title="'Auth'"),
            _item(2, "open", version="1"),
            _item(2, "closed", "'2026-12-04 09:00:00'", state_reason="'completed'", version="2"),
            _item(3, "closed", "'2026-12-04 09:00:00'", tombstoned_at="'2026-12-06 00:00:00'"),
            _item(1, "open", namespace="'code-gears'"),
            "INSERT INTO loom.code_pr_history (org, namespace, pr_number, title, merged_at, "
            f"opened_at) VALUES ('o', 'code-widgets', 1, 'Auth', {merged}, "
            "'2026-11-20 09:00:00'), ('o', 'code-widgets', 5, 'Ledger only', "
            "'2026-12-03 09:00:00', '1970-01-01 00:00:00')",
        )
    )


@local
@pytest.mark.asyncio
async def test_each_number_reads_its_mirror_rows_now() -> None:
    out = await _repo().item_states("o", "code-widgets", [5, 1, 2, 3, 4, 0, 1])

    assert sorted(out) == [1, 2, 5]
    assert sorted(r["src"] for r in out[1]) == ["gh", "pr"]
    gh, pr = sorted(out[1], key=lambda r: r["src"])
    assert (gh["is_pr"], gh["state"], gh["merged_at"]) == (True, "closed", "2026-12-05 09:00:00")
    assert (pr["is_pr"], pr["merged_at"], pr["closed_at"]) == (True, "2026-12-05 09:00:00", None)
    (issue,) = out[2]  # the newest version
    assert (issue["is_pr"], issue["state"], issue["state_reason"]) == (False, "closed", "completed")
    (ledger,) = out[5]
    assert (ledger["src"], ledger["title"], ledger["merged_at"]) == (
        "pr",
        "Ledger only",
        "2026-12-03 09:00:00",
    )
    # `event_refs.item_state` reads every row by the keys it expects
    assert [item_state(out[n]).state for n in (1, 2, 5)] == ["merged", "closed", "merged"]
    assert await _repo().item_states("o", "code-widgets", []) == {}
