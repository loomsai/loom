"""Repository groups for the code ops: an org's group list, the groups holding a
namespace, the authorization every op given `repo_group` runs before any work, the
members such a read runs on and the one it leads with, and the members an edit's audit
row names to its reader.

These read the list from a 30-second process cache that an edit on this replica drops.
`code.repo_group.list` reads the table instead, since an edit sends back the version it
answers. Only the membership is cached: every call decides afresh which members its
caller reads, with `repos.listing_gates`, the gate `code.repos` lists each repository by.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

from server.auth.authz import scope_refusal
from server.auth.context import current_auth
from server.code.app.search_fanout import fanout_cap
from server.code.domain.repo_groups import EDIT_OPS, GroupRecord, audit_members, refusal_text
from server.code.domain.scope import current_code_scope
from server.code.store import repo_groups as store
from server.core.errors import NotFoundError, ValidationError
from server.core.ttl_cache import TtlCache
from server.operations.base import Role
from server.settings import settings

# An edit reaches the other replicas within 30 s; authorization is never cached.
_ORG_GROUPS: TtlCache[str, tuple[GroupRecord, ...]] = TtlCache(
    30.0, name="code.repo_groups", maxsize=256
)


def org_of(org: str) -> str:
    """The org a group op acts in: the one given, else the deployment's code org."""
    org = org or settings.code_org
    if not org:
        raise ValidationError("no org given and this deployment sets no default (LOOM_CODE_ORG)")
    return org


async def org_groups(org: str) -> tuple[GroupRecord, ...]:
    """The org's live groups, in name order, as cached for up to 30 s."""
    hit = _ORG_GROUPS.get(org)
    if hit is None:
        # Counted from before the read, so a fill that spans an edit keeps the old list
        # for at most 30 s.
        started = time.monotonic()
        hit = tuple(await store.groups_of_org(org))
        _ORG_GROUPS.put(org, hit, started=started)
    return hit


def invalidate(org: str) -> None:
    """Drop the org's cached list after a write on this replica. The cached readers
    still see the old list for up to 30 s when a fill that began before the write puts
    it back, or when the next fill's read, not sequentially consistent, misses the
    insert."""
    _ORG_GROUPS.pop(org)


async def resolve(org: str, name: str) -> GroupRecord | None:
    """The live group named `name`; None for an unknown or malformed name."""
    name = name.strip()
    return next((g for g in await org_groups(org) if g.repo_group == name), None)


async def holding(org: str, ns: str) -> list[str]:
    """The names of the groups holding `ns`, in name order."""
    return [g.repo_group for g in await org_groups(org) if ns in g.members]


async def holding_map(org: str) -> dict[str, list[str]]:
    """Each member namespace of the org's groups, with the names of the groups holding
    it in name order."""
    out: dict[str, list[str]] = {}
    for g in await org_groups(org):
        for m in g.members:
            out.setdefault(m, []).append(g.repo_group)
    return out


async def authorize(org: str, group: str, *, op: str) -> list[str]:
    """The group's indexed members, in stored order, once the caller reads every one.

    No such group, and a group whose members the caller reads none of, answer the same
    404, so a read op cannot probe group names. A group with a member the caller cannot
    read is refused (403): the refusal names each member `code.repos` lists to the caller
    as request-only and counts the ones it hides. Members no longer indexed are skipped.
    A gate that cannot decide lists its member request-only or hides it, so the group is
    refused: this path fails closed."""
    from server.code.app.repos import listing_gates

    rec = await resolve(org, group)
    missing = NotFoundError(f"{op}: no repository group {group.strip()!r}")
    if rec is None:
        raise missing
    gates = await listing_gates(current_auth(), org, rec.members)
    configured = [m for m in rec.members if m in gates]
    readable = [m for m in configured if gates[m] is True]
    if not readable:
        raise missing
    refused = [m for m in configured if gates[m] is not True]
    if refused:
        named = [m for m in refused if gates[m] is False]
        hidden = len(refused) - len(named)
        # The members one call may name, so the suggested call is one the server takes.
        text = refusal_text(op, "read", rec.repo_group, named, hidden, readable[: fanout_cap()])
        err = await scope_refusal(text, Role.VIEWER, org, *refused)
        err.extra.update(repo_group=rec.repo_group, request_access=named, hidden_members=hidden)
        raise err
    return configured


def lead_of(org: str, group: str, members: list[str], named: str, *, op: str) -> str:
    """The member a read of `group` leads with, '' for none: `named`, the namespace the
    request named, when it is one of `members`, the group's indexed members (a stored
    member whose repository is no longer indexed is not). The MCP connection's code
    scope fills a namespace the call left out (`apply_code_scope`), and the request
    cannot tell it from the same namespace named, so the scope's namespace leads when it
    is one of them and is passed over otherwise, named or filled. Any other namespace
    named is refused. Call it after `authorize`, so a caller never learns the members of
    a group it cannot use."""
    if named in members:
        return named
    if not named or current_code_scope() == (org, named):
        return ""
    raise ValidationError(
        f"{op}: namespace {named!r} is not an indexed member of repository group "
        f"{group.strip()!r}; pass one of its members as namespace"
    )


async def scope_of(inp: Any, *, op: str) -> tuple[str, list[str]]:
    """(org, members) of a read given `repo_group`: the group's indexed members once the
    caller reads every one (`authorize`), led by the member `lead_of` picks."""
    if inp.namespaces:
        raise ValidationError(f"{op}: repo_group and namespaces are exclusive; pass one")
    org = org_of(inp.org)
    members = await authorize(org, inp.repo_group, op=op)
    if lead := lead_of(org, inp.repo_group, members, inp.named_namespace, op=op):
        return org, [lead, *(m for m in members if m != lead)]
    return org, members


async def listed_members(org: str, rows: Iterable[tuple[str, str]]) -> frozenset[str]:
    """The members, among those the group edit rows of `rows` name, that `code.repos`
    lists to the caller, readable or request-only: the ones `caller_audit_subject`
    names to it. `rows` are `(event_type, subject)` pairs of one audit answer in `org`.
    Rows of other events cost no read."""
    from server.code.app.repos import listing_gates

    named = {m for event, subject in rows if event in EDIT_OPS for m in audit_members(subject)}
    if not named:
        return frozenset()
    gates = await listing_gates(current_auth(), org, named)
    return frozenset(m for m, gate in gates.items() if gate is not None)
