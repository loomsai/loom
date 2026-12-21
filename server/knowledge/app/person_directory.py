"""A chat workspace's member directory, read with the workspace's own token: the names the
member ids a person preview matched show now (docs/architecture/speaker-erasure.md).

The workspaces are those `speaker_documents.resolve_slack_org` answered. A directory that
cannot be read (a refused or failed call, the deadline) answers `readable=False` with what
it found before, so a failure never reads as "no name". Every call draws on the budget of
the workspace's drawer and ends by the deadline.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from server.clients import slack
from server.knowledge.app import source_draw
from server.knowledge.app.speaker_documents import SlackSpace

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MemberNames:
    names: Mapping[str, str] = field(default_factory=dict)  # member id -> its name now
    readable: bool = True


async def member_names(space: SlackSpace, ids: Sequence[str], *, deadline: float) -> MemberNames:
    """Each of `ids` the workspace holds, with its name as the sync renders a mention of
    it (`users.info`), asked with the workspace's token on its drawer's budget. An id the
    workspace does not hold has no name there; a failed call, or one not answered by the
    deadline (a `time.monotonic()`), ends the pass unread."""
    names: dict[str, str] = {}
    with source_draw.live_scope(space.drawer, deadline=deadline):
        for ident in ids:
            left = deadline - time.monotonic()
            if left <= 0:
                return MemberNames(names, readable=False)
            try:
                async with asyncio.timeout(left):
                    user = await slack.user_info(space.token, ident)
            except (ValueError, slack.NotFound):
                continue  # not a member id of this workspace: no name
            except Exception as e:  # noqa: BLE001 — an unanswered lookup is a line, never a failed preview
                log.info("person directory: users.info failed: %s", type(e).__name__)
                return MemberNames(names, readable=False)
            names[ident] = user.name
    return MemberNames(names)


__all__ = ["MemberNames", "member_names"]
