"""The Python SDK's `memory.link` and `decision.record` send what the server reads to
settle an upstream note and nothing else: a re-affirm sends only the edge's keys and
relation (the server writes the stored fields again), a plain link and a decision
without `depends_on` send none of the new fields, and an answer from a server a release
behind that names a field the call set raises `NotAppliedError`."""

from __future__ import annotations

import functools
import json
from typing import Any

import httpx
import pytest
from loom import Agent, NotAppliedError

DECISION = {"category": "c", "scenario": "s", "reasoning": "r", "outcome": "o"}
# What a server a release behind answers: every field it does not know, named.
N1 = {"ignored_args": ["reaffirm", "successor_key", "depends_on"]}


class _Server:
    """The bodies the client posts, each answered with `answer`."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.answer: dict[str, Any] = {}

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(req.content))
        return httpx.Response(200, json=self.answer)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    s = _Server()
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(s.handle)),
    )
    return s


def _agent() -> Agent:
    return Agent("acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False)


async def test_a_reaffirm_sends_only_the_edge(server: _Server) -> None:
    # Fails when a re-affirm sends the call's own fields: the server ignores them, but a
    # server a release behind would write them over the stored edge.
    async with _agent() as a:
        await a.memory.link(
            "decisions/x",
            "assumption/x",
            relation="depends_on",
            reaffirm=True,
            successor_key="assumption/x2",
            label="ignored",
            explanation="ignored",
            evidence=["ignored"],
            confidence=0.2,
            weight=3.0,
        )
    assert server.sent == [
        {
            "org": "acme",
            "namespace": "docs",
            "from_key": "decisions/x",
            "to_key": "assumption/x",
            "relation": "depends_on",
            "reaffirm": True,
            "successor_key": "assumption/x2",
        }
    ]


async def test_a_plain_link_and_decision_send_no_settle_field(server: _Server) -> None:
    # Fails when a call that set none of the new fields sends one: a server a release
    # behind would name it in `ignored_args`, and the SDK would raise on that answer.
    server.answer = N1
    async with _agent() as a:
        await a.memory.link("decisions/x", "assumption/x", relation="depends_on")
        await a.decision.record(**DECISION)
    link, decision = server.sent
    assert not {"reaffirm", "successor_key", "tombstone"} & set(link)
    assert "depends_on" not in decision


@pytest.mark.parametrize(
    ("field", "call"),
    [
        ("reaffirm", lambda a: a.memory.link("a", "b", relation="depends_on", reaffirm=True)),
        ("successor_key", lambda a: a.memory.link("a", "b", reaffirm=True, successor_key="c")),
        ("depends_on", lambda a: a.decision.record(**DECISION, depends_on=["b"])),
    ],
)
async def test_an_ignored_settle_field_raises(server: _Server, field: str, call: Any) -> None:
    server.answer = {"ignored_args": [field]}
    async with _agent() as a:
        with pytest.raises(NotAppliedError) as raised:
            await call(a)
    assert field in raised.value.fields


async def test_a_reaffirm_with_a_tombstone_is_refused_before_it_is_sent(server: _Server) -> None:
    # Fails when the client drops one of the two: the caller asked both to remove the
    # edge and to keep it.
    async with _agent() as a:
        with pytest.raises(ValueError, match="tombstone"):
            await a.memory.link("a", "b", relation="depends_on", reaffirm=True, tombstone=True)
    assert server.sent == []
