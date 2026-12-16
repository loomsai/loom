"""The Python SDK's knowledge hit carries the marks a section's code changes leave (its code
state, commits, moved and stale anchors, the note, where the text is changed and the
guidance) and the decisions it rests on that changed, and a search page the note on
what those states compare. A hit or a page from a server that sends none of them reads
as no code, no mark and no note."""

from __future__ import annotations

import asyncio
from typing import Any

from loom import Agent
from loom.knowledge import SearchPage, _hit

_BASE = {"source_uri": "u", "chunk_idx": 0, "content": "c", "tags": [], "distance": 0.2}
_BASE |= {"similarity": 0.8}

_MOVED = {"code_namespace": "code-billing", "path": "src/pay.py", "state": "moved"}
_ANCHOR = {
    "key": "p1",
    "kind": "symbol",
    "state": "changed",
    "change_kind": "body",
    "opened_at": "2031-02-03T04:05:06Z",
}
_OWNER = {"kind": "repository", "repo": "github.com/acme/billing", "repo_path": "docs/pay.md"}
_GUIDANCE = {"next_step": "recheck_source", "reasons": ["code_changed"]}
_MARKED = {
    "code_state": "changed",
    "code_changed_since": "c" * 40,
    "code_rev": "a" * 40,
    "code_moved": [_MOVED],
    "stale_anchors": [_ANCHOR],
    "stale_note": "The code this section describes changed in cccccccc.",
    "text_owner": _OWNER,
    "use_guidance": _GUIDANCE,
}


def test_a_marked_hit_carries_every_mark_field() -> None:
    """Fails when `_hit` drops a field the server sends on a marked section."""
    hit = _hit(_BASE | _MARKED)
    assert (hit.code_state, hit.code_changed_since, hit.code_rev) == (
        "changed",
        "c" * 40,
        "a" * 40,
    )
    assert (hit.code_moved, hit.stale_anchors) == ([_MOVED], [_ANCHOR])
    assert hit.stale_note == _MARKED["stale_note"]
    assert (hit.text_owner, hit.use_guidance) == (_OWNER, _GUIDANCE)


def test_a_hit_without_the_fields_reads_as_no_code() -> None:
    """A server a release behind sends none of them, a fresh section empties and nulls:
    fails when either decodes as anything but no code, no mark and no note."""
    nulls = {"text_owner": None, "use_guidance": None, "code_moved": [], "stale_note": ""}
    for sent in (_BASE, _BASE | nulls):
        hit = _hit(sent)
        assert (hit.code_state, hit.code_changed_since, hit.code_rev) == ("", "", "")
        assert (hit.code_moved, hit.stale_anchors, hit.stale_note) == ([], [], "")
        assert (hit.text_owner, hit.use_guidance) == (None, None)


def test_a_hit_carries_its_changed_decisions() -> None:
    """Fails when `_hit` drops the decisions a hit's document rests on that changed, or
    decodes a server that sends none as anything but none."""
    changes = [
        {
            "key": "team-arch/decision:" + "a" * 16,
            "kind": "superseded",
            "successor": "team-arch/decision:" + "b" * 16,
            "readable": True,
        },
        {"key": "", "kind": "", "successor": "", "readable": False},
    ]
    assert _hit(_BASE | {"decision_changes": changes}).decision_changes == changes
    assert _hit(_BASE).decision_changes == []


def _page(answer: dict[str, Any]) -> SearchPage:
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        return answer

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        return asyncio.run(agent.knowledge.search_page("billing"))
    finally:
        asyncio.run(agent.close())


def test_a_search_page_carries_the_code_note() -> None:
    """Fails when the page drops the answer's `code_note`, or reads its absence as text."""
    note = "Code states compare each section with the repository's indexed trunk."
    page = _page({"results": [_BASE | _MARKED], "code_note": note})
    assert page.code_note == note and page.hits[0].code_state == "changed"
    assert _page({"results": []}).code_note == ""
