"""The Flow page's tool activity is per namespace, writes
count every way an agent populates a namespace, and a cross-namespace recall
is a read that actually fanned out."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.app.me_routes import (
    _SHARING_RECALL_OPS,
    _SHARING_WRITE_OPS,
    _fold_sharing_agent_rows,
    _sharing_agent_statement,
)
from server.operations.registry import ALL_OPERATIONS


def test_sharing_ops_are_registry_ops_and_cover_the_real_write_paths() -> None:
    names = {op.name for op in ALL_OPERATIONS}
    assert set(_SHARING_WRITE_OPS) <= names
    assert set(_SHARING_RECALL_OPS) <= names
    # the plugins' capture path, a seeded namespace, typed records, knowledge
    for op in (
        "observe.record",
        "memory.set_from_messages",
        "memory.record.write",
        "knowledge.add",
    ):
        assert op in _SHARING_WRITE_OPS
    assert not set(_SHARING_WRITE_OPS) & set(_SHARING_RECALL_OPS)


def _row(agent: str, namespace: str, writes: int, recalls: int, cross: int = 0, **pack: Any) -> Any:
    """One row of the per-agent statement; with no `pack` no pack row recorded a size, and
    the median over no rows is the NaN ClickHouse answers."""
    return {
        "agent": agent,
        "namespace": namespace,
        "writes": writes,
        "recalls": recalls,
        "cross_ns": cross,
        "pack_rows": 0,
        "pack_tokens_p50": float("nan"),
        "other_namespaces_tokens_max": 0,
        "taken_up_memories_tokens_max": 0,
        **pack,
    }


_SIZED = {
    "pack_rows": 3,
    "pack_tokens_p50": 1210.4,
    "other_namespaces_tokens_max": 400,
    "taken_up_memories_tokens_max": 0,
}


def test_fold_keeps_namespace_rows_and_sums_per_agent() -> None:
    rows = [
        _row("-", "code-clickhouse", 0, 44000),
        _row("claude-code", "team", 12, 30, 4, **_SIZED),
        _row("claude-code", "code-clickhouse", 0, 5),
    ]
    agents, per_ns = _fold_sharing_agent_rows(rows)
    assert per_ns[1] == {
        "agent": "claude-code",
        "namespace": "team",
        "writes": 12,
        "recalls": 30,
        "cross_namespace_recalls": 4,
        "pack_tokens_p50": 1210,
        "other_namespaces_tokens_max": 400,
        "taken_up_memories_tokens_max": 0,
    }
    assert agents == [
        {"agent": "-", "writes": 0, "recalls": 44000, "cross_namespace_recalls": 0},
        {"agent": "claude-code", "writes": 12, "recalls": 35, "cross_namespace_recalls": 4},
    ]


def test_pack_events_do_not_change_the_agent_or_recall_counts() -> None:
    """Fails when `context.pack` counts as a write or a recall, when a count is not
    conditional on its own op list, or when an agent whose only rows are packs gains a
    row (the `HAVING` is gone)."""
    assert "context.pack" not in {*_SHARING_WRITE_OPS, *_SHARING_RECALL_OPS}
    sql = " ".join(_sharing_agent_statement("SELECT 'team'").split())
    assert "countIf(operation IN {wops:Array(String)}) AS writes" in sql
    assert "countIf(operation IN {rops:Array(String)}) AS recalls" in sql
    assert (
        "countIf(operation IN {rops:Array(String)} AND args['namespace_scope']"
        " IN {cross:Array(String)}) AS cross_ns" in sql
    )
    assert "GROUP BY agent, namespace HAVING writes + recalls > 0 ORDER BY" in sql
    # The pack rows are read only where the statement names the operation.
    assert (
        "(operation IN {wops:Array(String)} OR operation IN {rops:Array(String)}"
        " OR operation = 'context.pack')" in sql
    )
    assert "AND success = true" in sql and "namespace IN (SELECT 'team')" in sql


def test_rows_without_the_key_do_not_lower_the_median() -> None:
    """Fails when the median takes a pack row that recorded no size as zero, or the fold
    answers a number where no pack row of the agent and namespace recorded one."""
    sql = " ".join(_sharing_agent_statement("SELECT 'team'").split())
    held = "operation = 'context.pack' AND mapContains(args, 'out_pack_tokens')"
    assert f"countIf({held}) AS pack_rows" in sql
    assert (
        f"quantileIf(0.5)(toUInt32OrZero(args['out_pack_tokens']), {held}) AS pack_tokens_p50"
        in sql
    )
    _, [unsized, sized] = _fold_sharing_agent_rows(
        [
            # Pack rows of a build that records no size: the section maxima are 0 there.
            _row("codex", "team", 1, 2),
            _row("claude-code", "team", 1, 1, **{**_SIZED, "pack_tokens_p50": 0.0}),
        ]
    )
    figures = ("pack_tokens_p50", "other_namespaces_tokens_max", "taken_up_memories_tokens_max")
    assert [unsized[f] for f in figures] == [None, None, None]
    # A recorded size of zero is a number, not "not recorded".
    assert [sized[f] for f in figures] == [0, 400, 0]


def test_the_figures_stay_on_the_namespace_rows() -> None:
    """Fails when a row summed across namespaces carries a pack figure: a median is not
    summed."""
    agents, per_ns = _fold_sharing_agent_rows(
        [_row("claude-code", "team", 1, 1, **_SIZED), _row("claude-code", "home", 2, 2, **_SIZED)]
    )
    assert [set(a) for a in agents] == [{"agent", "writes", "recalls", "cross_namespace_recalls"}]
    assert all(r["pack_tokens_p50"] == 1210 for r in per_ns)


def test_fold_of_nothing_is_two_empty_lists() -> None:
    assert _fold_sharing_agent_rows([]) == ([], [])


class _GrantsCH:
    """`local` granted to the single user, `team` to someone else; no activity."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        if "SELECT namespace, role, granted_at" in sql:
            assert params is not None and params["subs"] == ["you"]
            return [{"namespace": "local", "role": "admin", "granted_at": "2026-01-01"}]
        if "any(role)" in sql:
            return [
                {"namespace": "local", "role": "admin", "granted_at": "2026-01-01"},
                {"namespace": "team", "role": "admin", "granted_at": "2026-01-01"},
            ]
        if "uniqExact(subject)" in sql:
            return [{"namespace": "local", "members": 1}]
        return []


def test_the_single_user_sees_its_quiet_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the Sharing page of a server without sign-in drops a namespace the single
    user holds a grant on because it had little recent activity, or lists another
    subject's namespace from the whole org's grants."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.identity.app import me_callers
    from server.identity.app.me_routes import me_router
    from server.settings import settings

    ch = _GrantsCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def aliases(org: str, subject: str) -> list[str]:
        return [subject]

    monkeypatch.setattr(me_callers, "subject_aliases_of", aliases)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(settings, "auth_required", False)
    app = FastAPI()
    app.include_router(me_router)
    answer = TestClient(app).get("/v1/me/sharing-summary")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["subject"] == "you"
    assert [n["namespace"] for n in body["namespaces"]] == ["local"]
    assert body["totals"]["namespaces"] == 1
    assert not any("test-suite" in sql for sql in ch.sql)


def test_a_taken_up_search_counts_as_a_search_across_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the summary's cross-namespace count compares the recorded scope with one
    literal, so a `taken_up` search is counted as a plain recall."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.identity.app import me_callers
    from server.identity.app.me_routes import me_router
    from server.settings import settings

    sent: list[tuple[str, dict[str, Any]]] = []

    class _Recording(_GrantsCH):
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            sent.append((sql, dict(params or {})))
            return await super().query_all(sql, params)

    ch = _Recording()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def aliases(org: str, subject: str) -> list[str]:
        return [subject]

    monkeypatch.setattr(me_callers, "subject_aliases_of", aliases)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(settings, "auth_required", False)
    app = FastAPI()
    app.include_router(me_router)
    assert TestClient(app).get("/v1/me/sharing-summary").status_code == 200
    [(sql, params)] = [(s, p) for s, p in sent if "AS cross_ns" in s]
    assert "args['namespace_scope'] IN {cross:Array(String)}" in sql
    assert "'all_mine'" not in sql
    assert params["cross"] == ["all_mine", "taken_up"]
