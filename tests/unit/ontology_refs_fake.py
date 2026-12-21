"""In-memory stand-ins for the vocabulary refs plane's stores and leases, for unit tests
of its writers and readers: `RefsTable` is loom.ontology_code_refs (each key answers its
newest version, as FINAL does), `Entries` the registry rows they follow, and `Leases`
the refs leases (held, busy, released or left to expire)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterable
from datetime import datetime
from typing import Any

import pytest

from server.core import leases
from server.identity.domain.code_refs import ref_key
from server.identity.store import ontology as ontology_store
from server.identity.store import ontology_refs as store
from server.identity.store.ontology_refs import KEY, RefRow, ref_row

ORG, NS, CNS = "acme", "eng", "code-billing"
RID = "aaaaaaaaaa"  # the repository of CNS
T0 = datetime(2026, 5, 1, 12, 0, 0)


def row(declared: str = f"{RID}:models/customer.py#Customer", **fields: Any) -> RefRow:
    """A live row of `declared` in CNS, current at its anchored place, `fields` over it."""
    _, _, rest = declared.partition(":")
    path, _, symbol = rest.partition("#")
    base: dict[str, Any] = {
        "org": ORG,
        "code_namespace": CNS,
        "path": path,
        "qualified_name": f"models.customer::{symbol}" if symbol else "",
        "namespace": NS,
        "kind": "entity_type",
        "name": "customer",
        "ref_key": ref_key(declared),
        "declared": declared,
        "repo_id": declared.partition(":")[0],
        "state": "fresh",
        "shown_state": "current",
        "checked_at": T0,
        "state_since": T0,
        "fingerprint_version": "1",
        "version": 1,
    }
    return ref_row(base | fields, follows=int(fields.get("version", 1)) - 1)


class RefsTable:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.inserted: list[dict[str, Any]] = []
        self.statements = 0  # the reads and writes asked of the table
        for name in (
            "insert",
            "for_entry",
            "for_namespace",
            "stale_rows",
            "code_namespaces_among",
            "delete_code_namespace",
            "in_code_namespace",
            "for_paths",
            "for_commits",
            "for_keys",
            "lost",
            "uncovered",
            "owed",
            "holds_live",
            "code_namespaces",
            "held_namespaces",
        ):
            monkeypatch.setattr(store, name, self._counted(getattr(self, name)))

    def _counted(self, read: Any) -> Any:
        async def counted(*args: Any, **kw: Any) -> Any:
            self.statements += 1
            return await read(*args, **kw)

        return counted

    def put(self, *rows: RefRow) -> None:
        self.inserted += [dict(r) for r in rows]

    def final(self) -> list[dict[str, Any]]:
        newest: dict[tuple[Any, ...], dict[str, Any]] = {}
        for r in self.inserted:
            key = tuple(r[k] for k in KEY)
            if key not in newest or r["version"] >= newest[key]["version"]:
                newest[key] = r
        return list(newest.values())

    def live(self) -> list[dict[str, Any]]:
        return [r for r in self.final() if r["tombstoned_at"] is None]

    def _of(self, org: str, ns: str, kept: bool) -> list[Any]:
        def keeps(r: dict[str, Any]) -> bool:
            if kept:
                return r["tombstoned_at"] is not None and r["kept_for_restore"] == 1
            return r["tombstoned_at"] is None

        return [
            dict(r) for r in self.final() if (r["org"], r["namespace"]) == (org, ns) and keeps(r)
        ]

    async def insert(self, rows: Iterable[RefRow], **_: Any) -> None:
        self.put(*rows)

    async def for_entry(
        self, org: str, ns: str, kind: str, name: str, *, kept: bool = False, **_: Any
    ) -> list[Any]:
        return [r for r in self._of(org, ns, kept) if (r["kind"], r["name"]) == (kind, name)]

    async def for_namespace(
        self, org: str, ns: str, *, code_namespace: str | None = None, kept: bool = False, **_: Any
    ) -> list[Any]:
        return [
            r
            for r in self._of(org, ns, kept)
            if code_namespace is None or r["code_namespace"] == code_namespace
        ]

    async def stale_rows(self, org: str, ns: str, **_: Any) -> list[Any]:
        return [
            r
            for r in self._of(org, ns, False)
            if r["shown_state"] in ("renamed", "changed", "missing")
        ]

    def _repo(self, org: str, cns: str) -> list[Any]:
        """The live rows of a repository, in key order."""
        rows = [r for r in self.live() if (r["org"], r["code_namespace"]) == (org, cns)]
        return sorted((dict(r) for r in rows), key=store.key_of)

    async def in_code_namespace(self, org: str, cns: str, **_: Any) -> list[Any]:
        return self._repo(org, cns)

    async def for_paths(
        self, org: str, cns: str, paths: Iterable[str], *, include_former: bool = False, **_: Any
    ) -> list[Any]:
        wanted = set(paths)

        def on(r: dict[str, Any]) -> bool:
            if r["path"] in wanted:
                return True
            former = {f["path"] for f in r["former"]}
            return include_former and (r["anchored_path"] in wanted or bool(former & wanted))

        return [r for r in self._repo(org, cns) if on(r)]

    async def for_commits(self, org: str, cns: str, commits: Iterable[str], **_: Any) -> list[Any]:
        wanted = set(commits)
        return [r for r in self._repo(org, cns) if r["checked_commit"] in wanted]

    async def for_keys(
        self, org: str, cns: str, keys: Iterable[tuple[str, ...]], **_: Any
    ) -> list[Any]:
        wanted = set(keys)
        return [r for r in self._repo(org, cns) if store.key_of(r) in wanted]

    async def lost(self, org: str, cns: str, *, days: int, **_: Any) -> list[Any]:
        return [r for r in self._repo(org, cns) if r["state"] in ("unresolved", "missing")]

    def _page(
        self, rows: list[Any], after: tuple[str, ...] | None, limit: int
    ) -> tuple[list[Any], tuple[str, ...] | None]:
        rows = [r for r in rows if after is None or store.key_of(r) > after][:limit]
        return rows, (store.key_of(rows[-1]) if len(rows) >= limit else None)

    async def uncovered(
        self, org: str, cns: str, head: str, *, after: Any, limit: int, **_: Any
    ) -> tuple[list[Any], tuple[str, ...] | None]:
        rows = [
            r
            for r in self._repo(org, cns)
            if not r["covered"]
            and r["checked_commit"] != head
            and r["state"] != "pending"
            and r["fingerprint_version"]
        ]
        return self._page(rows, after, limit)

    async def owed(
        self,
        org: str,
        cns: str,
        version: str,
        prints_version: int,
        *,
        after: Any,
        limit: int,
        **_: Any,
    ) -> tuple[list[Any], tuple[str, ...] | None]:
        rows = [
            r
            for r in self._repo(org, cns)
            if r["fingerprint_version"] != version or r["prints_version"] != prints_version
        ]
        return self._page(rows, after, limit)

    async def holds_live(self, org: str, cns: str, **_: Any) -> bool:
        return bool(self._repo(org, cns))

    async def code_namespaces(self, *, live: bool = True, **_: Any) -> list[tuple[str, str]]:
        return sorted(
            {
                (r["org"], r["code_namespace"])
                for r in self.inserted
                if not live or r["tombstoned_at"] is None
            }
        )

    async def held_namespaces(self, **_: Any) -> list[tuple[str, str]]:
        return sorted(
            {
                (r["org"], r["namespace"])
                for r in self.inserted
                if r["tombstoned_at"] is None or r["kept_for_restore"] == 1
            }
        )

    async def code_namespaces_among(self, org: str, cnss: Iterable[str], **_: Any) -> list[str]:
        wanted = set(cnss)
        return sorted(
            {
                r["code_namespace"]
                for r in self.inserted
                if r["org"] == org and r["code_namespace"] in wanted
            }
        )

    async def delete_code_namespace(self, org: str, cns: str, **_: Any) -> None:
        self.inserted = [r for r in self.inserted if (r["org"], r["code_namespace"]) != (org, cns)]


class Entries:
    """The registry rows of loom.namespace_ontology the refs writers read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        monkeypatch.setattr(ontology_store, "read_entry", self.read_entry)
        monkeypatch.setattr(ontology_store, "stored_refs", self.stored_refs)

    def put(
        self,
        refs: list[str],
        *,
        status: str = "accepted",
        kind: str = "entity_type",
        name: str = "customer",
    ) -> None:
        self.rows[(ORG, NS, kind, name)] = {
            "org": ORG,
            "namespace": NS,
            "kind": kind,
            "name": name,
            "status": status,
            "code_refs": list(refs),
        }

    async def read_entry(self, org: str, ns: str, kind: str, name: str, **_: Any) -> Any:
        found = self.rows.get((org, ns, kind, name))
        return dict(found) if found else None

    async def stored_refs(self, org: str, ns: str, **_: Any) -> dict[tuple[str, str], Any]:
        return {
            (r["kind"], r["name"]): (r["status"], tuple(r["code_refs"]))
            for (o, n, _, _), r in self.rows.items()
            if (o, n) == (org, ns) and r["code_refs"]
        }


class _Held:
    def __init__(self, leases: Leases, name: str) -> None:
        self.leases, self.name = leases, name

    def let_expire(self) -> None:
        self.leases.expired.append(self.name)


class Leases:
    """The refs leases: `busy` names raise LeaseBusy, `unavailable` ones LeaseUnavailable
    (the lease store did not answer); every lease taken is recorded in order, with
    whether its block released it or left it to expire."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.busy: set[str] = set()
        self.unavailable: set[str] = set()
        self.taken: list[str] = []
        self.released: list[str] = []
        self.expired: list[str] = []
        self.waits: list[float] = []
        monkeypatch.setattr(leases, "cluster_lease", self.cluster_lease)

    @contextlib.asynccontextmanager
    async def cluster_lease(
        self, name: str, *, ttl_s: float, **options: Any
    ) -> AsyncIterator[_Held]:
        self.waits.append(float(options.get("wait_s", 0)))
        if name in self.busy:
            raise leases.LeaseBusy(name)
        if name in self.unavailable:
            raise leases.LeaseUnavailable("the lease store did not answer", operation=name)
        self.taken.append(name)
        held = _Held(self, name)
        try:
            yield held
        finally:
            if name not in self.expired:
                self.released.append(name)
