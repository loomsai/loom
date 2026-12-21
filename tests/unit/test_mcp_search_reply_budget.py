"""A `loom_search` reply fitted to its budget over MCP: both its text and its structured
block fit, the text names only the hits the reply carries (a cut drops the reader block,
which was rendered from every memory hit) and says what the cut left out, the reading rule
and a marked call's flag are counted in every measure, and the rule marks the session only
when the answer sent carries it."""

from __future__ import annotations

import copy
import re
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.domain.units import reply_chars
from server.core import request_work
from server.core.read_envelope import Coverage, LegCoverage
from server.memory.app.ask.reader_render import render_reader_block
from server.memory.app.loom_search import handler as handler_mod
from server.transport import mcp_tools
from server.transport.mcp_runs import caller_session
from tests.unit.test_loom_search_mcp_render import _make_harness, _principal

_RULE = "Read each memory below and cite its key in brackets. " * 30
_HEAD = "How to read the memories below:"


def _answer(n: int, size: int) -> dict[str, Any]:
    """A search answer of `n` memory hits of about `size` characters each, read as a
    reader block with its rule."""
    hits = [
        {
            "memory_key": f"note-{i:02d}",
            "memory_type": "preference",
            "content_excerpt": f"entry {i}: " + "harbor lantern quartz " * (size // 22),
            "rank_score": round(0.9 - i / 100, 2),
            "source": "fact",
            "namespace": "alice",
            "valid_at": "2026-03-02T00:00:00",
        }
        for i in range(n)
    ]
    block = render_reader_block(copy.deepcopy(hits), "q")
    return {
        "memory": {
            "results": hits,
            "abstain": False,
            "reader_block": block,
            "reader_instructions": _RULE,
        },
        "knowledge": {"results": []},
        "profile": {"results": []},
        "conversations": {"results": []},
    }


@pytest.fixture
def search(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, dict[str, Any], list[Any]]]:
    """`loom_search` over MCP answering `held["payload"]`, and the `instructions` flag of
    each render of its answer."""
    call, _ = _make_harness(monkeypatch)
    held: dict[str, Any] = {"payload": _answer(12, 900)}

    async def sections(plan: Any, deadline: Any) -> tuple[dict[str, Any], Coverage]:
        payload = copy.deepcopy(held["payload"])
        cov = Coverage(complete=True, summary="")
        for name in ("memory", "knowledge"):
            hits = len(payload[name]["results"])
            if name == "memory" or hits:
                cov.legs.append(LegCoverage(leg=name, state="searched", hits=hits))
        return payload, cov

    monkeypatch.setattr(handler_mod, "search_sections", sections)
    renders: list[Any] = []
    real = mcp_tools.search_answer

    def counted(*args: Any, **kwargs: Any) -> dict[str, Any]:
        renders.append(kwargs.get("instructions"))
        return real(*args, **kwargs)

    monkeypatch.setattr(mcp_tools, "search_answer", counted)
    yield call, held, renders
    mcp_tools._INSTRUCTED.clear()


def _due(session: str) -> bool:
    return mcp_tools.reading_rule_due(caller_session(_principal(), session))


def test_a_cut_serves_a_memory_hit_and_its_text_names_only_the_served_keys(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    call, _, renders = search
    result = call("s1", {"query": "q", "top_k": 12, "reply_chars": 3_000}, "full")
    assert result["isError"] is False
    text, structured = result["content"][0]["text"], result["structuredContent"]
    assert len(text) <= 3_000 and reply_chars(structured) <= 3_000
    served = [hit["memory_key"] for hit in structured["memory"]["results"]]
    assert served == [f"note-{i:02d}" for i in range(len(served))] and served
    assert set(re.findall(r"note-\d\d", text)) == set(served)
    assert structured["cut"]["dropped"] == 12 - len(served)
    # The block and its rule left with the hits it was rendered from.
    assert _HEAD not in text and mcp_tools.READER_RULE_POINTER.strip() not in text
    assert _due("s1"), "a session marked as told a rule it was not sent"
    # The first render, the skeleton and the result, each with the rule decided once.
    assert len(renders) == 3 and set(renders) == {True}


def test_the_reading_rule_is_measured_and_marks_the_session_once_it_is_sent(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    call, held, renders = search
    held["payload"] = _answer(3, 300)
    first = call("s2", {"query": "q"}, "full")["content"][0]["text"]
    assert _HEAD in first and not _due("s2")
    later = call("s2", {"query": "q"}, "full")["content"][0]["text"]
    assert _HEAD not in later and mcp_tools.READER_RULE_POINTER.strip() in later
    assert len(later) < len(first)

    # Within the budget with the pointer, past it with the rule: a session the rule is due
    # for is fitted with the rule counted, and is not marked by an answer without it.
    renders.clear()
    budget = len(first) - 10
    result = call("s3", {"query": "q", "reply_chars": budget}, "full")
    text = result["content"][0]["text"]
    assert len(text) <= budget and reply_chars(result["structuredContent"]) <= budget
    assert result["structuredContent"]["cut"]["dropped"] >= 1
    assert _HEAD not in text and _due("s3")
    assert set(renders) == {True}


def _documents(n: int, size: int) -> list[dict[str, Any]]:
    return [
        {
            "source_uri": f"doc://acme/guide-{i}",
            "chunk_idx": 0,
            "revision": 1,
            "namespace": "alice",
            "content": "harbor guide text " * (size // 18),
            "score": 0.5,
        }
        for i in range(n)
    ]


def test_a_cut_answers_text_names_the_cut_and_counts_what_it_left_out(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    """A section the cut emptied or shortened is counted with the hits it lost, never as a
    true count, and a line names the cut and how to narrow the call."""
    call, held, _ = search
    held["payload"] = _answer(6, 900)
    held["payload"]["knowledge"] = {"results": _documents(4, 600)}
    result = call("s4", {"query": "q", "top_k": 6, "reply_chars": 4_000}, "full")
    text, structured = result["content"][0]["text"], result["structuredContent"]
    served = len(structured["memory"]["results"])
    assert 0 < served < 6 and not (structured.get("knowledge") or {}).get("results")
    assert f"{served} memory ({6 - served} more cut), 0 knowledge (4 more cut) hit" in text
    dropped = structured["cut"]["dropped"]
    assert dropped == 10 - served
    assert (
        f"Cut to fit its reply_chars: {dropped} hits left out. "
        "Narrow the call with top_k or sections or bodies."
    ) in text
    assert "guide-" not in text, "a document hit the reply left out was named"


def test_an_answer_that_is_not_cut_names_no_cut(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    call, held, _ = search
    held["payload"] = _answer(2, 200)
    text = call("s5", {"query": "q"}, "full")["content"][0]["text"]
    assert "Cut to fit" not in text and "more cut" not in text


def test_a_marked_calls_flag_is_measured_with_its_answer(
    search: tuple[Any, dict[str, Any], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marked call's flag rides in the structured block and as a leading text block: an
    answer that lands exactly on the budget without it is cut to fit with it."""
    call, held, _ = search
    held["payload"] = _answer(4, 300)
    plain = call("m1", {"query": "q"}, "full")
    budget = max(len(plain["content"][0]["text"]), reply_chars(plain["structuredContent"]))
    assert "cut" not in plain["structuredContent"]
    monkeypatch.setattr(request_work, "mirror_marked", lambda: True)
    marked = call("m2", {"query": "q", "reply_chars": budget}, "full")
    flag, block = marked["content"]
    structured = marked["structuredContent"]
    assert flag["text"] == '{"mirrored": true}' and next(iter(structured)) == "mirrored"
    assert len(flag["text"]) + len(block["text"]) <= budget
    assert reply_chars(structured) <= budget
    assert structured["cut"]["dropped"] >= 1
