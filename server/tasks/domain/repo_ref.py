"""A run's repository reference, normalised without the registry: the 10-hex id the coding
plugins compute from the `origin` remote, which exists whether or not the repository is in
the code index, and the `owner/name` a person reads. A reference with no repository
identity (`identity_parts`) names neither."""

from __future__ import annotations

from dataclasses import dataclass

from server.code.domain.index.remote import ESCAPED, identity_parts, repo_id_of
from server.tasks.domain.run_text import clean

REF_MAX = 300  # not a setting: run.begin's and run.progress's wire bound on `repo`
NAME_MAX = 200  # not a setting: the stored `repo_name`'s bound, read by every build


@dataclass(frozen=True, slots=True)
class RepoRef:
    repo_id: str  # 10 hex; '' when the reference names no repository Loom can identify
    name: str  # owner/name for display; '' when `parse` takes none from the reference


NO_REPO = RepoRef("", "")


def parse(ref: str) -> RepoRef:
    """The id `ref` names (`repo:<id>`, `<id>`, a remote URL or `host/owner/name`) and its
    `owner/name` (the last two of the first three parts `identity_parts` gives, or both
    of two), cleaned as a run's text is. Neither for a reference with no identity: a
    path on the machine, or one whose reduction holds an `@`, a `?` or a `#`, written
    or percent-encoded, or a `\\` in any part, names no id and no name by itself.
    `owner/name` alone or a code namespace names no id here, and neither does a
    reference with no identity: the registry resolves each by name."""
    ref = (ref or "").strip()[:REF_MAX]
    if not ref:
        return NO_REPO
    repo_id = repo_id_of(ref)
    if repo_id == ref.removeprefix("repo:"):
        return RepoRef(repo_id, "")  # the id itself names no owner or name
    parts = identity_parts(ref)
    # The host leads a reduction of three parts or more.
    named = parts[1:3] if len(parts) >= 3 else parts
    if len(named) < 2:
        return RepoRef(repo_id, "")
    return RepoRef(repo_id, clean("/".join(named), NAME_MAX))


def run_repo_name(stored: object) -> str:
    """A run's stored `repo_name` as it is answered or copied into a link: '' for one
    that holds an `@`, a `?` or a `#`, written or percent-encoded (`ESCAPED`), or a
    `\\`, which a row can hold but no answer shows. The row keeps the name alone, so
    the name is all a read can judge: one taken from folders written with `/` reads as
    an `owner/name` and is answered as stored."""
    name = str(stored or "")
    return "" if any(c in name for c in "@?#\\") or ESCAPED.search(name) else name
