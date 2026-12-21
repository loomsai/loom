"""The rewrite a confirmed attribution opt-out starts, and the source governance worker's
leg that runs it again: every free meeting map of the namespace and of its mirrors that
names a listed person is stored again with their turns read as `Participant` and every
word kept, and the versions below every head that no longer names them are purged under
the opt-out's cause, whether the run, a meeting write that read the list, or a publication
since took the person out of the head; a held map is left, a second run finds nothing, and
an unreadable list or hold list rewrites nothing and leaves the run for the next pass."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import attribution_optout as a
from server.knowledge.app.speaker_documents import LoadedDoc, Rewritten
from server.knowledge.domain import speaker_text
from server.knowledge.domain.attribution_optout import OptOut, entry_of
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.store.attribution_optout import LegState, Listed
from server.knowledge.store.document_purge import PurgeResult
from tests.unit.speaker_world import ANA, BEN, DEMO, ORG, SHIP, meeting

NS = "eng"
MIRROR = "acl-" + "1" * 24
AT = datetime(2026, 11, 3, tzinfo=UTC)
LISTED = OptOut(ORG, (entry_of(ORG, "Ana Ruiz <ana@acme.com>", actor="", at=AT),))


def _names_ana(d: LoadedDoc, *, name_only: bool) -> bool:
    return any(
        p.email == ANA.email if not name_only else p.name == ANA.name
        for p in d.turn_map.participants
    )


@dataclass
class World:
    """Every stored version by namespace and address, oldest first, what ClickHouse holds
    of each address's versions (all of them unless a delivery is owed), the holds, and
    every rewrite and purge."""

    versions: dict[str, dict[str, list[LoadedDoc]]] = field(default_factory=dict)
    published: dict[tuple[str, str], int] = field(default_factory=dict)  # versions held
    held: set[str] = field(default_factory=set)
    holds_unread: bool = False
    mirrors: list[str] = field(default_factory=lambda: [MIRROR])
    listed: OptOut | None = LISTED
    pending: bool = False
    stored: list[tuple[str, str, str, str]] = field(default_factory=list)  # ns, uri, cause, writer
    purged: list[tuple[str, dict[str, int], str]] = field(default_factory=list)

    def put(self, ns: str, d: LoadedDoc) -> None:
        self.versions.setdefault(ns, {}).setdefault(d.source_uri, []).append(d)

    def head(self, ns: str, uri: str) -> LoadedDoc:
        return self.versions[ns][uri][-1]

    def in_clickhouse(self, ns: str, uri: str) -> list[LoadedDoc]:
        kept = self.versions[ns][uri]
        return kept[: self.published.get((ns, uri), len(kept))]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def read(org: str, ns: str) -> OptOut:
        if w.listed is None:
            raise a.OptOutUnreadable("ValueError")
        return w.listed

    async def matching(org: str, ns: str, **kw: Any) -> list[tuple[str, int]]:
        assert kw["kind"] == "meeting" and not kw["deleted"]
        assert (kw["emails"], kw["names"]) == (LISTED.person().emails, LISTED.person().names)
        found = []
        for uri in sorted(w.versions.get(ns, {})):
            head = w.in_clickhouse(ns, uri)[-1]
            if uri > kw["after"] and _names_ana(head, name_only=kw["name_only"]):
                found.append((uri, head.row.revision))
        return found[: kw["limit"]]

    async def versions(org: str, ns: str, **kw: Any) -> list[tuple[str, int]]:
        found = []
        for uri in sorted(w.versions.get(ns, {})):
            *below, head = w.in_clickhouse(ns, uri)
            names = [_names_ana(d, name_only=False) or _names_ana(d, name_only=True) for d in below]
            if uri > kw["after"] and any(names) and not _names_ana(head, name_only=False):
                found.append((uri, head.row.revision))
        return found[: kw["limit"]]

    async def held(org: str, ns: str, uris: Any) -> dict[str, tuple[str, ...]]:
        if w.holds_unread:
            raise HoldsUnreadable("holds")
        return {u: ("hold-1",) for u in uris if u in w.held}

    async def load(org: str, ns: str, uris: Any) -> dict[str, LoadedDoc]:
        return {u: w.head(ns, u) for u in uris}

    async def store(org: str, ns: str, d: LoadedDoc, r: Any, **kw: Any) -> Rewritten:
        assert kw["review_route"] == a.REVIEW_ROUTE
        revision = d.row.revision + 1
        if w.pending:
            w.published[(ns, d.source_uri)] = len(w.versions[ns][d.source_uri])
        w.put(ns, meeting(d.source_uri, _turns(r), r.turn_map.participants, revision=revision))
        w.stored.append((ns, d.source_uri, kw["cause"], kw["writer"]))
        return Rewritten(True, False, revision, r.turns_removed, 0, False, pending=w.pending)

    async def purge(org: str, ns: str, below: Any, **kw: Any) -> PurgeResult:
        w.purged.append((ns, dict(below), kw["cause"]))
        for uri, revision in below.items():
            w.versions[ns][uri] = [d for d in w.versions[ns][uri] if d.row.revision >= revision]
            w.published.pop((ns, uri), None)
        return PurgeResult(done=list(below), left=[], statements=1)

    async def mirrors(org: str, namespaces: Any, *, live_only: bool) -> list[str]:
        return list(w.mirrors)

    monkeypatch.setattr(a, "read", read)
    monkeypatch.setattr(a.speaker_matches, "matching_by_hash", matching)
    monkeypatch.setattr(a.speaker_matches, "versions_naming", versions)
    monkeypatch.setattr(a.legal_holds, "held_documents", held)
    monkeypatch.setattr(a.speaker_documents, "load_current", load)
    monkeypatch.setattr(a.speaker_documents, "store_rewrite", store)
    monkeypatch.setattr(a.speaker_documents, "purge_older_versions", purge)
    monkeypatch.setattr(a, "mirrors_of", mirrors)
    return w


def _turns(r: speaker_text.Rewrite) -> list[tuple[str, str]]:
    return [
        tuple(r.text[t.char_start : t.char_end].split(": ", 1))  # type: ignore[misc]
        for t in r.turn_map.turns
    ]


def _planning(uri: str, ns: str = NS, revision: int = 2) -> LoadedDoc:
    return meeting(
        uri, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], (ANA, BEN), ns=ns, revision=revision
    )


def _relabelled(uri: str, revision: int = 3) -> LoadedDoc:
    return meeting(uri, [("Participant", SHIP), ("Ben Ode", DEMO)], (BEN,), revision=revision)


async def _run(stop_in: float = 60.0) -> a.Tally:
    return await a.rewrite_namespace(
        ORG, NS, stop_at=time.monotonic() + stop_in, actor="human:admin@acme.com"
    )


async def test_every_free_map_of_the_namespace_and_its_mirror_is_rewritten(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.put(NS, _planning("rec://2"))
    world.put(MIRROR, _planning("rec://1", ns=MIRROR))
    world.held = {"rec://2"}

    tally = await _run()

    assert (tally.rewritten, tally.purged, tally.held) == (2, 2, 1) and tally.settled()
    assert world.stored == [
        (NS, "rec://1", a.CAUSE, a.ACTOR),
        (MIRROR, "rec://1", a.CAUSE, a.ACTOR),
    ]
    assert world.purged == [(NS, {"rec://1": 3}, a.CAUSE), (MIRROR, {"rec://1": 3}, a.CAUSE)]
    [rewritten] = world.versions[NS]["rec://1"]
    assert rewritten.text == f"Participant: {SHIP}\n\nBen Ode: {DEMO}"
    assert rewritten.turn_map.participants == (BEN,)
    assert world.head(NS, "rec://2").text.startswith("Ana Ruiz: ")


async def test_a_second_run_finds_nothing_to_rewrite_or_purge(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.mirrors = []
    await _run()
    world.stored.clear()
    world.purged.clear()

    tally = await _run()

    assert (tally.rewritten, tally.purged) == (0, 0) and world.stored == world.purged == []


async def test_a_rewrite_still_owed_to_clickhouse_is_purged_once_published(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.mirrors, world.pending = [], True

    first = await _run()

    assert first.rewritten == 1 and first.owed and not first.settled()
    assert world.purged == []
    # Still owed at the next run: ClickHouse's head names her, the head loaded does not.
    world.stored.clear()
    second = await _run()
    assert second.owed and world.stored == world.purged == []

    world.published.clear()  # delivered
    third = await _run()

    assert third.settled() and world.stored == []
    assert world.purged == [(NS, {"rec://1": 3}, a.CAUSE)]


async def test_versions_below_a_head_a_meeting_write_relabelled_are_purged(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.put(NS, _relabelled("rec://1"))  # a sync write that read the list
    world.mirrors = []

    tally = await _run()

    assert (tally.rewritten, tally.purged) == (0, 1) and world.stored == []
    assert world.purged == [(NS, {"rec://1": 3}, a.CAUSE)]


async def test_versions_below_a_held_head_stay(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.put(NS, _relabelled("rec://1"))
    world.mirrors, world.held = [], {"rec://1"}

    tally = await _run()

    assert tally.held == 1 and world.purged == []


async def test_an_unreadable_list_rewrites_nothing(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.listed = None

    tally = await _run()

    assert tally.unread and world.stored == [] and world.purged == []


async def test_unreadable_holds_rewrite_and_purge_nothing_and_leave_the_run_unread(
    world: World,
) -> None:
    world.put(NS, _planning("rec://1"))
    world.put(NS, _planning("rec://2"))
    world.put(NS, _relabelled("rec://2"))
    world.holds_unread = True

    tally = await _run()

    assert tally.unread and not tally.settled() and tally.held == 0
    assert world.stored == [] and world.purged == []


async def test_a_run_past_its_deadline_leaves_the_maps_for_the_next(world: World) -> None:
    world.put(NS, _planning("rec://1"))

    tally = await _run(stop_in=-1.0)

    assert tally.behind and world.stored == []


async def test_the_maps_are_read_a_page_at_a_time(world: World) -> None:
    world.mirrors = []
    for i in range(a.REWRITE_PAGE + 3):
        world.put(NS, _planning(f"rec://{i:03d}"))

    tally = await _run()

    assert tally.rewritten == tally.purged == a.REWRITE_PAGE + 3
    assert [len(below) for _ns, below, _c in world.purged] == [a.REWRITE_PAGE, 3]


@dataclass
class Leg:
    listed: list[Listed] = field(default_factory=list)
    states: dict[tuple[str, str], LegState] = field(default_factory=dict)
    ran: list[str] = field(default_factory=list)
    written: list[tuple[str, str]] = field(default_factory=list)
    tallies: dict[str, a.Tally] = field(default_factory=dict)
    failing: set[str] = field(default_factory=set)
    noted: list[str] = field(default_factory=list)


@pytest.fixture
def leg(monkeypatch: pytest.MonkeyPatch) -> Leg:
    g = Leg()

    async def listed(*, after: tuple[str, str]) -> list[Listed]:
        return [n for n in g.listed if (n.org, n.namespace) > after][: a.store.LISTS_PAGE]

    async def states(keys: Any, **_: Any) -> dict[tuple[str, str], LegState]:
        return {k: g.states[k] for k in keys if k in g.states}

    async def rewrite(org: str, ns: str, *, stop_at: float, actor: str) -> a.Tally:
        assert actor == a.ACTOR
        g.ran.append(ns)
        if ns in g.failing:
            raise RuntimeError("the purge's journal write failed")
        return g.tallies.get(ns, a.Tally(rewritten=1))

    def note_failure(exc: BaseException, what: str = "") -> None:
        g.noted.append(what)

    async def write_leg_state(org: str, ns: str, *, digest: str, ran_at: datetime) -> None:
        g.written.append((ns, digest))

    monkeypatch.setattr(a.store, "namespaces_with_lists", listed)
    monkeypatch.setattr(a.store, "read_leg_states", states)
    monkeypatch.setattr(a.store, "write_leg_state", write_leg_state)
    monkeypatch.setattr(a, "rewrite_namespace", rewrite)
    monkeypatch.setattr(a, "utc_now", lambda: AT)
    monkeypatch.setattr(a.pass_context, "note_failure", note_failure)
    return g


async def test_the_leg_runs_a_changed_or_stale_list_and_skips_a_fresh_one(leg: Leg) -> None:
    day = timedelta(seconds=a.RERUN_SECONDS)
    leg.listed = [
        Listed(ORG, "changed", "d2"),
        Listed(ORG, "fresh", "d1"),
        Listed(ORG, "new", "d1"),
        Listed(ORG, "stale", "d1"),
    ]
    leg.states = {
        (ORG, "changed"): LegState("d1", AT),
        (ORG, "fresh"): LegState("d1", AT - day / 2),
        (ORG, "stale"): LegState("d1", AT - day),
    }
    leg.tallies["new"] = a.Tally(unread=True)
    leg.tallies["stale"] = a.Tally(owed=True)

    tally = await a.optout_leg(stop_at=time.monotonic() + 60)

    assert leg.ran == ["changed", "new", "stale"]
    # An unread list or hold list, and a purge owed, run again at the next pass.
    assert leg.written == [("changed", "d2")]
    assert tally.counts() == {"optout_namespaces": 3, "optout_rewritten": 1}
    assert not tally.behind


async def test_a_namespace_left_with_maps_marks_the_pass_behind(leg: Leg) -> None:
    leg.listed = [Listed(ORG, "big", "d1"), Listed(ORG, "next", "d1")]
    leg.tallies["big"] = a.Tally(rewritten=5, behind=True)

    tally = await a.optout_leg(stop_at=time.monotonic() + 60)

    assert tally.behind and leg.ran == ["big"] and leg.written == []


async def test_a_failed_namespace_is_noted_and_the_next_still_runs(leg: Leg) -> None:
    leg.listed = [Listed(ORG, "broken", "d1"), Listed(ORG, "next", "d1")]
    leg.failing = {"broken"}

    tally = await a.optout_leg(stop_at=time.monotonic() + 60)

    assert leg.ran == ["broken", "next"] and leg.noted == ["attribution opt-out"]
    assert leg.written == [("next", "d1")] and not tally.behind


async def test_every_listed_namespace_is_reached_a_page_at_a_time(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(a.store, "LISTS_PAGE", 2)
    leg.listed = [Listed(ORG, f"ns-{i}", "d1") for i in range(5)]

    await a.optout_leg(stop_at=time.monotonic() + 60)

    assert leg.ran == [f"ns-{i}" for i in range(5)]
