"""The `knowledge_document_purge` pass: its batches, its cursor, its back-pressure, the
repair of an address still live, and the delete of finished records."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from server.core.vectors.index.domain import PURGE_DUE_BY
from server.knowledge.workers import document_purge as worker
from server.settings import settings
from server.workers.registry import pass_deadline_seconds, worker_spec
from server.workers.status import PUBLIC_COUNTS
from tests.unit.purge_worker_fakes import FakeClock, FakePurge, FakeRemovals, install


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def removals(clock: FakeClock) -> FakeRemovals:
    return FakeRemovals(clock)


@pytest.fixture
def purge(clock: FakeClock) -> FakePurge:
    return FakePurge(clock)


def _uris(prefix: str, n: int) -> list[str]:
    return [f"{prefix}-{i:05d}" for i in range(n)]


def test_registry_and_setting() -> None:
    spec = worker_spec("knowledge_document_purge")
    assert spec.behind_interval_seconds == settings.knowledge_document_purge_behind_interval_seconds
    assert settings.knowledge_document_purge_behind_interval_seconds == 30
    assert pass_deadline_seconds("knowledge_document_purge") == 900
    assert PUBLIC_COUNTS["knowledge_document_purge"] == {
        "purged",
        "deferred",
        "left",
        "records_cleared",
    }


async def test_a_backlog_of_one_namespace_goes_in_batches_of_a_thousand(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_removed("acme", "team", _uris("a", 2500), clock.now())
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert [len(c["uris"]) for c in purge.calls] == [1000, 1000, 500]
    assert ran.outcome["purged"] == 2500 and not ran.behind
    assert ran.after == ["", "", "", ""]
    assert all(c["vectors"] == "window" for c in purge.calls)


async def test_the_cursor_moves_past_handled_batches_only(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    for n in range(20):
        removals.add_removed("acme", f"ns{n:02d}", _uris(f"n{n}", 10), clock.now())
    purge.unclean = {u for _, _, r in removals.records for u in [r.source_uri]}
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert len(purge.calls) == 16 and ran.behind
    sixteenth = [r for o, n, r in removals.records if n == "ns15"][-1]
    assert ran.after == ["acme", "ns15", sixteenth.address_sha256, sixteenth.removal_id]
    assert ran.outcome["left"] == 160 and ran.outcome["purged"] == 0
    again = await run(ran.cursor)
    assert {c["ns"] for c in purge.calls[16:]} == {f"ns{n:02d}" for n in range(16, 20)}
    assert again.after == ["", "", "", ""]


async def test_a_full_page_marks_the_pass_behind(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    for n in range(30):
        removals.add_removed("acme", f"ns{n:02d}", _uris(f"n{n}", 1000), clock.now())
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock, deadline_s=10**6)
    ran = await run()
    assert len(purge.calls) == 16 and ran.behind and ran.wait == 30
    assert ran.after[1] == "ns15"
    clock.advance(30)
    second = await run(ran.cursor)
    assert len(purge.calls) == 30 and second.after == ["", "", "", ""] and not second.behind


async def test_no_batch_starts_past_the_deadline_share(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    for n in range(16):
        removals.add_removed("acme", f"ns{n:02d}", _uris(f"n{n}", 5), clock.now())
    purge.batch_seconds = 60
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert len(purge.calls) == 12
    assert ran.outcome["stopped"] == "deadline" and ran.behind
    assert ran.after[1] == "ns11"


async def test_another_writers_mutation_before_the_first_batch_idles(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_removed("acme", "team", _uris("a", 3), clock.now() - timedelta(hours=1))
    purge.mutations = [1]
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert purge.calls == [] and ran.idle and not ran.behind
    assert ran.outcome == {"idle": "mutations", "records_cleared": 0}
    assert ran.after == ["", "", "", ""]
    assert ran.lag == [3600.0]


async def test_its_own_postings_delete_does_not_stop_the_pass(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    for n in range(3):
        removals.add_removed("acme", f"ns{n}", _uris(f"n{n}", 2), clock.now())
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert purge.checks == [True, False, False]
    assert len(purge.calls) == 3 and not ran.idle


async def test_a_mutation_mid_pass_keeps_the_cursor(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    for n in range(3):
        removals.add_removed("acme", f"ns{n}", _uris(f"n{n}", 2), clock.now())
    purge.mutations = [0, 2]
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert len(purge.calls) == 1 and ran.outcome["stopped"] == "mutations"
    assert ran.after[1] == "ns0" and not ran.behind and not ran.idle


async def test_a_failing_batch_is_left_and_the_walk_goes_on(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    """The walk ends with the failed batch's records still `removed`: the next pass reads
    them again after the interval, not the behind interval."""
    for org in ("acme", "beta", "corp"):
        removals.add_removed(org, "team", _uris(org, 2), clock.now())
    purge.failing = {"acme"}
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert [c["org"] for c in purge.calls] == ["acme", "beta", "corp"]
    assert ran.outcome["purged"] == 4 and ran.outcome["left"] == 2
    assert ran.failures == ["document purge batch"]
    assert ran.after == ["", "", "", ""]
    assert ran.wait == worker_spec(worker.WORKER).interval_seconds == 600
    assert [uris for _, uris in removals.states] == [_uris("beta", 2), _uris("corp", 2)]
    assert {r.state for o, _, r in removals.records if o == "acme"} == {"removed"}


async def test_a_pass_cut_past_a_failing_batch_runs_again_soon(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    """Fails when a pass cut by its batch bound waits the 600 s interval because one of
    its batches failed: its cursor moved past that batch, so the walk goes on 30 s later."""
    for n in range(20):
        removals.add_removed(f"o{n:02d}", "team", _uris(f"n{n}", 2), clock.now())
    purge.failing = {"o03"}
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert len(purge.calls) == 16 and ran.failures == ["document purge batch"]
    assert ran.after[0] == "o15" and ran.wait == 30


@pytest.mark.parametrize("failing", ["fail_select", "fail_delete"])
async def test_a_failed_finished_records_sweep_keeps_the_interval_of_a_cut_pass(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    removals: FakeRemovals,
    purge: FakePurge,
    failing: str,
) -> None:
    """The finished-records selection reads every org's records, and after a failed
    selection or delete it runs again at the next pass: that pass comes after the
    interval, not 30 s later."""
    for n in range(20):
        removals.add_removed("acme", f"ns{n:02d}", _uris(f"n{n}", 2), clock.now())
    removals.add_finished("acme", "team", 1000, age_days=121)
    setattr(removals, failing, True)
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert ran.behind and ran.failures == ["finished removal records"]
    assert ran.wait == 600


async def test_an_address_still_live_is_tombstoned_and_purged_again(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    at = clock.now() - timedelta(hours=3)
    removals.add_removed("acme", "team", ["a.md", "b.md"], at)
    purge.unremoved = ["a.md"]
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert removals.tombstoned == [["a.md"]]
    assert [c["uris"] for c in purge.calls] == [["a.md", "b.md"], ["a.md"]]
    assert removals.states == [("purged", ["a.md", "b.md"])]
    assert ran.outcome["purged"] == 2
    assert all(c["due_by"] == at + PURGE_DUE_BY for c in purge.calls)


async def test_an_address_the_repair_cannot_reach_stays_removed(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_removed("acme", "team", ["a.md"], clock.now())
    purge.unremoved = ["a.md"]
    removals.tombstone_answer = []
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert len(purge.calls) == 1 and removals.states == [("purged", [])]
    assert ran.outcome["left"] == 1 and ran.outcome["purged"] == 0


async def test_the_vector_window_closes_by_the_oldest_removal(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    oldest = clock.now() - timedelta(hours=3)
    removals.add_removed("acme", "team", ["a.md"], oldest)
    removals.add_removed("acme", "team", ["b.md"], clock.now() - timedelta(hours=1))
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    await run()
    assert purge.calls[0]["due_by"] == oldest + PURGE_DUE_BY


async def test_each_address_is_purged_with_its_newest_removal_time(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    """An ingestion or a draft written after an address's last removal is a new write
    the purge leaves; the vector window still closes by the oldest record."""
    older, newer = clock.now() - timedelta(hours=5), clock.now() - timedelta(hours=1)
    removals.add_removed("acme", "team", ["a.md"], older)
    removals.add_removed("acme", "team", ["a.md", "b.md"], newer)
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    await run()
    (call,) = purge.calls
    assert call["removed_at"] == {"a.md": newer, "b.md": newer}
    assert call["due_by"] == older + PURGE_DUE_BY


async def test_a_small_young_page_of_finished_records_waits(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_finished("acme", "team", 999, age_days=126)
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert removals.selections == 1 and removals.deleted_finished == []
    assert ran.outcome["records_cleared"] == 0


async def test_the_selection_runs_at_most_every_six_hours(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    now = int(clock.time())
    cursor = json.dumps({"after": ["", "", "", ""], "swept_at": now - 3600, "full": 0})
    await run(cursor)
    assert removals.selections == 0
    cursor = json.dumps({"after": ["", "", "", ""], "swept_at": now - 3600, "full": 1})
    await run(cursor)
    assert removals.selections == 1
    cursor = json.dumps({"after": ["", "", "", ""], "swept_at": now - 7 * 3600, "full": 0})
    ran = await run(cursor)
    assert removals.selections == 2 and json.loads(ran.cursor)["swept_at"] == now


async def test_a_full_selection_runs_again_at_the_next_pass(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_finished("acme", "team", 10_000, age_days=121)
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert json.loads(ran.cursor)["full"] == 1
    clock.advance(30)
    await run(ran.cursor)
    assert removals.selections == 2


async def test_finished_records_go_per_namespace(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_finished("acme", "one", 600, age_days=121)
    removals.add_finished("acme", "two", 400, age_days=121)
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert [(o, n, k) for o, n, k, _ in removals.deleted_finished] == [
        ("acme", "one", 600),
        ("acme", "two", 400),
    ]
    assert ran.outcome["records_cleared"] == 1000 and ran.public["records_cleared"] == 1000


async def test_overdue_finished_records_go_whatever_the_page(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_finished("acme", "team", 10, age_days=128)
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert ran.outcome["records_cleared"] == 10


async def test_finished_records_go_after_an_idle_stop(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_removed("acme", "team", ["a.md"], clock.now())
    removals.add_finished("acme", "team", 1000, age_days=121)
    purge.mutations = [1]
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert purge.calls == [] and ran.idle
    assert ran.outcome == {"idle": "mutations", "records_cleared": 1000}


async def test_a_failed_finished_records_delete_is_noted(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, removals: FakeRemovals, purge: FakePurge
) -> None:
    removals.add_removed("acme", "team", ["a.md"], clock.now())
    removals.add_finished("acme", "team", 1000, age_days=121)
    removals.fail_delete = True
    run = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    ran = await run()
    assert ran.failures == ["finished removal records"]
    assert ran.outcome["purged"] == 1 and ran.outcome["records_cleared"] == 0
    assert json.loads(ran.cursor)["swept_at"] == 0


def test_the_cursor_reads_back_what_it_wrote() -> None:
    after = ("o" * 128, "n" * 128, "a" * 64, "r" * 36)
    text = worker._encode(after, worker.Swept(at=5, full=True))
    assert len(text) <= 512
    assert worker._cursor(text) == (after, worker.Swept(at=5, full=True))
    assert worker._cursor("") == (worker.START, worker.Swept())
    assert worker._cursor("not json") == (worker.START, worker.Swept())
