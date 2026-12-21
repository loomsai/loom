"""The Python SDK's character ranges and pages of `knowledge.get`: `get(chars=,
reply_chars=)` sends each field only when given and returns one page; `get_pages` yields
every page, posting each `cut.next` as given, and stops with `NotAppliedError` on a server
that does not apply a continuation, as a server a release behind answers one."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom import Agent, NotAppliedError

DIGEST = "c" * 32


def _run(
    answers: list[dict[str, Any]], call: Callable[[Agent], Any]
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """What `call` returns over a transport that answers `answers` in turn, and each path
    and body it sent."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=answers[len(sent) - 1])

    async def run() -> Any:
        agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://loom.test")
        agent.transport._client = httpx.AsyncClient(
            transport=httpx.MockTransport(reply), base_url="http://loom.test"
        )
        try:
            return await call(agent)
        finally:
            await agent.close()

    return asyncio.run(run()), sent


async def _pages(agent: Agent, **asked: Any) -> list[dict[str, Any]]:
    return [page async for page in agent.knowledge.get_pages("a.md", **asked)]


def _page(content: str, offset: int | None) -> dict[str, Any]:
    """A found page; with `offset`, cut, its `cut.next` reading on from there."""
    answer: dict[str, Any] = {"found": True, "source_uri": "a.md", "content": content}
    if offset is not None:
        arguments = {
            "source_uri": "a.md",
            "namespace": "n",
            "chars": {"start": 0, "end": None},
            "reply_chars": 900,
            "reply_offset": offset,
            "reply_set": DIGEST,
        }
        answer["cut"] = {
            "reason": "reply_budget",
            "next": {"op": "knowledge.get", "arguments": arguments},
        }
        answer["truncated"] = True
    return answer


def test_get_sends_chars_and_reply_chars_only_when_given() -> None:
    _, sent = _run([_page("abc", None)], lambda a: a.knowledge.get("a.md", chars=(4, 9)))
    ((_, body),) = sent
    assert body["chars"] == {"start": 4, "end": 9} and "reply_chars" not in body
    _, sent = _run(
        [_page("abc", None)],
        lambda a: a.knowledge.get("a.md", chars={"start": 4}, reply_chars=900),
    )
    assert (sent[0][1]["chars"], sent[0][1]["reply_chars"]) == ({"start": 4}, 900)
    # A mapping goes as given: the server names the key it does not know.
    _, sent = _run([_page("abc", None)], lambda a: a.knowledge.get("a.md", chars={"stop": 9}))
    assert sent[0][1]["chars"] == {"stop": 9}
    _, sent = _run([_page("abc", None)], lambda a: a.knowledge.get("a.md"))
    assert not {"chars", "reply_chars", "reply_offset", "reply_set"} & sent[0][1].keys()


def test_get_refuses_chars_with_lines_before_sending() -> None:
    with pytest.raises(ValueError, match="send chars or lines, not both"):
        _run([], lambda a: a.knowledge.get("a.md", chars=(0, 5), lines=(1, 2)))


def test_get_returns_one_page_and_follows_no_cut() -> None:
    out, sent = _run([_page("abc", 3)], lambda a: a.knowledge.get("a.md", reply_chars=900))
    assert out["cut"]["next"]["arguments"]["reply_offset"] == 3 and len(sent) == 1


def test_get_pages_posts_each_cut_next_unchanged_until_none() -> None:
    """Fails when a page is skipped, when a continuation is not posted to the op it names
    with its arguments as given and the call's org, or when the SDK sets `reply_offset`
    itself."""
    answers = [_page("ab", 2), _page("cd", 4), _page("e", None)]
    pages, sent = _run(answers, lambda a: _pages(a, chars=(0, None), reply_chars=900))
    assert pages == answers
    first = sent[0][1]
    assert (first["chars"], first["reply_chars"]) == ({"start": 0, "end": None}, 900)
    assert "reply_offset" not in first and "reply_set" not in first
    for (path, body), before in zip(sent[1:], answers[:-1], strict=True):
        assert path == "/v1/knowledge.get"
        assert body == {"org": "o", **before["cut"]["next"]["arguments"]}


def test_get_pages_yields_a_missing_answer_and_stops() -> None:
    missing = {"found": False, "source_uri": "a.md"}
    pages, sent = _run([missing], _pages)
    assert (pages, len(sent)) == ([missing], 1)


def test_get_pages_raises_when_a_continuation_is_not_applied() -> None:
    """A server a release behind serves page one again for a continuation and names its
    fields in `ignored_args`: fails when the read loops or yields that answer."""
    again = {**_page("ab", None), "ignored_args": ["reply_offset", "reply_set"]}
    with pytest.raises(NotAppliedError) as raised:
        _run([_page("ab", 2), again], lambda a: _pages(a, reply_chars=900))
    assert "reply_offset" in raised.value.fields


def test_get_pages_raises_when_chars_is_not_applied() -> None:
    whole = {**_page("abcdef", None), "ignored_args": ["chars"]}
    with pytest.raises(NotAppliedError) as raised:
        _run([whole], lambda a: _pages(a, chars=(1, 3)))
    assert raised.value.fields == ("chars",)
