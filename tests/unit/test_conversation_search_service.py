"""Unit tests for server/knowledge/app/conversation_search.py, the meaning leg."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app.conversation_search import (
    ConversationHit,
    ConversationVectorQuery,
    vector_search,
)
from tests.unit._fake_credentials import AWS_KEY_ID, OPENAI_KEY
from tests.unit.session_reach_fakes import everyone, no_directory_rows


@pytest.fixture(autouse=True)
def _no_namespace_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Session reach reads the namespace directory; these tests have none."""
    from server.knowledge.store import conversations as conversation_repo

    monkeypatch.setattr(conversation_repo, "session_reach_rows", no_directory_rows)


class StubCH:
    def __init__(self) -> None:
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []


def _q(**overrides) -> ConversationVectorQuery:
    base = {
        "org": "clickhouse",
        "namespace": "ns",
        "agent": "bot",
        "embedding_model": "text-embedding-3-small",
        "query_vec": [0.1] * 1536,
        "top_k": 10,
        "scope": WHOLE_NAMESPACE,
        "reach": everyone("ns"),
    }
    base.update(overrides)
    return ConversationVectorQuery(**base)


def _row() -> dict[str, Any]:
    return {
        "thread_id": "t-1",
        "msg_id": "m-7",
        "role": "user",
        "writer": "human:me@x",
        "ts": datetime(2026, 5, 17, 10, 0, tzinfo=UTC),
        "distance": 0.18,
    }


@pytest.mark.asyncio
async def test_vector_search_default_filters_and_order() -> None:
    ch = StubCH()
    ch.query_all_returns.append([_row()])
    out = await vector_search(_q(), ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "FROM loom.conversation_embeddings FINAL" in sql
    assert "embedding_dim > 0" in sql
    # Single bare-distance sort key so CH's vector-search rewrite stays
    # eligible; the recency tie-break moved to Python.
    assert "ORDER BY distance ASC" in sql
    assert "ts DESC" not in sql
    assert "LIMIT {lim:UInt32}" in sql
    # Relevance gate: rows beyond max_distance are dropped in SQL.
    assert "cosineDistance(embedding, {q:Array(Float32)}) <= {maxd:Float64}" in sql
    assert params["model"] == "text-embedding-3-small"
    # Only what the user and the assistant said; keys and the writer, no text.
    assert "role IN ('user', 'assistant')" in sql
    assert "SELECT thread_id, msg_id, role, ts, writer," in " ".join(sql.split())
    assert len(out) == 1 and isinstance(out[0], ConversationHit)


@pytest.mark.asyncio
async def test_optional_filters_thread_through() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await vector_search(
        _q(
            thread_id="t-9",
            role="assistant",
            run_id="r-1",
            user_id="u-1",
        ),
        ch=ch,
    )
    sql, params = ch.query_all_calls[0]
    assert "thread_id = {thread_id:String}" in sql
    assert "role = {role:String}" in sql
    assert "run_id = {run_id:String}" in sql
    assert "user_id = {user_id:String}" in sql
    assert params["thread_id"] == "t-9"
    assert params["role"] == "assistant"
    assert params["run_id"] == "r-1"
    assert params["user_id"] == "u-1"


@pytest.mark.asyncio
async def test_no_optional_filters_omits_clauses() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await vector_search(_q(), ch=ch)
    sql, _ = ch.query_all_calls[0]
    assert "thread_id = " not in sql
    assert "role = " not in sql
    assert "run_id = " not in sql
    assert "user_id = " not in sql


@pytest.mark.asyncio
async def test_explicit_agent_filters_but_wildcard_spans_all() -> None:
    """An explicit agent scopes to its own threads; '*'/'-' drop the predicate
    so an operator browse spans every agent (mirrors memory.search)."""
    ch = StubCH()
    ch.query_all_returns.append([])
    await vector_search(_q(agent="bot"), ch=ch)
    sql, params = ch.query_all_calls[-1]
    assert "agent = {agent:String}" in sql
    assert params["agent"] == "bot"

    for star in ("*", "-"):
        ch.query_all_returns.append([])
        await vector_search(_q(agent=star), ch=ch)
        sql, params = ch.query_all_calls[-1]
        assert "agent = {agent:String}" not in sql
        assert "agent" not in params


@pytest.mark.asyncio
async def test_recency_breaks_distance_ties_in_python() -> None:
    """Equal-distance rows come back newest-first.

    The tie-break runs in Python: a second SQL sort key (`, ts DESC`) would
    disqualify the query from ClickHouse's vector-search rewrite, which bails
    on any sort with more than one key. This pins the ordering so nobody moves
    it back into the SQL.
    """
    older = {**_row(), "msg_id": "m-old", "ts": datetime(2026, 1, 1, tzinfo=UTC)}
    newer = {**_row(), "msg_id": "m-new", "ts": datetime(2026, 6, 1, tzinfo=UTC)}
    nearer = {
        **_row(),
        "msg_id": "m-near",
        "distance": 0.01,
        "ts": datetime(2020, 1, 1, tzinfo=UTC),
    }
    ch = StubCH()
    # CH hands back distance-ordered rows; the tie pair arrives oldest-first.
    ch.query_all_returns.append([nearer, older, newer])
    out = await vector_search(_q(), ch=ch)
    assert [h.msg_id for h in out] == ["m-near", "m-new", "m-old"]


@pytest.mark.asyncio
async def test_tolerates_non_datetime_ts_in_tie_break() -> None:
    """A string or missing ts must not raise inside the sort comparator."""
    ch = StubCH()
    ch.query_all_returns.append(
        [
            {**_row(), "msg_id": "a", "ts": "2026-06-01T00:00:00+00:00"},
            {**_row(), "msg_id": "b", "ts": None},
        ]
    )
    out = await vector_search(_q(), ch=ch)
    assert {h.msg_id for h in out} == {"a", "b"}


@pytest.mark.asyncio
async def test_the_thread_list_shows_no_text_of_a_last_turn_that_reads_as_a_credential(
    monkeypatch,
) -> None:
    from server.knowledge.api.models_conversations import ConversationThreadsInput
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    def thread(tid: str, excerpt: str) -> dict[str, Any]:
        at = datetime(2026, 5, 17, 10, 0, tzinfo=UTC)
        return {
            "thread_id": tid,
            "last_agent": "a",
            "msg_count": 2,
            "first_seen": at,
            "last_seen": at,
            "last_role": "user",
            "last_content": excerpt,
        }

    # The key crosses the excerpt's 240-character cut, within the checked characters.
    async def recent(*a, **k):
        return [
            thread("t-key", "x " * 118 + "use " + AWS_KEY_ID),
            thread("t2", "lunch? " * 50),
        ]

    async def titles(*a, **k):
        return {"t2": "Deploy key " + OPENAI_KEY}

    monkeypatch.setattr(conversation_repo, "recent_threads", recent)
    monkeypatch.setattr(conversation_repo, "thread_titles", titles)
    out = await h.handle_conversation_threads(
        ConversationThreadsInput(org="o", namespace="ns", agent="a")
    )
    assert [(t.thread_id, t.last_content_excerpt, t.title) for t in out.threads] == [
        ("t-key", "", ""),
        ("t2", ("lunch? " * 50)[:240], ""),
    ]


def test_the_excerpt_setting_is_bounded_by_what_a_row_stores() -> None:
    """server.settings cannot import the knowledge plane, so the bound is a copy."""
    from annotated_types import Le

    from server.knowledge.domain.conversations import EMBEDDED_EXCERPT_CHARS
    from server.settings import Settings

    field = Settings.model_fields["conversation_search_excerpt_chars"]
    assert [m.le for m in field.metadata if isinstance(m, Le)] == [EMBEDDED_EXCERPT_CHARS]


@pytest.mark.asyncio
async def test_a_bounded_scope_rides_the_vector_statement() -> None:
    from server.identity.domain.read_scope import ReadFilters

    ch = StubCH()
    await vector_search(
        _q(scope=ReadFilters(scope="own_user", user_id="u-1", session_id=None)), ch=ch
    )
    sql, params = ch.query_all_calls[0]
    assert "user_id = {scope_uid:String}" in sql
    assert params["scope_uid"] == "u-1"


@pytest.mark.asyncio
async def test_a_window_and_the_phrase_turns_ride_the_vector_statement() -> None:
    ch = StubCH()
    await vector_search(
        _q(
            since=datetime(2026, 11, 1, tzinfo=UTC),
            until=datetime(2026, 11, 1, 23, 59, 59, 999000, tzinfo=UTC),
            keys=[("t-1", "m-7")],
            named_session=True,
        ),
        ch=ch,
    )
    sql, params = ch.query_all_calls[0]
    assert (
        "ts >= {since:DateTime64(3, 'UTC')}" in sql and "ts <= {until:DateTime64(3, 'UTC')}" in sql
    )
    assert params["until"] == "2026-11-01 23:59:59.999"
    assert "(thread_id, msg_id) IN {keys:Array(Tuple(String, String))}" in sql
    assert params["keys"] == [("t-1", "m-7")]
    assert "thread_id NOT IN ('', '-')" in sql
