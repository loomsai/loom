"""The client channel an act on a document records (FR-47): who closed a mark, confirmed
a section or changed a namespace's anchor rules, and through which client.

The transport comes from the call's binding (`invocation.call_transport`); the request
names the rest, and is believed only where the transport cannot tell: over MCP the
channel is `mcp` whatever the request stated.
"""

from __future__ import annotations

from typing import cast, get_args

from server.knowledge.api.models_anchors import ClientChannelIn
from server.knowledge.domain.marks import ClientChannel, actor_kind
from server.observability.invocation import call_transport

_STATED: frozenset[str] = frozenset(get_args(ClientChannelIn))


def resolve(sent: str | None, *, actor: str) -> ClientChannel:
    """The channel `actor`'s act records: `worker` for a worker's actor or outside a
    request, `mcp` for any call over MCP, otherwise what the client stated (`dashboard`,
    `cli`, `cli_unattended`, `http`), `http` when it stated none or a value this build
    does not know."""
    transport = call_transport()
    if actor_kind(actor) == "worker" or transport == "":
        return "worker"
    if transport == "mcp":
        return "mcp"
    return cast(ClientChannel, sent) if sent in _STATED else "http"
