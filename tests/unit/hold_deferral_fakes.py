"""Fakes for the retirements a legal hold defers: the held set, the deletes that refuse a
held document as the op and the store's backstop do, and the deferred removal records
(`document_removals`) the sync and the retirement queue write."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from server.code.app.index.pass_budget import PassBudget
from server.core.errors import LegalHoldError
from server.knowledge.app import document_removals, legal_holds, source_sync
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.removals import Removal, deferral_id
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_retirements as queue

ORG, NS = "acme", "eng"


def source(name: str = "weekly", kind: str = "slack") -> KnowledgeSource:
    return KnowledgeSource(org=ORG, namespace=NS, name=name, kind=kind, source_id=f"id-{name}")


def run(left: int = 100) -> source_sync.Pass:
    now = time.monotonic()
    return source_sync.Pass(budget=PassBudget(started=now, stop_after=now + 600), left=left)


def held_on(*uris: str, no: int = 7) -> HeldSet:
    return HeldSet({}, {u: (no,) for u in uris})


def retirement(reason: str = queue.REMOVED) -> queue.Retirement:
    return queue.Retirement(
        org=ORG,
        namespace=NS,
        name="weekly",
        source_id="id-weekly",
        kind="slack",
        home=NS,
        reason=reason,
    )


class Deletes:
    """`knowledge.delete` refusing the held addresses as the op and the store's backstop
    do."""

    def __init__(self, held: set[str]) -> None:
        self.held = held
        self.deleted: list[str] = []

    async def __call__(self, input: Any, *, review_route: str = "") -> Any:
        if input.source_uri in self.held:
            raise LegalHoldError("A namespace admin has preserved this document.")
        self.deleted.append(input.source_uri)
        return type("Out", (), {"deleted": True})()


@dataclass
class Records:
    """The deferred removal records, as `document_removals` reads and writes them."""

    rows: list[Removal] = field(default_factory=list)
    deferrals: list[dict[str, Any]] = field(default_factory=list)  # defer_restorable calls
    where_reads: list[dict[str, Any]] = field(default_factory=list)
    uri_reads: int = 0

    def add(
        self,
        uri: str,
        cause: str,
        *,
        source_name: str = "weekly",
        change_id: str = "",
        mechanism: str = "",
    ) -> None:
        self.rows.append(
            Removal(
                removal_id=deferral_id(cause),
                kind="restorable",
                cause=cause,
                state="deferred",
                source_name=source_name,
                item_type="",
                item_time=None,
                hold_ids=(7,),
                pass_id="",
                source_uri=uri,
                address_sha256=hashlib.sha256(uri.encode()).hexdigest(),
                change_id=change_id,
                mechanism=mechanism,
            )
        )

    def state(self, uri: str) -> str:
        return next(r.state for r in self.rows if r.source_uri == uri)

    async def deferred_uris(self, org: str, ns: str, *, source_name: str) -> set[str]:
        self.uri_reads += 1
        return {
            r.source_uri
            for r in self.rows
            if r.state == "deferred" and r.source_name == source_name
        }

    async def removals_where(self, org: str, ns: str, **kw: Any) -> list[Removal]:
        self.where_reads.append(kw)
        after, limit = kw.pop("after", ("", "")), kw.pop("limit")
        rows = sorted(
            (
                r
                for r in self.rows
                if r.state == kw["state"]
                and all(
                    not kw.get(k) or getattr(r, k) == kw[k]
                    for k in ("kind", "cause", "change_id", "source_name")
                )
                and (r.address_sha256, r.removal_id) > after
            ),
            key=lambda r: (r.address_sha256, r.removal_id),
        )
        return rows[:limit]

    async def set_state(
        self, org: str, ns: str, removals: Any, state: str, *, hold_ids: Any = (), pass_id: str = ""
    ) -> list[Removal]:
        keys = {(r.address_sha256, r.removal_id) for r in removals}
        self.rows = [
            replace(r, state=state, hold_ids=tuple(hold_ids) if state == "deferred" else r.hold_ids)
            if (r.address_sha256, r.removal_id) in keys
            else r
            for r in self.rows
        ]
        return list(removals)

    async def defer_restorable(self, org: str, ns: str, docs: Any, **kw: Any) -> int:
        self.deferrals.append({"docs": dict(docs), **kw})
        for uri, nos in docs.items():
            self.rows = [
                r
                for r in self.rows
                if not (r.source_uri == uri and r.removal_id == deferral_id(kw["cause"]))
            ]
            self.add(
                uri, kw["cause"], source_name=kw["source_name"], change_id=kw.get("change_id", "")
            )
            self.rows[-1] = replace(self.rows[-1], hold_ids=tuple(nos))
        return len(docs)


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> Records:
    r = Records()
    for name in ("deferred_uris", "removals_where", "set_state", "defer_restorable"):
        monkeypatch.setattr(document_removals, name, getattr(r, name))
    return r


@pytest.fixture
def sync(monkeypatch: pytest.MonkeyPatch, records: Records) -> dict[str, Any]:
    """The source's store reads and writes, held set `held` (None: unreadable)."""
    state: dict[str, Any] = {"held": HeldSet({}, {}), "reads": 0}

    async def held_set(org: str, namespace: str) -> HeldSet:
        state["reads"] += 1
        if state["held"] is None:
            raise HoldsUnreadable("ReadTimeout")
        return state["held"]

    async def free(src: KnowledgeSource, uri: str) -> bool:
        return True

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(source_sync, "_free", free)
    monkeypatch.setattr(source_sync.audit, "emit", nothing)
    monkeypatch.setattr(source_sync, "require_current", nothing)
    return state
