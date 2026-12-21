"""A code op is one `pg_registry.landing` block, which answers `PublicationPending` when a
delivery it waits for is still owed. `landing_keeps` returns an answer that reports work
left undone instead, an op that raises answers its own error, and under ClickHouse-only a
code op sends no Postgres statement."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import pg, pg_lease, pg_mirrors, pg_registry


@pytest.fixture
def owed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The deliveries still owed by (org, seq), and each poll of them."""
    state: dict[str, Any] = {"owed": set(), "polls": []}

    async def fetchval(sql: str, org: str, seqs: list[int]) -> int:
        assert sql.startswith("SELECT count(*) FROM loom.mirror_deliveries WHERE org = $1")
        state["polls"].append((org, sorted(seqs)))
        return sum((org, s) in state["owed"] for s in seqs)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetchval", fetchval)
    monkeypatch.setattr(pg_mirrors.settings, "pg_mirror_wait_s", 0.05)
    monkeypatch.setattr(pg_mirrors, "POLL_S", 0.01)
    return state


async def test_an_owed_row_answers_publication_pending_after_every_step(
    owed: dict[str, Any],
) -> None:
    owed["owed"].add(("acme", 2))
    steps: list[str] = []

    @pg_registry.landing()
    async def op() -> None:
        await pg_registry.land({"acme": [2]})
        steps.append("ran")

    with pytest.raises(pg_lease.PublicationPending):
        await op()
    assert steps == ["ran"]


async def test_an_answer_that_reports_work_left_undone_is_returned_when_the_wait_runs_out(
    owed: dict[str, Any],
) -> None:
    owed["owed"].add(("acme", 2))

    @pg_registry.landing_keeps(lambda answer: answer == "partly done")
    async def op(answer: str) -> str:
        await pg_registry.land({"acme": [2]})
        return answer

    assert await op("partly done") == "partly done"
    with pytest.raises(pg_lease.PublicationPending):
        await op("done")
    owed["owed"].clear()
    assert await op("done") == "done"


async def test_an_op_that_keeps_undone_answers_and_raises_waits_on_nothing(
    owed: dict[str, Any],
) -> None:
    owed["owed"].add(("acme", 1))

    @pg_registry.landing_keeps(lambda answer: True)
    async def op() -> str:
        await pg_registry.land({"acme": [1]})
        raise LookupError("its own error")

    with pytest.raises(LookupError):
        await op()
    assert owed["polls"] == []


async def test_a_clickhouse_only_code_op_writes_clickhouse_and_sends_no_postgres_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.store.index.code_repos import CodeReposMixin

    def refuse(*a: Any, **k: Any) -> Any:
        raise AssertionError("no Postgres statement under ClickHouse-only")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchrow", "fetchval", "execute", "transaction"):
        monkeypatch.setattr(pg, name, refuse)
    monkeypatch.setattr(pg_mirrors, "landed", refuse)

    class _CH:
        def __init__(self) -> None:
            self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
            self.executed: list[str] = []

        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            self.inserted.append((table, rows))

        async def query_one(self, sql: str, *_a: Any, **_k: Any) -> dict[str, Any]:
            return {"n": 1}

        async def execute(self, sql: str, *_a: Any, **_k: Any) -> None:
            self.executed.append(sql)

    ch = _CH()
    repos = CodeReposMixin(ch)  # type: ignore[arg-type]
    row = {"org": "acme", "namespace": "code-a", "classification": "restricted", "active": True}

    @pg_registry.landing_keeps(lambda answer: False)
    async def op() -> str:
        await repos.insert_code_repo_row(row)
        assert await repos.deactivate_code_repo("acme", "code-b")
        return "answer"

    assert await op() == "answer"
    assert ch.inserted == [("loom.code_repos", [row])]
    assert len(ch.executed) == 1 and "INSERT INTO loom.code_repos" in ch.executed[0]


def test_the_code_ops_keep_an_answer_that_reports_work_left_undone() -> None:
    from server.code.api.models_repos import (
        CodeRepoAddOutput,
        CodeRepoRemoveAllOutput,
        CodeRepoRemoveRefused,
    )
    from server.code.app import repo_admin

    add = CodeRepoAddOutput(
        org="o", namespace="n", repo="r", branch="main", join_policy="open", classification=""
    )
    assert not repo_admin._skipped_branches(add)
    add.skipped.append({"branch": "dev", "reason": "the org's repository quota is reached"})
    assert repo_admin._skipped_branches(add)

    removal = CodeRepoRemoveAllOutput(org="o", repo="r")
    refused = CodeRepoRemoveRefused(namespace="n", branch="b", code="X", message="m")
    removal.refused.append(refused)
    assert not repo_admin._retired_not_erased(removal)
    refused.retired = True
    assert repo_admin._retired_not_erased(removal)
