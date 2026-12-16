"""context.pack's `conversations` section: past-session turns by their words alone, shown
only when a turn holds enough of the query's rare words."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.fanout import Split
from server.knowledge.app import session_search
from server.knowledge.app.session_search import SessionPage, SessionQuery
from server.knowledge.domain.session_refs import CONVERSATIONS_HEADER, SessionHit
from server.memory.api.models_context import ContextPackInput
from server.memory.app import context_pack
from server.memory.app.context_pack import _PackState


def _hit(sid: str, rare: int, excerpt: str = "the retry budget is five") -> SessionHit:
    return SessionHit(
        namespace="ns",
        session_id=sid,
        msg_id="m",
        content_hash=None,
        said="user",
        ts=datetime(2026, 11, 3, tzinfo=UTC),
        writer="",
        source="evidence",
        match="lexical",
        rare_matched=rare,
        turn=4,
        excerpt=excerpt,
    )


class Search:
    """session_search.search: the queries it was asked, and the page it answers."""

    def __init__(self) -> None:
        self.queries: list[SessionQuery] = []
        self.page = SessionPage(hits=[])

    async def __call__(self, q: SessionQuery) -> SessionPage:
        self.queries.append(q)
        return self.page


@pytest.fixture
def search(monkeypatch: pytest.MonkeyPatch) -> Search:
    stub = Search()

    async def fanout(_org: str, ns: str, scope: str | None) -> Split:
        assert scope == "all_mine"
        return Split([ns, "team"], [])

    monkeypatch.setattr(session_search, "search", stub)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", fanout)
    return stub


async def _pack(**kw: Any) -> _PackState:
    data: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "session_id": "now",
        "query": "raise the retry budget",
        "include_conversations": True,
        "top_k": 3,
    }
    data.update(kw)
    st = _PackState(input=ContextPackInput(**data), default_section_tokens={})
    await context_pack._pack_conversations(st)
    return st


async def test_the_section_searches_by_words_leaving_the_current_session_out(
    search: Search,
) -> None:
    search.page = SessionPage(hits=[_hit("s1", rare=2)])
    st = await _pack()
    [q] = search.queries
    assert (q.mode, q.order, q.agent) == ("lexical", "relevance", "*")
    assert q.exclude_thread == "now" and q.namespaces == ["ns", "team"] and q.top_k == 3
    body = st.sections["conversations"]
    assert body.splitlines() == [
        CONVERSATIONS_HEADER,
        "- [session:s1#4 2026-11-03] the retry budget is five",
    ]
    assert st.section_meta["conversations"]["citations"] == ["session:s1#4"]
    assert st.section_meta["conversations"]["lexical_hits"] == 1


async def test_without_two_rare_words_in_a_turn_there_is_no_section(
    search: Search,
) -> None:
    search.page = SessionPage(hits=[_hit("s1", rare=1), _hit("s2", rare=1)])
    assert "conversations" not in (await _pack()).sections
    # a history cue is half the evidence: one rare word suffices
    st = await _pack(history_cue=True)
    assert len(st.sections["conversations"].splitlines()) == 3


async def test_a_history_cue_drops_its_own_words(search: Search) -> None:
    search.page = SessionPage(hits=[_hit("s1", rare=1)])
    await _pack(query="Why did we raise the retry budget, last time?", history_cue=True)
    assert search.queries[-1].query == "we raise retry budget,"
    # nothing but the cue: nothing is searched
    search.queries.clear()
    st = await _pack(query="why did we decide on it last time?", history_cue=True)
    assert search.queries == [] and "conversations" not in st.sections


async def test_only_whole_lines_that_fit_are_shown(search: Search) -> None:
    search.page = SessionPage(hits=[_hit("s1", rare=2), _hit("s2", rare=2, excerpt="x" * 400)])
    st = await _pack(section_token_budgets={"conversations": 100})
    lines = st.sections["conversations"].splitlines()
    assert lines[1].startswith("- [session:s1#4") and len(lines) == 2
    assert st.section_meta["conversations"]["evidence_truncated"] is True


async def test_a_query_of_short_words_searches_nothing(search: Search) -> None:
    st = await _pack(query="go to it")
    assert search.queries == [] and "conversations" not in st.sections


async def test_a_failed_search_drops_the_section_and_keeps_the_pack(
    monkeypatch: pytest.MonkeyPatch, search: Search
) -> None:
    from server.observability import degradations

    async def down(_q: SessionQuery) -> SessionPage:
        raise RuntimeError("reach read failed")

    monkeypatch.setattr(session_search, "search", down)
    degradations.begin()
    st = _PackState(
        input=ContextPackInput(
            org="o",
            namespace="ns",
            agent="a",
            query="raise the retry budget",
            include_conversations=True,
        ),
        default_section_tokens={},
    )
    assert (
        await context_pack._optional_section("conversations", context_pack._pack_conversations(st))
        is None
    )
    assert degradations.current() == ["context.pack: conversations_dropped (RuntimeError)"]
