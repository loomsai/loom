"""code.repo_group.list, code.repo_group.set and code.repo_group.delete.

A caller sees a group when it reads one of its members (`repos.listing_gates`, the gate
`code.repos` lists each repository by): the members it can request are named, the ones
it cannot see counted. Only an admin of every member, old and new, edits a group. An edit
runs under a claim on the org's groups, since ClickHouse has no compare-and-set: of two
edits that read one version, the second waits, reads the first one's row and answers 409
on its `if_version`, and of two creates at the org's last free group, the second answers
422.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from server.auth.authz import may_act_in_org, row_in_scope, scope_refusal
from server.auth.context import current_auth
from server.code.api.models_repo_groups import (
    CodeRepoGroupDeleteInput,
    CodeRepoGroupDeleteOutput,
    CodeRepoGroupListInput,
    CodeRepoGroupListOutput,
    CodeRepoGroupSetInput,
    CodeRepoGroupSetOutput,
    RepoGroup,
)
from server.code.app import groups
from server.code.app.common import require_code_intel
from server.code.app.repos import listing_gates
from server.code.domain.repo_groups import (
    DELETE_OP,
    MAX_GROUPS_PER_ORG,
    MIN_GROUP_MEMBERS,
    SET_OP,
    GroupRecord,
    member_diff,
    next_version,
    normalise_members,
    refusal_text,
)
from server.code.store import repo_groups as store
from server.core import leases
from server.core.datetimes import as_aware_utc, naive_utc_now_ms
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.observability.audit import digest
from server.operations.base import Role


def _acting_org(org: str) -> str:
    """The org an edit acts in, refused for a caller of another org."""
    org = groups.org_of(org)
    auth = current_auth()
    if auth is not None and not may_act_in_org(auth, org):
        raise AuthInsufficientError(f"principal cannot act in org {quoted_name(org)}")
    return org


@asynccontextmanager
async def _claim(org: str) -> AsyncIterator[None]:
    """The deployment-wide claim on the org's groups, for the reads, checks and write of
    one edit: one per org, so the cap check and the insert of a create see every other
    create. 503 when another edit holds it past the wait."""
    # An edit is three reads, at most 32 grant checks and one insert; the TTL is margin.
    async with leases.holding(f"code.repo_group/{org}", ttl_s=30, wait_s=5.0) as held:
        if not held:
            raise OverloadedError(
                f"another repository group edit in org {quoted_name(org)} is in progress; "
                "retry shortly"
            )
        yield


def _version_after(stored: int) -> int:
    """The next write's version, on this server's clock in microseconds."""
    return next_version(stored, time.time_ns() // 1_000)


def _check_version(name: str, if_version: int | None, live: GroupRecord | None) -> None:
    """The edit's precondition: `if_version` 0 creates only, n replaces version n only."""
    if if_version is None:
        return
    if if_version == 0 and live is not None:
        raise PreconditionFailedError(
            f"repository group {name!r} exists; send its version as if_version to replace "
            "it, or choose another name",
            current_version=live.version,
        )
    if if_version > 0 and (live is None or live.version != if_version):
        raise PreconditionFailedError(
            "repository group changed since it was read; read it again with "
            "code.repo_group.list and send its version as if_version",
            current_version=live.version if live else 0,
        )


async def _require_admin(
    op: str, org: str, name: str, members: Sequence[str], *, typed: Collection[str] = ()
) -> None:
    """Refuse unless the caller is admin on every one of `members`. The refusal names a
    refused member the directory lists to the caller, and one the caller `typed`, with
    the same words whether that one is hidden, unknown or visible, so an edit is no way
    to learn which namespaces exist; the rest it counts. A check that cannot decide
    refuses (`row_in_scope`)."""
    ok = await asyncio.gather(*(row_in_scope(org, m, Role.ADMIN) for m in members))
    refused = [m for m, admin in zip(members, ok, strict=True) if not admin]
    if not refused:
        return
    gates = await listing_gates(current_auth(), org, refused)
    named = [m for m in refused if gates.get(m) is not None or m in typed]
    hidden = len(refused) - len(named)
    err = await scope_refusal(
        refusal_text(op, "maintain", name, named, hidden), Role.ADMIN, org, *refused
    )
    err.extra.update(repo_group=name, not_maintained=named, hidden_members=hidden)
    raise err


async def _indexed(org: str) -> set[str]:
    """The org's configured code namespaces."""
    from server.code.app.index.repo_registry import refresh_db_repos
    from server.code.domain.index.repos import configured_repos

    await refresh_db_repos()
    return {c.namespace for c in configured_repos() if c.org == org}


def _wire(
    rec: GroupRecord, gates: Mapping[str, bool | None], admin: Mapping[str, bool]
) -> RepoGroup:
    """The group as this caller sees it: `gates` are the listing gates of its indexed
    members (a member absent is no longer indexed), `admin` whether the caller is admin
    on each member of a group whose every indexed member it reads."""
    unreadable = [m for m in rec.members if gates.get(m) is False]
    hidden = sum(1 for m in rec.members if m in gates and gates[m] is None)
    readable = not unreadable and not hidden
    return RepoGroup(
        repo_group=rec.repo_group,
        members=[m for m in rec.members if gates.get(m) is not None],
        description=rec.description,
        readable=readable,
        maintainer=readable and all(admin.get(m, False) for m in rec.members),
        unreadable=unreadable,
        hidden_members=hidden,
        not_indexed=sum(1 for m in rec.members if m not in gates),
        version=rec.version,
        updated_at=as_aware_utc(rec.updated_at).isoformat(),
    )


async def handle_code_repo_group_list(input: CodeRepoGroupListInput) -> CodeRepoGroupListOutput:
    """Every group of the org with a member the caller reads, or those holding
    `member` when the caller reads it. A caller of another org, and one that does not
    read `member`, get [] as for an org with no group. The filter is not named
    `namespace`: both transports fill an absent `namespace` of a code op with the
    caller's default code namespace. It reads the table, not the cache: an edit sends
    the version answered here back as `if_version`."""
    require_code_intel()
    org = groups.org_of(input.org)
    auth = current_auth()
    if auth is not None and not may_act_in_org(auth, org):
        return CodeRepoGroupListOutput(groups=[])
    recs = [
        r
        for r in await store.groups_of_org(org, fresh=True)
        if not input.member or input.member in r.members
    ]
    if not recs:
        return CodeRepoGroupListOutput(groups=[])
    gates = await listing_gates(auth, org, {m for r in recs for m in r.members})
    if input.member and gates.get(input.member) is not True:
        return CodeRepoGroupListOutput(groups=[])
    visible = [r for r in recs if any(gates.get(m) is True for m in r.members)]
    # Whether the caller maintains a group matters only where it reads every indexed
    # member; the flag decides nothing shown, so a check that cannot decide is just "no".
    whole = [r for r in visible if all(gates.get(m, True) for m in r.members)]
    asked = list(dict.fromkeys(m for r in whole for m in r.members))
    ok = await asyncio.gather(
        *(row_in_scope(org, m, Role.ADMIN, hides_answer=False) for m in asked)
    )
    admin = dict(zip(asked, ok, strict=True))
    return CodeRepoGroupListOutput(groups=[_wire(r, gates, admin) for r in visible])


async def handle_code_repo_group_set(input: CodeRepoGroupSetInput) -> CodeRepoGroupSetOutput:
    """Create or replace a group. The caller must be admin on every member of the group
    as stored and as sent; every member sent must be an indexed code namespace of the
    org."""
    require_code_intel()
    org = _acting_org(input.org)
    name = input.repo_group
    new = normalise_members(input.members)
    if len(new) < MIN_GROUP_MEMBERS:
        raise ValidationError(
            f"{SET_OP}: a repository group needs at least {MIN_GROUP_MEMBERS} distinct members"
        )
    async with _claim(org):
        old = await store.fetch_group(org, name)
        live = old if old is not None and not old.is_deleted else None
        _check_version(name, input.if_version, live)
        live_old = live.members if live else ()
        await _require_admin(SET_OP, org, name, list(dict.fromkeys([*live_old, *new])), typed=new)
        # Reached only by an admin of every name sent: one who could list them anyway.
        indexed = await _indexed(org)
        unknown = [m for m in new if m not in indexed]
        if unknown:
            raise ValidationError(
                f"{SET_OP}: not indexed code namespaces of org {org!r}: {', '.join(unknown)}"
            )
        if live is None and len(await store.groups_of_org(org, fresh=True)) >= MAX_GROUPS_PER_ORG:
            raise ValidationError(
                f"{SET_OP}: this org has {MAX_GROUPS_PER_ORG} repository groups; delete one first"
            )
        now = naive_utc_now_ms()
        base = old.version if old else 0
        rec = GroupRecord(
            org=org,
            repo_group=name,
            members=tuple(new),
            description=input.description,
            created_at=live.created_at if live else now,
            updated_at=now,
            is_deleted=False,
            version=_version_after(base),
        )
        await store.write_group(rec, base_version=base)
        groups.invalidate(org)
    added, removed = member_diff(live_old, new)
    # Admin on every member, each of them indexed: each is readable, and maintained.
    every = dict.fromkeys(new, True)
    return CodeRepoGroupSetOutput(
        group=_wire(rec, every, every), created=live is None, added=added, removed=removed
    )


async def handle_code_repo_group_delete(
    input: CodeRepoGroupDeleteInput,
) -> CodeRepoGroupDeleteOutput:
    """Delete a group: a version marked deleted, so a later create continues its
    versions. The caller must be admin on every stored member."""
    require_code_intel()
    org = _acting_org(input.org)
    name = input.repo_group
    async with _claim(org):
        old = await store.fetch_group(org, name)
        if old is None or old.is_deleted:
            raise NotFoundError(f"{DELETE_OP}: no repository group {name!r}")
        await _require_admin(DELETE_OP, org, name, old.members)
        gone = dataclasses.replace(
            old,
            updated_at=naive_utc_now_ms(),
            is_deleted=True,
            version=_version_after(old.version),
        )
        await store.write_group(gone, base_version=old.version)
        groups.invalidate(org)
    return CodeRepoGroupDeleteOutput(repo_group=name, deleted=True, members=list(old.members))


def group_audit_subject(input: Any, response: Any) -> dict[str, Any]:
    """A set's or a delete's audit row: the group, its members, what changed and the
    version written. The description is recorded as a digest, never as text. A reader
    gets only the members `code.repos` lists to it named (`groups.listed_members`)."""
    group = response.get("group") or {}
    description = getattr(input, "description", "")
    return {
        "org": groups.org_of(input.org),
        "repo_group": input.repo_group,
        "members": sorted(group.get("members") or response.get("members") or []),
        "added": response.get("added", []),
        "removed": response.get("removed", []),
        "created": bool(response.get("created", False)),
        "deleted": bool(response.get("deleted", False)),
        "version": int(group.get("version") or 0),
        **({"description": digest(description)} if description else {}),
    }


def group_audit_namespace(input: Any, response: Any) -> str:
    """The namespace a set's or a delete's audit row is filed under: `-`, as for an
    erasure that spans namespaces, so only a caller that reads the org whole reads it.
    Not a member: a build before the group rule answers the row as stored, which would
    name every member to that member's readers."""
    return "-"
