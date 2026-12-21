"""`agent.conversations` passes the search filters and the `ref` reads through to the
server, every body it sends is one the server's input model accepts, and the idempotency
key of a call that names an id is the id when a header carries it, else a digest of it."""

from __future__ import annotations

import hashlib
import json
import logging
import traceback
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from loom import Agent
from loom.errors import LoomError
from loom.transport import check_header_value
from pydantic import BaseModel

from server.knowledge.api.models_conversations import (
    ConversationAppendInput,
    ConversationCreateInput,
    ConversationDeleteInput,
    ConversationGetInput,
    ConversationSearchInput,
)

REF = "session:s-1#4"


class _RecordingTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # The `idempotency_key` each call was given, None for a call given none.
        self.keys: list[Any] = []

    async def post(self, op_path: str, payload: dict[str, Any], *a: Any, **k: Any) -> Any:
        self.calls.append((op_path, dict(payload)))
        self.keys.append(k.get("idempotency_key", a[0] if a else None))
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


#: Made-up ids a header cannot carry; each holds the part `word-` no log record repeats.
_UNSENDABLE_IDS = {
    "a line break inside": "word-a\nword-b",
    "a character outside ASCII": "word-a€word-b",
    "a space at its end": "word-a ",
}

#: Made-up ids that are not text.
_NOT_TEXT: dict[str, Any] = {"a number": 5, "None": None, "bytes": b"word-a"}

#: A made-up id that ends in a lone surrogate, half of a UTF-16 pair: text UTF-8 cannot
#: encode, so no JSON body carries it.
_LONE_SURROGATE_ID = "word-a\ud800"


async def _create(agent: Agent, given: Any) -> None:
    await agent.conversations.create(given)


async def _append(agent: Agent, given: Any) -> None:
    await agent.conversations.append("thread-0001", given, "user", "hello")


#: What sends an id, the op it is sent to and the argument that names it.
_ID_CALLS = pytest.mark.parametrize(
    ("send", "op", "argument"),
    [
        (_create, "conversation.create", "thread_id"),
        (_append, "conversation.append", "msg_id"),
    ],
    ids=["create", "append"],
)

#: The server's input model of each op that is sent an id.
_INPUT_MODELS: dict[str, type[BaseModel]] = {
    "conversation.create": ConversationCreateInput,
    "conversation.append": ConversationAppendInput,
}


def _digest_key(given: str) -> str:
    """The key of a call that names `given`, an id no header carries, written here apart
    from the SDK: `sha256-` and the hex SHA-256 of the id's UTF-8 bytes."""
    return "sha256-" + hashlib.sha256(given.encode("utf-8")).hexdigest()


@_ID_CALLS
@pytest.mark.parametrize("given", _UNSENDABLE_IDS.values(), ids=_UNSENDABLE_IDS.keys())
async def test_an_id_a_header_cannot_carry_is_sent_as_given_under_a_digest_as_its_key(
    agent: Agent,
    send: Any,
    op: str,
    argument: str,
    given: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when `create` or `append` refuses an id UTF-8 can encode, sends another id in
    the body than the one given or a body the server's input model refuses, hands the
    transport a key a header cannot carry or another than the digest of the id, or when a
    log record holds a part of the id. Records are captured on the root logger at DEBUG."""
    with caplog.at_level(logging.DEBUG):
        await send(agent, given)
    body = _sent(agent, op, _INPUT_MODELS[op])
    assert body[argument] == given
    transport: Any = agent.transport
    (key,) = transport.keys
    assert key == _digest_key(given) and len(key) == len("sha256-") + 64
    check_header_value(f"/v1/{op}", key, "idempotency_key")
    assert [r.name for r in caplog.records if "word-" in r.getMessage() + repr(r.args)] == []


async def test_a_repeat_of_a_call_sends_the_same_digest_key_and_another_id_sends_another(
    agent: Agent,
) -> None:
    """Fails when two calls that name one id no header carries send two keys, so that the
    second is not a repeat of the first, or when two such ids share a key."""
    for given in ("word-a€word-b", "word-a€word-b", "word-a€word-c"):
        await agent.conversations.append("thread-0001", given, "user", "hello")
    transport: Any = agent.transport
    first, again, other = transport.keys
    assert first == again and first != other


async def test_an_id_no_header_carries_reaches_the_server_in_the_body_under_its_digest_key() -> (
    None
):
    """Fails when the request of an `append` whose `msg_id` no header carries is not sent,
    holds another `msg_id` in its JSON body than the one given, or another
    `Idempotency-Key` than the digest of the id."""
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    a = Agent(org="o", namespace="n", agent="ag", base_url="http://x", api_key="x")
    a.transport._client._transport = httpx.MockTransport(handler)
    await a.conversations.append("thread-0001", "msg-é-0001", "user", "hello")
    await a.close()
    (req,) = sent
    assert json.loads(req.content)["msg_id"] == "msg-é-0001"
    assert req.headers["Idempotency-Key"] == _digest_key("msg-é-0001")


def _is_the_refusal_of_an_id(
    err: BaseException, said: str, caplog: pytest.LogCaptureFixture
) -> None:
    """`err` is the SDK's own refusal of an id, with the text `said`: a plain `LoomError`
    classed `input`, with no cause and no context, and no text of it and no log record
    holds a part of the id."""
    assert type(err) is LoomError
    assert str(err) == said
    assert (err.category, err.retryable) == ("input", False)
    assert err.__cause__ is None and err.__context__ is None
    # Where a part of the id could stand: the texts of the error and the source line of
    # each frame of its traceback, not a frame's file name.
    lines = [frame.line or "" for frame in traceback.extract_tb(err.__traceback__)]
    assert "word-" not in "\n".join([str(err), repr(err), repr(err.args), *lines])
    assert [r.name for r in caplog.records if "word-" in r.getMessage() + repr(r.args)] == []


@_ID_CALLS
@pytest.mark.parametrize("given", _NOT_TEXT.values(), ids=_NOT_TEXT.keys())
async def test_an_id_that_is_not_text_is_refused_naming_its_own_argument(
    agent: Agent,
    send: Any,
    op: str,
    argument: str,
    given: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when `create` or `append` hands the transport an id that is not `str`, or
    when the refusal names another argument than the id's own, or when a text of it or a
    log record holds a part of the id. Records are captured on the root logger at DEBUG."""
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await send(agent, given)
    _is_the_refusal_of_an_id(refused.value, f"/v1/{op}: not sent: {argument} must be text", caplog)
    assert agent.transport.calls == []  # type: ignore[attr-defined]


@_ID_CALLS
async def test_an_id_utf8_cannot_encode_is_refused_before_the_hook_runs_and_nothing_is_sent(
    send: Any, op: str, argument: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when `create` or `append` hands the real `Transport` an id that holds a lone
    surrogate, so that the `before_post` hook runs or a request is sent, when the refusal
    names another argument than the id's own, or when a text of it or a log record holds
    a part of the id. Records are captured on the root logger at DEBUG."""
    sent: list[httpx.Request] = []
    ran: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    async def hook(op_path: str, payload: dict[str, Any]) -> dict[str, str]:
        ran.append(op_path)
        return {}

    a = Agent(org="o", namespace="n", agent="ag", base_url="http://x", api_key="x")
    a.transport._client._transport = httpx.MockTransport(handler)
    a.transport.before_post = hook
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await send(a, _LONE_SURROGATE_ID)
    await a.close()
    said = f"/v1/{op}: not sent: {argument} must be text UTF-8 can encode"
    _is_the_refusal_of_an_id(refused.value, said, caplog)
    assert (ran, sent) == ([], [])


async def test_an_id_a_header_carries_is_sent_as_the_idempotency_key_of_its_call(
    agent: Agent,
) -> None:
    """Fails when `create` sends another idempotency key than its `thread_id`, or `append`
    another than its `msg_id`, an empty one included."""
    await agent.conversations.create("thread-0001")
    await agent.conversations.append("thread-0001", "msg-0001", "user", "hello")
    await agent.conversations.append("thread-0001", "", "user", "hello")
    transport: Any = agent.transport
    assert [path for path, _ in transport.calls] == [
        "/v1/conversation.create",
        "/v1/conversation.append",
        "/v1/conversation.append",
    ]
    assert transport.keys == ["thread-0001", "msg-0001", ""]
