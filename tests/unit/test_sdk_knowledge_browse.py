"""The Python SDK's `knowledge.list(delimiter=...)`, its stale list (`stale`, `repo`,
`mine`, order `stale_since`) and `knowledge.get(lines=...)`: each sends its field only when
given, and raises `NotAppliedError` when the server that answered names the field in
`ignored_args`, as a server a release behind does."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from loom import Agent, NotAppliedError
from loom.errors import PastTimeNotAnswered

FOUND = {"found": True, "source_uri": "a.md", "content": "two", "line_count": 3}


def _call(answer: dict[str, Any], call: Callable[[Agent], Any]) -> tuple[Any, dict[str, Any]]:
    """What `call` returns over a transport that answers `answer`, and the body it sent."""
    sent: list[dict[str, Any]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=answer)

    async def run() -> Any:
        agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://loom.test")
        agent.transport._client = httpx.AsyncClient(
            transport=httpx.MockTransport(reply), base_url="http://loom.test"
        )
        try:
            return await call(agent)
        finally:
            await agent.close()

    return asyncio.run(run()), sent[0]


def test_list_sends_delimiter_and_raises_when_ignored() -> None:
    out, body = _call(
        {"rows": [], "prefixes": [], "next_cursor": None},
        lambda a: a.knowledge.list(uri_prefix=["docs/"], delimiter="/"),
    )
    assert (body["delimiter"], body["uri_prefix"], out["prefixes"]) == ("/", ["docs/"], [])
    _, plain = _call({"rows": []}, lambda a: a.knowledge.list(uri_prefix=["docs/"]))
    assert "delimiter" not in plain
    with pytest.raises(NotAppliedError) as raised:
        _call(
            {"rows": [], "ignored_args": ["delimiter"]},
            lambda a: a.knowledge.list(delimiter="/"),
        )
    assert (raised.value.fields, raised.value.stored) == (("delimiter",), False)


def test_list_sends_the_stale_fields_and_raises_when_ignored() -> None:
    """Fails when a Python program cannot ask for the stale list, a plain list sends a
    stale field an older server would name, or a list an older server answered without
    `stale` reads as the stale list."""
    answer = {"rows": [], "next_cursor": None, "checked": [], "mine_note": ""}
    out, body = _call(
        answer,
        lambda a: a.knowledge.list(stale=True, repo="acme/widgets", order="stale_since"),
    )
    assert (body["stale"], body["repo"], body["order"]) == (True, "acme/widgets", "stale_since")
    assert "mine" not in body and out["checked"] == []
    _, mine = _call(answer, lambda a: a.knowledge.list(mine=True))
    assert mine["mine"] is True and not {"stale", "repo", "order"} & mine.keys()
    _, plain = _call({"rows": []}, lambda a: a.knowledge.list())
    assert not {"stale", "repo", "mine", "order"} & plain.keys()
    with pytest.raises(NotAppliedError) as raised:
        _call(
            {"rows": [], "ignored_args": ["stale", "mine"]},
            lambda a: a.knowledge.list(stale=True, mine=True),
        )
    assert (raised.value.fields, raised.value.stored) == (("mine", "stale"), False)


def test_get_sends_lines_and_raises_when_ignored() -> None:
    out, body = _call(FOUND, lambda a: a.knowledge.get("a.md", lines=(2, 2)))
    assert (body["lines"], out["line_count"]) == ({"start": 2, "end": 2}, 3)
    _, plain = _call(FOUND, lambda a: a.knowledge.get("a.md"))
    assert "lines" not in plain
    # A missing document answers no `line_count` whether or not `lines` was applied.
    missing, _ = _call(
        {"found": False, "source_uri": "b.md"}, lambda a: a.knowledge.get("b.md", lines=(1, 5))
    )
    assert missing is None
    with pytest.raises(NotAppliedError) as raised:
        _call(
            {**FOUND, "line_count": None, "ignored_args": ["lines"]},
            lambda a: a.knowledge.get("a.md", lines=(1, 5)),
        )
    assert (raised.value.fields, raised.value.stored) == (("lines",), False)


def test_get_sends_a_record_time_or_a_revision_and_returns_the_whole_answer() -> None:
    """Fails when `get` drops a time field, sends one a caller did not give, hands back
    None for a past-time answer that says what it covers, or returns today's document
    from a server that did not read the field."""
    past = {"clock": "record", "complete": True}
    covered = {**FOUND, "as_recorded": "exact", "history_coverage": past}
    at = datetime(2024, 3, 1, 9, 0, tzinfo=timezone(timedelta(hours=2)))
    out, body = _call(covered, lambda a: a.knowledge.get("a.md", known_as_of=at))
    assert (body["known_as_of"], out) == ("2024-03-01T09:00:00+02:00", covered)
    _, body = _call(covered, lambda a: a.knowledge.get("a.md", known_as_of="2024-03-01T00:00:00Z"))
    assert body["known_as_of"] == "2024-03-01T00:00:00Z" and "revision" not in body
    _, body = _call(covered, lambda a: a.knowledge.get("a.md", revision=2))
    assert body["revision"] == 2 and "known_as_of" not in body
    _, plain = _call(FOUND, lambda a: a.knowledge.get("a.md"))
    assert not {"known_as_of", "revision"} & set(plain)
    absent = {
        "found": False,
        "source_uri": "b.md",
        "history_coverage": {"clock": "record", "complete": False},
    }
    out, _ = _call(absent, lambda a: a.knowledge.get("b.md", revision=2))
    assert out == absent
    with pytest.raises(PastTimeNotAnswered) as raised:
        _call(FOUND, lambda a: a.knowledge.get("a.md", revision=2))
    assert raised.value.fields == ("revision",)


def test_list_sends_tags_none_only_when_given() -> None:
    """Fails when `list` drops the excluded tags, or sends the key on a call that
    names none, which a server that predates it would report as ignored."""
    _, body = _call({"rows": []}, lambda a: a.knowledge.list(tags_none=["draft", "Old"]))
    assert body["tags_none"] == ["draft", "Old"]
    _, plain = _call({"rows": []}, lambda a: a.knowledge.list())
    assert "tags_none" not in plain
    _, empty = _call({"rows": []}, lambda a: a.knowledge.list(tags_none=[]))
    assert "tags_none" not in empty
