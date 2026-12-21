"""Seeds the mentor's caches for a unit case, as `mentor_profile` keeps them: one read
of the agent and, built from it, the profile as each caller is told it."""

from __future__ import annotations

from collections.abc import Iterable

from server.auth.jwt import AuthInfo
from server.insights.app import mentor as m
from server.insights.app.mentor_rules import MentorProfile


def seed_profile(
    identity: tuple[str, str, str],
    ttl_s: float,
    profile: MentorProfile | None,
    *,
    callers: Iterable[AuthInfo | None] = (None,),
) -> m._AgentRead:
    """Keep `profile` for `ttl_s` seconds as a fresh read of the agent `identity` and as
    each of `callers` is told it (None: the caller with no principal bound). The read
    starts the agent's set of said codes from the profile, as a read of the store does.
    Returns the read, for a case that keeps another profile for one of its callers."""
    read = m._AgentRead(profile, m._shown_codes(profile))
    m._reads.put((*identity, m.WINDOW_SECONDS_DEFAULT), read, ttl_s=ttl_s)
    for auth in callers:
        m._cache_put(identity, ttl_s, profile, auth=auth, read=read)
    return read
