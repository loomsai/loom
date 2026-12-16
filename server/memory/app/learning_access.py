"""Access to private review candidates: unapproved definitions, which may contain a
team's queries, and a curator's drafts, which no person has read yet."""

from __future__ import annotations

from collections.abc import Sequence

from server.memory.domain.definitions import PRIVATE_CANDIDATE_KINDS
from server.settings import settings


async def private_candidates_visible(org: str, namespace: str) -> bool:
    """Whether the caller reads `namespace`'s private candidates."""
    return bool(await private_candidates_visible_in(org, [namespace]))


async def private_candidates_visible_in(org: str, namespaces: Sequence[str]) -> list[str]:
    """Those of `namespaces`, in order, whose private candidates (`PRIVATE_CANDIDATE_KINDS`)
    the caller reads: only a namespace admin does. Asked through one gate, it reads the
    caller's grants once. For a platform admin's checks that no claim or grant covers, it
    reads the org's repository registry once when it asks about two or more namespaces
    (`repositories_read_once`)."""
    from server.auth.authz import CachedGate
    from server.auth.context import current_auth
    from server.auth.directory import repositories_read_once
    from server.operations.base import Role

    auth = current_auth()
    if auth is None:
        return [] if settings.auth_actually_required() else list(namespaces)
    gate = CachedGate(auth, org)
    with repositories_read_once(namespaces):
        return [ns for ns in namespaces if await gate.admits(ns, Role.ADMIN)]


async def candidate_visible(org: str, namespace: str, source_kind: str) -> bool:
    """Ordinary learnings remain reader-visible; a private candidate needs admin."""
    return source_kind not in PRIVATE_CANDIDATE_KINDS or await private_candidates_visible(
        org, namespace
    )
