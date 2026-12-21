"""The decision-link pass (`knowledge.app.decision_link_pass`): which namespaces it checks,
the keys it plans and when again, its cursors, its low-water mark and cold start, the
rolling sweep, and the settle of an erasure's or a purge's pages. Every store is faked.
CH-free."""

from __future__ import annotations

import contextlib
import json
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import leases, namespace_write_marks, org_registry
from server.knowledge.app import anchor_reconcile, decision_gate, link_targets
from server.knowledge.app import decision_link_pass as dlp
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import target_key
from server.knowledge.store import document_links, document_marks
from server.knowledge.workers import doc_decision_links
from server.memory.app import decision_targets
from server.memory.app.decision_targets import KeyState
from server.memory.domain.upstream import (
    ChangeCursor,
    DecisionChanges,
    DecisionLapses,
    LapseCursor,
)
from server.settings import settings
from server.workers import pass_context, registry
from server.workers.pass_context import MAX_CURSOR

ORG = "acme"
NS = "code-shop"
PAGE = ("team-arch", "design/retry.md")
D = "decision:3f9a0c2e7b1d4a55"
E = "decision:0011223344556677"
F = "decision:8899aabbccddeeff"
CLAIMS, OUTCOME = "c" * 32, "o" * 32
NOW = datetime(2026, 12, 1, 12, 0, 0)


def _key(i: int) -> str:
    return f"decision:{i:016x}"


def _ns(dt: datetime) -> int:
    return dlp._ns(dt)


def _epoch(dt: datetime) -> int:
    return dlp._ns(dt) // 10**9


def _state(key: str, **kw: Any) -> KeyState:
    base: dict[str, Any] = {
        "key": key,
        "exists": True,
        "live": True,
        "stage": "decided",
        "ordinal": 2,
        "claims": CLAIMS,
        "outcome": OUTCOME,
        "success": None,
        "team_live": True,
        "last_user_id": "-",
        "departure": None,
        "changed_at": NOW - timedelta(seconds=30),
        "successor_key": "",
        "lagging": False,
        "fingerprint": "f1",
    }
    return KeyState(**(base | kw))


@dataclass
class World:
    """The stores the pass reads, faked; the calls it made."""

    now: datetime = NOW
    refused: list[str] | None = field(default_factory=list)
    gate: bool = True
    probes: dict[str, dict[str, int]] = field(default_factory=lambda: {ORG: {NS: 1}})
    marks: dict[str, dict[str, datetime]] = field(default_factory=dict)
    versions: dict[str, list[tuple[str, int]]] = field(default_factory=dict)  # ns -> (key, v)
    lapses: dict[str, list[tuple[str, datetime]]] = field(default_factory=dict)
    linked: dict[str, int] = field(default_factory=dict)
    states: dict[str, KeyState] = field(default_factory=dict)
    busy: set[str] = field(default_factory=set)  # keys `_plan_keys` answers busy
    planned: list[list[str]] = field(default_factory=list)
    oldest: int = 0
    slices: list[tuple[list[str], int | None]] = field(default_factory=list)
    lease_busy: set[tuple[str, str]] = field(default_factory=set)
    failing: set[tuple[str, str]] = field(default_factory=set)
    probe_failing: set[str] = field(default_factory=set)  # orgs whose `link_probes` raises
    cursor: str = ""
    calls: list[tuple[str, Any]] = field(default_factory=list)

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    for kept in (dlp._SEEN, dlp._THROUGH, dlp._FAILS, dlp._FAILED_NOW):
        kept.clear()
    monkeypatch.setattr(dlp, "_LAST_CURSOR", None)
    monkeypatch.setattr(dlp, "_ORGS", None)
    monkeypatch.setattr(dlp, "_CURSOR_WARNED", False)
    monkeypatch.setattr(dlp, "naive_utc_now", lambda: w.now)

    async def links_open() -> bool:
        return w.gate

    async def work_refused() -> list[str] | None:
        return w.refused

    def takes_work(org: str, refused: Any) -> bool:
        return refused is not None and org not in refused

    async def rests_on_namespaces(refused: Any) -> list[tuple[str, str]]:
        w.calls.append(("rests_on_namespaces", sorted(refused)))
        return sorted((o, n) for o, ns in w.probes.items() for n in ns if o not in refused)

    async def link_probes(org: str) -> dict[str, int]:
        w.calls.append(("link_probes", org))
        if org in w.probe_failing:
            raise RuntimeError("store down")
        return dict(w.probes.get(org, {}))

    async def raised_marks(org: str, namespaces: list[str], *, planes: Any = ()) -> dict:
        w.calls.append(("raised_marks", (org, tuple(planes))))
        return {n: t for n, t in w.marks.get(org, {}).items() if n in namespaces}

    async def linked_among(org: str, ns: str, keys: Sequence[str]) -> dict[str, int]:
        w.calls.append(("linked_among", sorted(keys)))
        return {k: w.linked[k] for k in keys if w.linked.get(k)}

    async def key_states(org: str, ns: str, keys: Any, *, now: Any = None) -> dict:
        keys = sorted(keys)
        w.calls.append(("key_states", keys))
        assert now is None or now.tzinfo is None
        return {k: w.states.get(k, _state(k)) for k in keys}

    async def changed_since(
        org: str, ns: str, cursor: ChangeCursor, *, limit: int, until: int = 2**64 - 1
    ) -> DecisionChanges:
        w.calls.append(("changed_since", (cursor, limit, until)))
        rows = sorted(
            ((v, k) for k, v in w.versions.get(ns, []) if (v, k) > tuple(cursor) and v < until),
        )
        got = rows[:limit]
        frontier = ChangeCursor(*got[-1]) if len(rows) > limit else None
        return DecisionChanges([(k, v) for v, k in got], frontier)

    async def lapsed_since(
        org: str, ns: str, cursor: LapseCursor, *, until: datetime, limit: int
    ) -> DecisionLapses:
        w.calls.append(("lapsed_since", (cursor, until, limit)))
        rows = sorted((t, k) for k, t in w.lapses.get(ns, []) if (t, k) > tuple(cursor))
        due = [r for r in rows if r[0] < until]
        got = due[:limit]
        frontier = LapseCursor(*got[-1]) if len(due) > limit else None
        ahead = min((t for t, _ in rows if t >= until), default=None) if frontier is None else None
        return DecisionLapses([(k, t) for t, k in got], frontier, ahead)

    async def plan_keys(
        org: str, ns: str, keys: Sequence[str], states: Any, read_at: Any, counts: Any, **kw: Any
    ) -> set[str]:
        w.calls.append(("plan_keys", list(keys)))
        if keys:
            w.planned.append(list(keys))
        return {k for k in keys if k in w.busy}

    async def oldest_live_version(org: str, ns: str) -> int:
        w.calls.append(("oldest_live_version", ns))
        return w.oldest

    async def linked_slice(org: str, ns: str, *, after: int, limit: int) -> tuple:
        w.calls.append(("linked_slice", (ns, after, limit)))
        keys, last = w.slices.pop(0) if w.slices else ([], None)
        return [_edge(k, ns=ns) for k in keys], last

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, **kw: Any) -> AsyncIterator[None]:
        org, ns = name.split(":", 2)[1:]
        if (org, ns) in w.lease_busy:
            raise leases.LeaseBusy(name)
        if (org, ns) in w.failing:
            raise RuntimeError("store down")
        w.calls.append(("lease", (org, ns)))
        yield None

    monkeypatch.setattr(decision_gate, "links_open", links_open)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(org_registry, "takes_work", takes_work)
    monkeypatch.setattr(document_links, "rests_on_namespaces", rests_on_namespaces)
    monkeypatch.setattr(document_links, "link_probes", link_probes)
    monkeypatch.setattr(document_links, "linked_among", linked_among)
    monkeypatch.setattr(document_links, "oldest_live_version", oldest_live_version)
    monkeypatch.setattr(document_links, "linked_slice", linked_slice)
    monkeypatch.setattr(namespace_write_marks, "raised_marks", raised_marks)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    monkeypatch.setattr(decision_targets, "changed_since", changed_since)
    monkeypatch.setattr(decision_targets, "lapsed_since", lapsed_since)
    monkeypatch.setattr(dlp, "_plan_keys", plan_keys)
    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: w.cursor)

    def set_cursor(value: str) -> None:
        w.cursor = value

    monkeypatch.setattr(pass_context, "set_cursor", set_cursor)
    return w


def _edge(key: str, *, ns: str = NS, page: tuple[str, str] = PAGE, **kw: Any) -> dict:
    row = {
        "org": ORG,
        "namespace": page[0],
        "source_uri": page[1],
        "kind": "rests_on",
        "edge_id": f"edge-{key}-{page[1]}",
        "agent": "a1",
        "user_id": "-",
        "session_id": "-",
        "actor": "agent:a1",
        "declared_by": "frontmatter",
        "target_namespace": ns,
        "target_uri": key,
        "target_key": target_key(ORG, ns, key),
        "target_user_id": "-",
        "target_revision": 2,
        "target_sha256": CLAIMS + OUTCOME,
        "state": "live",
        "target_revision_now": 2,
        "checked_at": NOW - timedelta(days=1),
        "tombstoned_at": None,
        "version": 1000,
    }
    return row | kw


def _seen() -> dlp._Seen:
    return dlp._SEEN[(ORG, NS)]


def _later(w: World, seconds: int = 20) -> None:
    w.now += timedelta(seconds=seconds)
    w.calls.clear()


def _cursor(w: World) -> dict[str, Any]:
    return json.loads(w.cursor) if w.cursor else {}


async def test_gate_closed_is_idle(world: World) -> None:
    world.gate = False
    assert await dlp.run() == {"idle": "fleet_gate"}
    assert world.calls == []


async def test_quiet_namespace_reads_only_the_org_probe(world: World) -> None:
    world.probes = {ORG: {NS: 1, "n2": 5}}
    world.marks = {ORG: {NS: NOW, "n2": NOW}}
    world.lapses = {NS: [("decision:ffffffffffffffff", NOW + timedelta(days=3))]}
    await dlp.run()
    _later(world)
    world.cursor = json.dumps({"s": {"n": None, "b": _epoch(NOW), "d": 1}})
    out = await dlp.run()
    assert world.names() == ["link_probes", "raised_marks"]
    assert out["namespaces_skipped_quiet"] == 2
    read_at = world.now - timedelta(seconds=5)
    for target in ((ORG, NS), (ORG, "n2")):
        entry = dlp._SEEN[target]
        assert entry.covered == _ns(read_at) and entry.lapse == LapseCursor(read_at)


async def test_only_memory_and_record_planes_make_a_namespace_due(world: World) -> None:
    await dlp.run()
    assert ("raised_marks", (ORG, ("memory", "record"))) in world.calls
    _later(world)
    out = await dlp.run()  # the stub answers no chunk mark: the planes read keeps it quiet
    assert out["namespaces_skipped_quiet"] == 1


async def test_busy_document_is_retried_without_a_new_write(world: World) -> None:
    world.linked = {D: 1}
    world.versions = {NS: [(D, _ns(NOW) - 20 * 10**9)]}
    world.busy = {D}
    out = await dlp.run()
    assert out["keys_busy"] == 1 and out["oldest_unchecked_s"] > 0
    assert D in _seen().retry
    _later(world)
    world.busy = set()
    out = await dlp.run()
    assert out.get("namespaces_skipped_quiet", 0) == 0
    assert world.planned[-1] == [D] and not _seen().retry


async def test_lagging_key_waits_and_the_others_are_planned(world: World) -> None:
    world.linked = {D: 1, E: 1}
    world.versions = {NS: [(D, _ns(NOW) - 20 * 10**9), (E, _ns(NOW) - 19 * 10**9)]}
    world.states = {E: _state(E, lagging=True)}
    out = await dlp.run()
    assert world.planned == [[D]] and out["keys_lagging"] == 1
    assert list(_seen().retry) == [E]
    _later(world)
    world.states = {}
    await dlp.run()
    assert world.planned[-1] == [E] and not _seen().retry


async def test_a_cut_head_read_continues_without_a_new_write(world: World) -> None:
    base = _ns(NOW) - 60 * 10**9
    world.versions = {NS: [(_key(i), base + i) for i in range(dlp.CHANGED_MAX + 10)]}
    out = await dlp.run()
    assert _seen().cut and out["namespaces_behind"] == 1
    frontier = _seen().head
    assert frontier is not None and _seen().covered == frontier.version
    _later(world)
    out = await dlp.run()
    assert out.get("namespaces_skipped_quiet", 0) == 0
    head_reads = [c[1] for c in world.calls if c[0] == "changed_since"]
    assert head_reads[0][0] == frontier
    assert not _seen().cut
    _later(world)
    out = await dlp.run()
    assert out["namespaces_skipped_quiet"] == 1


async def test_more_than_changed_max_keys_are_planned_oldest_first(world: World) -> None:
    base = _ns(NOW) - 60 * 10**9
    keys = [_key(i) for i in range(2500)]
    world.linked = dict.fromkeys(keys, 1)
    world.versions = {NS: [(k, base + i) for i, k in enumerate(keys)]}
    await dlp.run()
    assert world.planned == [keys[:2000]]
    _later(world)
    await dlp.run()
    assert world.planned[1][:500] == keys[2000:]


async def test_a_late_lower_version_is_planned_on_the_next_due_pass(world: World) -> None:
    world.linked = {D: 1}
    world.versions = {NS: [(D, _ns(NOW) - 20 * 10**9)]}
    await dlp.run()
    assert world.planned == [[D]]
    _later(world, 10)
    world.marks = {ORG: {NS: world.now}}
    world.versions = {NS: [(D, _ns(NOW) - 8 * 10**9)]}
    world.states = {D: _state(D, fingerprint="f2")}
    await dlp.run()
    assert world.planned[-1] == [D] and _seen().done[D][0] == "f2"


async def test_the_overlap_plans_an_unchanged_key_once(world: World) -> None:
    world.linked = {D: 1, E: 1}
    world.versions = {NS: [(D, _ns(NOW) - 20 * 10**9)]}
    await dlp.run()
    _later(world)
    world.marks = {ORG: {NS: world.now}}
    world.versions[NS].append((E, _ns(world.now) - 10**9))
    out = await dlp.run()
    assert ("key_states", sorted([D, E])) in world.calls
    assert world.planned[-1] == [E] and out["keys_unchanged"] == 1


async def test_a_late_edge_is_planned_by_its_edge_count(world: World) -> None:
    world.linked = {D: 1}
    world.versions = {NS: [(D, _ns(NOW) - 20 * 10**9)]}
    await dlp.run()
    _later(world)
    world.probes = {ORG: {NS: 2}}
    world.linked = {D: 2}
    await dlp.run()
    assert world.planned[-1] == [D]


async def test_an_unlinked_change_is_read_again_once_linked(world: World) -> None:
    world.versions = {NS: [(D, _ns(NOW) - 20 * 10**9)]}
    await dlp.run()
    assert not any(c == ("key_states", [D]) for c in world.calls)
    assert D not in _seen().done
    _later(world)
    world.probes = {ORG: {NS: 2}}
    world.linked = {D: 1}
    await dlp.run()
    assert world.planned == [[D]]


async def test_a_pass_that_wrote_edges_plans_nothing_next(world: World) -> None:
    world.linked = {D: 1}
    world.versions = {NS: [(D, _ns(NOW) - 20 * 10**9)]}
    await dlp.run()
    _later(world)
    world.probes = {ORG: {NS: 2}}  # the pass's own edge versions
    out = await dlp.run()
    assert out.get("namespaces_skipped_quiet", 0) == 0
    assert world.planned == [[D]] and out["keys_unchanged"] == 1


async def test_probe_is_the_newest_version_only(world: World) -> None:
    await dlp.run()
    _later(world)
    out = await dlp.run()  # a merge leaves max(version) where it was
    assert out["namespaces_skipped_quiet"] == 1


async def test_a_change_after_a_cold_start_is_planned_in_the_first_pass(world: World) -> None:
    w = _epoch(NOW) - 120
    world.cursor = json.dumps({"w": w})
    world.linked = {D: 1}
    world.versions = {NS: [(D, _ns(NOW) - 3 * 10**9)]}
    await dlp.run()
    assert world.planned[0] == [D]
    backfills = [c[1] for c in world.calls if c[0] == "changed_since" and c[1][2] != 2**64 - 1]
    assert backfills and backfills[0][0] == ChangeCursor(w * 10**9 - dlp.DELTA_OVERLAP_NS)
    assert backfills[0][2] == _seen().first
    assert "oldest_live_version" not in world.names()


async def test_first_pass_floor_is_the_oldest_live_edge(world: World) -> None:
    v = _ns(NOW) - 3600 * 10**9
    world.oldest = v
    await dlp.run()
    assert world.names().count("oldest_live_version") == 1
    floor = v - dlp.DELTA_OVERLAP_NS
    backfills = [c[1] for c in world.calls if c[0] == "changed_since" and c[1][2] != 2**64 - 1]
    assert backfills[0][0] == ChangeCursor(floor)
    lapse = next(c[1] for c in world.calls if c[0] == "lapsed_since")
    assert lapse[0] == LapseCursor(dlp._time(floor).replace(microsecond=0))


async def test_a_lapse_during_a_restart_is_planned_in_the_first_pass(world: World) -> None:
    w = _epoch(NOW) - 180
    world.cursor = json.dumps({"w": w})
    world.linked = {D: 1}
    world.lapses = {NS: [(D, NOW - timedelta(minutes=2))]}
    out = await dlp.run()
    lapse = next(c[1] for c in world.calls if c[0] == "lapsed_since")
    assert lapse[0].at <= dlp._time(w * 10**9 - dlp.DELTA_OVERLAP_NS)
    assert world.planned[0] == [D] and out["keys_lapsed"] == 1


async def test_heads_before_backfills(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.probes = {ORG: {NS: 1, "n2": 1}}
    world.oldest = _ns(NOW) - 86400 * 10**9
    await dlp.run()
    reads = [c for c in world.calls if c[0] in ("changed_since", "lapsed_since")]
    backfill = [i for i, c in enumerate(reads) if c[0] == "changed_since" and c[1][2] != 2**64 - 1]
    heads = [i for i in range(len(reads)) if i not in backfill]
    assert len(heads) == 4 and len(backfill) == 2  # two lapse and two head reads, then both
    assert max(heads) < min(backfill)
    # with no time left after phase 1, no backfill is read this pass
    dlp._SEEN.clear()
    _later(world)
    monkeypatch.setattr(dlp, "backfill_step", _never)
    monkeypatch.setattr(dlp, "STOP_SHARE", 0.0)
    await dlp.run()
    assert not any(c[0] == "changed_since" for c in world.calls)


async def _never(*a: Any, **kw: Any) -> None:
    raise AssertionError("no backfill past the deadline")


async def test_low_water_mark_is_the_least_through(world: World) -> None:
    world.probes = {ORG: {NS: 1, "n2": 1, "n3": 1}}
    w = _epoch(NOW) - 3600
    targets = sorted((ORG, n) for n in world.probes[ORG])
    dlp._THROUGH[targets[0]] = _ns(NOW) - 60 * 10**9
    dlp._THROUGH[targets[1]] = _ns(NOW) - 30 * 10**9
    got, failing = dlp._low_water(targets, w, [])
    assert got == w and failing == 0
    dlp._THROUGH[targets[2]] = _ns(NOW) - 10 * 10**9
    assert dlp._low_water(targets, w, [])[0] == (_ns(NOW) - 60 * 10**9) // 10**9
    seen = dlp._Seen(head=ChangeCursor(1), covered=_ns(NOW), retry={D: _ns(NOW) - 7200 * 10**9})
    dlp._remember(targets[2], seen)
    assert dlp._low_water(targets, w, [])[0] == (_ns(NOW) - 7200 * 10**9) // 10**9


async def test_backfill_ends_at_the_heads_first_start(world: World) -> None:
    world.oldest = _ns(NOW) - 86400 * 10**9
    base = world.oldest
    world.versions = {NS: [(_key(i), base + i) for i in range(dlp.CHANGED_MAX + 1)]}
    await dlp.run()
    first = _seen().first
    assert _seen().backfill is not None
    _later(world)
    world.cursor = json.dumps({**_cursor(world), "s": {"n": None, "b": _epoch(NOW)}})
    await dlp.run()
    backfills = [c[1] for c in world.calls if c[0] == "changed_since" and c[1][2] != 2**64 - 1]
    assert all(b[2] == first for b in backfills)
    assert _seen().backfill is None
    _later(world)
    out = await dlp.run()
    assert out["namespaces_skipped_quiet"] == 1


async def test_retry_and_lapses_leave_no_room_for_the_head(world: World) -> None:
    keys = [_key(i) for i in range(dlp.CHANGED_MAX)]
    await dlp.run()
    head = _seen().head
    _seen().retry = dict.fromkeys(keys, _ns(NOW))
    world.linked = dict.fromkeys(keys, 1)
    _later(world)
    out = await dlp.run()
    assert "changed_since" not in world.names()
    assert _seen().head == head and _seen().cut and out["namespaces_behind"] == 1
    _later(world)
    await dlp.run()
    assert [c[1][0] for c in world.calls if c[0] == "changed_since"] == [head]


async def test_unlinked_lapses_leave_room_for_the_head(world: World) -> None:
    keys = [_key(i) for i in range(1500)]
    world.lapses = {NS: [(k, NOW - timedelta(seconds=30)) for k in keys]}
    world.linked = dict.fromkeys(keys[:10], 1)
    out = await dlp.run()
    head = next(c[1] for c in world.calls if c[0] == "changed_since")
    assert head[1] == dlp.CHANGED_MAX - 10 and out["keys_lapsed"] == 10
    linked_reads = [c[1] for c in world.calls if c[0] == "linked_among"]
    assert len(linked_reads) == 1  # the lapsed keys' counts are not read again


async def test_a_failing_target_does_not_hold_the_low_water_mark(world: World) -> None:
    world.probes = {ORG: {"a": 1, "b": 1, "c": 1}}
    await dlp.run()
    first_w = _cursor(world)["w"]
    world.failing = {(ORG, "b")}
    held = dlp._THROUGH[(ORG, "b")] // 10**9
    for _ in range(dlp.FAILING_PASSES - 1):
        _later(world)
        world.marks = {ORG: dict.fromkeys("abc", world.now)}
        out = await dlp.run()
        assert _cursor(world)["w"] <= max(held, first_w)
    _later(world)
    world.marks = {ORG: dict.fromkeys("abc", world.now)}
    out = await dlp.run()
    assert out["targets_failing"] == 1 and out["low_water_age_s"] < 60 * 60
    assert _cursor(world)["w"] > held
    world.failing = set()
    _later(world)
    world.marks = {ORG: dict.fromkeys("abc", world.now)}
    out = await dlp.run()
    assert out["targets_failing"] == 0 and dlp._FAILS[(ORG, "b")] == 0


async def test_a_target_another_process_holds_stays_in_the_low_water_mark(world: World) -> None:
    """Fails when a namespace whose lease another process holds counts as failing: after
    FAILING_PASSES passes the mark would leave it out and pass the changes that holder has
    not planned, which a cold start after it stops then skips."""
    world.probes = {ORG: {"a": 1, "b": 1, "c": 1}}
    await dlp.run()
    world.lease_busy = {(ORG, "b")}
    held = dlp._THROUGH[(ORG, "b")] // 10**9
    for _ in range(dlp.FAILING_PASSES + 1):
        _later(world)
        world.marks = {ORG: dict.fromkeys("abc", world.now)}
        out = await dlp.run()
        assert out["targets_failing"] == 0 and _cursor(world)["w"] <= held
    assert dlp._FAILS.get((ORG, "b"), 0) == 0


async def test_an_org_whose_probe_fails_stays_in_the_low_water_mark(world: World) -> None:
    """Fails when a failed org probe drops the org's targets: their bounds are pruned as
    if the namespaces were gone, and `w` passes changes they have not planned, which a
    cold start then skips until the daily sweep."""
    world.probes = {ORG: {NS: 1}, "other": {"x": 1}}
    await dlp.run()
    held = dlp._THROUGH[("other", "x")] // 10**9
    world.probe_failing = {"other"}
    for _ in range(dlp.FAILING_PASSES - 1):
        _later(world)
        world.marks = {ORG: {NS: world.now}}
        out = await dlp.run()
        assert out["targets_failing"] == 0 and _cursor(world)["w"] <= held
    assert ("other", "x") in dlp._THROUGH
    _later(world)
    world.marks = {ORG: {NS: world.now}}
    out = await dlp.run()
    assert out["targets_failing"] == 2 and _cursor(world)["w"] > held  # x and the unlisted
    world.probe_failing = set()
    _later(world)
    out = await dlp.run()
    assert out["targets_failing"] == 0 and set(dlp._FAILS) == {(ORG, NS), ("other", "x")}


async def test_an_org_whose_probe_fails_holds_a_fresh_process_mark(world: World) -> None:
    """Fails when a fresh process, which holds no target of the org, lets `w` follow the
    targets it read: the org's changes since the mark are left to no cold start."""
    t0 = _epoch(NOW) - 600
    world.cursor = json.dumps({"w": t0})
    world.probes = {ORG: {NS: 1}, "other": {"x": 1}}
    world.probe_failing = {"other"}
    await dlp.run()
    assert _seen().backfill is None and dlp._THROUGH[(ORG, NS)] // 10**9 > t0
    assert _cursor(world)["w"] == t0 and dlp._FAILS[("other", "")] == 1


async def test_an_evicted_target_still_bounds_the_low_water_mark(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dlp, "SEEN_MAX", 1)
    world.probes = {ORG: {"a": 1, "b": 1}}
    t0 = _ns(NOW) - 600 * 10**9
    dlp._remember((ORG, "a"), dlp._Seen(head=ChangeCursor(1), covered=_ns(NOW), retry={D: t0}))
    dlp._remember((ORG, "b"), dlp._Seen(head=ChangeCursor(1), covered=_ns(NOW)))
    assert (ORG, "a") not in dlp._SEEN
    assert dlp._low_water(sorted(dlp._THROUGH), None, [])[0] == t0 // 10**9
    world.probes = {ORG: {"b": 1}}
    world.cursor = json.dumps({"s": {"n": None, "b": _epoch(NOW)}})
    await dlp.run()
    assert set(dlp._THROUGH) == {(ORG, "b")}


async def test_the_bounds_and_failure_counts_keep_to_the_targets_the_probes_list(
    world: World,
) -> None:
    """Fails when `_THROUGH`, `_FAILS` or `_FAILED_NOW` keeps a target the probes no
    longer list: across many orgs and namespaces they grow with the targets read, not
    with every target the process ever checked."""
    orgs = [f"o{i}" for i in range(10)]
    world.probes = {o: {f"n{j}": 1 for j in range(10)} for o in orgs}
    world.failing = {("o0", "n0")}
    await dlp.run()
    assert len(dlp._THROUGH) == 99 and len(dlp._FAILS) == 100
    assert dlp._FAILED_NOW == {("o0", "n0")}
    _later(world)
    world.probes = {o: {f"m{j}": 1 for j in range(3)} for o in orgs}
    world.failing = {("o1", "m1")}
    await dlp.run()
    targets = {(o, f"m{j}") for o in orgs for j in range(3)}
    assert set(dlp._THROUGH) == targets - {("o1", "m1")} and set(dlp._FAILS) == targets
    assert dlp._FAILED_NOW == {("o1", "m1")} and dlp._FAILS[("o1", "m1")] == 1


async def test_a_sweep_made_entry_does_not_lower_the_low_water_mark(world: World) -> None:
    t0 = _epoch(NOW) - 600
    world.cursor = json.dumps({"w": t0})
    world.failing = {(ORG, NS)}
    await dlp.run()  # the check fails before the sweep runs; the sweep's lease fails too
    assert (ORG, NS) not in dlp._THROUGH and dlp._FAILS[(ORG, NS)] == 1
    assert _cursor(world)["w"] == t0
    world.failing = set()
    seen = dlp._Seen(retry={D: _ns(NOW)})
    dlp._remember((ORG, NS), seen)
    assert (ORG, NS) not in dlp._THROUGH and dlp._FAILS[(ORG, NS)] == 1
    assert await dlp._floor(ORG, NS, t0) == t0 * 10**9 - dlp.DELTA_OVERLAP_NS


async def test_floor_reads_a_non_positive_mark_as_absent(world: World) -> None:
    world.oldest = 5 * 10**12
    for mark in (0, -5):
        assert await dlp._floor(ORG, NS, mark) == 5 * 10**12 - dlp.DELTA_OVERLAP_NS
    assert world.names().count("oldest_live_version") == 2
    assert await dlp._floor(ORG, NS, 1) == 1


async def test_seen_holds_no_linked_keys(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dlp, "SEEN_MAX", 2)
    monkeypatch.setattr(dlp, "DONE_MAX", 3)
    for ns in ("a", "b"):
        dlp._remember((ORG, ns), dlp._Seen(head=ChangeCursor(1)))
    dlp._remember((ORG, "a"), dlp._SEEN[(ORG, "a")])  # a quiet skip remembers too
    dlp._remember((ORG, "c"), dlp._Seen(head=ChangeCursor(1)))
    assert list(dlp._SEEN) == [(ORG, "a"), (ORG, "c")]
    done = {_key(i): ("f", 1, 10 + i) for i in range(5)}
    kept = dlp._trim(done, older_than=0)
    assert sorted(kept) == [_key(2), _key(3), _key(4)]
    assert dlp._trim(done, older_than=13) == {k: done[k] for k in (_key(3), _key(4))}
    assert set(dlp._Seen.__slots__) == {  # type: ignore[attr-defined]
        "mark", "probe", "head", "cut", "first", "covered", "backfill", "lapse",
        "next_lapse", "done", "retry",
    }  # fmt: skip


async def test_a_new_target_namespace_is_found_by_the_org_probe(world: World) -> None:
    await dlp.run()
    _later(world)
    world.probes = {ORG: {NS: 1, "new": 1}}
    await dlp.run()
    assert "rests_on_namespaces" not in world.names()
    assert ("lease", (ORG, "new")) in world.calls


async def test_a_refused_org_is_not_checked_or_swept(world: World) -> None:
    world.probes = {ORG: {NS: 1}, "other": {"x": 1}}
    world.refused = []
    await dlp.run()
    _later(world)
    world.refused = [ORG]
    world.cursor = json.dumps({"s": {"n": [0, dlp._tag((ORG, NS)), ""], "b": 1}})
    world.marks = {ORG: {NS: world.now}}
    await dlp.run()
    assert all(c[1] != (ORG, NS) for c in world.calls if c[0] == "lease")
    assert all(c[1][0] != NS for c in world.calls if c[0] == "linked_slice")


@pytest.mark.parametrize(("interval", "checked"), [(45, 1), (60, 2)])
async def test_the_row_runs_the_pass_at_its_interval_and_stops_by_its_deadline(
    world: World, monkeypatch: pytest.MonkeyPatch, interval: int, checked: int
) -> None:
    """Fails when the `doc_decision_links` row runs another pass, runs with the document
    anchors off, or does not take its cadence and its pass deadline (four intervals) from
    `code_doc_decision_links_interval_seconds`: no namespace starts past 80% of it."""
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", False)
    assert dlp.WORKER not in registry.enabled_worker_names()
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    monkeypatch.setattr(settings, "code_doc_decision_links_interval_seconds", interval)
    assert dlp.WORKER in registry.enabled_worker_names()
    spec = registry.worker_spec(dlp.WORKER)
    assert (spec.interval_seconds, spec.pass_callable) == (interval, doc_decision_links.run_pass)
    clock = [0.0]
    monkeypatch.setattr(dlp, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    check = dlp.check_namespace

    async def slow(*a: Any, **kw: Any) -> None:
        await check(*a, **kw)
        clock[0] += 150  # past 80% of the 180 s deadline of 45 s, within the 240 s of 60 s

    monkeypatch.setattr(dlp, "check_namespace", slow)
    world.probes = {ORG: {"a": 1, "b": 1}}
    out = await spec.pass_callable()
    assert out["namespaces"] == checked


async def test_pass_times_are_naive_utc(world: World) -> None:
    world.linked = {D: 1}
    world.lapses = {NS: [(D, NOW - timedelta(seconds=40))]}
    world.states = {D: _state(D, live=False, departure="expired")}
    world.busy = {D}
    out = await dlp.run()
    assert world.planned == [[D]] and out["oldest_unchecked_s"] >= 35
    seen = _seen()
    assert seen.lapse is not None and seen.lapse.at.tzinfo is None
    assert all(dlp._time(t).tzinfo is None for t in seen.retry.values())


async def test_cursor_fits_with_long_names() -> None:
    long = ("o" * 128, "n" * 128)
    cursor = {
        "a": [999_999, dlp._tag(long)],
        "s": {"n": [999_999, dlp._tag(long), f"{2**64 - 1:016x}"], "b": 1_900_000_000, "d": 1},
        "w": 1_900_000_000,
    }
    text = dlp._write_cursor(cursor)
    assert len(text) <= dlp.CURSOR_MAX < MAX_CURSOR
    assert dlp._read_cursor(text) == cursor


async def test_cursor_survives_a_target_list_change() -> None:
    targets = [(ORG, "a"), (ORG, "b"), (ORG, "c")]
    tag = dlp._tag(targets[2])
    assert dlp._position(targets[1:], 2, tag) == (1, True)
    assert dlp._position([(ORG, "a"), (ORG, "d")], 1, dlp._tag((ORG, "b"))) == (1, False)


async def test_unreadable_cursor_keeps_the_cycle_start(world: World) -> None:
    b = _epoch(NOW) - 3600
    dlp._write_cursor({"s": {"n": None, "b": b, "d": b + 60}, "w": b})
    world.cursor = '{"s": {"n": nu'
    await dlp.run()
    assert "linked_slice" not in world.names()
    assert _cursor(world)["s"]["b"] == b


_MALFORMED_SWEEPS: dict[str, Callable[[str], Any]] = {
    "not_an_object": lambda tag: [0, tag, ""],
    "no_key": lambda tag: {"n": [0, tag]},
    "key_not_hex": lambda tag: {"n": [0, tag, "zz"]},
    "key_short": lambda tag: {"n": [0, tag, "abc"]},
    "position_not_a_list": lambda tag: {"n": tag},
}


@pytest.mark.parametrize("shape", sorted(_MALFORMED_SWEEPS))
async def test_a_cursor_part_of_the_wrong_shape_reads_as_absent(world: World, shape: str) -> None:
    """Fails when a hand-edited cursor that still parses stops every pass at the sweep: a
    sweep position it cannot resume from starts a new cycle, and a `w` that is no
    integer is no low-water mark."""
    sweep = _MALFORMED_SWEEPS[shape](dlp._tag((ORG, NS)))
    world.cursor = json.dumps({"s": sweep, "w": "soon"})
    assert dlp._read_cursor(world.cursor) == {}
    world.slices = [([D], None)]
    await dlp.run()
    assert [c[1] for c in world.calls if c[0] == "linked_slice"] == [(NS, 0, dlp.SWEEP_KEYS)]
    assert "oldest_live_version" in world.names()  # no mark: the first pass's floor


async def test_a_resumable_sweep_position_is_kept() -> None:
    tag, key = dlp._tag((ORG, NS)), f"{2**64 - 1:016x}"
    for sweep in ({"n": None, "b": 1}, {"n": [3, tag, ""]}, {"n": [3, tag, key], "b": 1}):
        assert dlp._read_cursor(json.dumps({"s": sweep, "w": 5})) == {"s": sweep, "w": 5}


async def test_lapse_plans_its_key(world: World) -> None:
    world.linked = {D: 1}
    world.versions = {NS: [(D, _ns(NOW) - 20 * 10**9)]}
    world.lapses = {NS: [(D, NOW + timedelta(seconds=10))]}
    await dlp.run()
    assert _seen().next_lapse == NOW + timedelta(seconds=10)
    _later(world, 20)
    out = await dlp.run()
    assert out.get("namespaces_skipped_quiet", 0) == 0
    assert world.planned[-1] == [D]
    read_at = world.now - timedelta(seconds=5)
    assert _seen().lapse == LapseCursor(read_at) and _seen().next_lapse is None


async def test_sweep_resumes_from_the_cursor_after_a_restart(world: World) -> None:
    world.probes = {ORG: {"a": 1, NS: 1}}
    targets = sorted((ORG, n) for n in world.probes[ORG])
    b = _epoch(NOW) - 3600
    h = f"{12345:016x}"
    world.cursor = json.dumps({"s": {"n": [1, dlp._tag(targets[1]), h], "b": b}})
    world.slices = [([D], None)]
    await dlp.run()
    sweep = [c[1] for c in world.calls if c[0] == "linked_slice"]
    assert sweep[0] == (targets[1][1], int(h, 16), dlp.SWEEP_KEYS)
    s = _cursor(world)["s"]
    assert s["b"] == b and s["n"] is None and s["d"] >= b


async def test_sweep_reads_the_reverse_table_in_key_order(world: World) -> None:
    keys = [_key(i) for i in range(3)]
    world.cursor = json.dumps({"s": {"n": [0, dlp._tag((ORG, NS)), ""], "b": 1}})
    world.slices = [(keys, 99)]
    world.busy = {keys[1]}
    await dlp.run()
    assert [c[1] for c in world.calls if c[0] == "linked_slice"] == [(NS, 0, dlp.SWEEP_KEYS)]
    assert _cursor(world)["s"]["n"][2] == f"{99:016x}"
    assert keys[1] in _seen().retry
    _later(world)
    world.slices = [([keys[2]], None)]
    await dlp.run()
    assert [c[1] for c in world.calls if c[0] == "linked_slice"] == [(NS, 99, dlp.SWEEP_KEYS)]
    assert _cursor(world)["s"]["n"] is None


async def test_sweep_starts_once_a_day(world: World) -> None:
    b = _epoch(NOW) - 3600
    world.cursor = json.dumps({"s": {"n": None, "b": b, "d": b + 60}})
    await dlp.run()
    assert "linked_slice" not in world.names()


# --- _plan_keys and the settle, over faked mark and link stores ----------------------


@dataclass
class Docs:
    """The mark and link stores of a few documents, faked; what the waves wrote."""

    edges: list[dict] = field(default_factory=list)
    open_rows: list[dict] = field(default_factory=list)  # live and tombstoned decision rows
    episodes: list[dict] = field(default_factory=list)
    states: dict[str, KeyState] = field(default_factory=dict)  # address -> state
    busy: set[tuple[str, str]] = field(default_factory=set)
    waves: list[WavePlan] = field(default_factory=list)
    claimed: list[list[tuple[str, str]]] = field(default_factory=list)
    reads: Counter[str] = field(default_factory=Counter)
    needles: list[list[str]] = field(default_factory=list)  # each episodes read's
    focused: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def docs(monkeypatch: pytest.MonkeyPatch) -> Docs:
    s = Docs()

    def mine(rows: list[dict], wanted: Sequence[tuple[str, str]]) -> list[dict]:
        keys = set(wanted)
        return [r for r in rows if (r["namespace"], r["source_uri"]) in keys]

    async def of_documents(org: str, wanted: Any, *, kinds: Any = (), **kw: Any) -> list:
        s.reads["of_documents"] += 1
        return [e for e in mine(s.edges, wanted) if e["tombstoned_at"] is None]

    async def open_of_documents(org: str, wanted: Any) -> dict:
        s.reads["open_of_documents"] += 1
        out: dict = {}
        for r in mine(s.open_rows, wanted):
            if r["tombstoned_at"] is None:
                out.setdefault((r["namespace"], r["source_uri"]), []).append(
                    document_marks.mark_of(r)
                )
        return out

    async def open_rows_of_documents(org: str, wanted: Any) -> list:
        s.reads["open_rows_of_documents"] += 1
        return [r for r in mine(s.open_rows, wanted) if r["tombstoned_at"] is None]

    async def decision_episodes(org: str, wanted: Any, *, needles: Any = ()) -> dict:
        s.reads["decision_episodes"] += 1
        s.needles.append(list(needles))
        out: dict = {}
        for r in mine(s.episodes, wanted):
            if not needles or any(n in r["parts"] for n in needles):
                out.setdefault((r["namespace"], r["source_uri"]), []).append(r)
        return out

    async def decision_open_rows(org: str, wanted: Any) -> list:
        s.reads["decision_open_rows"] += 1
        return mine(s.open_rows, wanted)

    async def history_reads(*a: Any, **kw: Any) -> Any:
        raise AssertionError("the settle reads no history")

    async def document_heads(org: str, wanted: Any, **kw: Any) -> dict:
        return {d: object() for d in wanted}

    async def key_states(org: str, ns: str, keys: Any, *, now: Any = None) -> dict:
        s.reads["key_states"] += 1
        found = {k: s.states.get(f"{ns}/{k}") for k in keys}
        return {k: v for k, v in found.items() if v is not None}

    async def naming(org: str, targets: Any, *, kind: str, limit: int | None, **kw: Any) -> list:
        assert kind == "rests_on" and limit is None  # every edge of a planned key
        named = set(targets)
        return [
            e
            for e in s.edges
            if (e["target_namespace"], e["target_uri"]) in named and e["tombstoned_at"] is None
        ]

    async def for_each_claimed_wave(
        org: str, wanted: Any, plan: Callable[[list], Awaitable[WavePlan]]
    ) -> list:
        wanted = sorted(set(wanted))
        s.claimed.append(wanted)
        held = [d for d in wanted if d not in s.busy]
        if held:
            s.waves.append(await plan(held))
        return [d for d in wanted if d in s.busy]

    async def focus(org: str, **kw: Any) -> None:
        s.focused.append(kw)

    monkeypatch.setattr(document_links, "of_documents", of_documents)
    monkeypatch.setattr(document_links, "naming", naming)
    monkeypatch.setattr(document_marks, "open_of_documents", open_of_documents)
    monkeypatch.setattr(document_marks, "open_rows_of_documents", open_rows_of_documents)
    monkeypatch.setattr(document_marks, "decision_episodes", decision_episodes)
    monkeypatch.setattr(document_marks, "decision_open_rows", decision_open_rows)
    monkeypatch.setattr(document_marks, "history_reads", history_reads)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    monkeypatch.setattr(dlp, "for_each_claimed_wave", for_each_claimed_wave)
    monkeypatch.setattr(anchor_reconcile, "focus", focus)
    return s


def _opened_mark(page: tuple[str, str], *addresses: str, at: datetime = NOW) -> marks.Mark:
    """A decision mark of `page` with an open revised part per address."""
    changes = [
        marks.PartChange(
            key=a,
            kind="decision",
            channel="frontmatter",
            declared="",
            state="revised",
            change_kind="revised",
            commit="",
            author="",
            place=None,
            was=None,
            revision_used=2,
            revision_now=3,
        )
        for a in addresses
    ]
    m = marks.raise_parts(
        None,
        changes,
        namespace=page[0],
        source_uri=page[1],
        cause="decision",
        section_key="",
        section_path=(),
        section_sha256="",
        at=at,
        mark_id=f"00000000-0000-0000-0000-{abs(hash(page)) % 10**12:012d}",
    )
    assert m is not None
    return m


def _rows_of(mark: marks.Mark, *, version: int = 500) -> tuple[dict, dict]:
    w = document_marks.DocRow(
        ORG, document_marks.DocIdentity("a1", "-", "-"), "agent:a1", {}, version
    )
    return dict(document_marks.open_row(mark, w)), dict(document_marks.mark_row(mark, w))


def _gone(key: str) -> KeyState:
    return _state(key, exists=False, live=False, claims="", outcome="")


def _names(rows: Sequence[dict], needle: str) -> bool:
    return any(needle in str(r["parts"]) for r in rows)


async def test_settle_scrubs_gone_addresses_from_every_episode(docs: Docs) -> None:
    addr_d, addr_e, addr_f = f"{NS}/{D}", f"{NS}/{E}", f"{NS}/{F}"
    docs.edges = [_edge(D), _edge(F, target_revision_now=3, state="revised")]
    mark = _opened_mark(PAGE, addr_d, addr_e, addr_f)
    open_row, _ = _rows_of(mark)
    old = _opened_mark(PAGE, addr_d, at=NOW - timedelta(days=9))
    shut = marks.close_parts(
        old, [addr_d], marks.Close("confirmed", "agent:a1", "agent", "mcp", NOW - timedelta(days=8))
    )
    assert shut is not None
    shut = type(shut)(**{**shut.__dict__, "mark_id": "11111111-0000-0000-0000-000000000001"})
    _, episode1 = _rows_of(shut, version=100)
    other = type(shut)(**{**shut.__dict__, "mark_id": "11111111-0000-0000-0000-000000000002"})
    _, episode2 = _rows_of(other, version=101)
    docs.open_rows = [open_row]
    docs.episodes = [episode1, episode2]
    docs.states = {
        addr_d: _gone(D),
        addr_e: _gone(E),
        addr_f: _state(F, lagging=True),
    }
    closed = await dlp.settle_documents(ORG, [PAGE])
    assert closed == 2
    (wave,) = docs.waves
    finals = [t.after for t in wave.marks.transitions]
    closes = {
        p["how"] for t in wave.marks.transitions for p in marks.closed_parts(t.before, t.after)
    }
    assert closes == {"decision_gone"}
    last = finals[-1]
    assert [p["key"] for p in last.parts] == ["erased:0", "erased:1", addr_f]
    assert last.parts[2]["closed_at"] is None
    (end,) = wave.links
    assert end["tombstoned_at"] is not None and end["target_uri"] == D
    assert len(wave.episodes) == 2 and not _names(wave.episodes, addr_d)
    # every episode before the claim; under it, every one naming a gone address
    assert docs.needles == [[], sorted(json.dumps(a) for a in (addr_d, addr_e))]


async def test_settle_scrubs_a_page_whose_address_is_in_an_episode_alone(docs: Docs) -> None:
    addr = f"{NS}/{D}"
    old = _opened_mark(PAGE, addr, at=NOW - timedelta(days=3))
    shut = marks.close_parts(
        old,
        [addr],
        marks.Close("decision_dropped", "agent:a1", "agent", "mcp", NOW - timedelta(days=2)),
    )
    assert shut is not None and not shut.open
    tombstoned, episode = _rows_of(shut, version=100)
    assert tombstoned["tombstoned_at"] is not None
    docs.open_rows = [tombstoned]
    docs.episodes = [episode]
    docs.states = {addr: _gone(D)}
    await dlp.settle_documents(ORG, [PAGE])
    assert docs.claimed == [[PAGE]]
    (wave,) = docs.waves
    (ep,) = wave.episodes
    assert "erased:0" in ep["parts"] and addr not in ep["parts"]
    (row,) = wave.open_rows
    assert row["tombstoned_at"] == tombstoned["tombstoned_at"] and addr not in row["parts"]


async def test_a_focus_of_documents_without_decision_marks_claims_nothing(docs: Docs) -> None:
    pages = [("team-arch", f"p{i}.md") for i in range(50)]
    assert await dlp.settle_documents(ORG, pages) == 0
    assert docs.reads == Counter(
        {"open_of_documents": 1, "of_documents": 1, "decision_episodes": 1}
    )
    assert docs.claimed == []


async def test_settle_claims_only_documents_owed_a_write(docs: Docs) -> None:
    p1, p2, p3, p4 = (("team-arch", f"p{i}.md") for i in range(1, 5))
    a, b, c, e = (f"{NS}/{_key(i)}" for i in range(1, 5))
    open1, _ = _rows_of(_opened_mark(p1, a))  # an open part with no live edge
    docs.open_rows = [open1]
    docs.edges = [_edge(_key(2), page=p2), _edge(_key(3), page=p3)]
    old = marks.close_parts(
        _opened_mark(p4, e),
        [e],
        marks.Close("confirmed", "agent:a1", "agent", "mcp", NOW - timedelta(days=1)),
    )
    assert old is not None
    _, episode4 = _rows_of(old)
    docs.episodes = [episode4]
    docs.states = {a: _state(_key(1)), b: _state(_key(2)), c: _gone(_key(3)), e: _state(_key(4))}
    await dlp.settle_documents(ORG, [p1, p2, p3, p4])
    assert docs.claimed == [[p1, p3]]
    assert docs.reads["decision_open_rows"] == 1


async def test_a_busy_document_is_queued_again_and_settled_next_pass(docs: Docs) -> None:
    addr = f"{NS}/{D}"
    open_row, _ = _rows_of(_opened_mark(PAGE, addr))
    docs.open_rows = [open_row]
    docs.states = {addr: _gone(D)}
    docs.busy = {PAGE}
    assert await dlp.settle_documents(ORG, [PAGE]) == 0
    assert docs.focused == [{"documents": [PAGE], "live_only": True, "settle": True}]
    docs.busy = set()
    assert await dlp.settle_documents(ORG, [PAGE]) == 1


async def test_unchanged_documents_are_not_claimed(docs: Docs) -> None:
    docs.edges = [_edge(D)]
    counts: Counter[str] = Counter()
    busy = await dlp._plan_keys(ORG, NS, [D], {D: _state(D, ordinal=7)}, NOW, counts)
    assert busy == set() and docs.claimed == [[]] and counts["links_checked"] == 1


async def test_a_changed_key_marks_its_documents(docs: Docs) -> None:
    docs.edges = [_edge(D)]
    counts: Counter[str] = Counter()
    revised = _state(D, claims="d" * 32, ordinal=3)
    await dlp._plan_keys(ORG, NS, [D], {D: revised}, NOW, counts)
    (wave,) = docs.waves
    (t,) = wave.marks.transitions
    assert t.before is None and t.after.parts[0]["key"] == f"{NS}/{D}"
    assert counts["marks_opened"] == 1 and wave.links[0]["state"] == "revised"
    assert wave.links[0]["target_revision"] == 2 and wave.links[0]["actor"] == marks.WORKER_ACTOR


async def test_a_purged_decision_settles_its_resting_pages(docs: Docs) -> None:
    """Fails when the pass, finding a decision that holds no row (a purge whose focus
    failed or was never queued), leaves the edge live, the part open or the address in
    the page's mark rows: the edge ends, the part closes `decision_gone`, a second version
    scrubs the address, and a closed episode naming it is rewritten."""
    addr = f"{NS}/{D}"
    docs.edges = [_edge(D)]
    open_row, _ = _rows_of(_opened_mark(PAGE, addr))
    old = marks.close_parts(
        _opened_mark(PAGE, addr, at=NOW - timedelta(days=9)),
        [addr],
        marks.Close("confirmed", "agent:a1", "agent", "mcp", NOW - timedelta(days=8)),
    )
    assert old is not None
    old = type(old)(**{**old.__dict__, "mark_id": "11111111-0000-0000-0000-000000000001"})
    _, episode = _rows_of(old, version=100)
    docs.open_rows = [open_row]
    docs.episodes = [episode]
    counts: Counter[str] = Counter()
    assert await dlp._plan_keys(ORG, NS, [D], {D: _gone(D)}, NOW, counts) == set()
    assert docs.claimed == [[PAGE]]
    (wave,) = docs.waves
    (end,) = wave.links
    assert end["target_uri"] == D and end["tombstoned_at"] == NOW
    close, scrub = wave.marks.transitions
    shut = marks.closed_parts(close.before, close.after)
    assert [(p["key"], p["how"]) for p in shut] == [(addr, "decision_gone")]
    assert scrub.before is close.after
    assert [p["key"] for p in scrub.after.parts] == ["erased:0"]
    (ep,) = wave.episodes
    assert ep["mark_id"] == old.mark_id and "erased:0" in ep["parts"]
    assert not _names(wave.episodes, f"{NS}/decision:")
    assert wave.open_rows == []  # the transitions write the open row
    assert counts["parts_closed"] == 1
