"""In-memory stores for the per-source governance legs (`source_governance.run_once`):
sources, controls and change rows by version, governance rows, sync states, the
documents of each source with their heads, legal holds, leases and the removal funnel.
Every statement a fake answers is logged in `GovWorld.sent`, with the source or
namespace it read, so a test can count what a pass sends. Used by
`tests/unit/test_source_governance.py` and `tests/unit/test_purge_throughput.py`."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import leases
from server.knowledge.app import (
    document_removals,
    document_state,
    legal_holds,
    source_controls,
    source_governance,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain import source_controls as domain
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import Change, Controls, Item, StateDelta
from server.knowledge.domain.sources import KnowledgeSource, source_tag
from server.knowledge.store import source_controls as store_controls
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import sources as sources_store
from server.observability import metrics

ORG = "acme"
NOW = datetime(2026, 12, 13, 13, 2, tzinfo=UTC)


def sid(n: int) -> str:
    return f"11111111-2222-4333-8444-{n:012d}"


@dataclass
class Doc:
    """One live copy of a source's item: what its head says, and what the page
    statement reads (`page_time`, the head's time unless a test makes them disagree)."""

    uri: str
    source: str
    namespace: str
    item_time: datetime | None
    item_type: str = "meeting_transcript"
    deleted: bool = False
    tags: tuple[str, ...] = ()
    page_time: datetime | None = None

    def seen_at(self) -> datetime | None:
        return self.page_time or self.item_time


@dataclass
class GovWorld:
    now: datetime = NOW
    sources: list[KnowledgeSource] = field(default_factory=list)
    inactive: set[tuple[str, str]] = field(default_factory=set)
    controls: list[dict[str, Any]] = field(default_factory=list)  # every version written
    changes: list[dict[str, Any]] = field(default_factory=list)
    states: dict[tuple[str, str, str], tuple[str, dict[str, Any]]] = field(default_factory=dict)
    sync: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)  # details
    docs: dict[str, Doc] = field(default_factory=dict)
    deferred: set[str] = field(default_factory=set)  # addresses deferred for retention
    held: dict[str, HeldSet | None] = field(default_factory=dict)  # namespace -> held set
    busy: set[str] = field(default_factory=set)  # turn leases another holder keeps
    failing: set[str] = field(default_factory=set)  # sources whose page read raises
    candidates: dict[str, int] = field(default_factory=dict)  # change id -> open candidates
    sent: list[tuple[str, str]] = field(default_factory=list)  # (statement, what it read)
    removals: list[dict[str, Any]] = field(default_factory=list)  # privacy_remove calls
    cancelled: list[str] = field(default_factory=list)  # cancel_candidates ids, in order
    recorded: list[dict[str, Any]] = field(default_factory=list)  # removal metrics
    sync_writes: int = 0
    turn_leases: list[str] = field(default_factory=list)
    pages: list[tuple[datetime, str]] = field(default_factory=list)  # each page's keyset
    # Run once before the statement of that name answers (then dropped): a concurrent
    # writer landing between two statements of a pass.
    before: dict[str, Callable[[], None]] = field(default_factory=dict)

    # ---- seeding ----

    def source(
        self, name: str, *, ns: str = "legal", kind: str = "recording", n: int = 1
    ) -> KnowledgeSource:
        src = KnowledgeSource(org=ORG, namespace=ns, name=name, kind=kind, source_id=sid(n))
        self.sources.append(src)
        self.held.setdefault(ns, HeldSet({}, {}))
        return src

    def retention(self, src: KnowledgeSource, days: int, scope: str = "", **more: Any) -> None:
        """A controls row of the live source id, as an op writes it."""
        controls = Controls(src.source_id, days, domain.resolve_scope(src.kind, scope), **more)
        version = max((r["version"] for r in self.controls), default=0) + 1
        self.controls.append(
            store_controls.controls_row(src, controls, scope, actor="ana", version=version)
        )

    def change(
        self,
        src: KnowledgeSource,
        change_id: str,
        *,
        state: str = "pending",
        due_in: timedelta = timedelta(minutes=-1),
        cause: str = "retention",
        next_: dict[str, Any] | None = None,
        changed_ago: timedelta = timedelta(hours=1),
    ) -> None:
        change = Change(
            change_id=change_id,
            source_id=src.source_id,
            cause=cause,
            rule_id="",
            state=state,
            deletes_at=self.now + due_in,
            documents=1,
            by_type=domain.by_type_of(["meeting_transcript"]),
            previous={"retention_days": 0, "retention_scope": "all"},
            next=next_ if next_ is not None else {"retention_days": 30, "retention_scope": "all"},
            confirmed_by="human:ana@acme.com",
            created_at=self.now - changed_ago,
            changed_at=self.now - changed_ago,
        )
        version = max((r["version"] for r in self.changes), default=0) + 1
        self.changes.append(store_controls.change_row(src, change, version=version))

    def doc(
        self,
        src: KnowledgeSource,
        uri: str,
        days_old: float | None,
        *,
        item_type: str = "meeting_transcript",
        page_days_old: float | None = None,
    ) -> Doc:
        at = None if days_old is None else self.now - timedelta(days=days_old)
        page = None if page_days_old is None else self.now - timedelta(days=page_days_old)
        doc = Doc(
            uri,
            src.name,
            src.namespace,
            at,
            item_type,
            tags=(source_tag(src.name),),
            page_time=page,
        )
        self.docs[uri] = doc
        return doc

    def docs_of(self, src: KnowledgeSource, count: int, days_old: float, prefix: str = "") -> None:
        for i in range(count):
            self.doc(src, f"zoom://{prefix or src.name}/{i:05}", days_old)

    def row(self, src: KnowledgeSource, **detail: Any) -> None:
        """The source's governance row, as an earlier pass left it."""
        self.states[(src.org, src.namespace, src.name)] = (src.source_id, {"v": 1, **detail})

    # ---- reading back ----

    def detail(self, src: KnowledgeSource) -> dict[str, Any]:
        return self.states.get((src.org, src.namespace, src.name), ("", {}))[1]

    def live(self, src: KnowledgeSource) -> list[str]:
        return sorted(d.uri for d in self.docs.values() if d.source == src.name and not d.deleted)

    def removed(self) -> list[str]:
        return [u for call in self.removals for u in call["removed"]]

    def newest(self, rows: Sequence[dict[str, Any]], key: str) -> dict[Any, dict[str, Any]]:
        out: dict[Any, dict[str, Any]] = {}
        for r in rows:
            k = (r["org"], r["namespace"], r[key])
            if k not in out or r["version"] >= out[k]["version"]:
                out[k] = r
        return out

    def controls_of(self, src: KnowledgeSource) -> Controls:
        row = self.newest(self.controls, "source_name").get((src.org, src.namespace, src.name))
        assert row is not None
        return domain.decode_controls(row, kind=src.kind, source_id=src.source_id).controls

    def change_state(self, change_id: str) -> str:
        return next(
            r["state"]
            for r in self.newest(self.changes, "change_id").values()
            if r["change_id"] == change_id
        )

    def count(self, statement: str) -> int:
        return sum(s == statement for s, _ in self.sent)

    # ---- the fakes ----

    def _log(self, statement: str, what: str = "") -> None:
        self.sent.append((statement, what))
        hook = self.before.pop(statement, None)
        if hook is not None:
            hook()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> GovWorld:
        w = self

        async def all_active_sources(**_: Any) -> list[KnowledgeSource]:
            w._log("sources")
            return [s for s in w.sources if s.active]

        async def inactive_namespaces(pairs: Any, **_: Any) -> set[tuple[str, str]]:
            w._log("inactive namespaces")
            return {p for p in pairs if p in w.inactive}

        async def pass_order(**_: Any) -> dict[tuple[str, str, str], gov_store.OrderRow]:
            w._log("pass order")
            out = {}
            for key, (source_id, detail) in w.states.items():
                raw = detail.get("pass_at")
                at = datetime.fromisoformat(raw) if isinstance(raw, str) else None
                out[key] = gov_store.OrderRow(
                    source_id,
                    at,
                    len(domain.unsettled_of(detail)),
                    detail.get("more") is True,
                    len(detail.get("blocked") or []),
                )
            return out

        async def read_states(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
            w._log("read states", ns)
            return {
                n: gov_store.StoredState(*w.states[(org, ns, n)])
                for n in names
                if (org, ns, n) in w.states
            }

        async def update_states(org: str, ns: str, deltas: Any, **_: Any) -> dict[str, Any]:
            w._log("update states", ns)
            out = {}
            for name, (source_id, delta) in deltas.items():
                stored_id, detail = w.states.get((org, ns, name), ("", None))
                out[name] = domain.apply_state_delta(detail, stored_id, source_id, delta)
                w.states[(org, ns, name)] = (source_id, out[name])
            return out

        async def update_state(
            org: str, ns: str, name: str, *, source_id: str, delta: StateDelta, **_: Any
        ) -> dict[str, Any]:
            return (await update_states(org, ns, {name: (source_id, delta)}))[name]

        async def retention_page(org: str, ns: str, tag: str, name: str, **kw: Any) -> list[Item]:
            w._log("retention page", name)
            if name in w.failing:
                raise RuntimeError("the page read failed")
            w.pages.append(kw["after"])
            found = sorted(
                (
                    (at, d.uri, d.item_type)
                    for d in w.docs.values()
                    if d.namespace == ns
                    and tag in d.tags
                    and not d.deleted
                    and (at := d.seen_at()) is not None
                    and at < kw["cutoff"]
                    and d.item_type in kw["types"]
                    and (at, d.uri) > kw["after"]
                    and d.uri not in w.deferred
                ),
            )
            return [Item(uri, at, t) for at, uri, t in found[: kw["limit"]]]

        async def counts(org: str, ns: str, tag: str, **kw: Any) -> gov_store.Counts:
            w._log("counts", tag)
            own = [
                d
                for d in w.docs.values()
                if d.namespace == ns and tag in d.tags and not d.deleted
                if d.item_type in kw["types"]
            ]
            held = set(kw.get("held") or ())
            past = [d for d in own if (at := d.seen_at()) is not None and at < kw["cutoff"]]
            in_held = (
                len(past)
                if kw.get("whole_source_held")
                else len([d for d in past if d.uri in held])
            )
            return gov_store.Counts(sum(d.seen_at() is None for d in own), len(past), in_held)

        async def read_controls(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
            w._log("read controls", ns)
            newest = w.newest(w.controls, "source_name")
            return {n: newest[(org, ns, n)] for n in names if (org, ns, n) in newest}

        async def read_changes(org: str, ns: str, names: Any, **kw: Any) -> list[dict[str, Any]]:
            w._log("read changes", ns)
            since = kw.get("since")
            return [
                r
                for (o, n, _), r in w.newest(w.changes, "change_id").items()
                if (o, n) == (org, ns)
                and r["source_name"] in names
                and r["state"] in kw["states"]
                and (r["state"] != "applied" or since is None or r["changed_at"] >= since)
            ]

        async def controls_version(org: str, ns: str, name: str, **_: Any) -> int:
            w._log("controls version", name)
            row = w.newest(w.controls, "source_name").get((org, ns, name))
            return int(row["version"]) if row is not None else 0

        async def next_version(*_: Any, **__: Any) -> int:
            return max((r["version"] for r in [*w.controls, *w.changes]), default=0) + 1

        async def insert_controls(rows: Any, **_: Any) -> None:
            w._log("insert controls")
            w.controls += list(rows)

        async def insert_changes(rows: Any, **_: Any) -> None:
            w._log("insert changes")
            w.changes += list(rows)

        async def controls_in_force(**_: Any) -> set[tuple[str, str, str, str]]:
            w._log("controls in force")
            return {
                (o, n, name, str(r["source_id"]))
                for (o, n, name), r in w.newest(w.controls, "source_name").items()
                if r["retention_days"] > 0 or r["follow_store"]
            }

        async def due_changes(*, now: datetime, **_: Any) -> set[tuple[str, str, str, str]]:
            w._log("due changes")
            return {
                (o, n, r["source_name"], str(r["source_id"]))
                for (o, n, _), r in w.newest(w.changes, "change_id").items()
                if r["state"] == "pending" and r["deletes_at"] <= now
            }

        async def held_set(org: str, ns: str) -> HeldSet:
            w._log("held set", ns)
            held = w.held.get(ns, HeldSet({}, {}))
            if held is None:
                raise HoldsUnreadable("the holds table did not answer")
            return held

        async def head_facts(org: str, ns: str, keys: Any) -> dict[str, HeadFacts]:
            w._log("head facts", ns)
            out = {}
            for k in keys:
                d = w.docs.get(k)
                if d is None or d.namespace != ns:
                    continue
                md: dict[str, Any] = {"source_item_type": d.item_type}
                if d.item_time is not None:
                    md["source_modified_at"] = d.item_time.isoformat()
                out[k] = HeadFacts(1, d.deleted, None, "-", "d-" + k, 1, md, d.tags)
            return out

        async def privacy_remove(org: str, ns: str, uris: Sequence[str], **kw: Any) -> RemoveResult:
            w._log("privacy remove", kw["source"].name)
            held: HeldSet = kw["held"]
            result = RemoveResult()
            for u in uris:
                d = w.docs[u]
                if held.covers(d.source, u):
                    w.deferred.add(u)
                    result.deferred.append(u)
                else:
                    d.deleted = True
                    result.removed.append(u)
            w.removals.append(
                {"uris": list(uris), **kw, "removed": result.removed, "deferred": result.deferred}
            )
            return result

        async def cancel_candidates(org: str, ns: str, change_id: str) -> int:
            w._log("cancel candidates", change_id)
            w.cancelled.append(change_id)
            return w.candidates.pop(change_id, 0)

        @asynccontextmanager
        async def cluster_lease(name: str, **_: Any) -> AsyncIterator[None]:
            if name in w.busy:
                raise leases.LeaseBusy(name)
            w.turn_leases.append(name)
            yield

        @asynccontextmanager
        async def sources_lease(org: str, ns: str, **_: Any) -> AsyncIterator[None]:
            yield

        async def read_sync(src: KnowledgeSource) -> dict[str, str]:
            w._log("read sync state", src.name)
            detail = w.sync.get((src.org, src.namespace, src.name))
            return {} if detail is None else {"detail": json.dumps(detail)}

        async def write_sync(src: KnowledgeSource, state: Any, changes: Any) -> None:
            w._log("write sync state", src.name)
            w.sync_writes += 1
            before = json.loads(state.get("detail") or "{}")
            w.sync[(src.org, src.namespace, src.name)] = {**before, **changes}

        def record(**kw: Any) -> None:
            w.recorded.append(kw)

        for target, name, fn in [
            (sources_store, "all_active_sources", all_active_sources),
            (sources_store, "inactive_namespaces", inactive_namespaces),
            (gov_store, "pass_order", pass_order),
            (gov_store, "read_states", read_states),
            (gov_store, "update_state", update_state),
            (gov_store, "update_states", update_states),
            (gov_store, "retention_page", retention_page),
            (gov_store, "counts", counts),
            (store_controls, "read_controls", read_controls),
            (store_controls, "read_changes", read_changes),
            (store_controls, "controls_version", controls_version),
            (store_controls, "controls_next_version", next_version),
            (store_controls, "change_next_version", next_version),
            (store_controls, "insert_controls", insert_controls),
            (store_controls, "insert_changes", insert_changes),
            (store_controls, "controls_in_force", controls_in_force),
            (store_controls, "due_changes", due_changes),
            (legal_holds, "held_set", held_set),
            (document_state, "head_facts", head_facts),
            (document_removals, "privacy_remove", privacy_remove),
            (document_removals, "cancel_candidates", cancel_candidates),
            (leases, "cluster_lease", cluster_lease),
            (source_ops, "sources_lease", sources_lease),
            (source_ops, "_read_state", read_sync),
            (source_ops, "_update_state", write_sync),
            (metrics, "record_governance_removals", record),
            (source_governance, "utc_now", lambda: w.now),
            (source_controls, "utc_now", lambda: w.now),
        ]:
            monkeypatch.setattr(target, name, fn)
        return w


def rewritten(world: GovWorld, src: KnowledgeSource, days: int) -> Callable[[], None]:
    """A hook writing the source's retention anew, as an op does under the sources lease
    (which the turn lease does not stop)."""
    return lambda: world.retention(src, days)
