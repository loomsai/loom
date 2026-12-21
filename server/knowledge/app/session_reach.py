"""The caller's session reach in the namespaces of one read (`server.knowledge.domain.
session_reach`), and the writer list it compares `writer` with.

Read on every call and never cached across requests, so a changed switch or owner applies
on the next call; only the registry read behind a person's writer list is cached, for the
revocation refresh interval.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Collection

from server.auth.context import current_auth
from server.auth.own_namespace import caller_owns
from server.auth.service_accounts import (
    RegistryUnreadable,
    inheriting_tokens_of,
    read_sa_creator,
)
from server.core import pg
from server.core.errors import BackendUnavailableError
from server.knowledge.domain.session_reach import Reach, reach_from_rows
from server.knowledge.store import conversations as conversation_repo
from server.memory.app.provenance import session_owner
from server.memory.domain import trust
from server.settings import settings

log = logging.getLogger(__name__)


async def session_reach(org: str, namespaces: list[str]) -> Reach:
    """The caller's reach in each of `namespaces`. A directory that cannot be read refuses
    the read (503): reach decides who sees whose turns, so it never guesses."""
    try:
        rows = await conversation_repo.session_reach_rows(org, namespaces)
    except pg.PostgresUnavailableError:
        raise  # a refusal of its own: the registry's head is unreachable
    except Exception as e:  # every read failure refuses: reach is a security read, never a guess
        log.warning("session reach read failed: %s", type(e).__name__)
        raise BackendUnavailableError("the namespace directory could not be read") from e
    auth = current_auth()
    me = session_owner()
    owners = {str(r["namespace"]): str(r["owner_email"] or "") for r in rows}
    owned_flags, mine = await asyncio.gather(
        asyncio.gather(*(caller_owns(org, ns, owners.get(ns, ""), auth) for ns in namespaces)),
        my_writer_list(org, me),
    )
    owned = {ns for ns, own in zip(namespaces, owned_flags, strict=True) if own}
    return reach_from_rows(
        rows,
        namespaces,
        me=me,
        mine=mine,
        owned=owned,
        now_s=int(time.time()),
        deployment_days=max(0, settings.retention_conversations_days),
    )


async def my_writer_list(org: str, me: str) -> tuple[str, ...]:
    """The writers that are the caller: `me` and, when `me` is a person, the general tokens
    the person made that read through their grants. () for an empty `me`; `(me,)` for a
    token, which never reads its creator's or a sibling token's turns, and for a person
    when the registry cannot be read (fewer rows, never more)."""
    if not me:
        return ()
    if not me.startswith(trust.HUMAN_PREFIX):
        return (me,)
    try:
        subjects = await inheriting_tokens_of(org, trust.subject_of(me))
    except RegistryUnreadable:
        return (me,)
    tokens = sorted(trust.actor_for(s, is_service_account=True) for s in subjects)
    return (me, *tokens)


async def token_creators(org: str, writers: Collection[str]) -> dict[str, str]:
    """writer -> its creator's subject, for each token writer whose registry row names a
    person it reads as (an inheriting creator): what a hit prints for another person's
    token. A writer left out (a person, no row, revoked, an agent sign-up's account, or an
    unreadable registry) prints its own subject."""
    tokens = sorted(w for w in set(writers) if w.startswith(trust.PROCESS_PREFIX))

    async def creator_of(writer: str) -> str:
        try:
            found = await read_sa_creator(org, trust.subject_of(writer))
        except RegistryUnreadable:
            return ""
        if found is None or not found.inherits or found.kind == "agent":
            return ""
        return found.subject

    creators = await asyncio.gather(*(creator_of(w) for w in tokens))
    return {w: c for w, c in zip(tokens, creators, strict=True) if c}
