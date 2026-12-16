"""knowledge.source.set_retention against in-memory stores: a dry run counts and hashes and
writes nothing, a deleting change needs the source's name and a live hash and then waits
an hour, a lengthening is in force at once, a cancel restores the values before, and what
runs while the sources lease is held is the short list of keyed statements 7.1 counts."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import machines
from server.core import ch
from server.core.errors import (
    BadConfigError,
    HoldsUnreadableError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_sources import KnowledgeSourceSetRetentionInput
from server.knowledge.app import document_removals, legal_holds, source_controls
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import Item
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_controls as store
from server.knowledge.store import source_governance as gov_store
from server.memory.app import decision_lineage

NOW = datetime(2026, 12, 13, 13, 2, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"
ORG, NS, NAME = "acme", "legal", "board-calls"
ADMIN = "human:ana@acme.com"


@dataclass
class World:
    src: KnowledgeSource
    now: datetime = NOW
    controls: list[dict[str, Any]] = field(default_factory=list)  # every version written
    changes: list[dict[str, Any]] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    held: HeldSet | None = None  # None: unreadable
    fleet: bool = True
    change_no: int = 0
    sync: dict[str, str] = field(default_factory=dict)
    unsettled: list[str] = field(default_factory=list)
    candidates: list[tuple[str, list[str]]] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    leased: bool = False
    leases: int = 0
    statements: list[str] = field(default_factory=list)  # every statement sent
    in_lease: list[list[str]] = field(default_factory=list)  # those of each lease hold

    def sent(self, what: str) -> None:
        self.statements.append(what)
        if self.leased:
            self.in_lease[-1].append(what)

    def newest(self, rows: Sequence[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            if r[key] not in out or r["version"] >= out[r[key]]["version"]:
                out[r[key]] = r
        return out

    def writes(self) -> int:
        return sum(s.startswith("insert") for s in self.statements)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="recording", source_id=SID))
    w.held = HeldSet({}, {})

    async def source_or_404(org: str, namespace: str, name: str) -> KnowledgeSource:
        w.sent("source")
        if name != w.src.name:
            raise NotFoundError("no source", reason="source_not_found")
        return w.src

    @asynccontextmanager
    async def sources_lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        assert not w.leased
        w.leased, w.leases = True, w.leases + 1
        w.in_lease.append([])
        try:
            yield
        finally:
            w.leased = False

    async def read_controls(org: str, ns: str, names: Sequence[str]) -> dict[str, Any]:
        w.sent("read controls")
        return {n: r for n, r in w.newest(w.controls, "source_name").items() if n in names}

    async def read_changes(org: str, ns: str, names: Sequence[str], **kw: Any) -> list[Any]:
        w.sent("read changes")
        states = kw.get("states")
        return [r for r in w.newest(w.changes, "change_id").values() if r["state"] in states]

    async def controls_next_version(org: str, ns: str, name: str) -> int:
        w.sent("controls version")
        return len(w.controls) + 1

    async def insert_controls(rows: list[dict[str, Any]]) -> None:
        w.sent("insert controls")
        w.controls += rows

    async def next_change_no(org: str, ns: str) -> int:
        w.sent("change number")
        w.change_no += 1
        return w.change_no

    async def change_next_version(org: str, ns: str, name: str, change_id: str) -> int:
        w.sent("change version")
        return len(w.changes) + 1

    async def insert_changes(rows: list[dict[str, Any]]) -> None:
        w.sent("insert change")
        w.changes += rows

    async def plan_items(org: str, ns: str, tag: str, **kw: Any) -> list[Item]:
        w.sent("plan items")
        cutoff = kw["cutoff"]
        return [i for i in w.items if i.item_time is None or i.item_time < cutoff]

    async def counts(*_: Any, **__: Any) -> gov_store.Counts:
        w.sent("counts")
        return gov_store.Counts(0, 0, 0)

    async def update_state(org: str, ns: str, name: str, **kw: Any) -> dict[str, Any]:
        w.sent("read governance row")
        w.sent("insert governance row")
        delta = kw["delta"]
        w.unsettled += [i for i in delta.add_unsettled if i not in w.unsettled]
        return {}

    async def read_state(src: KnowledgeSource) -> dict[str, str]:
        w.sent("read sync state")
        return dict(w.sync)

    async def update_sync(src: KnowledgeSource, state: dict[str, str], changes: Any) -> None:
        w.sent("insert sync state")
        detail = json.loads(state.get("detail") or "{}") | changes
        w.sync = {**state, "detail": json.dumps(detail)}

    async def held_set(org: str, ns: str) -> HeldSet:
        if w.held is None:
            raise HoldsUnreadable("down")
        return w.held

    async def removal_effects(org: str, ns: str, uris: list[str]) -> dict[str, tuple[int, int]]:
        w.sent("removal effects")
        return {u: (1, 0) for u in uris}

    async def fleet_at(client: Any, migration: int) -> bool:
        return w.fleet

    async def record_candidates(org: str, ns: str, uris: list[str], **kw: Any) -> None:
        w.candidates.append((kw["change_id"], list(uris)))

    async def cancel_candidates(org: str, ns: str, change_id: str) -> None:
        w.cancelled.append(change_id)

    async def namespace_retention(org: str, ns: str) -> tuple[int, str]:
        return 0, ""

    for target, name, fn in [
        (source_ops, "_source_or_404", source_or_404),
        (source_ops, "sources_lease", sources_lease),
        (source_ops, "_read_state", read_state),
        (source_ops, "_update_state", update_sync),
        (store, "read_controls", read_controls),
        (store, "read_changes", read_changes),
        (store, "controls_next_version", controls_next_version),
        (store, "insert_controls", insert_controls),
        (store, "next_change_no", next_change_no),
        (store, "change_next_version", change_next_version),
        (store, "insert_changes", insert_changes),
        (gov_store, "plan_items", plan_items),
        (gov_store, "counts", counts),
        (gov_store, "update_state", update_state),
        (legal_holds, "held_set", held_set),
        (decision_lineage, "removal_effects", removal_effects),
        (machines, "fleet_at", fleet_at),
        (ch, "get_client", lambda: None),
        (document_removals, "record_candidates", record_candidates),
        (document_removals, "cancel_candidates", cancel_candidates),
        (source_controls, "namespace_retention", namespace_retention),
        (source_controls, "writer_actor", lambda: ADMIN),
        (source_controls, "utc_now", lambda: w.now),
    ]:
        monkeypatch.setattr(target, name, fn)
    return w


def _transcripts(w: World, *days_old: float) -> None:
    w.items = [
        Item(f"zoom://rec/{n}", NOW - timedelta(days=d), "meeting_transcript")
        for n, d in enumerate(days_old)
    ]


def call(**kw: Any) -> Any:
    body = KnowledgeSourceSetRetentionInput(org=ORG, namespace=NS, name=NAME, **kw)
    return asyncio.run(source_controls.handle_knowledge_source_set_retention(body))


def _confirmed(w: World, days: int = 30) -> Any:
    digest = call(retention_days=days, dry_run=True).would_delete.preview_sha256
    return call(retention_days=days, confirm=NAME, preview_sha256=digest)


def test_a_dry_run_counts_and_hashes_and_writes_nothing(world: World) -> None:
    _transcripts(world, 40, 31, 2)
    out = call(retention_days=30, dry_run=True)
    would = out.would_delete
    assert would.documents == 2 and would.by_type.meeting_transcript == 2
    assert len(would.preview_sha256) == 64 and would.decisions_deleted == 2
    assert out.retention_days == 0 and not out.changed
    assert world.writes() == 0 and world.leases == 0


def test_a_deleting_change_without_confirm_answers_the_counts_and_no_hash(world: World) -> None:
    _transcripts(world, 40)
    with pytest.raises(ValidationError) as e:
        call(retention_days=30)
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert e.value.extra["would_delete"]["documents"] == 1
    assert e.value.extra["would_delete"]["preview_sha256"] == ""
    assert world.writes() == 0


def test_a_hash_from_before_a_document_was_added_is_stale(world: World) -> None:
    _transcripts(world, 40)
    digest = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    _transcripts(world, 40, 35)
    with pytest.raises(PreconditionFailedError) as e:
        call(retention_days=30, confirm=NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"
    assert e.value.extra["would_delete"]["documents"] == 2
    assert world.writes() == 0


def test_a_confirm_within_the_hour_opens_a_pending_change(world: World) -> None:
    _transcripts(world, 40, 31)
    digest = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    world.now = NOW + timedelta(minutes=50)
    out = call(retention_days=30, confirm=NAME, preview_sha256=digest)
    change = out.pending_change
    assert out.changed and change.id == "pc_1" and change.documents == 2
    assert out.retention_days == 0  # the controls change when the hour is over
    assert world.candidates == [("pc_1", ["zoom://rec/0", "zoom://rec/1"])]


def test_a_hash_past_its_hour_is_stale(world: World) -> None:
    _transcripts(world, 40)
    digest = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    world.now = NOW + timedelta(minutes=61)
    with pytest.raises(PreconditionFailedError) as e:
        call(retention_days=30, confirm=NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"


def test_a_change_while_one_is_pending_is_refused_dry_run_too(world: World) -> None:
    _transcripts(world, 40)
    _confirmed(world)
    for dry_run in (False, True):
        with pytest.raises(PreconditionFailedError) as e:
            call(retention_days=20, dry_run=dry_run)
        assert e.value.extra["reason"] == "change_pending"
        assert e.value.extra["pending_change"]["id"] == "pc_1"


def test_lengthening_is_in_force_at_once_with_the_values_before(world: World) -> None:
    out = call(retention_days=365)
    assert out.changed and out.retention_days == 365 and out.previous.retention_days == 0
    _transcripts(world, 40)
    out = call(retention_days=400)
    assert out.retention_days == 400 and out.previous.retention_days == 365


def test_a_cancel_restores_and_cancels_the_candidates(world: World) -> None:
    _transcripts(world, 40)
    _confirmed(world)
    out = call(cancel_pending="pc_1")
    assert out.changed and out.restored == "Retention goes back to none."
    assert world.cancelled == ["pc_1"] and world.unsettled == ["pc_1"]
    state = world.newest(world.changes, "change_id")["pc_1"]["state"]
    assert state == "cancelled"
    assert call(cancel_pending="pc_1").changed  # a retry cancels the candidates again
    assert world.cancelled == ["pc_1", "pc_1"]


def test_an_applied_change_cannot_be_cancelled(world: World) -> None:
    _transcripts(world, 40)
    _confirmed(world)
    row = dict(world.newest(world.changes, "change_id")["pc_1"])
    world.changes.append(row | {"state": "applied", "version": row["version"] + 1})
    with pytest.raises(PreconditionFailedError) as e:
        call(cancel_pending="pc_1")
    assert e.value.extra["reason"] == "change_applied"


def test_an_unknown_change_id_is_not_found(world: World) -> None:
    with pytest.raises(NotFoundError) as e:
        call(cancel_pending="pc_9")
    assert e.value.extra["reason"] == "change_not_found"


def test_cancel_pending_goes_alone(world: World) -> None:
    with pytest.raises(ValidationError):
        call(cancel_pending="pc_1", retention_days=30)


def test_a_fleet_behind_refuses_a_write_but_not_a_dry_run(world: World) -> None:
    world.fleet = False
    assert not call(retention_days=30, dry_run=True).changed
    with pytest.raises(OverloadedError) as e:
        call(retention_days=30)
    assert e.value.extra["retry_after_s"] == 30
    assert world.writes() == 0


def test_an_unreadable_held_set_refuses(world: World) -> None:
    world.held = None
    with pytest.raises(HoldsUnreadableError):
        call(retention_days=30, dry_run=True)


def test_a_mirrored_source_takes_no_retention(world: World) -> None:
    world.src = KnowledgeSource(
        org=ORG, namespace=NS, name=NAME, kind="gdrive", source_id=SID, access="mirrored"
    )
    with pytest.raises(BadConfigError) as e:
        call(retention_days=30, dry_run=True)
    assert e.value.extra["reason"] == "not_governable"


def test_slack_takes_no_retention_yet_and_zero_is_accepted(world: World) -> None:
    world.src = KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="slack", source_id=SID)
    with pytest.raises(BadConfigError) as e:
        call(retention_days=30)
    assert e.value.extra["reason"] == "kind_not_ready"
    assert str(e.value) == (
        "This Loom version does not apply retention or exclusion rules to Slack sources yet."
    )
    assert call(retention_days=0).retention_days == 0


def test_an_unreadable_controls_row_is_rewritten_by_a_call_that_deletes_nothing(
    world: World,
) -> None:
    world.controls.append(
        store.controls_row(
            world.src, source_controls.defaults("recording", SID), "", actor="x", version=1
        )
        | {"retention_scope": "every"}
    )
    assert call(retention_days=30, dry_run=True).retention_unreadable
    out = call(retention_days=365)
    assert out.retention_days == 365 and not out.retention_unreadable


# ---- under the sources lease (7.1) ----


def test_a_confirm_that_deletes_nothing_holds_the_lease_for_seven_statements(
    world: World,
) -> None:
    world.sync = {"detail": json.dumps({"blocked": ["retention_unreadable"]})}
    call(retention_days=365)
    held = world.in_lease[0]
    assert held == [
        "source",
        "read controls",
        "read changes",
        "controls version",
        "insert controls",
        "read sync state",
        "insert sync state",
    ]
    assert json.loads(world.sync["detail"])["blocked"] == []


def test_a_confirm_over_an_unreadable_row_that_opens_a_change_holds_it_for_ten(
    world: World,
) -> None:
    world.controls.append(
        store.controls_row(
            world.src, source_controls.defaults("recording", SID), "", actor="x", version=1
        )
        | {"retention_days": -1}
    )
    world.sync = {"detail": json.dumps({"blocked": ["retention_unreadable"]})}
    _transcripts(world, 40)
    _confirmed(world)
    (held,) = world.in_lease[:1]
    assert len(held) == 10
    assert "plan items" not in held and "removal effects" not in held


def test_a_confirm_over_a_readable_row_that_opens_a_change_holds_it_for_eight(
    world: World,
) -> None:
    world.sync = {"detail": json.dumps({"blocked": ["retention_unreadable"]})}
    _transcripts(world, 40)
    _confirmed(world)
    (held,) = world.in_lease[:1]
    assert len(held) == 8 and "insert controls" not in held


def test_a_cancel_holds_the_lease_for_seven_statements(world: World) -> None:
    _transcripts(world, 40)
    _confirmed(world)
    before = len(world.in_lease)
    call(cancel_pending="pc_1")
    assert len(world.in_lease[before]) == 7


def test_a_dry_run_never_takes_the_lease(world: World) -> None:
    _transcripts(world, 40)
    call(retention_days=30, dry_run=True)
    assert world.leases == 0
