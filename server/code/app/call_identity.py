"""Who made a code call and from where: its session, client, actor and origin, read from
the request's declared invocation values and its token, never from a body field that
names the actor."""

from __future__ import annotations

import re
from dataclasses import dataclass

from server.code.domain.clients import CLIENT_IDS, ID_RE
from server.memory.app.provenance import label_actor, writer_actor
from server.memory.domain.trust import fold_principal
from server.observability import invocation
from server.observability.consumer import UI_CONSUMER, current_consumer

_SESSION = re.compile(ID_RE)


@dataclass(frozen=True, slots=True)
class CallIdentity:
    session_id: str  # the id rule (`ID_RE`), or "-" when the call named no session
    client: str  # one of CLIENT_IDS
    actor: str  # label_actor(): the case-folded principal, "-" with no auth
    origin: str  # tool | hook | unknown, or worker, which only the server binds


def code_call_identity(*, body_client: str = "", body_session: str = "") -> CallIdentity:
    """The identity of the current code call, each field by its first rule that holds.
    Reads context variables only, so a caller takes it before any deferred task."""
    session = body_session if _SESSION.fullmatch(body_session) else ""
    return CallIdentity(
        session_id=session or invocation.declared("conversation_id") or "-",
        client=_client(body_client),
        actor=label_actor(),
        origin=invocation.declared("origin") or "unknown",
    )


def _client(body_client: str) -> str:
    # Any letter case, as `request_repo.parse_request_client` reads the same header.
    for named in (body_client, invocation.declared("client")):
        if (client := named.lower()) in CLIENT_IDS:
            return client
    if invocation.declared("origin") == "hook":
        return "unknown"  # a hook too old to name its client
    if invocation.declared("transport") == "mcp":
        return "mcp"
    if current_consumer() == UI_CONSUMER:
        return "dashboard"
    return "sdk"


async def own_actor_spellings(org: str) -> list[str]:
    """Every folded actor spelling of the caller's principal, sorted, as rows store
    `label_actor()`; [] with no auth. A failed alias read narrows it to the subject."""
    # Lazy: the memory search module imports the code plane.
    from server.memory.app.search.trace import reader_actors

    return sorted({fold_principal(a) for a in await reader_actors(org, writer_actor())})
