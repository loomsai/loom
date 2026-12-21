"""The repository namespace a request may read.

A repository keeps what agents read about it beyond its code (its documents
and its decision memories) in one place: its trunk branch's code namespace
(the first of `repos.repo_members`). Every branch of the repository reads that one
namespace, and it carries the repository's own access, so a restricted
repository's documents and decisions are as restricted as its code.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from server.auth.authz import row_in_scope, row_reach
from server.code.app.common import resolve_code_identity
from server.code.domain.index import repo_documents
from server.code.domain.index.remote import repo_id_of
from server.code.domain.index.repos import (
    RegistryUnread,
    configured_repos,
    derived_once,
    page_namespaces,
    repo_for_namespace,
    repo_members,
)
from server.code.domain.scope import current_code_scope
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger("loom.repo_scope")


def trunk_namespace_of(org: str, code_namespace: str) -> str:
    """The trunk code namespace of the repository `code_namespace` indexes;
    "" when it is not a repository index."""
    cfg = repo_for_namespace(org, code_namespace)
    if cfg is None:
        return ""
    members = repo_members(org, cfg.repo)
    return members[0].namespace if members else ""


async def readable_repo_namespace(org: str, code_namespace: str) -> str:
    """`trunk_namespace_of`, passed through the gate for the current
    principal (VIEWER); "" when unbound, refused, or the check fails (closed). A grant
    that could not be read is noted: the repository legs it drops may be readable."""
    try:
        ns = trunk_namespace_of(org, code_namespace)  # refuses until the registry is read
        if not ns:
            return ""
        verdict = await row_reach(org, ns, Role.VIEWER)
        if verdict is None:
            degradations.partial("identity", "repo_gate_unverified")
        return ns if verdict else ""
    except RegistryUnread as e:  # unread: closed, and no warning per request
        degradations.partial("identity", "repo_registry_unread", e)
        return ""
    except Exception as e:  # noqa: BLE001 — a gate that cannot check refuses
        degradations.partial("identity", "repo_gate_unchecked", e)
        # One line per scoped request while the grants read is down.
        log.warning("repository namespace gate failed (closed): %s", e)
        return ""


def repo_trunk(org: str, repo: str) -> tuple[str, str]:
    """(trunk code namespace, `repo:<id>` tag) of the repository `repo` names (owner/name
    or a remote URL), matched by owner/name (`repo_slug`) as code.repos matches a
    candidate, without its fork-to-upstream step; ("", "") when no repository configured
    in `org` is that one. It reads the configured snapshot: the caller refreshes it
    (`refresh_db_repos`) and gates."""
    from server.code.app.repos import repo_slug
    from server.code.domain.index.remote import entry_tag

    slug = repo_slug(repo)
    entries = [c for c in configured_repos() if slug and c.org == org and repo_slug(c.repo) == slug]
    if not entries:
        return "", ""
    # The entries that spell the repository as the first does; any of them may be the one
    # that names the remote.
    same = [c for c in entries if c.repo == entries[0].repo]
    tag = next((t for c in same if (t := entry_tag(c.git_remote, c.repo))), "")
    return trunk_namespace_of(org, entries[0].namespace), tag


def namespace_repo_tag(org: str, namespace: str) -> str:
    """`repo:<id>` of the repository configured for code namespace `namespace` in
    `org`, whichever of its branches that is; "" when none is, or the registry is
    unread (closed). The namespace's name is never read as a repository id."""
    from server.code.domain.index.remote import entry_tag

    try:
        cfg = repo_for_namespace(org, namespace)
    except RegistryUnread:
        return ""
    return entry_tag(cfg.git_remote, cfg.repo) if cfg is not None else ""


async def session_repo_tag(org: str, write_namespace: str) -> str:
    """The `repo:<id>` tag a `memory.set` into `write_namespace` of `org` takes from
    the request's code scope; "" adds none. The scope's org must be the write's. The
    scope must name a configured repository the caller may read, else nothing is added.
    Then a write into a configured code namespace takes that repository's tag, whatever
    repository the scope names; any other namespace takes the scope's repository's."""
    scope = current_code_scope()
    if not scope or scope[0] != org:
        return ""
    if not await readable_repo_namespace(org, scope[1]):
        return ""
    return namespace_repo_tag(org, write_namespace) or namespace_repo_tag(org, scope[1])


def repo_names(org: str) -> dict[str, tuple[str, str]]:
    """`repo:<id>` tag -> (owner/name, trunk code namespace) of each repository
    configured in `org`."""
    from server.code.app.repos import repo_slug
    from server.code.domain.index.remote import entry_tag

    names: dict[str, tuple[str, str]] = {}
    with derived_once():  # each entry is asked for its trunk
        for c in configured_repos():
            if c.org == org and (tag := entry_tag(c.git_remote, c.repo)):
                name = repo_slug(c.repo) or c.repo
                names.setdefault(tag, (name, trunk_namespace_of(org, c.namespace)))
    return names


async def repo_namespace_in_scope(org: str) -> str:
    """The trunk code namespace of the repository the request's code scope
    names, when it is in `org` and the caller may read it; "" otherwise. The
    one gate for `loom_search`'s repository legs (documents and decisions)."""
    scope = current_code_scope()
    if not scope or scope[0] != org:
        return ""
    return await readable_repo_namespace(org, scope[1])


@dataclass(frozen=True)
class Repository:
    repo_id: str  # 10 hex
    name: str  # owner/name as code.repos shows it
    code_namespace: str  # trunk


@dataclass(frozen=True)
class AnchorTarget:
    repository: Repository
    head: str  # the indexed commit (git_head); '' before the first index
    tip: str  # the fetched tip the index pass published; '' none
    options: repo_documents.Options


def repositories_by_id(org: str) -> dict[str, Repository]:
    """Every configured repository of `org` by id, from one snapshot of the registry.
    RegistryUnread propagates."""
    return {
        tag.removeprefix("repo:"): Repository(tag.removeprefix("repo:"), name, trunk)
        for tag, (name, trunk) in repo_names(org).items()
        if trunk
    }


def stored_repository(org: str, repo_id: str) -> Repository | None:
    """The configured repository of a repository id a stored row already names, with no
    caller to authorise: the system path of a vocabulary ref's reconcile and follow, which
    write what they resolve into a row and return it to no one (every reader filters by
    its own access). None when no configured entry is that repository any more.
    RegistryUnread propagates."""
    found = repositories_by_id(org).get(repo_id)
    if found is None or repo_for_namespace(org, found.code_namespace) is None:
        return None
    return found


def retired_code_namespace(org: str, code_namespace: str) -> bool:
    """Whether the registry holds a retirement of `code_namespace`: a removed page row,
    which `code.repo.remove` leaves for a page entry and an operator entry alike, and no
    configured entry naming it. Absence from the configuration alone is never a
    retirement (operator JSON that fell back to the scalar entry, an entry skipped for the
    page). False while self-service is off: no retirement can be written then.
    RegistryUnread propagates."""
    return (org, code_namespace) in page_namespaces() and repo_for_namespace(
        org, code_namespace
    ) is None


def resolve_repository(org: str, ref: str) -> Repository | None:
    """The configured repository `ref` names: an id form (`repo:<id>`, `<id>`, a git
    remote URL, `host/owner/name`), an owner/name, or one of its code namespaces. None
    when none does. No access check: a caller acting for a principal gates the answer.
    RegistryUnread propagates, so an unread registry never reads as an unknown name."""
    ref = ref.strip()
    if not ref:
        return None
    by_id = repositories_by_id(org)
    if (rid := repo_id_of(ref)) and rid in by_id:
        return by_id[rid]
    trunk, tag = repo_trunk(org, ref)
    if not trunk:
        trunk, tag = trunk_namespace_of(org, ref), namespace_repo_tag(org, ref)
    return by_id.get(tag.removeprefix("repo:")) if trunk and tag else None


def shown_reference(org: str, repo_id: str, ref: str) -> str:
    """`ref` as a name the registry holds for the configured repository `repo_id` of
    `org`, in the form `ref` takes: its id (`repo:<id>` or `<id>`) as written, the key
    of an entry of it (`repo_key`: host, a port that is not the default, and path) when
    `ref` states that key, its `owner/name` when `ref` ends in it, a code namespace of it
    as written. '' for a text that is none of these, for an empty id or reference, when
    no entry has the id, and while the registry is unread. So what is shown is equal to
    a name the registry holds, never a rewrite of a text a request sent or a row
    stores. It scans the org's entries: a caller asks once for each distinct pair of a
    read."""
    from server.code.app.repos import repo_slug
    from server.code.domain.index.remote import entry_tag, repo_key, stated_repo_key

    ref = ref.strip()
    if not repo_id or not ref:
        return ""
    tag = f"repo:{repo_id}"
    try:
        entries = [
            c for c in configured_repos() if c.org == org and entry_tag(c.git_remote, c.repo) == tag
        ]
    except RegistryUnread:  # unread: closed, never the text as stored
        return ""
    if not entries:
        return ""
    if ref.removeprefix("repo:") == repo_id:
        return ref
    stated, slug = stated_repo_key(ref), repo_slug(ref)
    keys = [repo_key(c.repo, c.git_remote) for c in entries]
    if stated and stated in keys:
        return stated
    if slug and slug in {repo_slug(c.repo) for c in entries}:
        return slug
    return ref if ref in {c.namespace for c in entries} else ""


@dataclass(frozen=True, slots=True)
class ReadableRepository:
    """A configured repository the caller may read, and the code namespace a read of it
    takes."""

    repository: Repository
    # A branch namespace of the repository the request named, else its trunk.
    namespace: str
    cfg: Any  # repo_for_namespace(org, namespace)


async def readable_repository(
    org: str, *, repo: str, namespace: str, files_row: bool = False
) -> ReadableRepository | None:
    """The configured repository `repo` (any reference `resolve_repository` takes) or the
    code namespace `namespace` names, when the caller may read the namespace read: with
    `repo`, `namespace` when it is a branch namespace of that repository, else the trunk.
    None for an unknown name, an unread registry (noted) or a refusal, verified or not:
    a caller answers each alike, so the answer never tells an unreadable repository from
    an unknown one. `files_row`: the namespace read is the one the call's ledger row is
    filed in once the caller is admitted on it (`authz.row_in_scope`)."""
    named = namespace_repo_tag(org, namespace).removeprefix("repo:")
    try:
        found = resolve_repository(org, repo) if repo else repositories_by_id(org).get(named)
        if found is None:
            return None
        read = namespace if named == found.repo_id else found.code_namespace
        cfg = repo_for_namespace(org, read)
    except RegistryUnread as e:  # unread: closed, as an unknown name
        degradations.partial("identity", "repo_registry_unread", e)
        return None
    if cfg is None or not await row_in_scope(org, read, Role.VIEWER, files_row=files_row):
        return None
    return ReadableRepository(found, read, cfg)


async def requested_repository(input: Any) -> tuple[str, ReadableRepository | None]:
    """(org, `readable_repository`) of a request that names its repository by `repo` or
    a code `namespace`: with neither, the deployment's code namespace
    (`resolve_code_identity`)."""
    org = input.org or settings.code_org
    named = input.named_namespace
    if not input.repo and not named:
        org, named = resolve_code_identity(input.org, input.namespace)
    return org, await readable_repository(org, repo=input.repo, namespace=named, files_row=True)


async def anchor_targets(org: str, repo_ids: Sequence[str]) -> dict[str, AnchorTarget]:
    """The configured repositories among `repo_ids` with their indexed head, their fetched
    tip and their `repo_documents` option, in one state read. Unknown ids are absent; the
    registry is not read for none."""
    from server.code.app.index_status import published_clone_head
    from server.code.store.index import CodeRepo

    if not repo_ids:
        return {}
    by_id = repositories_by_id(org)
    known = [by_id[rid] for rid in dict.fromkeys(repo_ids) if rid in by_id]
    if not known:
        return {}
    states = await CodeRepo().all_state_many([(org, r.code_namespace) for r in known])
    targets: dict[str, AnchorTarget] = {}
    for r in known:
        state = states.get((org, r.code_namespace), {})
        cfg = repo_for_namespace(org, r.code_namespace)
        head = str((state.get("git_head") or {}).get("value") or "")
        tip = published_clone_head(state, cfg.git_branch) if cfg is not None else ""
        documents = state.get(repo_documents.STATE_KEY) or {}
        options = repo_documents.parse(str(documents.get("detail") or "")) or (
            repo_documents.Options()
        )
        targets[r.repo_id] = AnchorTarget(r, head, tip, options)
    return targets
