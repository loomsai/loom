"""`loom_search`'s text answer prints a knowledge hit's stale note after its excerpt and
before its `[use: …]` guidance, and the once-per-reply sentences once, after the hits:
the indexed-repository sentence is left out when the memory section already printed
it."""

from __future__ import annotations

from typing import Any

from server.knowledge.domain import mark_notes
from server.memory.domain import code_change
from server.memory.domain.use_guidance import document_guidance
from server.transport.mcp_tools import search_answer

NOTE = " (code_state=changed) (the code this section describes changed: …; fix it with knowledge.upsert)"


def _knowledge_hit(**over: Any) -> dict[str, Any]:
    guidance = document_guidance("asserted", code_state="changed").model_dump(mode="json")
    hit: dict[str, Any] = {
        "source_uri": "doc://auth.md",
        "content": "Tokens are checked by validateToken.",
        "namespace": "docs",
        "code_state": "changed",
        "stale_anchors": [{"key": "p1", "state": "changed"}],
        "stale_note": NOTE,
        "text_owner": {"kind": "repository", "repo": "r1", "repo_name": "widgets"},
        "use_guidance": guidance,
    }
    return hit | over


def _text(memory: list[dict[str, Any]], knowledge: list[dict[str, Any]]) -> list[str]:
    payload = {
        "memory": {"results": memory},
        "knowledge": {"results": knowledge},
        "profile": {"results": []},
        "conversations": {"results": []},
    }
    answer = search_answer(payload, {"query": "token checks"}, "docs", "")
    return str(answer["content"][0]["text"]).splitlines()


def test_note_sits_after_excerpt_before_use() -> None:
    lines = _text([], [_knowledge_hit()])
    (hit,) = [ln for ln in lines if ln.startswith("  - [doc://auth.md]")]
    assert hit.endswith(f"validateToken.{NOTE} [use: recheck_source]")


def test_once_per_reply_printed_once_beside_memory() -> None:
    once = f"{code_change.INDEXED}. {mark_notes.BRANCH_FIX_ONCE}"
    alone = _text([], [_knowledge_hit(), _knowledge_hit(source_uri="doc://b.md")])
    assert alone.count(once) == 1
    memory = {"memory_key": "auth", "content_excerpt": "checks tokens", "code_state": "changed"}
    beside = "\n".join(_text([memory], [_knowledge_hit()]))
    assert beside.count(code_change.INDEXED) == 1  # the memory section said it
    assert beside.count(mark_notes.BRANCH_FIX_ONCE) == 1


def test_a_hit_that_names_no_code_prints_no_once_line() -> None:
    plain = _knowledge_hit(code_state="", stale_anchors=[], stale_note="", text_owner=None)
    text = "\n".join(_text([], [plain]))
    assert code_change.INDEXED not in text and mark_notes.BRANCH_FIX_ONCE not in text
