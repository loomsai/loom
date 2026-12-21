"""The catalogue leg's refresh phase (`catalog_leg.refresh_phase`): which sources it
refreshes, in which order, under which bounds, and that it runs before any retag; and
the refresh at the end of a mirrored source's sync turn (`catalog_leg.in_turn`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.app.index import pass_budget
from server.core import leases, org_registry
from server.core.ch import current_query_tag
from server.core.errors import OverloadedError
from server.knowledge.app import catalog_leg, catalog_stats, catalog_tags
from server.knowledge.app.catalog_tags import Owner, RetagResult
from server.knowledge.domain.card_tags import Wanted
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as source_store
from tests.unit.clock_fake import ManualClock

ORG, NS = "acme", "support"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
MIRROR = "acl-" + "e" * 24


def _source(name: str, **over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": name,
        "kind": "gdrive",
        "source_id": f"id-{name}",
    }
    return KnowledgeSource(**(fields | over))


def _owner(name: str, **over: Any) -> Owner:
    owner = catalog_tags.source_owner(_source(name, **over))
    assert owner is not None
    return owner


def _counted_at(at: datetime, mark: str = "1:1") -> str:
    """A clocks row's body whose copies were last counted at `at` under `mark`."""
    return json.dumps({"counts": {"read_at": at.isoformat(), "mark": mark, "at": at.isoformat()}})


class _Phase:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = ManualClock(t=1000.0)
        self.fleet: bool | None = True  # None: the heartbeats could not be read
        self.newest: dict[tuple[str, str], datetime] = {}
        self.bodies: dict[tuple[str, str], str] = {}  # clocks bodies other than '{}'
        self.marks: dict[str, str] = {}  # ownership tag: its copies' mark
        self.events: list[str] = []
        self.tags: list[str] = []
        self.counted: dict[str, Any] = {}  # source: the count its visit was handed
        self.read_counts: list[bool] = []  # whether each refresh may count its own copies
        self.failures: list[tuple[str, str]] = []
        self.failing: set[str] = set()
        self.count_failing: set[str] = set()  # copy namespaces whose count read fails
        self.count_slow: dict[str, float] = {}  # seconds a copy namespace's count read takes
        self.busy: set[str] = set()
        self.slow: dict[str, float] = {}  # seconds a source's refresh takes
        self.clock_reads: list[list[str]] = []  # the orgs each clocks read names
        self.count_reads: list[tuple[str, list[str]]] = []
        self.count_log: list[str] = []  # each count read's start and end, in order

        async def fleet_state(client: Any, migration: int) -> bool | None:
            assert migration == catalog_store.STATS_MIGRATION
            return self.fleet

        async def newest_clocks(orgs: Any) -> dict[tuple[str, str, str], Any]:
            self.clock_reads.append(list(orgs))
            return {
                (ORG, *k): (at, self.bodies.get(k, "{}"))
                for k, at in self.newest.items()
                if ORG in orgs
            }

        async def copies_marks(org: str, namespace: str, tags: Any) -> dict[str, str]:
            return {t: self.marks.get(t, "1:1") for t in tags}

        async def count_rows(org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
            self.count_reads.append((namespace, sorted(kw["tags"])))
            self.tags.append(current_query_tag())
            self.count_log.append(f"start:{namespace}")
            await asyncio.sleep(0)  # a read waits on the database: other visits run
            self.count_log.append(f"end:{namespace}")
            self.clock.advance(self.count_slow.get(namespace, 0.0))
            if namespace in self.count_failing:
                raise OverloadedError("the count read failed")
            return []

        async def refresh(
            src: KnowledgeSource, *, counted: Any = None, read_counts: bool = True
        ) -> Any:
            self.events.append(f"refresh:{src.name}")
            self.read_counts.append(read_counts)
            self.tags.append(current_query_tag())
            self.counted[src.name] = counted
            self.clock.advance(self.slow.get(src.name, 0.0))
            if src.name in self.failing:
                raise OverloadedError("the stats write failed")
            return 1

        @contextlib.asynccontextmanager
        async def cluster_lease(name: str, *, ttl_s: float) -> AsyncIterator[None]:
            if name in self.busy:
                raise leases.LeaseBusy(name)
            yield

        async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource:
            return _source(name, namespace=namespace)

        def note_failure(e: BaseException, what: str) -> None:
            self.failures.append((what, type(e).__name__))

        monkeypatch.setattr(catalog_stats.machines, "fleet_state", fleet_state)
        monkeypatch.setattr(catalog_stats.ch, "get_client", lambda: object())
        monkeypatch.setattr(catalog_stats, "refresh", refresh)
        monkeypatch.setattr(catalog_store, "newest_clocks", newest_clocks)
        monkeypatch.setattr(catalog_store, "copies_marks", copies_marks)
        monkeypatch.setattr(catalog_store, "count_rows", count_rows)
        monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
        monkeypatch.setattr(source_store, "get_source", get_source)
        monkeypatch.setattr(catalog_leg, "utc_now", lambda: NOW)
        monkeypatch.setattr(catalog_leg.time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(pass_budget.time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(catalog_leg.pass_context, "note_failure", note_failure)

    def run(self, owners: list[Owner], *, seconds: float = 60.0) -> catalog_leg.Tally:
        tally = catalog_leg.Tally()
        asyncio.run(catalog_leg.refresh_phase(owners, stop_at=self.clock.t + seconds, tally=tally))
        return tally


@pytest.fixture
def phase(monkeypatch: pytest.MonkeyPatch) -> _Phase:
    return _Phase(monkeypatch)


def test_missing_rows_go_first_then_the_oldest_and_a_fresh_one_is_left(phase: _Phase) -> None:
    phase.newest = {
        (NS, "id-old"): NOW - timedelta(hours=3),
        (NS, "id-older"): NOW - timedelta(hours=5),
        (NS, "id-fresh"): NOW - timedelta(seconds=catalog_stats.REFRESH_AFTER_S - 1),
    }
    owners = [_owner(n) for n in ("old", "fresh", "missing", "older")]
    tally = phase.run(owners)
    assert phase.events == ["refresh:missing", "refresh:older", "refresh:old"]
    assert tally.refreshed == 3 and not tally.behind
    assert set(phase.tags) == {catalog_stats.ROUTE}
    assert phase.clock_reads == [[ORG]]


def test_one_clocks_read_serves_the_owners_of_every_org(phase: _Phase) -> None:
    """The newest clocks rows of every org the pass serves come from one statement, read
    before the refresh window is spent, however many orgs there are."""
    phase.newest = {(NS, "id-fresh"): NOW}
    owners = [_owner("fresh"), _owner("other", org="globex"), _owner("third", org="initech")]
    tally = phase.run(owners)
    assert phase.clock_reads == [[ORG, "globex", "initech"]]
    assert phase.events == ["refresh:other", "refresh:third"] and tally.refreshed == 2


def test_one_count_read_per_copy_namespace_serves_every_due_visit(phase: _Phase) -> None:
    """The first visit of a copy namespace counts the copies of every due source there in
    one read, and each visit is handed its source's count; a source counted under its
    copies' current mark is not counted again and its visit keeps the count that stands."""
    phase.newest = {(NS, "id-kept"): NOW - timedelta(hours=1)}
    phase.bodies = {(NS, "id-kept"): _counted_at(NOW - timedelta(hours=1))}
    owners = [_owner(n) for n in ("a", "b", "kept")]
    tally = phase.run(owners)
    assert phase.count_reads == [(NS, ["source:a", "source:b"])]
    assert phase.events[0] == "refresh:a" and tally.refreshed == 3
    assert phase.counted["a"] is not None and phase.counted["a"].groups == []
    assert phase.counted["b"] is not None and phase.counted["kept"] is None
    assert set(phase.tags) == {catalog_stats.ROUTE}
    assert phase.read_counts == [False] * 3  # every visit is handed its count, none reads

    # Another source's copies moved: the kept count still stands.
    phase.count_reads.clear()
    phase.marks["source:a"] = "2:2"
    phase.run(owners)
    assert phase.count_reads == [(NS, ["source:a", "source:b"])]

    # Its own copies moved since: counted again with the others.
    phase.count_reads.clear()
    phase.marks["source:kept"] = "2:2"
    phase.run(owners)
    assert phase.count_reads == [(NS, ["source:a", "source:b", "source:kept"])]


def test_the_visits_running_at_once_start_in_different_namespaces(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The due sources are taken one copy namespace at a time in turn, so two visits at
    once run two namespaces' count reads side by side rather than one waiting on the
    other's."""
    owners = [_owner("a1"), _owner("a2"), _owner("b1", namespace="billing")]
    monkeypatch.setattr(catalog_leg, "CATALOG_CONCURRENCY", 1)
    phase.run(owners)
    assert phase.events == ["refresh:a1", "refresh:b1", "refresh:a2"]

    monkeypatch.setattr(catalog_leg, "CATALOG_CONCURRENCY", 2)
    phase.count_log.clear()
    phase.run(owners)
    assert phase.count_log == ["start:support", "start:billing", "end:support", "end:billing"]


def test_a_failed_count_read_is_noted_and_its_sources_keep_their_counts(phase: _Phase) -> None:
    phase.count_failing = {NS}
    tally = phase.run([_owner("a"), _owner("b")])
    assert phase.failures == [("catalog count", "OverloadedError")]
    assert phase.counted == {"a": None, "b": None} and tally.refreshed == 2


def test_no_refresh_starts_past_its_stop_and_the_tally_is_behind(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_leg, "CATALOG_CONCURRENCY", 1)
    phase.slow = {"a": 61.0}
    tally = phase.run([_owner("a"), _owner("b")], seconds=60.0)
    assert phase.events == ["refresh:a"]
    assert tally.refreshed == 1 and tally.behind


def test_a_visit_writes_its_clocks_row_however_long_its_count_read_takes(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy namespace's count read runs in its first visit, which then writes its clocks
    row even when the read outlasts the window; the next namespace's visit does not start,
    and the next pass takes it first."""
    monkeypatch.setattr(catalog_leg, "CATALOG_CONCURRENCY", 1)
    phase.count_slow = {NS: 61.0, "billing": 61.0}
    owners = [_owner("a"), _owner("b", namespace="billing")]
    tally = phase.run(owners, seconds=60.0)
    assert phase.count_reads == [(NS, ["source:a"])]
    assert phase.events == ["refresh:a"] and phase.counted["a"] is not None
    assert tally.refreshed == 1 and tally.behind

    phase.newest = {(NS, "id-a"): NOW}
    phase.events.clear()
    phase.run(owners, seconds=60.0)
    assert phase.events == ["refresh:b"]


def test_a_failing_refresh_is_noted_and_the_others_run(phase: _Phase) -> None:
    phase.failing = {"b"}
    phase.busy = {_owner("c").lease}
    tally = phase.run([_owner("a"), _owner("b"), _owner("c"), _owner("d")])
    assert sorted(phase.events) == ["refresh:a", "refresh:b", "refresh:d"]
    assert phase.failures == [("catalog refresh", "OverloadedError")]
    assert tally.refreshed == 2


def test_nothing_is_read_until_the_fleet_runs_the_migration(phase: _Phase) -> None:
    phase.fleet = False
    tally = phase.run([_owner("a")])
    assert phase.events == [] and phase.clock_reads == []
    assert tally.refreshed == 0 and not tally.behind


def _run_with_retags(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch, owners: list[Owner]
) -> catalog_leg.Tally:
    """`run_once` over `owners`, one at a time, the first retag running to the leg's stop."""

    async def found(reads: Any) -> list[Owner]:
        return owners

    async def work_refused() -> list[str] | None:
        return []

    async def read_owner_states(keys: Any) -> dict[Any, Any]:
        return {}

    async def wanted_of(items: Any) -> list[Wanted]:
        return [Wanted(admin=("team:a",)) for _ in items]

    async def retag(owner: Owner, w: Wanted, state: Any, budget: Any, **kw: Any) -> RetagResult:
        phase.events.append(f"retag:{owner.card_key}")
        phase.clock.t = budget.stop_after  # the first retag runs to the leg's stop
        return RetagResult(rewritten=1)

    monkeypatch.setattr(catalog_leg, "owners", found)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(catalog_store, "read_owner_states", read_owner_states)
    monkeypatch.setattr(catalog_tags, "wanted_of", wanted_of)
    monkeypatch.setattr(catalog_tags, "retag", retag)
    monkeypatch.setattr(catalog_leg, "CATALOG_CONCURRENCY", 1)
    monkeypatch.setattr(catalog_leg.metrics_gauges, "set_tags_pending", lambda n: None)
    monkeypatch.setattr(catalog_leg, "probe_lane", _no_probes)  # test_catalog_probe_lane.py
    return asyncio.run(
        catalog_leg.run_once(
            refresh_stop_at=phase.clock.t + 30, stop_at=phase.clock.t + 90, reads=object()
        )
    )


async def _no_probes(*_: Any, **__: Any) -> None:
    return None


def test_the_refresh_phase_runs_before_a_retag_that_takes_its_whole_budget(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    tally = _run_with_retags(phase, monkeypatch, [_owner("a"), _owner("b"), _owner("c")])
    assert phase.events[:3] == ["refresh:a", "refresh:b", "refresh:c"]
    assert phase.events[3:] == ["retag:a"]
    assert tally.refreshed == 3 and tally.counts()["cards_refreshed"] == 3


def test_a_failed_clocks_read_is_noted_and_the_retags_still_run(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any) -> Any:
        raise OverloadedError("the stats read failed")

    monkeypatch.setattr(catalog_store, "newest_clocks", fails)
    tally = phase.run([_owner("a")])
    assert phase.failures == [("catalog refresh", "OverloadedError")]
    assert tally.behind and tally.refreshed == 0 and phase.events == []
    tally = _run_with_retags(phase, monkeypatch, [_owner("a")])
    assert phase.events == ["retag:a"] and tally.owners == 1


def test_unread_heartbeats_are_noted_and_mark_the_pass_behind(phase: _Phase) -> None:
    """A fleet that cannot be read is no fleet behind: the refresh phase says it failed,
    so the clocks never go stale in silence."""
    phase.fleet = None
    tally = phase.run([_owner("a")])
    assert phase.failures == [("catalog refresh", "BackendUnavailableError")]
    assert tally.behind and phase.events == [] and phase.clock_reads == []


def test_a_mirrored_turn_refreshes_its_source_when_due(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fresh(owner: Owner) -> Any:
        return Wanted(), None

    monkeypatch.setattr(catalog_leg, "_fresh", fresh)
    monkeypatch.setattr(catalog_leg, "due", lambda w, state, now: False)
    src = _source("private", access=MIRRORED_ACCESS, mirror=MIRROR)
    asyncio.run(catalog_leg.in_turn(src, pass_end=phase.clock.t + 600))
    assert phase.events == ["refresh:private"]
    assert phase.read_counts == [True]  # a mirror's turn counts its own copies

    phase.failing = {"private"}
    asyncio.run(catalog_leg.in_turn(src, pass_end=phase.clock.t + 600))
    # A mirror's failure is its one code, never its text.
    assert phase.failures == [("catalog refresh", "RuntimeError")]

    phase.fleet = False
    phase.events.clear()
    asyncio.run(catalog_leg.in_turn(src, pass_end=phase.clock.t + 600))
    assert phase.events == []
