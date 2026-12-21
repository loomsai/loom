"""The shared reply-size and budget helpers of the code ops (`server/code/domain/units.py`):
the tokenizer note, the MCP reply length, the first-fit budget fill, and the MCP bundle
budget (`server/code/domain/bundle.py`), which follows the request's reply budget and the
live ceiling."""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from server.code.domain import bundle, units
from server.code.domain.units import (
    CHARS_PER_TOKEN,
    TOKENIZER_NOTE,
    fill_budget,
    reply_chars,
    reply_max_chars,
    result_size_hint_chars,
)
from server.core.read_envelope import ReplyBudget, bind_budget
from server.settings import settings as loom_settings
from server.transport.lean_results import lean_result, tool_text


def test_the_tokenizer_note_names_every_rate_and_the_claude_margin():
    for kind, rate in CHARS_PER_TOKEN.items():
        assert f"{rate:g}" in TOKENIZER_NOTE, kind
    assert "35 %" in TOKENIZER_NOTE
    assert "o200k_base" in TOKENIZER_NOTE


def test_the_reply_limits_leave_a_margin_under_the_size_hint():
    assert loom_settings.mcp_reply_max_chars == 48_000
    assert reply_max_chars() == 48_000
    assert result_size_hint_chars() == 100_000
    assert reply_max_chars() < 50_000 < result_size_hint_chars()
    assert set(units.LARGE_REPLY_TOOLS) == {"loom_code_read", "loom_code_rename_plan", "loom_op"}


def test_a_code_reply_fits_the_request_budget_and_follows_the_live_ceiling(monkeypatch):
    with bind_budget(ReplyBudget(9_000, "call")):
        assert reply_max_chars() == 9_000
    monkeypatch.setattr(loom_settings, "mcp_reply_max_chars", 20_000)
    assert reply_max_chars() == 20_000
    assert result_size_hint_chars() == 44_000


def test_an_mcp_bundle_plans_within_the_request_reply_budget():
    default = bundle.budget_for(bundle.MCP_MAX, mcp=True)
    assert default.max_chars == 48_000 and default.effective == 12_000
    with bind_budget(ReplyBudget(9_000, "connection")):
        bound = bundle.budget_for(bundle.MCP_MAX, mcp=True)
    assert bound.max_chars == 9_000 and bound.effective == 9_000 // 4 and bound.clamped
    assert bundle.budget_for(bundle.MCP_MAX, mcp=False).max_chars is None


def test_an_mcp_bundle_follows_a_changed_ceiling_with_no_reload(monkeypatch):
    assert bundle.effective_max() == 12_000
    monkeypatch.setattr(loom_settings, "mcp_reply_max_chars", 20_000)
    assert bundle.effective_max() == 5_000
    assert bundle.budget_for(bundle.MCP_MAX, mcp=True).effective == 5_000


def test_reply_chars_bounds_the_text_block_the_transport_writes():
    """Fails when the text block of a payload is longer than `reply_chars`, in characters
    or in UTF-8 bytes: the code ops fit their replies to it."""
    ascii_ = {"path": "src/a.py", "body": 'def f():\n    return "x"\n', "count": 3, "ok": True}
    wide = {**ascii_, "path": "src/ü.py", "body": "# 日本 \U0001f600\u202e\n"}
    for payload in (ascii_, wide):
        assert lean_result(payload, {}) == payload, "nothing here for the transport to lean"
    assert reply_chars(ascii_) == len(tool_text(None, ascii_))
    text = tool_text(None, wide)
    assert len(text.encode()) < reply_chars(wide) and len(text) < reply_chars(wide)


def test_fill_budget_skips_what_does_not_fit_and_goes_on():
    kept, left = fill_budget([5, 7, 2, 1], lambda c: c, 8)
    assert kept == [5, 2, 1]
    assert left == [7]


def test_fill_budget_fills_the_floor_of_budget_times_fill():
    kept, left = fill_budget([3, 3, 3], lambda c: c, 10, fill=0.9)  # floor(9.0) = 9
    assert kept == [3, 3, 3] and left == []
    kept, left = fill_budget([3, 3, 3], lambda c: c, 10, fill=0.85)  # floor(8.5) = 8
    assert kept == [3, 3] and left == [3]


def test_fill_budget_keeps_the_input_order_in_both_lists():
    items = [("a", 4), ("b", 9), ("c", 1), ("d", 9), ("e", 2)]
    kept, left = fill_budget(items, lambda i: i[1], 10)
    assert [k for k, _ in kept] == ["a", "c", "e"]
    assert [k for k, _ in left] == ["b", "d"]


def test_a_zero_budget_keeps_only_free_items():
    assert fill_budget([0, 1, 0], lambda c: c, 0) == ([0, 0], [1])


@pytest.mark.parametrize(
    ("budget", "fill", "cost"),
    [(-1, 1.0, 1), (10, 0.0, 1), (10, 1.5, 1), (10, -0.5, 1), (10, 1.0, -1)],
)
def test_fill_budget_rejects_a_negative_budget_or_cost_and_a_bad_fill(
    budget: int, fill: float, cost: int
):
    with pytest.raises(ValueError):
        fill_budget([1, 2], lambda _: cost, budget, fill=fill)


@settings(max_examples=100, derandomize=True, database=None, print_blob=True, deadline=None)
@given(
    costs=st.lists(st.integers(min_value=0, max_value=50), max_size=30),
    budget=st.integers(min_value=0, max_value=400),
    fill=st.floats(min_value=0.01, max_value=1.0, allow_nan=False),
)
def test_fill_budget_never_passes_its_limit_and_partitions_in_order(
    costs: list[int], budget: int, fill: float
):
    items = list(enumerate(costs))  # distinct items, so order and membership are checkable
    calls: list[int] = []

    def cost(item: tuple[int, int]) -> int:
        calls.append(item[0])
        return item[1]

    kept, left = fill_budget(items, cost, budget, fill=fill)
    assert sum(c for _, c in kept) <= math.floor(budget * fill)
    assert sorted(kept + left) == items
    assert kept == [i for i in items if i in kept] and left == [i for i in items if i in left]
    assert calls == [i for i, _ in items], "cost is called once per item, in order"
    # first fit: every item left out would not fit what was left when the walk reached it
    used = 0
    limit = math.floor(budget * fill)
    for item in items:
        if item in kept:
            used += item[1]
        else:
            assert used + item[1] > limit
