"""Wire models of `code.hook_events`: a code hook's post of the local reads and searches
it checked. Each event is validated on its own (`server.code.domain.hook_events`), so a
bad event is dropped and counted, never a 422."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from server.code.api.models_common import _CodeIdentity
from server.code.domain.clients import ID_RE
from server.code.domain.hook_events import MAX_EVENTS


class CodeHookEventsInput(_CodeIdentity):
    """Record what a code hook decided about the local reads and searches of one session.
    Each kept event is stored as one row; `org` and `namespace` name the repository branch
    the events belong to."""

    session_id: str = Field(pattern=ID_RE, description="The client's session id; required.")
    client: str = Field(
        "unknown",
        max_length=32,
        description=(
            "The hook client id, in any letter case; a value that names no hook client lets "
            "the X-Loom-Client header decide, and the row stores unknown when neither does."
        ),
    )
    hook_version: str = Field(
        "", max_length=32, description="The plugin or bundle version that wrote the events."
    )
    events: list[dict[str, Any]] = Field(
        max_length=MAX_EVENTS,
        description=(
            "Up to 200 events of this session, each checked on its own; the event fields "
            "are listed on the agent-use page."
        ),
    )


class CodeHookEventsOutput(BaseModel):
    recorded: int = Field(description="Events stored.")
    dropped: int = Field(description="Events not stored; recorded + dropped = events posted.")
    # keys from DROPPED_REASONS (server/code/domain/hook_events.py)
    dropped_reasons: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Events not stored, by reason: invalid, stale_ts, future_ts, unknown_reason, "
            "log_off (the deployment records no code telemetry)."
        ),
    )
