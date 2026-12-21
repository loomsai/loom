"""Who may reach a speaker erasure's namespaces through the org-wide view.

An org admin admitted by the org-wide view alone (`authz.org_wide_admin`) never reaches a
restricted namespace hidden from it, nor a collection it may not read, and its reads never
reach a repository its reach does not cover: a speaker preview answers titles, addresses,
turns and decisions, so it is refused such a namespace by name and never searches one
under `["*"]`, as `handle_erasure_export` does. A speaker erasure's own check keeps the
repositories: it deletes what the person wrote there, and reads none of it.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass

from server.auth import authz, sharing
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.core.listed_names import quoted_name
from server.operations.base import Role


def across_namespaces(org: str) -> str:
    """The refusal of a speaker erasure or preview across namespaces of `org` without the
    org-wide view."""
    return (
        f"Erasing across namespaces needs an org admin of org {quoted_name(org)} signed in "
        "itself, or a platform admin."
    )


@dataclass(frozen=True, slots=True)
class OrgWideView:
    """What the current caller may not reach of the org, whatever its role."""

    hidden: frozenset[str]  # namespaces hidden from it by name; never "*"
    readable: frozenset[str] | None  # collections it may read; None: every one


async def org_wide_view(auth: AuthInfo, org: str, *, erasing: bool = False) -> OrgWideView | None:
    """The caller's view of the org, for a read: less the restricted namespaces hidden
    from it and the repositories its reach does not cover (`repositories_hidden`);
    `erasing`, for a speaker erasure's own check, less the restricted namespaces alone.
    None when they cannot be told, which admits nothing by the view."""
    hidden = await auth_context.restricted_namespaces_hidden_from(org)
    if "*" in hidden:
        return None
    if not erasing:
        repositories = await auth_context.repositories_hidden(auth, org)
        if "*" in repositories:
            return None
        hidden = [*hidden, *repositories]
    readable = None if authz.is_platform_admin(auth) else await sharing.readable(auth, org)
    return OrgWideView(frozenset(hidden), None if readable is None else frozenset(readable))


def admits_org_wide(ns: str, view: OrgWideView) -> bool:
    """Whether the view reaches `ns`: not hidden, and not a collection it may not read."""
    if ns in view.hidden:
        return False
    return not (sharing.is_collection(ns) and view.readable is not None and ns not in view.readable)


async def saga_visible(auth: AuthInfo, org: str, namespaces: Sequence[str] | None) -> bool:
    """Whether the caller may read a speaker saga whose stored scope names `namespaces`
    (None: unparsable), in `erasure.status` and `erasure.list` alike: an org-wide admin, or
    an admin of one of its namespaces, whose view reaches every one of them. An org-wide
    admin is decided by its view alone: its org role passes `row_in_scope` on every
    ordinary namespace, which would serve a scope that also names a hidden one."""
    if namespaces is None:
        return authz.org_wide_admin(auth, org)
    scope = tuple(namespaces)
    return scope in await visible_scopes(auth, org, [scope])


async def visible_scopes(
    auth: AuthInfo, org: str, scopes: Collection[tuple[str, ...]]
) -> set[tuple[str, ...]]:
    """The scopes of `scopes` whose sagas the caller may read by `saga_visible`'s rule,
    decided together for a page of sagas: at most one `row_in_scope` per namespace, each
    scope stopping at the first namespace it administers, and one view read, none when no
    scope passed the admin test."""
    org_wide = authz.org_wide_admin(auth, org)
    admin_of: dict[str, bool] = {}

    async def administers(scope: tuple[str, ...]) -> bool:
        for ns in scope:
            if ns not in admin_of:
                admin_of[ns] = await authz.row_in_scope(org, ns, Role.ADMIN)
            if admin_of[ns]:
                return True
        return False

    admitted = [s for s in scopes if org_wide or await administers(s)]
    view = await org_wide_view(auth, org) if admitted else None
    if view is None:
        return set()
    return {s for s in admitted if all(admits_org_wide(ns, view) for ns in s)}


__all__ = [
    "across_namespaces",
    "OrgWideView",
    "admits_org_wide",
    "org_wide_view",
    "saga_visible",
    "visible_scopes",
]
