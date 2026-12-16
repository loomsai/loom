"""A copy rule's schedule: when a stored one is live, what a save's body may carry,
and what the schedule a save leaves is, over the in-memory store of
`tests/unit/test_copy_rule_ops.py`.

A consent is stored only for a revision that existed before the call, a pause keeps it
and a change of the conditions ends it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pydantic
import pytest

from server.core.errors import PreconditionFailedError
from server.memory.domain.copy_rules import schedule_live
from tests.unit.principals import ORG
from tests.unit.test_copy_rule_ops import (
    ALICE,
    TEAM,
    body,
    delete,
    listed,
    refused,
    rules,  # noqa: F401 — the fixture
    save,
)

AT = datetime(2020, 1, 1)


def _row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "revision": 3,
        "enabled": True,
        "tombstoned_at": None,
        "schedule_hours": 24,
        "schedule_revision": 3,
        "schedule_consented_at": AT,
    }
    return {**row, **over}


def test_a_schedule_is_live_only_at_the_revision_it_names() -> None:
    assert schedule_live(_row())
    # The rule moved to a revision no consent named.
    assert not schedule_live(_row(revision=4))
    assert not schedule_live(_row(schedule_revision=2))
    assert not schedule_live(_row(enabled=False))
    assert not schedule_live(_row(tombstoned_at=AT))
    assert not schedule_live(_row(schedule_consented_at=None))
    assert not schedule_live(_row(schedule_hours=0))


def test_a_schedule_needs_the_revision_it_consents_to() -> None:
    assert body(schedule_hours=24, schedule_revision=1).schedule_hours == 24
    assert body(schedule_hours=0).schedule_revision is None
    assert body().schedule_hours is None
    with pytest.raises(pydantic.ValidationError, match="a schedule names the revision"):
        body(schedule_hours=24)
    # A revision without an interval consents to nothing.
    for hours in ({}, {"schedule_hours": 0}):
        with pytest.raises(pydantic.ValidationError, match="schedule_revision"):
            body(schedule_revision=1, **hours)
    with pytest.raises(pydantic.ValidationError):
        body(schedule_hours=24, schedule_revision=0)


@pytest.mark.parametrize("hours", [-1, 721])
def test_hours_out_of_range_are_refused(hours: int) -> None:
    assert body(schedule_hours=720, schedule_revision=1).schedule_hours == 720
    with pytest.raises(pydantic.ValidationError):
        body(schedule_hours=hours, schedule_revision=1)


def _stored(rules: Any) -> tuple[int, int, datetime | None]:  # noqa: F811
    row = rules.rows[(ORG, TEAM, "runbooks")]
    return row["schedule_hours"], row["schedule_revision"], row["schedule_consented_at"]


async def test_a_consent_is_written_once_and_a_pause_keeps_it(rules: Any) -> None:  # noqa: F811
    await save(ALICE, enabled=True)
    consented = await save(ALICE, enabled=True, schedule_hours=24, schedule_revision=1)
    assert consented.revised is False
    schedule = consented.rule.schedule
    assert (schedule.every_hours, schedule.revision, schedule.live) == (24, 1, True)
    hours, revision, at = _stored(rules)
    assert (hours, revision) == (24, 1) and at is not None
    # The same consent again writes nothing and keeps its time.
    written = len(rules.writes)
    again = await save(ALICE, enabled=True, schedule_hours=24, schedule_revision=1)
    assert len(rules.writes) == written and again.rule.schedule == schedule
    # A pause and a resume leave the schedule out and keep it.
    paused = await save(ALICE)
    assert paused.rule.schedule == schedule.model_copy(update={"live": False})
    resumed = await save(ALICE, enabled=True)
    assert resumed.rule.schedule == schedule and _stored(rules) == (24, 1, at)
    # Another interval is another consent.
    await save(ALICE, enabled=True, schedule_hours=48, schedule_revision=1)
    assert _stored(rules)[:2] == (48, 1)
    off = await save(ALICE, enabled=True, schedule_hours=0)
    assert off.rule.schedule is None and _stored(rules) == (0, 0, None)


async def test_a_consent_is_refused_for_a_revision_the_call_creates_or_does_not_hold(
    rules: Any,  # noqa: F811
) -> None:
    new = await refused(
        rules, PreconditionFailedError, ALICE, "fresh", schedule_hours=24, schedule_revision=1
    )
    # The refusal names a revision the save did not store, and says so.
    assert str(new) == (
        "revision 1 is not stored: save the rule without a schedule, "
        "preview revision 1, then consent to it"
    )
    assert await listed("fresh") == []
    await save(ALICE)
    other = await refused(
        rules, PreconditionFailedError, ALICE, "runbooks", schedule_hours=24, schedule_revision=2
    )
    assert str(other) == "the rule is at revision 1: preview that revision and consent to it"
    # The body names the revision its own change of the conditions would create.
    changed = await refused(
        rules,
        PreconditionFailedError,
        ALICE,
        "runbooks",
        conditions={"pinned": True},
        schedule_hours=24,
        schedule_revision=2,
    )
    assert str(changed) == (
        "revision 2 is not stored: save the rule without a schedule, "
        "preview revision 2, then consent to it"
    )
    [rule] = await listed("runbooks")
    assert (rule.revision, rule.conditions, rule.schedule) == (1, {"tags_all": ["runbook"]}, None)


async def test_new_conditions_and_a_delete_end_the_schedule(rules: Any) -> None:  # noqa: F811
    await save(ALICE, enabled=True)
    await save(ALICE, enabled=True, schedule_hours=24, schedule_revision=1)
    changed = await save(ALICE, enabled=True, conditions={"pinned": True})
    assert (changed.rule.revision, changed.rule.schedule) == (2, None)
    assert changed.rule.executed_as == "copy_rule:runbooks@2"
    assert _stored(rules) == (0, 0, None)
    await save(
        ALICE, enabled=True, conditions={"pinned": True}, schedule_hours=1, schedule_revision=2
    )
    assert _stored(rules)[:2] == (1, 2)
    assert (await delete(ALICE)).deleted
    assert _stored(rules) == (0, 0, None)
    anew = await save(ALICE, enabled=True, conditions={"pinned": True})
    assert (anew.rule.revision, anew.rule.schedule) == (3, None)


async def test_hours_stored_without_a_consent_time_read_as_no_schedule(rules: Any) -> None:  # noqa: F811
    await save(ALICE, enabled=True)
    rules.rows[(ORG, TEAM, "runbooks")].update(schedule_hours=24, schedule_revision=1)
    [rule] = await listed("runbooks")
    assert rule.schedule is None
    # A consent over such a row is stored with its time.
    consented = await save(ALICE, enabled=True, schedule_hours=24, schedule_revision=1)
    assert consented.rule.schedule is not None and consented.rule.schedule.live
