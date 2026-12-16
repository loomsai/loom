"""`agent.conversations` passes the search filters and the `ref` reads through to the
server, and every body it sends is one the server's input model accepts."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest
from loom import Agent
from pydantic import BaseModel

from server.knowledge.api.models_conversations import (
    ConversationDeleteInput,
    ConversationGetInput,
    ConversationSearchInput,
)

REF = "session:s-1#4"


class _RecordingTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def post(self, op_path: str, payload: dict[str, Any], *a: Any, **k: Any) -> Any:
        self.calls.append((op_path, dict(payload)))
        return {}

    async def close(self) -> None:
        pass


@pytest.fixture
def agent() -> Agent:
    a = Agent(org="o", namespace="n", agent="ag", api_key="x")
    a.transport = _RecordingTransport()  # type: ignore[assignment]
    return a


def _sent(agent: Agent, op: str, model: type[BaseModel]) -> dict[str, Any]:
    """The one body posted to `op`, after checking the server would take it."""
    calls: list[tuple[str, dict[str, Any]]] = agent.transport.calls  # type: ignore[attr-defined]
    ((path, body),) = calls
    assert path == f"/v1/{op}"
    model.model_validate(body)
    return body


async def test_search_by_phrase_alone_sends_only_what_was_set(agent: Agent) -> None:
    await agent.conversations.search(phrase="rate limit")
    body = _sent(agent, "conversation.search", ConversationSearchInput)
    assert body == {
        "org": "o",
        "namespace": "n",
        "agent": "ag",
        "query": "",
        "top_k": 20,
        "phrase": "rate limit",
    }


async def test_search_passes_every_filter(agent: Agent) -> None:
    await agent.conversations.search(
        "retry policy",
        phrase="backoff",
        search_mode="lexical",
        order="recent",
        since=datetime(2026, 9, 1, 8, 30, tzinfo=UTC),
        until=date(2026, 9, 30),
        repo="repo:0123456789",
        mine=True,
        namespace_scope="this",
        thread_id="t-1",
        role="user",
        run_id="r-1",
        top_k=5,
    )
    body = _sent(agent, "conversation.search", ConversationSearchInput)
    assert {k: v for k, v in body.items() if k not in ("org", "namespace", "agent")} == {
        "query": "retry policy",
        "top_k": 5,
        "phrase": "backoff",
        "search_mode": "lexical",
        "order": "recent",
        "since": "2026-09-01T08:30:00+00:00",
        "until": "2026-09-30",
        "repo": "repo:0123456789",
        "mine": True,
        "namespace_scope": "this",
        "thread_id": "t-1",
        "role": "user",
        "run_id": "r-1",
    }


@pytest.mark.parametrize(
    "kwargs",
    [{"since": "2026-09-01"}, {"until": datetime(2026, 9, 1, tzinfo=UTC)}, {"thread_id": "t-1"}],
)
async def test_search_by_time_or_thread_needs_no_query(
    agent: Agent, kwargs: dict[str, Any]
) -> None:
    await agent.conversations.search(**kwargs)
    _sent(agent, "conversation.search", ConversationSearchInput)


@pytest.mark.parametrize("kwargs", [{}, {"query": "  "}, {"phrase": " "}, {"mine": True}])
async def test_search_with_nothing_to_search_refuses_before_sending(
    agent: Agent, kwargs: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="query, a phrase, a since/until window or a thread_id"):
        await agent.conversations.search(**kwargs)
    assert agent.transport.calls == []  # type: ignore[attr-defined]


async def test_get_by_ref_reads_the_turns_around_a_search_hit(agent: Agent) -> None:
    await agent.conversations.get(ref=REF, window=2, max_chars=500)
    body = _sent(agent, "conversation.get", ConversationGetInput)
    assert body == {
        "org": "o",
        "namespace": "n",
        "agent": "ag",
        "ref": REF,
        "window": 2,
        "max_chars": 500,
    }


async def test_get_by_thread_id_reads_the_thread(agent: Agent) -> None:
    await agent.conversations.get("t-1", include_messages=True, limit=10, order="desc")
    body = _sent(agent, "conversation.get", ConversationGetInput)
    assert body == {
        "org": "o",
        "namespace": "n",
        "agent": "ag",
        "thread_id": "t-1",
        "include_messages": True,
        "limit": 10,
        "offset": 0,
        "order": "desc",
    }


async def test_delete_by_ref_names_the_hit_s_session(agent: Agent) -> None:
    await agent.conversations.delete(ref=REF, confirm_thread_id="s-1")
    body = _sent(agent, "conversation.delete", ConversationDeleteInput)
    assert body == {
        "org": "o",
        "namespace": "n",
        "agent": "ag",
        "ref": REF,
        "confirm_thread_id": "s-1",
    }


async def test_delete_by_thread_id_is_unchanged(agent: Agent) -> None:
    await agent.conversations.delete("t-1", confirm_thread_id="t-1")
    body = _sent(agent, "conversation.delete", ConversationDeleteInput)
    assert (body["thread_id"], body["confirm_thread_id"]) == ("t-1", "t-1")
    assert "ref" not in body


@pytest.mark.parametrize("method", ["get", "delete"])
@pytest.mark.parametrize("thread_id, ref", [(None, None), ("t-1", REF)])
async def test_get_and_delete_take_exactly_one_of_thread_id_and_ref(
    agent: Agent, method: str, thread_id: str | None, ref: str | None
) -> None:
    call = getattr(agent.conversations, method)
    extra = {"confirm_thread_id": "t-1"} if method == "delete" else {}
    with pytest.raises(ValueError, match="pass thread_id or ref"):
        await call(thread_id, ref=ref, **extra)
    assert agent.transport.calls == []  # type: ignore[attr-defined]
