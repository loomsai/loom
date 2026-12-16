"""`Agent.run.reliance` posts the run to `run.reliance` under the agent's org and
namespace and returns the answer as the server sent it. It sends `namespaces` only when
the caller names some."""

from __future__ import annotations

import asyncio
from typing import Any

from loom import Agent

# What the stand-in server adds to its answer: a build that reads the fields this
# step added sends `coverage`.
_EXTRA: dict[str, Any] = {}


def _sent(*args: Any, **kwargs: Any) -> tuple[list[tuple[str, dict[str, Any]]], Any, Any]:
    """What `agent.run.reliance(*args, **kwargs)` posts, its answer and the server's."""
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[tuple[str, dict[str, Any]]] = []
    answer = {"found": True, "items": [], "truncated": False, **_EXTRA}

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append((op_path, payload))
        return answer

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        out = asyncio.run(agent.run.reliance(*args, **kwargs))
    finally:
        asyncio.run(agent.close())
    return sent, out, answer


def test_reliance_posts_the_run_to_its_op() -> None:
    sent, out, answer = _sent("r1")

    assert sent == [("/v1/run.reliance", {"org": "o", "namespace": "n", "run_id": "r1"})]
    assert out is answer


def test_reliance_sends_the_named_namespaces() -> None:
    sent, _, _ = _sent("r1", namespaces=("team-kb", "@me"))

    assert sent == [
        (
            "/v1/run.reliance",
            {"org": "o", "namespace": "n", "run_id": "r1", "namespaces": ["team-kb", "@me"]},
        )
    ]
    # No name is no field: a server that does not know it is sent today's body.
    for nothing in (None, [], ()):
        [(_, body)] = _sent("r1", namespaces=nothing)[0]
        assert "namespaces" not in body


def test_reliance_sends_a_request_id_content_and_keys_only_when_asked() -> None:
    _EXTRA["coverage"] = {"complete": True}
    try:
        [(_, by_request)] = _sent(request_id="q1", include_content=True, keys=["k1", "k2"])[0]
        [(_, plain)] = _sent("r1", include_content=False, keys=[])[0]
    finally:
        _EXTRA.clear()

    assert by_request == {
        "org": "o",
        "namespace": "n",
        "request_id": "q1",
        "include_content": True,
        "keys": ["k1", "k2"],
    }
    assert plain == {"org": "o", "namespace": "n", "run_id": "r1"}


def test_reliance_raises_when_the_answer_to_a_new_field_has_no_coverage() -> None:
    """A server that does not read `request_id`, `include_content` or `keys` answers the
    plain list with no `coverage`. Fails when the client returns that answer as if the
    fields were read."""
    import pytest
    from loom import PastTimeNotAnswered

    for asked in ({"request_id": "q1"}, {"include_content": True}, {"keys": ["k1"]}):
        args = () if "request_id" in asked else ("r1",)
        with pytest.raises(PastTimeNotAnswered) as refused:
            _sent(*args, **asked)
        assert refused.value.fields == tuple(asked)
    # The plain call asks for nothing an older server lacks.
    assert _sent("r1")[1] == {"found": True, "items": [], "truncated": False}
