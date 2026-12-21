"""The loom_search response carries the answer — the reading
rule rides once per MCP session, and below-threshold padding is not served."""

from __future__ import annotations

import inspect
import time

import pytest

from server.memory.app.loom_search import fanout as loom_search_fanout
from server.transport import mcp_tools
from server.transport.mcp_runs import CallerSession, caller_session


def _session(session_id: str) -> CallerSession:
    """The session `session_id` names for the caller with no token."""
    return caller_session(None, session_id)


@pytest.fixture(autouse=True)
def _clean():
    mcp_tools._INSTRUCTED.clear()
    yield
    mcp_tools._INSTRUCTED.clear()


def _due_then_sent(session: CallerSession) -> bool:
    """Whether the rule is due for `session`, which is then marked as having it."""
    due = mcp_tools.reading_rule_due(session)
    mcp_tools.reading_rule_sent(session)
    return due


def test_the_rule_is_due_once_per_session_and_always_without_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    assert mcp_tools.reading_rule_due(_session("s1")) is True
    assert mcp_tools.reading_rule_due(_session("s1")) is True, "asking marks nothing"
    mcp_tools.reading_rule_sent(_session("s1"))
    now[0] = 101.0
    assert mcp_tools.reading_rule_due(_session("s1")) is False
    assert mcp_tools.reading_rule_due(_session("s2")) is True
    for _ in range(2):
        assert _due_then_sent(_session("")) is True
    now[0] = 100.0 + mcp_tools._INSTRUCTED.ttl_s
    assert mcp_tools.reading_rule_due(_session("s1")) is True, "expired: due again"


def test_the_cap_drops_the_least_recently_read_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_tools._INSTRUCTED, "_maxsize", 3)
    for sid in ("s0", "s1", "s2"):
        _due_then_sent(_session(sid))
    # Read again, so s1 is the one to go.
    assert _due_then_sent(_session("s0")) is False
    assert _due_then_sent(_session("new")) is True
    assert len(mcp_tools._INSTRUCTED) == 3 and _session("s1") not in mcp_tools._INSTRUCTED


def test_second_response_carries_the_pointer_not_the_rule() -> None:
    memory = {
        "reader_block": "[2026-09-19] [coffee_type] (semantic) espresso",
        "reader_instructions": "LONG RULE " * 100,
    }
    hits = [{"memory_key": "coffee_type"}]
    first = "\n".join(mcp_tools._memory_section_lines(memory, hits, 5, instructions=True))
    later = "\n".join(mcp_tools._memory_section_lines(memory, hits, 5, instructions=False))
    assert "How to read the memories below: LONG RULE" in first
    assert "LONG RULE" not in later and mcp_tools.READER_RULE_POINTER.strip() in later
    assert len(later) < len(first) / 3  # the real rule is 4,306 chars; the pointer ~180
    assert "[coffee_type]" in later, "the block itself always rides"


def test_the_tool_drops_sub_floor_padding(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.settings import settings

    assert loom_search_fanout.floor_mode() == "drop"
    monkeypatch.setattr(settings, "mcp_loom_search_floor_mode", "bogus")
    assert loom_search_fanout.floor_mode() == "drop", "an unknown value falls back to drop"
    monkeypatch.setattr(settings, "mcp_loom_search_floor_mode", "ids_only")
    assert loom_search_fanout.floor_mode() == "ids_only"
    assert "floor_mode=floor_mode()," in inspect.getsource(loom_search_fanout._memory_input)
    src = inspect.getsource(mcp_tools.search_answer)
    assert "instructions=instructions" in src and "_INSTRUCTED" not in src
    MemorySearchInput(org="o", namespace="n", agent="*", query="q", floor_mode="drop")


def test_flagged_rows_leave_the_section_when_a_real_hit_exists() -> None:
    """The calibration flags rows under its own bar, above the floor
    `drop` uses; the tool removes them. Their paragraphs leave when
    search_sections renders the block from the final rows."""
    memory = {
        "results": [
            {"memory_key": "coffee_type", "content_excerpt": "espresso"},
            {"memory_key": "fav_place", "content_excerpt": "mountain", "below_threshold": True},
            {"memory_key": "event:b88f", "content_excerpt": "Step 6/6", "below_threshold": True},
        ],
        "reader_block": "[2026-09-19] [coffee_type] (semantic) espresso\n\n[2026-09-18] [fav_place] (semantic) mountain\n\n[2026-09-18] [event:b88f] (semantic) Step 6/6",
        "candidates_total": 20,
    }
    out = loom_search_fanout.drop_flagged_hits(memory)
    assert [h["memory_key"] for h in out["results"]] == ["coffee_type"]
    assert out["below_threshold_dropped"] == 2 and out["candidates_total"] == 20
    # All flagged: an abstain-shaped answer keeps its evidence.
    all_flagged = {
        "results": [{"memory_key": "a", "below_threshold": True}],
        "reader_block": "[d] [a] x",
    }
    assert loom_search_fanout.drop_flagged_hits(all_flagged) is all_flagged
    assert loom_search_fanout.drop_flagged_hits({"results": []}) == {"results": []}
