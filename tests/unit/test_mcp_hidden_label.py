"""loom_search prints a hidden-text label under a knowledge hit whose passage the original
hid (`mcp_tools.search_answer`), and the lean result keeps `hidden` only when it says
something (`lean_results.lean_knowledge_hits`).

An MCP call never reads a passage left out of agent reads (`include_hidden` is refused
over MCP), so the label an agent sees is a hidden slide's or sheet's. A defect these fail
on: a hit from a hidden slide shown as ordinary text, a label line under every hit, and
an empty `hidden` spent on every lean hit. CH-free.
"""

from __future__ import annotations

from typing import Any

from server.knowledge.api.models_knowledge import _SearchHit
from server.transport import mcp_tools
from server.transport.lean_results import lean_knowledge_hits


def _hit(**over: Any) -> _SearchHit:
    base: dict[str, Any] = {
        "source_uri": "decks/q3.pptx",
        "chunk_idx": 0,
        "content": "Margins fell in the north.",
        "tags": [],
        "distance": 0.4,
        "similarity": 0.6,
    }
    return _SearchHit(**{**base, **over})


def _lines(*hits: _SearchHit) -> list[str]:
    payload = {
        "memory": {"results": []},
        "knowledge": {"results": [h.model_dump() for h in hits]},
        "profile": {"results": []},
        "conversations": {"results": []},
    }
    answer = mcp_tools.search_answer(payload, {"query": "margins"}, "team", "")
    return answer["content"][0]["text"].splitlines()


def test_a_hit_from_a_hidden_slide_is_followed_by_its_label() -> None:
    lines = _lines(_hit(hidden="hidden_slide"), _hit(source_uri="notes.md"))

    at = next(i for i, line in enumerate(lines) if "[decks/q3.pptx]" in line)
    assert lines[at + 1] == "    [hidden in the original: hidden slide]"
    after = next(i for i, line in enumerate(lines) if "[notes.md]" in line)
    assert "hidden in the original" not in " ".join(lines[after:])


def test_a_hit_with_no_hidden_text_has_no_label_line() -> None:
    assert not any("hidden in the original" in line for line in _lines(_hit()))


def test_the_lean_hit_drops_an_empty_hidden_and_keeps_a_label() -> None:
    section = {
        "results": [_hit().model_dump(), _hit(hidden="hidden_sheet").model_dump()],
    }

    lean_knowledge_hits(section, "excerpt")

    plain, sheet = section["results"]
    assert "hidden" not in plain
    assert sheet["hidden"] == "hidden_sheet"
