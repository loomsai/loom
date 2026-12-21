"""The catalogue leg's probe lane: which cards' examples it runs and in what order, the
budget that cuts it, the failures it notes, and the gauge of failing cards it publishes."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import Any

import pytest

from server.core.background import bounded_gather
from server.core.datetimes import utc_now
from server.core.errors import BackendUnavailableError
from server.knowledge.app import catalog_admin, catalog_leg, catalog_probe, catalog_stats
from server.knowledge.domain.catalog_card import CardExample, examples_json, parse_examples
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.observability import metrics_gauges

ORG, NS = "acme", "support"
EXAMPLES = examples_json([CardExample(query="open incidents")])


def _src(name: str, **over: Any) -> KnowledgeSource:
    fields = {"org": ORG, "namespace": NS, "name": name, "kind": "mcp", "source_id": f"id-{name}"}
    return KnowledgeSource(**(fields | over))


def _key(src: KnowledgeSource) -> tuple[str, str, str]:
    return src.org, src.namespace, src.source_id


class _Reads:
    def __init__(self, sources: list[KnowledgeSource], inactive: set[tuple[str, str]]) -> None:
        self.sources, self.inactive = sources, inactive

    async def active_sources(self) -> list[KnowledgeSource]:
        return self.sources

    async def inactive_namespaces(self, pairs: Any) -> set[tuple[str, str]]:
        return {p for p in pairs if p in self.inactive}


class _Lane:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sources: list[KnowledgeSource] = []
        self.inactive: set[tuple[str, str]] = set()
        self.examples: dict[tuple[str, str, str], str] = {}
        self.newest: dict[tuple[str, str, str], tuple[Any, str]] = {}
        self.failing_runs: set[str] = set()  # sources whose run flags the card
        self.raising: set[str] = set()
        self.hanging: set[str] = set()
        self.error: Exception = BackendUnavailableError("the search failed")
        self.fleet = True
        self.read_fails = False
        self.ran: list[str] = []
        self.gauge: list[int] = []
        self.failures: list[tuple[str, str]] = []

        async def run(src: KnowledgeSource) -> catalog_probe.Probe:
            self.ran.append(src.name)
            if src.name in self.hanging:
                await asyncio.sleep(10)
            if src.name in self.raising:
                raise self.error
            return catalog_probe.Probe("d", (), (), src.name in self.failing_runs)

        async def cards_with_examples() -> Any:
            if self.read_fails:
                raise BackendUnavailableError("the cards read failed")
            return dict(self.examples)

        async def newest_probes(orgs: Any) -> Any:
            return dict(self.newest)

        async def fleet() -> bool:
            return self.fleet

        def note_failure(e: BaseException, leg: str) -> None:
            self.failures.append((leg, type(e).__name__))

        monkeypatch.setattr(catalog_probe, "run", run)
        monkeypatch.setattr(catalog_store, "cards_with_examples", cards_with_examples)
        monkeypatch.setattr(catalog_store, "newest_probes", newest_probes)
        monkeypatch.setattr(catalog_stats, "require_stats_fleet", fleet)
        monkeypatch.setattr(catalog_leg.pass_context, "note_failure", note_failure)
        monkeypatch.setattr(metrics_gauges, "set_cards_probe_failing", self.gauge.append)

    def card(self, src: KnowledgeSource, *, ran_ago: timedelta | None, failing: bool = False):
        self.sources.append(src)
        self.examples[_key(src)] = EXAMPLES
        if ran_ago is not None:
            sha = catalog_probe.examples_sha256(parse_examples(EXAMPLES))
            probe = catalog_probe.Probe(sha, (), (), failing)
            self.newest[_key(src)] = (utc_now() - ran_ago, probe.body())

    def run(self, seconds: float = 5.0, refused: list[str] | None = None) -> catalog_leg.Tally:
        tally = catalog_leg.Tally()
        reads: Any = _Reads(self.sources, self.inactive)
        stop_at = time.monotonic() + seconds
        asyncio.run(catalog_leg.probe_lane(reads, refused or [], stop_at=stop_at, tally=tally))
        return tally


@pytest.fixture
def lane(monkeypatch: pytest.MonkeyPatch) -> _Lane:
    # The lint reads every operation's name once; read here, outside the lanes' budgets.
    catalog_admin.registry_names()
    return _Lane(monkeypatch)


DAY = timedelta(seconds=catalog_probe.CARD_PROBE_INTERVAL_S)


def test_due_cards_run_the_oldest_first_and_the_gauge_counts_every_flag(lane: _Lane) -> None:
    """Fails when a card that is not due runs, when the never-run card waits behind an
    older run, or when the gauge leaves out a flag the lane did not run or keeps one a run
    cleared."""
    lane.card(_src("old"), ran_ago=DAY * 2)
    lane.card(_src("new"), ran_ago=None)
    lane.card(_src("fresh-flagged"), ran_ago=timedelta(hours=1), failing=True)
    lane.card(_src("cleared"), ran_ago=DAY, failing=True)
    lane.failing_runs = {"old"}
    lane.sources.append(_src("no-card"))
    tally = lane.run()
    assert lane.ran == ["new", "old", "cleared"]
    assert tally.probed == 3 and tally.counts()["cards_probed"] == 3 and not tally.behind
    assert lane.gauge == [2]  # fresh-flagged, and old, which its run flagged


def test_a_mirrored_source_runs_and_a_refused_org_or_inactive_namespace_does_not(
    lane: _Lane,
) -> None:
    lane.card(_src("mirrored", access=MIRRORED_ACCESS), ran_ago=None)
    lane.card(_src("suspended", org="other", source_id="id-s"), ran_ago=None, failing=True)
    lane.card(_src("idle", namespace="idle"), ran_ago=None)
    lane.inactive = {(ORG, "idle")}
    lane.run(refused=["other"])
    assert lane.ran == ["mirrored"]
    assert lane.gauge == [0]


def test_a_card_whose_examples_were_removed_runs_once_more_to_clear_its_flag(
    lane: _Lane,
) -> None:
    src = _src("emptied")
    lane.card(src, ran_ago=timedelta(hours=1), failing=True)
    del lane.examples[_key(src)]
    lane.run()
    assert lane.ran == ["emptied"] and lane.gauge == [0]


def test_a_source_with_no_examples_and_no_probe_row_is_passed_over(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the lane weighs a source nothing can make due, which builds a card
    summary for each such source on every pass."""
    weighed: list[str] = []
    real_due = catalog_probe.due

    def due(raw: str, newest: Any, now: Any) -> bool:
        weighed.append(raw)
        return real_due(raw, newest, now)

    monkeypatch.setattr(catalog_probe, "due", due)
    lane.card(_src("carded"), ran_ago=None)
    lane.sources.append(_src("no-card"))
    lane.run()
    assert weighed == [EXAMPLES] and lane.ran == ["carded"] and lane.gauge == [0]


def test_no_probe_starts_past_the_lanes_stop(lane: _Lane) -> None:
    lane.card(_src("due"), ran_ago=None)
    lane.card(_src("flagged"), ran_ago=timedelta(hours=1), failing=True)
    tally = lane.run(seconds=-1)
    assert lane.ran == [] and tally.behind and tally.probed == 0
    assert lane.gauge == [1]


def test_a_probe_running_at_the_stop_is_cut_and_ends_the_lane(lane: _Lane) -> None:
    """Fails when a hung probe holds the pass past its stop, or the lane runs on."""
    lane.card(_src("hangs"), ran_ago=None)
    lane.card(_src("next"), ran_ago=DAY)
    lane.hanging = {"hangs"}
    started = time.monotonic()
    tally = lane.run(seconds=0.2)
    assert time.monotonic() - started < 5
    assert lane.ran == ["hangs"] and tally.behind and tally.probed == 0


def test_a_failed_probe_is_noted_and_the_next_runs(lane: _Lane) -> None:
    lane.card(_src("fails"), ran_ago=None)
    lane.card(_src("next"), ran_ago=DAY)
    lane.raising = {"fails"}
    tally = lane.run()
    assert lane.ran == ["fails", "next"] and tally.probed == 1
    assert lane.failures == [("catalog probe", "BackendUnavailableError")]


def test_nothing_is_read_or_published_until_the_fleet_runs_the_migration(lane: _Lane) -> None:
    lane.card(_src("due"), ran_ago=None)
    lane.fleet = False
    lane.run()
    assert lane.ran == [] and lane.gauge == []


def test_a_failed_read_is_noted_and_publishes_nothing(lane: _Lane) -> None:
    lane.card(_src("due"), ran_ago=None)
    lane.read_fails = True
    lane.run()
    assert lane.ran == [] and lane.gauge == []
    assert lane.failures == [("catalog probe", "BackendUnavailableError")]


def test_the_gauge_reports_for_an_hour_after_its_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_000.0]
    monkeypatch.setattr(metrics_gauges.time, "time", lambda: clock[0])
    monkeypatch.setattr(metrics_gauges, "_cards_probe_failing", [])
    metrics_gauges.set_cards_probe_failing(3)
    assert [o.value for o in metrics_gauges._cards_probe_failing_sources(None)] == [3]
    clock[0] += 3_601
    assert metrics_gauges._cards_probe_failing_sources(None) == []


@pytest.fixture
def one_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pass over one card owner, with no refresh due and no state or wanted tags stored."""
    owner = type("Owner", (), {"org": ORG, "state_at": (NS, "k")})()

    async def owners(reads: Any) -> list[Any]:
        return [owner]

    async def work_refused() -> list[str]:
        return []

    async def no_refresh(*_: Any, **__: Any) -> None:
        return None

    async def states(found: Any) -> dict[Any, Any]:
        return {}

    async def wanted_of(found: Any) -> list[Any]:
        return [None for _ in found]

    monkeypatch.setattr(catalog_leg, "owners", owners)
    monkeypatch.setattr(catalog_leg.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(catalog_leg, "refresh_phase", no_refresh)
    monkeypatch.setattr(catalog_leg, "_states", states)
    monkeypatch.setattr(catalog_leg.catalog_tags, "wanted_of", wanted_of)


@pytest.mark.usefixtures("one_owner")
def test_the_lane_runs_beside_the_retags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the lane waits for the retags, or takes a retag slot: the one retag
    waits for the lane to start."""

    async def run_test() -> None:
        lane_started = asyncio.Event()

        async def lane(reads: Any, refused: Any, *, stop_at: float, tally: Any) -> None:
            lane_started.set()

        async def visit(o: Any, budget: Any, tally: Any) -> bool:
            await lane_started.wait()
            return False

        monkeypatch.setattr(catalog_leg, "probe_lane", lane)
        monkeypatch.setattr(catalog_leg, "_visit", visit)
        stop = time.monotonic() + 5
        leg = catalog_leg.run_once(refresh_stop_at=stop, stop_at=stop, reads=object())  # type: ignore[arg-type]
        await asyncio.wait_for(leg, timeout=2)

    monkeypatch.setattr(catalog_leg, "due", lambda w, state, now: True)
    monkeypatch.setattr(catalog_leg, "waits", lambda w, state, now: False)
    monkeypatch.setattr(catalog_leg.metrics_gauges, "set_tags_pending", lambda n: None)
    asyncio.run(run_test())


@pytest.mark.usefixtures("one_owner")
def test_a_retag_that_raises_stops_the_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the lane runs on, holding the probe's principal and writing probe rows,
    after the retags raised and the pass counts itself over."""

    async def run_test() -> list[str]:
        lane_started = asyncio.Event()
        ended: list[str] = []

        async def lane(reads: Any, refused: Any, *, stop_at: float, tally: Any) -> None:
            lane_started.set()
            try:
                await asyncio.sleep(10)
            finally:
                ended.append("lane")

        def due(w: Any, state: Any, now: Any) -> bool:
            raise RuntimeError("the owner's state could not be read")

        async def retag_after_lane(*_: Any, **__: Any) -> list[Any]:
            await lane_started.wait()
            return await bounded_gather(*_, **__)

        monkeypatch.setattr(catalog_leg, "probe_lane", lane)
        monkeypatch.setattr(catalog_leg, "due", due)
        monkeypatch.setattr(catalog_leg, "bounded_gather", retag_after_lane)
        stop = time.monotonic() + 5
        leg = catalog_leg.run_once(refresh_stop_at=stop, stop_at=stop, reads=object())  # type: ignore[arg-type]
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(leg, timeout=2)
        return ended

    assert asyncio.run(run_test()) == ["lane"]


def test_a_probes_own_timeout_is_its_failure_not_the_lanes_stop(lane: _Lane) -> None:
    """Fails when a read inside a probe that times out ends the lane as its stop would."""
    lane.card(_src("times-out"), ran_ago=None)
    lane.card(_src("next"), ran_ago=DAY)
    lane.raising = {"times-out"}
    lane.error = TimeoutError("a read timed out")
    tally = lane.run()
    assert lane.ran == ["times-out", "next"] and not tally.behind
    assert lane.failures == [("catalog probe", "TimeoutError")]
