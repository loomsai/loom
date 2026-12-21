"""A chat source whose token stays revoked (`server.knowledge.app.source_revocation`): the
clock of its refused turns and the status it gives, the purge of its copies once the
admin-set period has run, in slices under the sources lease and only while every process
knows the cause, and the one receipt written once no live copy is left."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index.pass_budget import PassBudget
from server.knowledge.app import source_revocation, source_sync
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.domain import removals
from server.knowledge.domain import sources as domain
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
ORG, NS = "acme", "eng"
T0 = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
SINCE = T0.isoformat()
DAYS = 10
DUE = T0 + timedelta(days=DAYS)
SRC = KnowledgeSource(
    ORG, NS, "eng-chat", "slack", "id-1", credential_enc="sealed-1", secret_enc="sealed-1"
)


def _uri(i: int) -> str:
    return f"slack://T0123ABCD/C0123ABCD/{1733234567 + i}.000100"


# ---- the clock -----------------------------------------------------------------------------


def test_the_gate_names_its_migration_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_revoked_purge_gate.sql")]
    assert names == [f"{domain.REVOKED_PURGE_MIGRATION:03d}_revoked_purge_gate.sql"]


def test_the_first_revoked_refusal_starts_the_clock_and_a_later_one_keeps_it() -> None:
    first = source_revocation.note_turn({}, refused_code="token_revoked", now=T0)
    assert first == {"revoked_since": SINCE}
    later = source_revocation.note_turn(
        first, refused_code="account_inactive", now=T0 + timedelta(hours=12)
    )
    assert later == {"revoked_since": SINCE}


@pytest.mark.parametrize("code", [None, "invalid_auth", ""])
def test_a_passing_token_or_another_refusal_clears_the_clock(code: str | None) -> None:
    running = {"revoked_since": SINCE, "revoked_purged_at": SINCE}
    assert source_revocation.note_turn(running, refused_code=code, now=T0) == {
        "revoked_since": "",
        "revoked_purged_at": "",
    }
    # Nothing to clear writes nothing.
    assert source_revocation.note_turn({}, refused_code=code, now=T0) == {}


def test_the_status_says_revoked_after_a_day_of_revoked_refusals() -> None:
    keys = {"revoked_since": SINCE}
    just_before = T0 + timedelta(hours=23, minutes=59)
    assert source_revocation.status_of(keys, just_before) == "credential_invalid"
    assert source_revocation.status_of(keys, T0 + timedelta(hours=24)) == "credential_revoked"
    assert source_revocation.status_of({}, T0 + timedelta(days=30)) == "credential_invalid"


def test_the_purge_time_is_the_clock_plus_the_setting() -> None:
    assert domain.revoked_purge_at(SINCE, DAYS) == DUE
    assert domain.revoked_purge_at("", DAYS) is None
    assert domain.revoked_purge_at("not a time", DAYS) is None


def test_the_shown_sync_state_derives_the_purge_time_from_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_source_revoked_purge_days", 3)
    detail = json.dumps({"status": "credential_revoked", "revoked_since": SINCE})
    shown = domain.sync_shown(SRC, detail)
    assert shown["revoked_since"] == SINCE
    assert shown["revoked_purge_at"] == (T0 + timedelta(days=3)).isoformat()
    assert "revoked_purge_at" not in domain.sync_shown(SRC, json.dumps({"status": "ok"}))


# ---- the purge -----------------------------------------------------------------------------


class _World:
    """The stores a purge reads and writes, the fleet, the sources lease and the audit log."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.copies: list[str] = []
        self.deferred: set[str] = set()
        self.fleet_ready = True
        self.fleet_asked: list[int] = []
        # The source as each read under the lease finds it, and its stored clock.
        self.current: KnowledgeSource | None = SRC
        self.stored_since = SINCE
        # After this many removal calls, the source changes (a rotation) or its clock clears.
        self.rotate_after: int | None = None
        self.clear_after: int | None = None
        self.calls: list[tuple[str, list[str]]] = []
        self.leases: list[tuple[str, str]] = []
        # Whether each sync-state read under the lease took the maps keyed by document.
        self.state_maps: list[bool] = []
        # The receipt marks written to the sync state under the lease.
        self.marks: list[str] = []
        self.counts: dict[str, int] = {}
        self.audits: list[dict[str, Any]] = []
        self.audit_error: Exception | None = None
        self.mark_error: Exception | None = None
        m = source_revocation

        async def every_copy(org: str, ns: str, tag: str) -> list[dict[str, str]]:
            assert (org, ns, tag) == (ORG, NS, "source:eng-chat")
            return [{"source_uri": u} for u in self.copies]

        async def deferred_uris(org: str, ns: str, *, source_name: str) -> set[str]:
            return set(self.deferred)

        async def fleet_at(ch: Any, migration: int) -> bool:
            self.fleet_asked.append(migration)
            return self.fleet_ready

        @contextlib.asynccontextmanager
        async def sources_lease(org: str, ns: str, **_: Any) -> AsyncIterator[None]:
            self.leases.append((org, ns))
            yield

        async def current(src: KnowledgeSource) -> KnowledgeSource | None:
            if self.rotate_after is not None and len(self.calls) >= self.rotate_after:
                return dataclasses.replace(SRC, credential_enc="sealed-2")
            return self.current

        async def read_states(
            org: str, ns: str, sources: dict[str, str], *, maps: bool = False
        ) -> dict[str, dict[str, str]]:
            assert (org, ns, sources) == (ORG, NS, {SRC.name: SRC.source_id})
            self.state_maps.append(maps)
            cleared = self.clear_after is not None and len(self.calls) >= self.clear_after
            since = "" if cleared else self.stored_since
            return {SRC.name: {"state_value": "", "detail": json.dumps({"revoked_since": since})}}

        async def update_state(
            src: KnowledgeSource, state: dict[str, str], changes: dict[str, Any]
        ) -> None:
            if self.mark_error is not None:
                raise self.mark_error
            assert json.loads(state["detail"])["revoked_since"] == self.stored_since
            self.marks.append(changes["revoked_purged_at"])

        async def privacy_remove(org: str, ns: str, uris: Sequence[str], **kw: Any) -> RemoveResult:
            assert (org, ns, kw["source"], kw["actor"]) == (ORG, NS, SRC, SYNC_WORKER_ACTOR)
            assert kw["decided"] == removals.Decided("revocation")
            self.calls.append((kw["cause"], list(uris)))
            out = RemoveResult()
            for uri in uris:
                if kw["held"].covers(SRC.name, uri):
                    out.deferred.append(uri)
                else:
                    self.copies.remove(uri)
                    out.removed.append(uri)
            return out

        async def state_counts(org: str, ns: str, **kw: Any) -> dict[str, int]:
            assert kw == {"cause": "credential_revoked", "source_name": "eng-chat", "since": T0}
            return dict(self.counts)

        async def emit_strict(event_type: str, **kw: Any) -> str:
            if self.audit_error is not None:
                raise self.audit_error
            self.audits.append({"event_type": event_type, **kw})
            return "h"

        for target, name, fn in [
            (m.store, "every_copy", every_copy),
            (m.document_removals, "deferred_uris", deferred_uris),
            (m.document_removals, "privacy_remove", privacy_remove),
            (m.machines, "fleet_at", fleet_at),
            (m.source_ops, "sources_lease", sources_lease),
            (m.source_ops, "current_native_source", current),
            (m.store, "read_states", read_states),
            (m.source_ops, "_update_state", update_state),
            (m.removals_store, "state_counts", state_counts),
            (m.audit, "emit_strict", emit_strict),
        ]:
            monkeypatch.setattr(target, name, fn)
        monkeypatch.setattr("server.core.ch.get_client", lambda: None)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def _run(left: int = 40) -> source_sync.Pass:
    start = time.monotonic()
    return source_sync.Pass(budget=PassBudget(start, start + 450.0), left=left)


def _purge(
    *,
    now: datetime = DUE,
    held: HeldSet | None = None,
    detail: dict[str, Any] | None = None,
    run: source_sync.Pass | None = None,
) -> source_sync.TurnResult:
    result = source_sync.TurnResult()
    asyncio.run(
        source_revocation.purge_if_due(
            SRC,
            detail if detail is not None else {"revoked_since": SINCE},
            result,
            code="token_revoked",
            days=DAYS,
            now=now,
            run=run or _run(),
            held=held or HeldSet({}, {}),
        )
    )
    return result


def test_nothing_is_removed_or_asked_before_the_period_has_run(world: _World) -> None:
    world.copies = [_uri(1)]
    result = _purge(now=DUE - timedelta(seconds=1))
    assert world.calls == [] and world.fleet_asked == [] and result.removed == 0


def test_a_due_purge_hands_every_copy_to_privacy_removal_in_slices(world: _World) -> None:
    world.copies = [_uri(i) for i in range(450)]
    result = _purge()
    assert [(cause, len(uris)) for cause, uris in world.calls] == [
        ("credential_revoked", 200),
        ("credential_revoked", 200),
        ("credential_revoked", 50),
    ]
    assert world.leases == [(ORG, NS)] * 3
    # Each slice reads the clock again without the maps keyed by document.
    assert world.state_maps == [False] * 3
    assert world.fleet_asked == [domain.REVOKED_PURGE_MIGRATION]
    assert (result.removed, result.deferred, world.copies) == (450, 0, [])
    assert world.audits == []  # the receipt waits for a turn that finds nothing left


def test_below_the_gate_a_due_purge_removes_nothing(world: _World) -> None:
    world.copies = [_uri(1)]
    world.fleet_ready = False
    assert _purge().removed == 0
    assert world.calls == [] and world.copies == [_uri(1)] and world.audits == []


def test_a_rotation_between_slices_stops_after_the_slice_in_flight(world: _World) -> None:
    world.copies = [_uri(i) for i in range(450)]
    world.rotate_after = 1
    assert _purge().removed == 200 and len(world.calls) == 1


def test_a_clock_cleared_under_the_lease_stops_the_purge(world: _World) -> None:
    world.copies = [_uri(i) for i in range(450)]
    world.clear_after = 2
    assert _purge().removed == 400 and len(world.calls) == 2


def test_a_source_gone_under_the_lease_removes_nothing(world: _World) -> None:
    world.copies = [_uri(1)]
    world.current = None
    assert _purge().removed == 0 and world.calls == []


def test_the_pass_bound_stops_the_purge(world: _World) -> None:
    world.copies = [_uri(1)]
    result = _purge(run=_run(left=0))
    assert world.calls == [] and result.cut and result.pass_bound == source_sync.CUT_DOCUMENTS


def test_a_held_copy_is_deferred_after_the_unheld_ones_and_not_handed_again(
    world: _World,
) -> None:
    world.copies = [_uri(1), _uri(2), _uri(3)]
    held = HeldSet({}, {_uri(1): (4,)})
    result = _purge(held=held)
    assert world.calls == [("credential_revoked", [_uri(2), _uri(3), _uri(1)])]
    assert (result.removed, result.deferred) == (2, 1)
    # The next turn reads the deferred record and hands nothing; the held copy does not
    # hold the receipt back.
    world.deferred = {_uri(1)}
    world.counts = {"removed": 1, "purged": 1, "deferred": 1}
    _purge(held=held)
    assert len(world.calls) == 1
    [row] = world.audits
    assert row["subject"]["deferred"] == 1 and row["subject"]["removed"] == 2
    assert world.marks == [DUE.isoformat()]


def test_once_no_copy_is_left_one_receipt_names_the_source_and_the_cause(
    world: _World,
) -> None:
    world.counts = {"purged": 12, "cancelled": 3}
    result = _purge(now=DUE + timedelta(minutes=15))
    [row] = world.audits
    done_at = (DUE + timedelta(minutes=15)).isoformat()
    assert row == {
        "event_type": removals.COPIES_PURGED,
        "org": ORG,
        "namespace": NS,
        "actor": SYNC_WORKER_ACTOR,
        "subject": {
            "source": "eng-chat",
            "source_id": "id-1",
            "kind": "slack",
            "cause": "credential_revoked",
            "mechanism": "revocation",
            "removed": 12,
            "deferred": 0,
            "done_at": done_at,
        },
    }
    # The mark is written under the lease right after the row, with the state's maps, not
    # left to the turn's end.
    assert world.marks == [done_at] and world.leases == [(ORG, NS)]
    assert world.state_maps == [True] and result.kind_state == {} and world.calls == []
    # A later turn of the same run writes no second receipt.
    _purge(detail={"revoked_since": SINCE, "revoked_purged_at": done_at})
    assert len(world.audits) == 1


@pytest.mark.parametrize("failing", ["audit", "mark"])
def test_a_receipt_or_mark_that_could_not_be_written_is_written_by_a_later_turn(
    world: _World, failing: str
) -> None:
    setattr(world, f"{failing}_error", RuntimeError("store down"))
    _purge()
    assert world.marks == [] and len(world.audits) == (1 if failing == "mark" else 0)
    setattr(world, f"{failing}_error", None)
    _purge()
    assert world.marks == [DUE.isoformat()] and world.audits


def test_a_clock_cleared_before_the_mark_leaves_none(world: _World) -> None:
    world.clear_after = 0  # a rotation between the receipt and its mark
    _purge()
    assert len(world.audits) == 1 and world.marks == []
