"""A code/tracker tool's `namespace` that names no namespace.

A model may pass a repository-ish name (`namespace: "clickhouse"`) to a code
or tracker tool. Answering that with the access refusal ("No access: … claim
the namespace in the dashboard") reads as a grant problem and sends the model looking
elsewhere, so:

- A name that is a repository ("ClickHouse/ClickHouse"), its name
  ("clickhouse") or a code namespace without its prefix resolves to that
  repository's code namespace. The call runs there, and the result says so
  (`namespace_resolved`).
- `<repository or namespace>@<branch>` names the namespace that indexes that branch of
  the repository (`resolve_branch`), on HTTP as on MCP. A branch the repository does
  not index answers UNKNOWN_BRANCH with the branches the caller reads.
- A code namespace named with a longer or shorter commit hash than the
  indexed one resolves the same way, when the caller reads exactly one such
  namespace (`revision_matches`).
- Any other unknown name gets "no namespace 'X'" and the nearest namespaces
  the caller can read, never the claim text.
- The claim text stays for a real refusal on a namespace that exists, except a
  restricted or closed one the listings and the join keep from the caller (`kept_from`):
  it is answered as a name that does not exist, and no near name resolves to it.

The resolvers read the process's configured repositories and tracker namespaces (no
ClickHouse read); `kept_from` reads the directory row of a refused namespace that is
restricted or that the classification snapshot lists as closed, and the caller's live
rows there (grants and pending requests) under each of their spellings.
"""

from __future__ import annotations

import difflib
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from server.core.listed_names import quoted_name, shown_name

if TYPE_CHECKING:  # the registry reads are lazy: no import cycle at runtime
    from server.code.domain.index.repos import RepoConfig
    from server.tracker.domain.namespaces import TrackerNamespace

UNKNOWN_NAMESPACE = "UNKNOWN_NAMESPACE"

log = logging.getLogger(__name__)

# the {from, to} of this request's resolution, attached to its result
RESOLVED: ContextVar[dict[str, str] | None] = ContextVar("loom_namespace_resolved", default=None)


def _norm(text: str) -> str:
    return str(text or "").strip().strip("/").lower()


def _listed() -> list[Any]:
    """The configured repositories; none until the code registry's first read, when an
    entry it will skip would map a member's namespace to the operator's repository."""
    from server.code.domain.index.repos import RegistryUnread, configured_repos

    try:
        return configured_repos()
    except RegistryUnread:
        return []


def _tracker_namespaces(org: str) -> Iterable[TrackerNamespace]:
    """`org`'s tracker namespaces; every org's when `org` is empty."""
    from server.tracker.domain.namespaces import configured_namespaces, org_namespaces

    return org_namespaces(org).values() if org else configured_namespaces()


def known_namespaces(org: str) -> dict[str, str]:
    """namespace → its repository (owner/name), for every configured code
    repository and tracker namespace of `org`."""
    out: dict[str, str] = {}
    for r in _listed():
        if not org or r.org == org:
            out[r.namespace] = r.repo
    for t in _tracker_namespaces(org):
        out.setdefault(t.namespace, (t.repos or [""])[0])
    return out


def match(name: str, known: dict[str, str], *, default_branch: set[str] | None = None) -> str:
    """The namespace `name` means, or "": an exact namespace, then a
    repository (`owner/name`), then a repository's name or a code
    namespace without its prefix. Several namespaces for one repository
    (release branches): the default branch's, else the shortest name."""
    n = _norm(name)
    if not n:
        return ""
    for ns in known:
        if _norm(ns) == n:
            return ns
    cands: list[str] = []
    for ns, repo in known.items():
        r = _norm(repo)
        short = r.rsplit("/", 1)[-1]
        if n in (r, short) or _norm(ns) in (f"code-{n}", f"qa-{n}", f"tracker-{n}"):
            cands.append(ns)
    if not cands:
        return ""
    code = [c for c in cands if c.startswith("code-")] or cands
    main = [c for c in code if c in (default_branch or set())]
    return sorted(main or code, key=lambda c: (len(c), c))[0]


def _members(org: str, repo: str) -> list[RepoConfig]:
    """The entries of `repo` and of every other spelling of it that `match` takes for
    the same repository (case, surrounding slashes), `repo`'s own spelling first."""
    from server.code.domain.index.repos import configured_repos, repo_members

    spellings = {
        c.repo for c in configured_repos() if c.org == org and _norm(c.repo) == _norm(repo)
    }
    spellings.add(repo)
    return [
        m for s in sorted(spellings, key=lambda s: (s != repo, s)) for m in repo_members(org, s)
    ]


# A code namespace that ends in a commit hash: (the name up to it, the hash).
_REVISION = re.compile(r"^(code-.+)-([0-9a-f]{7,40})$")


async def resolve_branch(
    org: str,
    name: str,
    may_read: Callable[[str], Awaitable[tuple[bool, bool]]],
    hidden: Callable[[str], Awaitable[tuple[bool, bool]]],
) -> str | None:
    """The namespace `<repository or namespace>@<branch>` names, for a code call on
    any transport. None when `name` is not that form, names no configured repository,
    or the caller reads none of the repository's branches: the gate then refuses it
    as the namespace it literally is. `@` is not a namespace character
    (`server.core.naming`), so the form never collides with a name; a configured
    namespace that does hold one (an operator entry is not checked against the rule)
    is the name it spells, never a branch.

    `may_read(namespace)` is the gate's read check, `(allowed, unverified)`. A branch
    the repository does not index, or that the caller may not read, raises
    UnknownBranchError naming the branches the caller reads: one answer for both, so
    it confirms no branch the caller cannot read. A check that could not run leaves
    the branch unknown, so it is never answered as one that is not there: the gate's
    PermissionError, marked `unverified`, and the request is the server's failure
    (`server.auth.fail_closed`). The gate still authorizes the namespace this
    returns.

    `hidden(namespace)` is `kept_from` for the caller, `(hidden, unverified)`: a
    repository the caller reads no branch of and is kept from on every entry takes no
    part, and the name is matched again without it, as if it were not configured.
    `hidden` is read only where another repository would take the name; with none, the
    answer is None either way. Only on reads that all ran: where one failed, the name is
    refused as unverified, never resolved to another repository."""
    from server.code.domain.index.repos import RegistryUnread, repo_for_namespace
    from server.core.errors import UnknownBranchError

    repository, sep, branch = name.partition("@")
    repository, branch = repository.strip(), branch.strip()
    if not (sep and repository and branch):
        return None
    try:
        known = known_namespaces(org)
        if name in known:  # an operator entry is not checked against the name rule
            return None
        branches = default_branches(org)
        while True:
            via = match(repository, known, default_branch=branches)
            cfg = repo_for_namespace(org, via) if via else None
            if cfg is None:
                return None
            members = _members(org, cfg.repo)
            checks = [(m, await may_read(m.namespace)) for m in members if m.git_branch]
            readable = [m for m, (allowed, _) in checks if allowed]
            unverified = any(u for _, (_, u) in checks)
            if readable or unverified:
                break
            drop = {via, *(m.namespace for m in members)}  # `via`: the loop ends whatever
            rest = {k: v for k, v in known.items() if k not in drop}
            after = match(repository, rest, default_branch=branches)
            if not (after and repo_for_namespace(org, after)):
                return None  # kept from it or told of it, the answer is this: nothing to read
            kept = await _kept_from_every(members, hidden)
            if not kept:
                unverified = kept is None
                break
            known = rest
    except RegistryUnread:
        return None
    hit = next((m for m in readable if m.git_branch == branch), None)
    if hit is None and unverified:
        from server.auth.fail_closed import note_answered_unverified

        note_answered_unverified()
        refused = PermissionError(f"the branches {quoted_name(name)} names could not be checked")
        setattr(refused, "unverified", True)  # noqa: B010 — PermissionError declares no field
        raise refused
    if not readable:
        return None
    if hit is None:
        names = [m.git_branch for m in readable]
        raise UnknownBranchError(
            f"{cfg.repo!r} indexes no branch {quoted_name(branch)} that you can read. "
            f"Readable branches: {', '.join(names)}.",
            repository=cfg.repo,
            branch=shown_name(branch) or "",
            branches=names,
        )
    RESOLVED.set({"from": name, "to": hit.namespace})
    return hit.namespace


async def _kept_from_every(
    members: list[RepoConfig], hidden: Callable[[str], Awaitable[tuple[bool, bool]]]
) -> bool | None:
    """Whether the caller is kept from every entry of a repository, read up to the first
    it is not; None when a read that decides it failed."""
    for m in members:
        kept, unverified = await hidden(m.namespace)
        if unverified:
            return None
        if not kept:
            return False
    return True


def revision_matches(name: str, known: Iterable[str]) -> list[str]:
    """The code namespaces `name` differs from only in the length of its commit
    hash: the same name up to a trailing hash of 7 to 40 hex characters, and
    one hash a prefix of the other (`code-app-c559a84…` in full for an index
    named by its first 12 characters, or the reverse). The caller resolves
    to one only when it can read exactly one of them."""
    given = _REVISION.match(_norm(name))
    if not given:
        return []
    out: list[str] = []
    for ns in known:
        m = _REVISION.match(_norm(ns))
        if m and m[1] == given[1] and (m[2].startswith(given[2]) or given[2].startswith(m[2])):
            out.append(ns)
    return out


def suggest(name: str, readable: list[str], *, limit: int = 3) -> list[str]:
    """The readable namespaces nearest `name`: a substring match first, then
    difflib's close matches, then the first readable ones (the checkout's
    code scope leads `readable`)."""
    n = _norm(name)
    sub = [ns for ns in readable if n and n in _norm(ns)]
    close = difflib.get_close_matches(n, [_norm(r) for r in readable], n=limit, cutoff=0.5)
    by_norm = {_norm(r): r for r in readable}
    out = list(dict.fromkeys([*sub, *[by_norm[c] for c in close if c in by_norm], *readable]))
    return out[:limit]


def suggestable(org: str, names: Callable[[str, str], bool]) -> list[str]:
    """The namespaces a refusal may name to this caller: the configured code and tracker
    namespaces, a restricted one, or one that may be closed (`may_be_closed`), only where
    `names(org, namespace)` says the token's claim names it literally
    (`authz.names_namespace`: a `*` claim names none, as the restricted gate reads it),
    and the checkout's own code scope first when it is one of them. The scope is the
    client's header, so it counts only as any other name does."""
    from server.code.domain.index.repos import derived_once
    from server.code.domain.scope import current_code_scope
    from server.identity.app.namespace_classification import is_restricted_cached, may_be_closed

    out: list[str] = []
    # Each classification asks every code entry for its own, so they derive once here.
    with derived_once():
        for r in _listed():
            if org and r.org != org:
                continue
            # The directory row may say restricted where the configuration does not yet. A
            # closed namespace is left out as a restricted one is, for its members too, who
            # find it in `code.repos`.
            restricted = r.classification == "restricted" or is_restricted_cached(
                r.org, r.namespace
            )
            if names(org, r.namespace) or not (restricted or may_be_closed(r.org, r.namespace)):
                out.append(r.namespace)
        for t in _tracker_namespaces(org):
            ns = t.namespace
            # `restricted` is the source's credential flag; the row's classification
            # outlives it.
            restricted = t.restricted or is_restricted_cached(t.org, ns)
            if names(org, ns) or not (restricted or may_be_closed(t.org, ns)):
                out.append(ns)
    scope = current_code_scope()
    if scope and (not org or scope[0] == org) and scope[1] in out:
        out.insert(0, scope[1])
    return list(dict.fromkeys(out))


async def kept_from(auth: Any, org: str, namespace: str) -> tuple[bool, bool]:
    """Whether a configured `namespace` of `org` that the gate refused to the caller is
    answered as a name that does not exist, as `code.repos` and the join answer it: a
    restricted one is when it has no active directory row, or, unless it is a repository
    whose rule resolves to approval (`join_policy.listed_when_restricted`), when the caller
    (a delegated token, neither its creator nor itself) holds no grant or request there
    (`namespace_membership.holds_live_row`); a closed one is when the caller holds none
    there either and the token's claim does not name it (`authz.names_namespace`: such a
    token knows the name, and the gate's refusal, which names it too, tells it nothing
    new); any other is not. Beside it, whether a read it needed failed, which keeps the
    name from the caller too. A namespace the cached classification and the repository
    entries call standard, and that the snapshot holds as not closed (`may_be_closed`),
    reads nothing."""
    from server.auth.authz import may_be_restricted, names_namespace
    from server.core.logging_config import log_value
    from server.identity.app.namespace_classification import (
        RESTRICTED,
        is_restricted_cached,
        may_be_closed,
    )
    from server.identity.app.namespace_membership import holds_live_row
    from server.identity.app.registration import namespace_row
    from server.identity.domain.join_policy import (
        CLOSED,
        effective_join_policy,
        listed_when_restricted,
    )

    if not await may_be_restricted(org, namespace) and not may_be_closed(org, namespace):
        return False, False
    try:
        row = await namespace_row(org, namespace)
    except Exception as e:  # noqa: BLE001 — an unread rule keeps the name, as the listing does
        log.warning(
            "directory row of %s/%s unread: %s", log_value(org), log_value(namespace), log_value(e)
        )
        return True, True
    # `may_be_restricted` is True while the classification cannot be read, and
    # `may_be_closed` while the snapshot holds nothing: the repository entry, the last
    # snapshot and the row just read decide then.
    row = row or {}
    restricted = is_restricted_cached(org, namespace) or row.get("classification") == RESTRICTED
    active = bool(row.get("active"))
    policy = effective_join_policy(row)
    if not (restricted or (active and policy == CLOSED)):
        return False, False
    if not active:
        return True, False  # the join takes nothing there, and `code.repos` lists nothing
    if restricted and listed_when_restricted(str(row.get("kind") or "memory"), policy):
        return False, False
    if not restricted and names_namespace(auth, org, namespace):
        return False, False
    subjects = [str(getattr(auth, k, "") or "") for k in ("creator", "subject")]
    try:
        for subject in dict.fromkeys(filter(None, subjects)):
            if await holds_live_row(org, namespace, subject):
                return False, False
        return True, False
    except Exception as e:  # noqa: BLE001 — an unread standing keeps the name, as the listing does
        log.warning(
            "standing on %s/%s unread: %s", log_value(org), log_value(namespace), log_value(e)
        )
        return True, True


def default_branches(org: str) -> set[str]:
    """The code namespaces that index their repository's default branch."""
    return {
        r.namespace
        for r in _listed()
        if (not org or r.org == org) and str(r.git_branch or "") in ("", "main", "master")
    }


def unknown_result(name: str, suggestions: list[str]) -> dict[str, Any]:
    """The tool result for a namespace no repository or tracker has."""
    named = " / ".join(repr(s) for s in suggestions)
    hint = f"Did you mean {named}? Pass one of those. " if suggestions else ""
    msg = (
        f"no namespace {name!r}: no indexed repository or tracker record has that name. "
        f"{hint}On a code tool, omit `namespace` to use this checkout's repository."
    )
    body = {"error": msg, "code": UNKNOWN_NAMESPACE, "namespace": name, "did_you_mean": suggestions}
    return {"content": [{"type": "text", "text": msg}], "isError": True, "structuredContent": body}
