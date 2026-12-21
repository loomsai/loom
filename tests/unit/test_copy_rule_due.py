"""When a copy rule is due to run unattended, which stored run counts as its last, and
the closed codes a run row takes."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.memory.domain.copy_rules import (
    RETRY_AFTER_FAILED,
    RUN_REASONS,
    RUN_TRIGGERS,
    counted_run,
    next_due,
    schedule_live,
)
from server.memory.store.copy_rule_runs import _COLUMNS, run_row

CONSENTED = datetime(2030, 1, 2, 3, 4, 5)
STARTED = CONSENTED + timedelta(days=3, minutes=7)


def due(**over: Any) -> datetime | None:
    given: dict[str, Any] = {
        "live": True,
        "every_hours": 24,
        "consented_at": CONSENTED,
        "last_started_at": None,
        "last_outcome": "",
    }
    return next_due(**{**given, **over})


def run(**over: Any) -> dict[str, Any]:
    columns: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "rule_id": "runbooks",
        "from_namespace": "alice-notes",
        "revision": 3,
        "trigger": "schedule",
        "started_at": STARTED,
        "finished_at": STARTED + timedelta(seconds=4),
        "outcome": "ran",
        "reason": "",
        "applied": 2,
        "failed": 0,
        "pending": 5,
        "version": 9,
    }
    return run_row(**{**columns, **over})


def test_due_is_the_consent_time_when_never_run() -> None:
    assert due() == CONSENTED
    assert due(every_hours=720) == CONSENTED


def test_due_is_the_last_start_plus_the_interval() -> None:
    for outcome in ("ran", "waiting", "refused"):
        assert due(last_started_at=STARTED, last_outcome=outcome) == STARTED + timedelta(hours=24)
    assert due(last_started_at=STARTED, last_outcome="ran", every_hours=1) == STARTED + timedelta(
        hours=1
    )


def test_a_failed_run_is_due_one_hour_after_its_start() -> None:
    assert RETRY_AFTER_FAILED == timedelta(hours=1)
    # Whatever the interval, and not counted from the run's end.
    for hours in (1, 24, 720):
        assert due(
            last_started_at=STARTED, last_outcome="failed", every_hours=hours
        ) == STARTED + timedelta(hours=1)


def test_no_due_time_without_a_live_schedule() -> None:
    rule: dict[str, Any] = {
        "revision": 3,
        "enabled": True,
        "tombstoned_at": None,
        "schedule_hours": 24,
        "schedule_revision": 3,
        "schedule_consented_at": CONSENTED,
    }
    assert schedule_live(rule)
    for name, stored in (
        ("paused", {"enabled": False}),
        (
            "turned off",
            {"schedule_hours": 0, "schedule_revision": 0, "schedule_consented_at": None},
        ),
        ("consented for another revision", {"revision": 4}),
    ):
        row = {**rule, **stored}
        assert not schedule_live(row), name
        for last in ({}, {"last_started_at": STARTED, "last_outcome": "ran"}):
            answer = due(
                live=schedule_live(row),
                every_hours=row["schedule_hours"],
                consented_at=row["schedule_consented_at"],
                **last,
            )
            assert answer is None, name


def test_a_run_older_than_the_rule_does_not_count() -> None:
    stored = run()
    assert counted_run(stored, STARTED) is stored
    assert counted_run(stored, STARTED - timedelta(days=1)) is stored
    # The id was deleted and saved again after the run started.
    assert counted_run(stored, STARTED + timedelta(milliseconds=1)) is None
    assert counted_run(None, STARTED) is None


def test_a_run_row_takes_only_the_closed_codes() -> None:
    assert RUN_TRIGGERS == ("schedule", "request", "manual")
    assert RUN_REASONS == {
        "ran": ("",),
        "waiting": ("deferred",),
        "refused": (
            "owner_lost_access",
            "owner_revoked",
            "restricted",
            "rule_too_wide",
            "usage_unavailable",
            "conditions_unreadable",
        ),
        "failed": ("standing_unverified", "usage_unavailable", "error"),
    }
    for trigger in RUN_TRIGGERS:
        for outcome, reasons in RUN_REASONS.items():
            for reason in reasons:
                row = run(trigger=trigger, outcome=outcome, reason=reason)
                assert list(row) == _COLUMNS.split(", ")
                assert (row["trigger"], row["outcome"], row["reason"]) == (trigger, outcome, reason)
    with pytest.raises(ValueError, match="trigger"):
        run(trigger="cron")
    for outcome, reason in (
        ("ran", "deferred"),
        ("waiting", ""),
        ("refused", "error"),
        ("failed", "restricted"),
        ("refused", ""),
        ("done", ""),
    ):
        with pytest.raises(ValueError, match="outcome"):
            run(outcome=outcome, reason=reason)
    # A whole row: a column left out is refused, never stored as its default.
    with pytest.raises(TypeError):
        run_row(org="acme", namespace="team", rule_id="runbooks")
