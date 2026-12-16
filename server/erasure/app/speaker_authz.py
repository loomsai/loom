"""Who may reach a speaker erasure's namespaces through the org-wide view.

An org admin admitted by the org-wide view alone (`authz.org_wide_admin`) never reaches a
restricted namespace hidden from it, nor a collection it may not read: a speaker preview
answers titles, addresses, turns and decisions, so it is refused such a namespace by
name and never searches one under `["*"]`, as `handle_erasure_export` does.
"""

from __future__ import annotations

from dataclasses import dataclass

from server.auth import authz, sharing
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo


@dataclass(frozen=True, slots=True)
class OrgWideView:
    """What the current caller may not reach of the org, whatever its role."""

    hidden: frozenset[str]  # restricted namespaces hidden from it; never "*"
    readable: frozenset[str] | None  # collections it may read; None: every one


async def org_wide_view(auth: AuthInfo, org: str) -> OrgWideView | None:
    """The caller's view of the org; None when the restricted namespaces cannot be told,
    which admits nothing by the view."""
    hidden = await auth_context.restricted_namespaces_hidden_from(org)
    if "*" in hidden:
        return None
    readable = None if authz.is_platform_admin(auth) else await sharing.readable(auth, org)
    return OrgWideView(frozenset(hidden), None if readable is None else frozenset(readable))


def admits_org_wide(ns: str, view: OrgWideView) -> bool:
    """Whether the view reaches `ns`: not hidden, and not a collection it may not read."""
    if ns in view.hidden:
        return False
    return not (sharing.is_collection(ns) and view.readable is not None and ns not in view.readable)


__all__ = ["OrgWideView", "admits_org_wide", "org_wide_view"]
