"""`Agent.run.revision_runs` posts the item and the window to `run.revision_runs` under
the agent's org and namespace and returns the answer as the server sent it."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from loom import Agent


def _sent(*args: Any, **kwargs: Any) -> tuple[list[tuple[str, dict[str, Any]]], Any, Any]:
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[tuple[str, dict[str, Any]]] = []
    answer = {"found": False, "revisions": [], "truncated": False}

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append((op_path, payload))
        return answer

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        out = asyncio.run(agent.run.revision_runs(*args, **kwargs))
    finally:
        asyncio.run(agent.close())
    return sent, out, answer


def test_revision_runs_posts_the_item_and_window_to_its_op() -> None:
    since = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)

    sent, out, answer = _sent(
        "docs://guide", "document", since=since, until="2026-05-20T00:00:00Z", limit=3
    )

    assert sent == [
        (
            "/v1/run.revision_runs",
            {
                "org": "o",
                "namespace": "n",
                "limit": 3,
                "kind": "document",
                "key": "docs://guide",
                "since": "2026-05-01T12:00:00+00:00",
                "until": "2026-05-20T00:00:00Z",
            },
        )
    ]
    assert out is answer


def test_revision_runs_sends_the_named_run_namespaces() -> None:
    [(_, named)] = _sent("metric/active-users", run_namespaces=("alice-home", "@me"))[0]
    [(_, empty)] = _sent("metric/active-users", run_namespaces=[])[0]

    assert named["run_namespaces"] == ["alice-home", "@me"]
    # An empty list is not sent: a server without the field names it in `ignored_args`.
    assert "run_namespaces" not in empty


def test_revision_runs_by_report_sends_the_report_id_and_no_key() -> None:
    """The server refuses a report beside a key or a kind the caller set, so the helper
    sends neither, its default kind included."""
    sent, out, answer = _sent(report_id="3f9a1c", limit=5)

    assert sent == [
        ("/v1/run.revision_runs", {"org": "o", "namespace": "n", "limit": 5, "report_id": "3f9a1c"})
    ]
    assert out is answer


def test_revision_runs_sends_no_window_it_was_not_given() -> None:
    [(path, body)] = _sent("metric/active-users")[0]

    assert path == "/v1/run.revision_runs"
    assert body == {
        "org": "o",
        "namespace": "n",
        "kind": "memory",
        "key": "metric/active-users",
        "limit": 10,
    }
