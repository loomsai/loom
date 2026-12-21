"""cost.record_turns: the server prices the agent's raw usage counters."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from server.observability.cost_accumulator import is_priced, turn_cost_usd


def test_turn_cost_applies_cache_multipliers_and_the_fable_read_override() -> None:
    # opus 5: $5 / $25 per M -> 0.005 / 0.025 per 1k
    c = turn_cost_usd(
        "claude-opus-5",
        input_tokens=1000,
        output_tokens=1000,
        cache_read_tokens=1000,
        cache_creation_5m_tokens=1000,
        cache_creation_1h_tokens=1000,
    )
    assert c == pytest.approx(0.005 + 0.025 + 0.0005 + 0.00625 + 0.010)
    # fable 5.1 reads at a flat $0.25/M, not 0.1 x $10
    f = turn_cost_usd(
        "claude-fable-5-1", input_tokens=0, output_tokens=0, cache_read_tokens=1_000_000
    )
    assert f == pytest.approx(0.25)
    # fable and mythos 5.2: $8 / $40 per M, a read at a flat $0.20/M, a 1-hour write at 2 x $8
    for model in ("claude-fable-5-2", "claude-mythos-5-2"):
        assert is_priced(model)
        assert turn_cost_usd(model, input_tokens=10**6, output_tokens=10**6) == pytest.approx(48.0)
        cached = turn_cost_usd(
            model,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=10**6,
            cache_creation_1h_tokens=10**6,
        )
        assert cached == pytest.approx(0.20 + 16.0)
    assert turn_cost_usd("gpt-9-unknown", input_tokens=10**6, output_tokens=10**6) == 0.0
    assert is_priced("claude-sonnet-5") and not is_priced("gpt-9-unknown")


class _FakeCH:
    def __init__(self) -> None:
        self.rows: list[list[Any]] = []
        self.cols: list[str] = []

    async def insert(self, table, rows, *, column_names, settings=None):
        assert table == "loom.agent_turn_usage"
        self.rows.extend(rows)
        self.cols = column_names


def test_handler_prices_rows_and_reports_unpriced_models() -> None:
    from server.insights.api.models_cost import CostRecordTurnsInput
    from server.insights.app import cost as h

    fake = _FakeCH()

    class _Client:
        client = fake

        async def query_all(self, sql, params=None):
            return []

    inp = CostRecordTurnsInput(
        org="o",
        namespace="n",
        agent="claude",
        session_id="s1",
        consumer="claude-code",
        turns=[
            {
                "message_id": "m1",
                "model": "claude-fable-5-1",
                "input_tokens": 2,
                "cache_read_tokens": 29592,
                "cache_creation_1h_tokens": 16146,
                "output_tokens": 292,
                "turn_at": "2026-09-11T17:00:00.000Z",
            },
            {
                "message_id": "m2",
                "model": "mystery-model",
                "input_tokens": 100,
                "output_tokens": 10,
            },
        ],
    )
    with patch.object(h, "get_client", return_value=_Client()):
        out = asyncio.run(h.handle_cost_record_turns(inp))
    assert out.recorded == 2 and out.priced == 1 and out.unpriced_models == ["mystery-model"]
    expected = (
        2 / 1000 * 0.010 + 29592 / 1000 * 0.00025 + 16146 / 1000 * 0.010 * 2.0 + 292 / 1000 * 0.050
    )
    assert out.cost_usd == pytest.approx(round(expected, 6))
    by = dict(zip(fake.cols, fake.rows[0], strict=True))
    assert by["session_id"] == "s1" and by["message_id"] == "m1" and by["priced"] is True
    assert by["cache_creation_1h_tokens"] == 16146 and by["turn_at"].year == 2026
    by2 = dict(zip(fake.cols, fake.rows[1], strict=True))
    assert by2["priced"] is False and by2["cost_usd"] == 0.0


def test_a_turn_dated_in_the_future_is_stored_as_sent_and_reported() -> None:
    # A replay must land in the same run, so the turn keeps its own time.
    from datetime import UTC, datetime, timedelta

    from server.insights.api.models_cost import CostRecordTurnsInput
    from server.insights.app import cost as h

    fake = _FakeCH()

    class _Client:
        client = fake

    ahead = datetime.now(UTC) + timedelta(hours=1)
    # A second ahead is ordinary skew and is not counted.
    skewed = datetime.now(UTC) + timedelta(seconds=1)
    inp = CostRecordTurnsInput(
        org="o",
        namespace="n",
        session_id="s1",
        turns=[
            {"message_id": "m1", "model": "claude-opus-5-5", "turn_at": ahead.isoformat()},
            {"message_id": "m2", "model": "claude-opus-5-5", "turn_at": skewed.isoformat()},
        ],
    )
    with patch.object(h, "get_client", return_value=_Client()):
        out = asyncio.run(h.handle_cost_record_turns(inp))
    by = dict(zip(fake.cols, fake.rows[0], strict=True))
    assert by["turn_at"] == ahead and out.turns_dated_ahead == 1


def test_a_turn_without_a_time_keeps_the_one_it_is_recorded_with() -> None:
    from datetime import UTC, datetime

    from server.insights.api.models_cost import CostRecordTurnsInput
    from server.insights.app import cost as h

    fake = _FakeCH()
    recorded = datetime(2026, 10, 15, 12, 0, 0, 500000)  # naive UTC, as ClickHouse reads it
    asked: list[str] = []

    class _Client:
        client = fake

        async def query_all(self, sql, params=None):
            asked.extend(params["ids"])
            return [{"message_id": "m1", "recorded_at": recorded}]

    client = _Client()
    inp = CostRecordTurnsInput(
        org="o",
        namespace="n",
        session_id="s1",
        turns=[
            {"message_id": "m1", "model": "claude-opus-5-5"},
            {"message_id": "m2", "model": "claude-opus-5-5", "turn_at": "not a time"},
            {"message_id": "m3", "model": "claude-opus-5-5", "turn_at": "2026-10-15T13:00:00Z"},
            # Parses, but its offset takes it before year 1.
            {
                "message_id": "m4",
                "model": "claude-opus-5-5",
                "turn_at": "0001-01-01T00:00:00+01:00",
            },
        ],
    )
    with patch.object(h, "get_client", return_value=client):
        asyncio.run(h.handle_cost_record_turns(inp))
    rows = [dict(zip(fake.cols, row, strict=True)) for row in fake.rows]
    at = {r["message_id"]: r["turn_at"] for r in rows}
    assert asked == ["m1", "m2", "m4"]  # only the turns that came without a time
    assert at["m1"] == recorded.replace(tzinfo=UTC)
    # Never recorded before: now.
    assert abs((datetime.now(UTC) - at["m2"]).total_seconds()) < 60
    assert abs((datetime.now(UTC) - at["m4"]).total_seconds()) < 60
    assert at["m3"] == datetime(2026, 10, 15, 13, tzinfo=UTC)


def test_a_failed_lookup_dates_an_undated_turn_now() -> None:
    from datetime import UTC, datetime

    from server.insights.api.models_cost import CostRecordTurnsInput
    from server.insights.app import cost as h

    fake = _FakeCH()

    class _Client:
        client = fake

        async def query_all(self, sql, params=None):
            raise RuntimeError("ch down")

    inp = CostRecordTurnsInput(
        org="o",
        namespace="n",
        session_id="s1",
        turns=[{"message_id": "m1", "model": "claude-opus-5-5"}],
    )
    with patch.object(h, "get_client", return_value=_Client()):
        out = asyncio.run(h.handle_cost_record_turns(inp))
    by = dict(zip(fake.cols, fake.rows[0], strict=True))
    assert out.recorded == 1
    assert abs((datetime.now(UTC) - by["turn_at"]).total_seconds()) < 60


def test_handler_write_failure_records_nothing() -> None:
    from server.insights.api.models_cost import CostRecordTurnsInput
    from server.insights.app import cost as h

    class _Boom:
        async def insert(self, *a, **k):
            raise RuntimeError("ch down")

    class _Client:
        client = _Boom()

        async def query_all(self, sql, params=None):
            return []

    inp = CostRecordTurnsInput(
        org="o",
        namespace="n",
        session_id="s1",
        turns=[{"message_id": "m", "model": "claude-opus-5", "input_tokens": 1}],
    )
    with patch.object(h, "get_client", return_value=_Client()):
        out = asyncio.run(h.handle_cost_record_turns(inp))
    assert out.recorded == 0


def test_agent_summary_groups_and_totals_from_the_ledger() -> None:
    from datetime import date

    from server.insights.api.models_cost import CostAgentSummaryInput
    from server.insights.app import cost as h

    captured: dict[str, Any] = {}

    class _CH:
        async def query_all(self, sql, params=None):
            captured["sql"] = sql
            captured["params"] = params
            return [
                {
                    "model": "claude-fable-5-1",
                    "turns": 12,
                    "sessions": 3,
                    "input_tokens": 100,
                    "cache_read_tokens": 90000,
                    "cache_write_tokens": 16146,
                    "output_tokens": 2000,
                    "cost_usd": 0.445,
                    "unpriced_turns": 0,
                },
                {
                    "model": "mystery",
                    "turns": 2,
                    "sessions": 1,
                    "input_tokens": 10,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 5,
                    "cost_usd": 0.0,
                    "unpriced_turns": 2,
                },
            ]

    with patch.object(h, "get_client", return_value=_CH()):
        out = asyncio.run(
            h.handle_cost_agent_summary(
                CostAgentSummaryInput(
                    org="o",
                    namespace="n",
                    from_date=date(2026, 9, 1),
                    to_date=date(2026, 9, 11),
                    consumer="claude-code",
                )
            )
        )
    assert "FROM loom.agent_turn_usage FINAL" in captured["sql"]
    assert "GROUP BY model" in captured["sql"] and "consumer = {consumer:String}" in captured["sql"]
    assert captured["params"]["ns"] == "n" and captured["params"]["consumer"] == "claude-code"
    assert [r.model for r in out.rows] == ["claude-fable-5-1", "mystery"]
    assert out.total_turns == 14 and out.unpriced_turns == 2
    assert out.total_cost_usd == pytest.approx(0.445)
    assert out.rows[0].cache_write_tokens == 16146 and out.rows[0].namespace is None


def test_a_well_formed_prompt_id_is_kept() -> None:
    from server.insights.api.models_cost import TurnUsage

    assert TurnUsage(message_id="m", model="m", prompt_id="p-1").prompt_id == "p-1"


@pytest.mark.parametrize("value", ["x" * 129, "a b", 7, None])
def test_a_malformed_prompt_id_is_dropped_not_refused(value: Any) -> None:
    from server.insights.api.models_cost import TurnUsage

    assert TurnUsage(message_id="m", model="m", prompt_id=value).prompt_id == ""


def test_reasoning_over_the_output_is_stored_as_zero_and_counted() -> None:
    from server.insights.api.models_cost import CostRecordTurnsInput
    from server.insights.app import cost as h
    from server.insights.store.cost import TURN_USAGE_COLUMNS

    fake = _FakeCH()

    class _Client:
        client = fake

    at = "2026-10-15T13:00:00Z"
    inp = CostRecordTurnsInput(
        org="o",
        namespace="n",
        session_id="s1",
        turns=[
            {
                "message_id": "m1",
                "model": "claude-opus-5-5",
                "output_tokens": 4,
                "reasoning_tokens": 5,
                "prompt_id": "p-1",
                "turn_at": at,
            },
            {
                "message_id": "m2",
                "model": "claude-opus-5-5",
                "output_tokens": 5,
                "reasoning_tokens": 5,
                "prompt_id": "p-1",
                "turn_at": at,
            },
            {"message_id": "m3", "model": "claude-opus-5-5", "output_tokens": 9, "turn_at": at},
        ],
    )
    with patch.object(h, "get_client", return_value=_Client()):
        out = asyncio.run(h.handle_cost_record_turns(inp))
    assert (out.recorded, out.reasoning_dropped) == (3, 1)
    assert fake.cols == list(TURN_USAGE_COLUMNS) and fake.cols[-2:] == [
        "prompt_id",
        "reasoning_tokens",
    ]
    stored = [row[-2:] for row in fake.rows]
    assert stored == [["p-1", 0], ["p-1", 5], ["", 0]]
    # The output tokens and the price stay as sent: reasoning is inside them.
    by = dict(zip(fake.cols, fake.rows[0], strict=True))
    assert by["output_tokens"] == 4
    assert by["cost_usd"] == round(
        turn_cost_usd("claude-opus-5-5", input_tokens=0, output_tokens=4), 6
    )


def _summary(group_by: list[str], rows: list[dict[str, Any]]) -> tuple[str, Any]:
    from datetime import date

    from server.insights.api.models_cost import CostAgentSummaryInput
    from server.insights.app import cost as h

    captured: dict[str, str] = {}

    class _CH:
        async def query_all(self, sql, params=None):
            captured["sql"] = sql
            return rows

    inp = CostAgentSummaryInput(
        org="o",
        namespace="n",
        from_date=date(2026, 9, 1),
        to_date=date(2026, 9, 11),
        group_by=group_by,
    )
    with patch.object(h, "get_client", return_value=_CH()):
        out = asyncio.run(h.handle_cost_agent_summary(inp))
    return captured["sql"], out


def test_agent_summary_groups_by_the_prompt_with_undeclared_ids_folded() -> None:
    row = {"turn_prompt": "p-1", "turns": 2, "sessions": 1, "reasoning_tokens": 7}
    sql, out = _summary(["prompt_id", "model"], [{**row, "model": "claude-opus-5-5"}])
    assert "if(prompt_id IN ('', '-'), '', prompt_id) AS turn_prompt" in sql
    assert "GROUP BY turn_prompt, model" in sql
    assert "FROM loom.agent_turn_usage FINAL" in sql
    assert "sum(toUInt64(reasoning_tokens))" in sql
    assert [(r.prompt_id, r.model, r.turns, r.reasoning_tokens) for r in out.rows] == [
        ("p-1", "claude-opus-5-5", 2, 7)
    ]


def test_agent_summary_names_the_prompt_only_when_grouped_by_it() -> None:
    sql, out = _summary(["model"], [{"model": "m", "turn_prompt": "p-1", "turns": 1}])
    assert "turn_prompt" not in sql and "GROUP BY model" in sql
    assert out.rows[0].prompt_id is None and out.rows[0].reasoning_tokens == 0
