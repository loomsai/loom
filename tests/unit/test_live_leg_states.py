"""A registration's live state across the deployment is read from the leg and breaker
audit rows of live processes: a dead process's breaker is ignored, and any live process
holding it open reads open."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.live.app import broker
from server.live.store import audit_reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_OPENED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
_LATER = datetime(2026, 12, 1, 9, 5, tzinfo=UTC)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    data: dict[str, Any] = {"outcomes": [], "heads": [], "live": [], "asked": []}

    async def outcomes_24h(org: str, namespaces: list[str] | None) -> list[dict[str, Any]]:
        data["asked"].append((org, namespaces))
        return data["outcomes"]

    async def breaker_heads(org: str, namespaces: list[str] | None) -> list[dict[str, Any]]:
        return data["heads"]

    async def read_live(ch: Any) -> list[dict[str, Any]]:
        return data["live"]

    monkeypatch.setattr(audit_reads, "outcomes_24h", outcomes_24h)
    monkeypatch.setattr(audit_reads, "breaker_heads", breaker_heads)
    monkeypatch.setattr(broker.instances, "read_live", read_live)
    return data


def _row(**kw: Any) -> dict[str, Any]:
    return {"namespace": "team", "source_id": "s1", "source_name": "docs", "engine": "native", **kw}


async def test_a_dead_process_breaker_is_ignored_and_a_live_open_one_wins(
    reads: dict[str, Any],
) -> None:
    reads["live"] = [{"host": "web-a", "pid": 10}, {"host": "web-b", "pid": 11}]
    reads["outcomes"] = [_row(outcome="searched", n=7), _row(outcome="cut_off:deadline", n=2)]
    reads["heads"] = [
        _row(instance="web-gone:9", state="open", at=_OPENED),
        _row(instance="web-a:10", state="closed", at=_OPENED),
    ]
    [state] = await broker.leg_states("acme", ["team"])
    assert (state.breaker, state.opened_at) == ("closed", None)
    assert state.outcomes_24h == {"searched": 7, "cut_off:deadline": 2}
    assert state.in_flight is None
    reads["heads"].append(_row(instance="web-b:11", state="open", at=_LATER))
    reads["heads"].append(_row(instance="web-a:10", state="half_open", at=_LATER))
    [state] = await broker.leg_states("acme", ["team"])
    assert (state.breaker, state.opened_at) == ("open", _LATER)


async def test_no_namespace_reads_nothing(reads: dict[str, Any]) -> None:
    assert await broker.leg_states("acme", []) == []
    assert reads["asked"] == []
    await broker.leg_states("acme", None)
    assert reads["asked"] == [("acme", None)]


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        return []


async def test_the_audit_reads_filter_on_the_org_and_bound_their_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    monkeypatch.setattr(audit_reads, "get_client", lambda: client)
    await audit_reads.outcomes_24h("acme", ["team"])
    await audit_reads.breaker_heads("acme", None)
    (leg_sql, leg_params), (head_sql, head_params) = client.calls
    assert "event_type = 'live.leg'" in leg_sql and "namespace IN" in leg_sql
    assert leg_params == {"org": "acme", "limit": 100_000, "namespaces": ["team"]}
    assert "event_type = 'live.breaker'" in head_sql and "namespace IN" not in head_sql
    assert head_params == {"org": "acme", "limit": 100_000}
    assert all("LIMIT {limit:UInt32}" in sql for sql, _ in client.calls)


def _leg_row(
    namespace: str, source_id: str, state: str = "", reason: str = "", *, private: bool = False
) -> str:
    subject: dict[str, Any] = {
        "source_id": source_id,
        "source_name": "docs" if source_id else "",
        "engine": "native" if source_id else "",
    }
    subject.update({"private": True} if private else {"state": state, "reason": reason})
    return (
        "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id) "
        f"VALUES ('live.leg', 'acme', '{namespace}', 'system:live', '{json.dumps(subject)}', '')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_leg_row_with_no_registration_or_outcome_is_left_out_of_the_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the day's outcomes over every namespace count the row of a leg on
    another org's registration, which goes to the caller's org with no source named, or
    the row of a leg run under private work, which holds no outcome."""
    client = LocalCH(
        ddl("audit_log"),
        _leg_row("team", "s1", "searched"),
        _leg_row("team", "s1", "cut_off", "deadline"),
        _leg_row("", "", "not_found"),
        _leg_row("team", "s2", private=True),
    )
    monkeypatch.setattr(audit_reads, "get_client", lambda: client)
    rows = await audit_reads.outcomes_24h("acme", None)
    assert sorted((r["namespace"], r["source_id"], r["outcome"], int(r["n"])) for r in rows) == [
        ("team", "s1", "cut_off:deadline", 1),
        ("team", "s1", "searched", 1),
    ]
