"""A run's repository reference, normalised without the registry: the 10-hex id the coding
plugins compute from the `origin` remote, which exists whether or not the repository is in
the code index, and the `owner/name` a person reads."""

from __future__ import annotations

from dataclasses import dataclass

from server.code.domain.index.remote import remote_parts, repo_id_of
from server.tasks.domain.run_text import clean

REF_MAX = 300  # not a setting: run.begin's and run.progress's wire bound on `repo`
NAME_MAX = 200  # not a setting: the stored `repo_name`'s bound, read by every build


@dataclass(frozen=True, slots=True)
class RepoRef:
    repo_id: str  # 10 hex; '' when the reference names no repository Loom can identify
    name: str  # owner/name for display; '' when the reference has no owner and name


NO_REPO = RepoRef("", "")


def parse(ref: str) -> RepoRef:
    """The id `ref` names (`repo:<id>`, `<id>`, a remote URL or `host/owner/name`) and its
    `owner/name` (the last two of the first three path parts, as `repo_tag` reads them),
    cleaned as a run's text is. `owner/name` alone or a code namespace names no id here:
    the registry resolves it."""
    ref = (ref or "").strip()[:REF_MAX]
    if not ref:
        return NO_REPO
    repo_id = repo_id_of(ref)
    if repo_id == ref.removeprefix("repo:"):
        return RepoRef(repo_id, "")  # the id itself names no owner or name
    parts = remote_parts(ref)
    name = "/".join(parts[1:3] if len(parts) >= 3 else parts) if len(parts) >= 2 else ""
    return RepoRef(repo_id, clean(name, NAME_MAX))
