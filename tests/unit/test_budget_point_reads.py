"""The single-namespace cost-cap reads: `namespace_over_cap` and
`namespace_budget_ratio` answer from the same cap and 24 h spend."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core.ttl_cache import clear_all
from server.observability import budget
from tests.unit.budget_fake import spend_rows


class _CH:
    def __init__(self, cap: float | None, spent: float, *, boom: bool = False) -> None:
        self.cap, self.spent, self.boom = cap, spent, boom
        self.statements: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if self.boom:
            raise RuntimeError("ch down")
        self.statements.append(sql)
        policy = None if self.cap is None else {"daily_cost_cap_usd": self.cap}
        return spend_rows(("o", "n"), params, policy=policy, ops={"": self.spent})


def _read(monkeypatch: pytest.MonkeyPatch, ch: _CH, default_cap: float) -> tuple[bool, float]:
    from server.settings import settings

    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(settings, "default_daily_cost_cap_usd", default_cap)
    clear_all()  # each pair of checks reads as a new process does
    over = asyncio.run(budget.namespace_over_cap("o", "n"))
    ratio = asyncio.run(budget.namespace_budget_ratio("o", "n"))
    return over, ratio


def test_the_caps_and_the_spend_are_one_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH(cap=0.0, spent=99.0)
    assert _read(monkeypatch, ch, default_cap=0.0) == (False, 0.0)
    [sql] = ch.statements
    assert "FROM loom.namespaces FINAL" in sql and "FROM loom.agent_spend_hourly" in sql


def test_namespace_cap_wins_over_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _read(monkeypatch, _CH(cap=2.0, spent=1.0), default_cap=100.0) == (False, 0.5)
    assert _read(monkeypatch, _CH(cap=2.0, spent=2.0), default_cap=100.0) == (True, 1.0)


def test_default_cap_applies_without_a_namespace_row(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _read(monkeypatch, _CH(cap=None, spent=3.0), default_cap=2.0) == (True, 1.5)


def test_a_read_error_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _read(monkeypatch, _CH(cap=1.0, spent=5.0, boom=True), default_cap=1.0) == (False, 0.0)


def test_a_failed_read_is_under_the_cap_unless_the_caller_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request keeps working through a budget-read blip; a background spender (the
    conflict resolver) stops paying instead."""
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH(cap=1.0, spent=0.0, boom=True))
    assert asyncio.run(budget.namespace_over_cap("o", "n")) is False
    assert asyncio.run(budget.namespace_over_cap("o", "n", fail_open=False)) is True

    class Boom:
        async def query_all(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("ch down")

    pairs = [("o", "n")]
    assert asyncio.run(budget.namespaces_over_cap(pairs, ch=Boom())) == {("o", "n"): False}
    over = asyncio.run(budget.namespaces_over_cap(pairs, fail_open=False, ch=Boom()))
    assert over == {("o", "n"): True}
