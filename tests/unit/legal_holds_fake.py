"""An in-memory loom.legal_holds, loom.documents and deferred loom.document_removals for
the legal-hold unit tests.

`HoldsWorld` stands in for every statement of `server.knowledge.store.legal_holds` the
app calls, the source list, the holds lease, the namespace's directory row, the fleet
check, the writing principal, the latest source row and the decision counts a release
preview reads. Coverage is computed in Python from the documents' head tags, as the SQL
computes it from `loom.documents FINAL`, and from a repository document's address; a
deferred record is also covered by the source it names.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, machines
from server.code.domain.index.repo_documents import rid_of
from server.core import leases
from server.knowledge.app import legal_holds
from server.knowledge.app import sources as sources_app
from server.knowledge.domain.legal_holds import Target, source_names_of, target_key
from server.knowledge.store import legal_holds as store
from server.knowledge.store import sources as sources_store
from server.memory.app import decision_lineage

ORG, NS = "acme", "legal"
ADMIN = "human:ana@acme.com"
PLACED = datetime(2026, 12, 3, 9, 30, tzinfo=UTC).replace(tzinfo=None)


@dataclass
class Doc:
    tags: list[str]
    title: str = ""
    deleted: bool = False


@dataclass
class Waiting:
    """A deferred removal record."""

    uri: str
    source_name: str
    cause: str
    kind: str
    removal_id: str
    ns: str = NS


@dataclass
class HoldsWorld:
    rows: list[dict[str, Any]] = field(default_factory=list)  # every version written
    docs: dict[tuple[str, str], dict[str, Doc]] = field(default_factory=dict)
    sources: dict[tuple[str, str], list[SimpleNamespace]] = field(default_factory=dict)
    retention: dict[tuple[str, str], int] = field(default_factory=dict)
    writes: list[dict[str, Any]] = field(default_factory=list)
    leases_taken: list[str] = field(default_factory=list)
    directory_rows: list[tuple[str, str]] = field(default_factory=list)
    lease_busy: bool = False
    fleet: bool = True
    fleet_short: set[int] = field(default_factory=set)  # migrations a server has not reached
    fleet_reads: list[int] = field(default_factory=list)  # the migration each read asked for
    mirrors: dict[str, str] = field(default_factory=dict)  # mirror -> its namespace
    admin: bool = True
    unreadable: bool = False
    hidden: set[str] = field(default_factory=set)  # what the org-wide view may not read
    pages: list[tuple[Any, Any]] = field(default_factory=list)  # rows_page calls
    active_reads: list[list[str]] = field(default_factory=list)  # active_rows_in calls
    statements: list[str] = field(default_factory=list)  # each store and source read sent
    waiting: list[Waiting] = field(default_factory=list)  # deferred removal records
    # uri -> (unfrozen, frozen) decisions a removal acts on; removal_effects calls
    effects: dict[str, tuple[int, int]] = field(default_factory=dict)
    effects_reads: list[list[str]] = field(default_factory=list)
    resolved: dict[str, str] = field(default_factory=dict)  # link -> the address it names

    # ---- seeding ----

    def doc(self, uri: str, *sources: str, title: str = "", ns: str = NS, **kw: Any) -> None:
        tags = [f"source:{s}" for s in sources]
        self.docs.setdefault((ORG, ns), {})[uri] = Doc(tags, title, **kw)

    def source(
        self,
        name: str,
        *,
        ns: str = NS,
        mode: str = "shared",
        access: str = "namespace",
        kind: str = "",
    ) -> None:
        self.sources.setdefault((ORG, ns), []).append(
            SimpleNamespace(
                org=ORG,
                namespace=ns,
                name=name,
                source_id=f"id-{name}",
                credential_mode=mode,
                access=access,
                worker_subject="",
                worker_history=None,
                kind=kind or ("slack" if mode != "worker" else "mcp"),
                active=True,
            )
        )

    def seed(
        self,
        no: int,
        *targets: tuple[str, str],
        ns: str = NS,
        state: str = "active",
        reason: str = "Matter 2026-14",
        erased_at: datetime | None = None,
        version: int = 1,
    ) -> None:
        self.rows.append(
            {
                "org": ORG,
                "namespace": ns,
                "hold_no": no,
                "agent": "-",
                "user_id": "-",
                "session_id": "-",
                "state": state,
                "reason": reason,
                "targets": [(k, v, f"id-{v}" if k == "source" else "") for k, v in targets],
                "placed_by": ADMIN,
                "placed_at": PLACED,
                "updated_by": ADMIN,
                "updated_at": PLACED,
                "released_by": "",
                "released_at": None,
                "erased_at": erased_at,
                "version": version,
            }
        )

    def defer(
        self,
        uri: str,
        source_name: str = "",
        cause: str = "source_retired",
        *,
        kind: str = "",
        removal_id: str = "",
        ns: str = NS,
    ) -> None:
        privacy = cause not in ("source_retired", "store_retired", "copy_expired")
        self.waiting.append(
            Waiting(
                uri,
                source_name,
                cause,
                kind or ("privacy" if privacy else "restorable"),
                removal_id or f"hold:{cause}",
                ns,
            )
        )

    # ---- reads as FINAL answers them ----

    def heads(self, ns: str = NS) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        for r in self.rows:
            if r["org"] == ORG and r["namespace"] == ns:
                if r["hold_no"] not in out or r["version"] >= out[r["hold_no"]]["version"]:
                    out[r["hold_no"]] = r
        return out

    def head(self, no: int, ns: str = NS) -> dict[str, Any]:
        return self.heads(ns)[no]

    def _covered_by(self, row: dict[str, Any], ns: str, keys: set[str] | None = None) -> set[str]:
        """The addresses `row`'s targets (or those of `keys`) cover."""
        out: set[str] = set()
        for kind, value, _ in row["targets"]:
            if keys is not None and f"{kind}:{value}" not in keys:
                continue
            for uri, d in self.docs.get((ORG, ns), {}).items():
                if (
                    (kind == "source" and value in source_names_of(d.tags))
                    or (kind == "document" and uri == value)
                    or (kind == "repository" and rid_of(uri) == value)
                ):
                    out.add(uri)
        return out

    def _record_covered(self, w: Waiting, row: dict[str, Any], keys: set[str] | None) -> bool:
        """Whether `row`'s targets (or those of `keys`) cover a deferred record: by its
        address, a source tag of its head, or the source it names."""
        doc = self.docs.get((ORG, w.ns), {}).get(w.uri)
        names = source_names_of(doc.tags) if doc is not None else frozenset()
        for kind, value, _ in row["targets"]:
            if keys is not None and f"{kind}:{value}" not in keys:
                continue
            if kind == "document" and value == w.uri:
                return True
            if kind == "repository" and rid_of(w.uri) == value:
                return True
            if kind == "source" and (value in names or value == w.source_name):
                return True
        return False

    def _let_go(self, ns: str, no: int, gone: list[str]) -> tuple[list[Waiting], list[Waiting]]:
        """The deferred records the targets `gone` of hold `no` let go: those nothing left
        covers, and those another hold or a target left still covers."""
        row = self.head(no, ns)
        keys = {f"{k}:{v}" for k, v, _ in row["targets"] if target_key(Target(k, v)) in gone}
        free, kept = [], []
        for w in self.waiting:
            if w.ns != ns or not self._record_covered(w, row, keys):
                continue
            after = any(
                self._record_covered(w, other, None)
                for other_no, other in self.heads(ns).items()
                if other["state"] == "active" and other_no != no
            ) or self._record_covered(w, row, {f"{k}:{v}" for k, v, _ in row["targets"]} - keys)
            (kept if after else free).append(w)
        return free, kept

    # ---- the store ----

    def _check(self) -> None:
        if self.unreadable:
            raise ConnectionError("clickhouse is down")

    async def active_rows(self, org: str, ns: str) -> list[dict[str, Any]]:
        """A mirror's are those of its namespace: it holds none of its own."""
        self._check()
        ns = self.mirrors.get(ns, ns)
        return [dict(r) for r in self.heads(ns).values() if r["state"] == "active"]

    async def active_rows_in(self, org: str, namespaces: Sequence[str]) -> list[dict[str, Any]]:
        self.active_reads.append(list(namespaces))
        self._check()
        return [r for ns in namespaces for r in await self.active_rows(org, ns)]

    async def active_count(self, org: str, ns: str) -> int:
        return len(await self.active_rows(org, ns))

    async def active_namespaces(self, org: str, namespaces: Sequence[str] | None) -> set[str]:
        self._check()
        names = {r["namespace"] for r in self.rows}
        return {n for n in names if any(r["state"] == "active" for r in self.heads(n).values())} & (
            set(namespaces) if namespaces is not None else names
        )

    async def row(self, org: str, ns: str, no: int) -> dict[str, Any] | None:
        self._check()
        got = self.heads(ns).get(no)
        return dict(got) if got else None

    async def last_number(self, org: str, ns: str) -> int:
        return max((r["hold_no"] for r in self.rows if r["namespace"] == ns), default=0)

    async def write(self, row: dict[str, Any]) -> None:
        self.rows.append(dict(row))
        self.writes.append(dict(row))

    async def marked_candidates(self, org: str, ns: str, cut: datetime) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.heads(ns).values()
            if r["state"] == "active" and r["erased_at"] is None and r["placed_at"] <= cut
        ]

    async def source_tags_of(self, org: str, ns: str, uris: list[str]) -> dict[str, Any]:
        self._check()
        docs = self.docs.get((ORG, ns), {})
        return {u: (source_names_of(docs[u].tags), docs[u].title) for u in uris if u in docs}

    async def source_combos(self, org: str, ns: str, names: list[str]) -> dict[frozenset[str], int]:
        out: dict[frozenset[str], int] = {}
        for d in self.docs.get((ORG, ns), {}).values():
            combo = frozenset(source_names_of(d.tags) & set(names))
            if combo:
                out[combo] = out.get(combo, 0) + 1
        return out

    async def let_go(
        self, org: str, ns: str, no: int, gone: list[str]
    ) -> tuple[int, dict[int, int]]:
        from server.knowledge.domain.legal_holds import Target, target_key

        row = self.head(no, ns)
        keys = {f"{k}:{v}" for k, v, _ in row["targets"] if target_key(Target(k, v)) in gone}
        kept = {f"{k}:{v}" for k, v, _ in row["targets"]} - keys
        released = self._covered_by(row, ns, keys) - self._covered_by(row, ns, kept)
        others: dict[int, int] = {}
        for other_no, other in self.heads(ns).items():
            if other_no != no and other["state"] == "active":
                n = len(released & self._covered_by(other, ns))
                if n:
                    others[other_no] = n
        return len(released), others

    async def documents_page(
        self,
        org: str,
        ns: str,
        no: int,
        *,
        after: str,
        limit: int,
        waiting_only: bool = False,
        gone: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        row = self.head(no, ns)
        if gone is None:
            shown = self._covered_by(row, ns)
        else:
            keys = {f"{k}:{v}" for k, v, _ in row["targets"] if target_key(Target(k, v)) in gone}
            kept = {f"{k}:{v}" for k, v, _ in row["targets"]} - keys
            shown = self._covered_by(row, ns, keys) - self._covered_by(row, ns, kept)
        if waiting_only:
            shown &= {w.uri for w in self.waiting if w.ns == ns}
        covered = sorted(u for u in shown if u > after)
        docs = self.docs[(ORG, ns)]
        return [
            {
                "source_uri": u,
                "title": docs[u].title,
                "tags": docs[u].tags,
                "item_time": None,
            }
            for u in covered[:limit]
        ]

    async def would_run_counts(
        self, org: str, ns: str, no: int, gone: Sequence[str]
    ) -> list[tuple[str, str, str, int, int]]:
        free, _ = self._let_go(ns, no, list(gone))
        groups: dict[tuple[str, str, str], tuple[int, int]] = {}
        for w in free:
            key = (w.source_name, w.cause, w.kind)
            n, x = groups.get(key, (0, 0))
            digest = hashlib.sha256(f"{w.uri}\x1f{w.cause}\x1f{w.removal_id}".encode()).digest()
            groups[key] = (n + 1, x ^ int.from_bytes(digest[:8], "big"))
        return [(*k, n, x) for k, (n, x) in sorted(groups.items())]

    async def would_run_addresses(
        self,
        org: str,
        ns: str,
        no: int,
        gone: Sequence[str],
        groups: Sequence[tuple[str, str]],
        *,
        limit: int,
    ) -> list[tuple[str, bool]]:
        free, _ = self._let_go(ns, no, list(gone))
        out: dict[str, bool] = {}
        for w in free:
            if (w.source_name, w.cause) in set(groups):
                out[w.uri] = out.get(w.uri, False) or w.kind == "privacy"
        return sorted(out.items())[:limit]

    async def still_held_addresses(
        self, org: str, ns: str, no: int, gone: Sequence[str], *, limit: int
    ) -> list[str]:
        _, kept = self._let_go(ns, no, list(gone))
        return sorted({w.uri for w in kept})[:limit]

    async def deferred_counts(
        self, org: str, namespaces: Sequence[str]
    ) -> dict[tuple[str, str, str], int]:
        out: dict[tuple[str, str, str], int] = {}
        for w in self.waiting:
            if w.ns in namespaces:
                key = (w.ns, w.source_name, w.cause)
                out[key] = out.get(key, 0) + 1
        return out

    async def deferred_on_document_targets(
        self, org: str, namespaces: Sequence[str]
    ) -> list[tuple[str, str, str, str]]:
        named = {
            (ns, v)
            for ns in namespaces
            for r in self.heads(ns).values()
            if r["state"] == "active"
            for k, v, _ in r["targets"]
            if k == "document"
        }
        return [
            (w.ns, w.uri, w.source_name, w.cause) for w in self.waiting if (w.ns, w.uri) in named
        ]

    async def deferred_causes(self, org: str, ns: str, hashes: Sequence[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for w in self.waiting:
            if w.ns == ns and hashlib.sha256(w.uri.encode()).hexdigest() in hashes:
                out.setdefault(w.uri, w.cause)
        return out

    async def held_count_of_source(self, org: str, ns: str, name: str) -> int:
        self._check()
        held: set[str] = set()
        for r in self.heads(ns).values():
            if r["state"] == "active":
                held |= self._covered_by(r, ns)
        docs = self.docs.get((ORG, ns), {})
        return sum(
            1
            for u in held
            if u in docs and not docs[u].deleted and name in source_names_of(docs[u].tags)
        )

    async def latest_source(self, org: str, ns: str, name: str) -> SimpleNamespace | None:
        return next((s for s in self.sources.get((org, ns), []) if s.name == name), None)

    async def document_addresses_in(
        self, org: str, ns: str, values: Sequence[str]
    ) -> dict[str, str | None]:
        """No link resolves unless `resolved` names it: a value no document holds stays
        missing, as `sources.document_addresses_in` answers for it."""
        return {v: self.resolved.get(v) for v in values}

    async def removal_effects(
        self, org: str, ns: str, uris: Sequence[str]
    ) -> dict[str, tuple[int, int]]:
        if len(uris) > decision_lineage.REMOVAL_EFFECTS_MAX:
            raise ValueError("too many documents")
        self.effects_reads.append(list(uris))
        return {u: self.effects.get(u, (0, 0)) for u in uris}

    async def namespace_retention_days(self, org: str, ns: str) -> int:
        return self.retention.get((org, ns), 0)

    async def rows_page(
        self,
        org: str,
        namespaces: list[str] | None,
        *,
        include_released: bool,
        after: tuple[str, int] | None,
        limit: int,
        visible: Any = None,
    ) -> list[dict[str, Any]]:
        if namespaces is None and visible is None:
            raise ValueError("an org-wide read needs the visible scope")
        self._check()
        self.pages.append((namespaces, visible))
        a_ns, a_no = after or ("", 4294967295)
        out = []
        for ns in sorted({r["namespace"] for r in self.rows}):
            if (namespaces and ns not in namespaces) or (namespaces is None and ns in self.hidden):
                continue
            for no, r in sorted(self.heads(ns).items(), reverse=True):
                if (include_released or r["state"] == "active") and (
                    ns > a_ns or (ns == a_ns and no < a_no)
                ):
                    out.append(dict(r))
        return out[: limit + 1]

    async def repository_counts(self, org: str, ns: str, rids: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for uri in self.docs.get((ORG, ns), {}):
            if (rid := rid_of(uri)) in rids:
                out[rid] = out.get(rid, 0) + 1
        return out

    async def page_repository_counts(
        self, org: str, holds: Sequence[tuple[str, int]]
    ) -> dict[tuple[str, str], int]:
        out: dict[tuple[str, str], int] = {}
        for ns, no in holds:
            rids = [v for k, v, _ in self.head(no, ns)["targets"] if k == "repository"]
            for rid, n in (await self.repository_counts(org, ns, rids)).items():
                out[(ns, rid)] = n
        return out

    async def document_rows(self, org: str, namespaces: list[str]) -> dict[str, int]:
        return {ns: len(self.docs.get((ORG, ns), {})) for ns in namespaces}

    async def page_source_combos(
        self, org: str, holds: Sequence[tuple[str, int]]
    ) -> dict[str, dict[frozenset[str], int]]:
        out: dict[str, dict[frozenset[str], int]] = {}
        for ns in {n for n, _ in holds}:
            names = [
                v
                for n, no in holds
                if n == ns
                for k, v, _ in self.head(no, ns)["targets"]
                if k == "source"
            ]
            if combos := await self.source_combos(org, ns, names):
                out[ns] = combos
        return out

    async def page_document_presence(
        self, org: str, holds: Sequence[tuple[str, int]]
    ) -> dict[tuple[str, str], tuple[frozenset[str], str]]:
        out = {}
        for ns, no in holds:
            uris = [v for k, v, _ in self.head(no, ns)["targets"] if k == "document"]
            for uri, got in (await self.source_tags_of(org, ns, uris)).items():
                out[(ns, uri)] = got
        return out

    async def active_sources_in(self, org: str, namespaces: list[str]) -> list[SimpleNamespace]:
        return [s for ns in namespaces for s in self.sources.get((org, ns), [])]

    async def list_sources(self, org: str, ns: str) -> list[SimpleNamespace]:
        return list(self.sources.get((org, ns), []))

    # ---- the locks and the principal ----

    @asynccontextmanager
    async def cluster_lease(self, name: str, *, ttl_s: float, **_: Any) -> AsyncIterator[None]:
        if self.lease_busy:
            raise leases.LeaseBusy(name)
        self.leases_taken.append(name)
        yield

    @asynccontextmanager
    async def account_change(self, org: str, ns: str, **_: Any) -> AsyncIterator[None]:
        self.directory_rows.append((org, ns))
        yield

    async def fleet_at(self, ch: Any, migration: int) -> bool:
        self.fleet_reads.append(migration)
        return self.fleet and migration not in self.fleet_short

    async def row_reach(self, org: str, ns: str, role: Any = None) -> bool:
        return self.admin


def _counted(w: HoldsWorld, name: str, read: Any) -> Any:
    """`read`, noting each call in `w.statements`: one call stands for one statement."""

    async def call(*a: Any, **k: Any) -> Any:
        w.statements.append(name)
        return await read(*a, **k)

    return call


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> HoldsWorld:
    w = HoldsWorld()
    for name in (
        "active_rows",
        "active_rows_in",
        "active_count",
        "active_namespaces",
        "row",
        "last_number",
        "write",
        "marked_candidates",
        "source_tags_of",
        "source_combos",
        "let_go",
        "documents_page",
        "namespace_retention_days",
        "rows_page",
        "document_rows",
        "page_source_combos",
        "page_document_presence",
        "would_run_counts",
        "would_run_addresses",
        "still_held_addresses",
        "deferred_counts",
        "deferred_on_document_targets",
        "deferred_causes",
        "held_count_of_source",
        "repository_counts",
        "page_repository_counts",
    ):
        monkeypatch.setattr(store, name, _counted(w, name, getattr(w, name)))
    for name in ("list_sources", "active_sources_in", "latest_source"):
        monkeypatch.setattr(sources_store, name, _counted(w, name, getattr(w, name)))
    monkeypatch.setattr(
        decision_lineage, "removal_effects", _counted(w, "removal_effects", w.removal_effects)
    )
    monkeypatch.setattr(
        sources_app,
        "document_addresses_in",
        _counted(w, "document_addresses_in", w.document_addresses_in),
    )
    monkeypatch.setattr(leases, "cluster_lease", w.cluster_lease)
    monkeypatch.setattr(legal_holds, "account_change", w.account_change)
    monkeypatch.setattr(machines, "fleet_at", w.fleet_at)
    monkeypatch.setattr(legal_holds.ch, "get_client", lambda: object())
    monkeypatch.setattr(authz, "row_reach", w.row_reach)
    monkeypatch.setattr(legal_holds, "writer_actor", lambda fallback="": ADMIN)
    return w
