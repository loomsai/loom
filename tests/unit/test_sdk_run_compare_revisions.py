"""`Agent.run.compare_revisions` posts the item, the two versions as decimal text, the
task set and the window to `run.compare_revisions` under the agent's org and namespace
and returns the answer as the server sent it."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from loom import Agent

V1 = 1_780_000_000_000_000_001


def _sent(*args: Any, **kwargs: Any) -> tuple[list[tuple[str, dict[str, Any]]], Any, Any]:
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[tuple[str, dict[str, Any]]] = []
    answer = {"found": False, "missing": ["baseline"], "baseline": None, "compared": None}

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append((op_path, payload))
        return answer

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        out = asyncio.run(agent.run.compare_revisions(*args, **kwargs))
    finally:
        asyncio.run(agent.close())
    return sent, out, answer


def test_compare_revisions_sends_both_versions_as_text_and_the_task_set() -> None:
    """A memory version is above 2^53: sent as a number it would be rounded on the way.
    Fails when a version given as an integer is not sent as its decimal text."""
    since = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)

    sent, out, answer = _sent(
        "metric/active-users",
        V1,
        str(V1 + 1),
        task_set={"model": ("m-large", ""), "agent": ["planner"]},
        run_namespaces=("alice-home", "@me"),
        since=since,
        until="2026-05-20T00:00:00Z",
    )

    assert sent == [
        (
            "/v1/run.compare_revisions",
            {
                "org": "o",
                "namespace": "n",
                "kind": "memory",
                "key": "metric/active-users",
                "baseline": "1780000000000000001",
                "compared": "1780000000000000002",
                "task_set": {"model": ["m-large", ""], "agent": ["planner"]},
                "run_namespaces": ["alice-home", "@me"],
                "since": "2026-05-01T12:00:00+00:00",
                "until": "2026-05-20T00:00:00Z",
            },
        )
    ]
    assert out is answer


def test_compare_revisions_of_a_document_sends_only_what_was_given() -> None:
    [(_, payload)] = _sent("doc://handbook/leave.md", 3, 4, "document", run_namespaces=[])[0]

    assert payload == {
        "org": "o",
        "namespace": "n",
        "kind": "document",
        "key": "doc://handbook/leave.md",
        "baseline": "3",
        "compared": "4",
    }
