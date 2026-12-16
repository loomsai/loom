"""memory.recall — the raw turns, by text and by time."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.cursors import decode_cursor
from server.knowledge.app import bm25 as kb
from server.knowledge.app import evidence_recall
from server.knowledge.store import session_lexical
from server.memory.api.models_temporal import MemoryRecallInput
from server.memory.app import recall as h
from server.memory.domain import recall as svc
from tests.unit.session_reach_fakes import no_directory_rows


@pytest.fixture(autouse=True)
def _no_namespace_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Session reach reads the namespace directory; these tests have none."""
    from server.knowledge.store import conversations as conversation_repo

    monkeypatch.setattr(conversation_repo, "session_reach_rows", no_directory_rows)


def test_query_tokens_drop_stop_words_dedupe_and_cap() -> None:
    assert svc.query_tokens("What did I say about the Chicago trip?") == ["say", "chicago", "trip"]
    assert svc.query_tokens("the the a of") == []
    assert svc.query_tokens("Six Flags six flags SIX") == ["six", "flags"]
    assert len(svc.query_tokens(" ".join(f"tok{i}" for i in range(80)))) == svc.MAX_QUERY_TOKENS
    # A single character is not a token; "x1" is.
    assert svc.query_tokens("x x1 y") == ["x1"]


def test_resolve_order_auto_follows_the_query() -> None:
    assert svc.resolve_order("auto", ["chicago"]) == "relevance"
    assert svc.resolve_order("auto", []) == "recent"
    assert svc.resolve_order("recent", ["chicago"]) == "recent"


def test_page_rows_splits_limit_plus_one() -> None:
    rows = [{"i": i} for i in range(21)]
    page, more = svc.page_rows(rows, 20)
    assert len(page) == 20 and more is True
    page, more = svc.page_rows(rows[:5], 20)
    assert len(page) == 5 and more is False


class _CH:
    """The ClickHouse client the evidence statements read: the count statement answers
    `total`, the page statement `rows`."""

    def __init__(self, rows: list[dict[str, Any]], total: int) -> None:
        self.rows, self.total = rows, total
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.calls.append((sql, params or {}))
        return [{"n": self.total}] if "uniqExact" in sql else self.rows


def _turn(i: int, ts: str, content: str, said: str = "user") -> dict[str, Any]:
    return {
        "eid": f"00000000-0000-0000-0000-{i:012d}",
        "session_id": "s1",
        "said": said,
        "actor": "",
        "observed": ts,
        "content": content,
        "matched": 2,
    }


def _inp(**kw: Any) -> MemoryRecallInput:
    data: dict[str, Any] = {"org": "o", "namespace": "n", "agent": "*"}
    data.update(kw)
    return MemoryRecallInput(**data)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    client = _CH([], 0)
    monkeypatch.setattr(session_lexical, "_default_client", lambda: client)

    async def stats(*_a: Any, tokens: list[str], **_k: Any) -> kb.SessionStats:
        return kb.SessionStats(n=100, avgdl=12.0, df={t: 3 for t in tokens})

    monkeypatch.setattr(kb, "session_stats", stats)
    monkeypatch.setattr(evidence_recall, "get_client", lambda: None)
    return client


@pytest.mark.asyncio
async def test_recall_refuses_an_unscoped_read(ch: _CH) -> None:
    # "id" is a token of 2 characters: the evidence index holds none that short
    for query in ("the of and", "id"):
        with pytest.raises(HTTPException) as ei:
            await h.handle_memory_recall(_inp(query=query))
        assert ei.value.status_code == 400
        assert ei.value.detail["code"] == "RECALL_REQUIRES_FILTER"
    assert ch.calls == []


@pytest.mark.asyncio
async def test_recall_pages_newest_first_with_a_cursor_and_reports_totals(ch: _CH) -> None:
    ch.rows = [_turn(i, f"2024-01-{24 - i:02d} 10:00:00", f"turn {i} six flags") for i in range(3)]
    ch.total = 124
    out = await h.handle_memory_recall(_inp(query="six flags", order="recent", top_k=2))
    assert out.order == "recent"
    assert out.returned == 2 and out.total_matched == 124 and out.has_more is True
    assert out.next_cursor and out.next_offset == -1
    assert out.turns[0].content == "turn 0 six flags" and out.turns[0].matched_tokens == 2
    assert out.turns[0].role == "user"
    assert out.query_tokens == ["six", "flags"]
    page_sql, page_params = ch.calls[0]
    assert page_params["org"] == "o" and page_params["nss"] == ["n"] and page_params["lim"] == 3
    # each turn once, however many extraction windows kept it, counted the same way
    assert "LIMIT 1 BY namespace, session_id, role, content_sha256" in page_sql
    assert "uniqExact(namespace, session_id, role, content_sha256)" in ch.calls[1][0]
    # a recent page is not scored
    assert "toFloat32(0) AS lexical" in page_sql and "ORDER BY observed_at DESC" in page_sql

    # The cursor decodes to the last row shown and feeds the next page.
    ts, eid = decode_cursor(out.next_cursor)
    assert ts == datetime(2024, 1, 23, 10, 0) and eid.endswith("000000000001")
    await h.handle_memory_recall(
        _inp(query="six flags", order="recent", top_k=2, cursor=out.next_cursor)
    )
    sql, params = ch.calls[-2]
    assert "(observed_at, evidence_id) < ({cur_ts:DateTime}, {cur_id:UUID})" in sql
    assert params["cur_ts"] == ts


@pytest.mark.asyncio
async def test_recall_relevance_ranks_by_bm25_pages_by_offset_and_truncates(ch: _CH) -> None:
    ch.rows = [_turn(1, "2024-01-24 10:00:00", "x" * 1000), _turn(2, "2024-01-23 10:00:00", "y")]
    ch.total = 2
    out = await h.handle_memory_recall(_inp(query="anything here", top_k=1, max_chars=100))
    assert out.order == "relevance"
    assert out.has_more is True and out.next_offset == 1 and out.next_cursor == ""
    assert out.turns[0].truncated is True and len(out.turns[0].content) == 100
    assert out.tokens_returned == 25
    sql, params = ch.calls[0]
    assert "ORDER BY lexical DESC, observed_at DESC" in sql
    assert params["toks"] == ["anything"] and params["off"] == 0
    assert "hasAllTokens(content_lc, {narrow:Array(String)})" in sql


@pytest.mark.asyncio
async def test_recall_any_match_and_filters_reach_the_statements(ch: _CH) -> None:
    await h.handle_memory_recall(
        _inp(
            query="six flags",
            match="any",
            agent="bot",
            role="assistant",
            thread="s9",
            since=datetime(2024, 1, 1),
            until=datetime(2024, 2, 1),
            offset=40,
        )
    )
    (page_sql, page), (count_sql, count) = ch.calls
    for sql in (page_sql, count_sql):
        assert "hasAnyTokens(content_lc, {narrow:Array(String)})" in sql
        assert "source_type = 'message'" in sql
    assert page["off"] == 40
    for params in (page, count):
        assert params["eq_agent"] == "bot" and params["eq_role"] == "assistant"
        assert params["eq_session_id"] == "s9"
        assert params["since"] == "2024-01-01 00:00:00.000"


@pytest.mark.asyncio
async def test_recall_time_window_without_a_query_is_newest_first(ch: _CH) -> None:
    out = await h.handle_memory_recall(
        _inp(since=datetime(2024, 1, 1), until=datetime(2024, 1, 2), thread="s1", role="user")
    )
    assert out.order == "recent" and out.returned == 0 and out.has_more is False
    sql, params = ch.calls[0]
    assert "hasAllTokens" not in sql and "hasAnyTokens" not in sql
    assert params["eq_session_id"] == "s1" and params["eq_role"] == "user"
    assert "toUInt32(0) AS matched" in sql


@pytest.mark.asyncio
async def test_recall_rejects_a_foreign_cursor(ch: _CH) -> None:
    with pytest.raises(HTTPException) as ei:
        await h.handle_memory_recall(
            _inp(query="six flags", order="recent", cursor="not-a-cursor!")
        )
    assert ei.value.detail["code"] == "BAD_CURSOR"
