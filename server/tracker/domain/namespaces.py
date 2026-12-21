"""Which tracker namespace reads which upstream rows, with which credential.

A tracker namespace is a directory row and nothing else: no loom table holds its
data. Each `namespaces` entry of `LOOM_TRACKER_SOURCES_JSON` names the source it
reads, the repositories it may name in a predicate (`"repos": ["Org/repo"]`) and
whether it is `restricted`, which decides the credential it reads with:

- every statement reads only the namespace's repositories, and a standard
  namespace's carries `is_private = 0` — loom's predicate is the wall (one
  credential serves every namespace, so there is no upstream row policy behind
  it);
- a restricted namespace also reads the private rows and the restricted class
  (incidents, escalations, customers, Slack, instances) its declared `audience`
  reaches, and serves nothing until it declares one; the restricted class is
  refused on a standard namespace before any read (`scope.py`).

A tracker namespace belongs to one org: `(org, namespace)` keys it, and a request
reads only its own org's bindings. A namespace in neither the sources JSON nor the
self-service registry (merged by `server/tracker/domain/sources.py`) is unknown to the
tracker plane and every read answers empty. A namespace's `source` is the key of the
source it reads: its credential and the database its statements name.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from server.tracker.domain import sources as _sources
from server.tracker.domain.scope import scope_digest

log = logging.getLogger("loom.tracker.namespaces")

CREDENTIAL = _sources.DEFAULT_SOURCE  # the default tracker source


@dataclass(frozen=True)
class TrackerNamespace:
    org: str
    namespace: str
    repos: tuple[str, ...] = field(default_factory=tuple)
    restricted: bool = False
    source: str = CREDENTIAL  # The key of the source (and credential) it reads
    # A restricted namespace's declared audience; one without it serves nothing
    audience_declared: bool = False
    aud_containers: tuple[str, ...] = ()
    aud_values: tuple[str, ...] = ()
    # `scope.scope_digest` of the repositories and audience: the cached reads' key
    scope_key: str = ""

    @property
    def credential(self) -> str:
        return self.source

    @property
    def database(self) -> str:
        """The database the namespace's statements name — the source's."""
        ep = _sources.endpoint(self.source)
        return ep.database if ep is not None else ""  # No default database


def repo_namespaces(org: str) -> dict[str, str]:
    """One org's allowlist repository → namespace over every source. Invalid JSON
    = no entries from that setting (loud once, never a guess)."""
    out: dict[str, str] = {}
    for entry in _sources.namespace_entries_for(org).values():
        for repo in entry.repos:
            out[repo] = entry.namespace
    return out


def _namespace_of(e: _sources.NamespaceEntry) -> TrackerNamespace:
    return TrackerNamespace(
        org=e.org,
        namespace=e.namespace,
        repos=e.repos,
        restricted=e.restricted,
        source=e.source,
        audience_declared=e.audience is not None,
        aud_containers=tuple(e.audience.containers) if e.audience else (),
        aud_values=tuple(e.audience.values) if e.audience else (),
        scope_key=scope_digest(e.repos, e.restricted, e.audience),
    )


def configured_namespaces() -> list[TrackerNamespace]:
    """Every org's tracker namespaces, sorted by (org, namespace), from the merged sources
    map: for workers and the boot registration, which act in each one's own org. A request
    reads its org's alone (`org_namespaces`, `tracker_namespace`)."""
    entries = _sources.namespace_entries()
    return [_namespace_of(entries[k]) for k in sorted(entries)]


def org_namespaces(org: str) -> dict[str, TrackerNamespace]:
    """One org's tracker namespaces: namespace → its source, repositories,
    classification and audience."""
    return {ns: _namespace_of(e) for ns, e in _sources.namespace_entries_for(org).items()}


def tracker_namespace(org: str, namespace: str) -> TrackerNamespace | None:
    """The configured tracker namespace, or None when (org, namespace) is not one: another
    org's namespace of the same name is not this org's."""
    entry = _sources.namespace_entry(org, namespace)
    return _namespace_of(entry) if entry is not None else None


def split_source_id(source_id: str) -> tuple[str, int]:
    """`Acme/widgets#42` → (`Acme/widgets`, 42)."""
    repo, _, num = (source_id or "").partition("#")
    try:
        return repo.strip(), int(num)
    except ValueError:
        return repo.strip(), 0


def ref_of(repo: str, number: int) -> str:
    return f"{repo}#{int(number)}"


__all__ = [
    "CREDENTIAL",
    "TrackerNamespace",
    "configured_namespaces",
    "org_namespaces",
    "ref_of",
    "repo_namespaces",
    "split_source_id",
    "tracker_namespace",
]
