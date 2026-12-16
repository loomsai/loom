"""A run's repository reference resolved against the code registry: an `owner/name` or a
code namespace the registry knows gets its id, and a known id gets the registry's name,
only for a repository the caller may read. And a repository's code namespace, only for a
caller who reads it."""

from __future__ import annotations

from server.code.app.repo_scope import (
    readable_repo_namespace,
    repositories_by_id,
    resolve_repository,
)
from server.code.domain.index.repos import RegistryUnread
from server.observability import degradations
from server.tasks.domain.repo_ref import NO_REPO, RepoRef, parse


async def resolve(org: str, ref: str) -> RepoRef:
    """`parse(ref)`, with the id the registry gives an `owner/name` or a code namespace and
    the display name it holds for a known id. A repository the caller may not read (its
    trunk code namespace, as a read) answers as one the registry does not know, so a
    reference never confirms a restricted repository or names its owner. The registry is
    an in-process snapshot whose one failure is RegistryUnread: then the reference keeps
    what it says itself, and the degradation is noted."""
    if not ref.strip():
        return NO_REPO
    parsed = parse(ref)
    try:
        if parsed.repo_id:
            found = repositories_by_id(org).get(parsed.repo_id)
        else:
            found = resolve_repository(org, ref)
    except RegistryUnread as e:
        degradations.partial("run_state", "registry_unread", e)
        return parsed
    if found is None or not await readable_repo_namespace(org, found.code_namespace):
        return parsed
    return RepoRef(found.repo_id, found.name)


async def readable_code_namespace(org: str, repo_id: str, *, noted_as: str) -> str:
    """The trunk code namespace of repository `repo_id` when the registry indexes it and
    the caller may read it; "" otherwise, the same answer for both, so it never confirms
    that a repository the caller cannot read is indexed. An unread registry answers ""
    (closed) and is noted under `noted_as`."""
    try:
        repo = repositories_by_id(org).get(repo_id)
    except RegistryUnread as e:
        degradations.partial(noted_as, "registry_unread", e)
        return ""
    return await readable_repo_namespace(org, repo.code_namespace) if repo else ""
