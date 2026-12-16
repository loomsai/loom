"""The channel an act records (FR-47): `mcp` over MCP whatever the request stated,
`worker` outside a request and for a worker's actor, otherwise the stated channel, `http`
when none or one this build does not know."""

from __future__ import annotations

import pytest

from server.knowledge.app import client_channel
from server.knowledge.domain import marks
from server.observability import invocation


@pytest.mark.parametrize(
    ("transport", "sent", "actor", "channel"),
    [
        ("http", "cli", "human:ada", "cli"),
        ("http", "cli_unattended", "human:ada", "cli_unattended"),
        ("http", "dashboard", "human:ada", "dashboard"),
        ("http", None, "process:bot", "http"),
        ("http", "http", "process:bot", "http"),
        ("http", "mcp", "process:bot", "http"),  # only the transport says mcp
        ("http", "worker", "human:ada", "http"),  # nor may a request claim a worker
        ("mcp", "dashboard", "human:ada", "mcp"),
        ("mcp", "cli", "process:bot", "mcp"),
        ("mcp", None, "process:bot", "mcp"),
        ("http", "dashboard", "worker:code-repo-documents", "worker"),
        ("", "dashboard", "human:ada", "worker"),
        ("", None, "", "worker"),
    ],
)
def test_resolve(transport: str, sent: str | None, actor: str, channel: str) -> None:
    with invocation.bind({"transport": transport} if transport else {}):
        assert client_channel.resolve(sent, actor=actor) == channel


@pytest.mark.parametrize(
    ("actor", "kind"),
    [
        ("human:ada", "person"),
        ("process:ci-bot", "agent"),
        ("svc:pipeline", "agent"),
        ("", "agent"),
        ("worker:code-doc-anchors", "worker"),
    ],
)
def test_the_kind_of_an_actor(actor: str, kind: str) -> None:
    assert marks.actor_kind(actor) == kind
