"""How a source's sync state reads in a search's coverage and on the card
(`coverage_state.source_state`): the first rule that matches decides, a source with no
sync time never reads current, the bound is the sync interval times the age factor, and
a worker's source is judged as its copies are."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.coverage_state import source_state
from server.knowledge.domain.sources import BUDGET_UNAVAILABLE, NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.domain.sync_health import FAILING, KNOWN

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
INTERVAL = 600
FACTOR = 3.0
BOUND = 3 * INTERVAL
# (state, last synced, lag bound) as a read's coverage names a source.
Judged = tuple[str, datetime | None, int | None]
KNOWLEDGE = Path(__file__).resolve().parents[2] / "server" / "knowledge"


def _plain(name: str = "handbook") -> KnowledgeSource:
    return KnowledgeSource(org="acme", namespace="team", name=name, kind="web", source_id="s-1")


def _assigned(*, paused: bool = False) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="pages",
        ref="notes-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="selected",
        changed_since=False,
        max_documents=100,
        paused=paused,
    )
    return encode_assigned_source(
        org="acme",
        namespace="team",
        name="notes",
        source_id="22222222-2222-4333-8444-555555555555",
        worker_subject="sa:worker",
        registrant="sa:control",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id="page-1"),),
    )


def _ago(seconds: float) -> str:
    return (NOW - timedelta(seconds=seconds)).isoformat()


def _judged(src: KnowledgeSource, detail: dict[str, Any] | None) -> Judged:
    health = source_state(src, detail, now=NOW, sync_interval_s=INTERVAL, age_factor=FACTOR)
    return health.state, health.last_synced_at, health.lag_bound_s


def test_a_source_synced_within_its_bound_is_current() -> None:
    assert _judged(_plain(), {"status": "ok", "last_synced_at": _ago(BOUND)}) == (
        "current",
        NOW - timedelta(seconds=BOUND),
        BOUND,
    )


def test_a_second_past_the_bound_reads_behind() -> None:
    state, _at, bound = _judged(_plain(), {"status": "ok", "last_synced_at": _ago(BOUND + 1)})
    assert (state, bound) == ("behind", BOUND)


def test_the_bound_follows_the_age_factor() -> None:
    detail = {"status": "ok", "last_synced_at": _ago(2 * INTERVAL + 1)}
    tighter = source_state(_plain(), detail, now=NOW, sync_interval_s=INTERVAL, age_factor=2.0)
    assert (tighter.state, tighter.lag_bound_s) == ("behind", 2 * INTERVAL)
    assert _judged(_plain(), detail)[0] == "current"


def test_a_source_that_never_synced_is_behind_never_current() -> None:
    """A first import still running has no sync time: it reads behind."""
    assert _judged(_plain(), {"status": "importing"})[0] == "behind"
    assert _judged(_plain(), {})[0] == "behind"


@pytest.mark.parametrize("status", ["provider_removed", BUDGET_UNAVAILABLE, "rate_limited"])
def test_a_turn_that_did_not_fail_is_judged_by_its_sync_time(status: str) -> None:
    """A recording its provider removed, a budget store that did not answer and a rate
    limit leave the source syncing: current while recent, behind once old."""
    assert _judged(_plain(), {"status": status, "last_synced_at": _ago(1)})[0] == "current"
    old = {"status": status, "last_synced_at": _ago(BOUND + 1)}
    assert _judged(_plain(), old)[0] == "behind"


@pytest.mark.parametrize("status", sorted(FAILING))
def test_a_stopped_status_reads_not_syncing_however_recent(status: str) -> None:
    state, _at, bound = _judged(_plain(), {"status": status, "last_synced_at": _ago(1)})
    assert (state, bound) == ("not_syncing", BOUND)


def test_governance_that_blocks_the_source_reads_not_syncing() -> None:
    detail = {"status": "ok", "last_synced_at": _ago(1), "blocked": ["held"]}
    assert _judged(_plain(), detail)[0] == "not_syncing"


def test_a_status_this_build_does_not_know_reads_unknown() -> None:
    assert _judged(_plain(), {"status": "later_word", "last_synced_at": _ago(1)})[0] == "unknown"


def test_a_missing_state_reads_unknown() -> None:
    assert _judged(_plain(), None) == ("unknown", None, None)


def test_every_failing_status_is_known() -> None:
    assert FAILING <= KNOWN


def test_every_status_a_worker_turn_leaves_is_placed() -> None:
    assert schedule.NEEDS_PERSON | {schedule.FAILED} <= FAILING
    assert schedule.HEALTHY <= KNOWN - FAILING


def test_every_status_a_sync_turn_writes_is_placed() -> None:
    """A turn ends with `TurnResult.fail(status, error)`, most with the status as text:
    each one is in a set, so a renamed or a new status fails here instead of reading
    `unknown` in every search's coverage."""
    written: set[str] = set()
    for path in KNOWLEDGE.rglob("*.py"):
        text = path.read_text()
        if ".fail(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "fail"
                and len(node.args) == 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                written.add(node.args[0].value)
    assert {"credential_invalid", "rate_limited"} <= written  # the scan finds the turns
    assert written - KNOWN == set()


def test_a_paused_assignment_reads_paused_whatever_its_state() -> None:
    detail = {"status": "failed", "verified_at": _ago(1)}
    assert _judged(_assigned(paused=True), detail) == ("paused", None, None)
    assert _judged(_assigned(paused=True), None) == ("paused", None, None)


def test_a_worker_source_verified_within_a_day_is_current() -> None:
    """Its lag bound is the silence its state is judged by: current up to it."""
    detail = {"status": "ok", "verified_at": _ago(schedule.SILENT_SECONDS)}
    assert _judged(_assigned(), detail) == (
        "current",
        NOW - timedelta(seconds=schedule.SILENT_SECONDS),
        schedule.SILENT_SECONDS,
    )


def test_a_worker_source_silent_past_a_day_is_not_syncing() -> None:
    detail = {"status": "ok", "verified_at": _ago(schedule.SILENT_SECONDS + 1)}
    assert _judged(_assigned(), detail) == (
        "not_syncing",
        NOW - timedelta(seconds=schedule.SILENT_SECONDS + 1),
        schedule.SILENT_SECONDS,
    )


def test_a_worker_source_that_failed_or_needs_a_person_is_not_syncing() -> None:
    assert _judged(_assigned(), {"status": "failed", "verified_at": _ago(1)})[0] == "not_syncing"
    assert _judged(_assigned(), {"status": schedule.NEEDS_RECONNECT})[0] == "not_syncing"


def test_a_worker_source_never_verified_reads_unknown() -> None:
    """The worker rule decides before the time since the last sync: a worker's source
    with a sync time but no verified turn is not current."""
    detail = {"status": "ok", "last_synced_at": _ago(1)}
    assert _judged(_assigned(), detail)[0] == "unknown"


def _paused_by_budget(
    src: KnowledgeSource, detail: dict[str, Any] | None, seconds: float
) -> tuple[str, datetime | None, int | None, datetime | None]:
    """(state, last synced, lag bound, paused until) with a budget pause ending `seconds`
    from now, as the surfaces that read the budget judge the source."""
    health = source_state(
        src,
        detail,
        now=NOW,
        sync_interval_s=INTERVAL,
        age_factor=FACTOR,
        budget_paused_until=NOW + timedelta(seconds=seconds),
    )
    return health.state, health.last_synced_at, health.lag_bound_s, health.paused_until


def test_a_running_budget_pause_reads_paused_with_its_end_and_an_ended_one_does_not() -> None:
    detail = {"status": "rate_limited", "last_synced_at": _ago(60)}
    assert _paused_by_budget(_plain(), detail, 1) == (
        "paused",
        NOW - timedelta(seconds=60),
        BOUND,
        NOW + timedelta(seconds=1),
    )
    assert _paused_by_budget(_plain(), detail, -1)[::3] == ("current", None)
    # Before a missing state: the pause is known whether or not the state was read.
    assert _paused_by_budget(_plain(), None, 1)[::2] == ("paused", BOUND)


def test_an_administrators_pause_wins_over_a_budget_pause() -> None:
    assert _paused_by_budget(_assigned(paused=True), None, 60) == ("paused", None, None, None)


def test_a_budget_paused_worker_source_keeps_its_silence_bound() -> None:
    detail = {"status": "ok", "verified_at": _ago(1)}
    state, _at, bound, until = _paused_by_budget(_assigned(), detail, 60)
    assert (state, bound, until) == ("paused", schedule.SILENT_SECONDS, NOW + timedelta(seconds=60))
