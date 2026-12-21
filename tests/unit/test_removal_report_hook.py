"""A removal request resolved by a document action: `deleted_for_good` and `rule_added`
read `taken` until the item's privacy removal record is `removed` or `purged`, and
`document_removals` settles them (`removal_requests.after_removals`) as its records change.

These tests fail when a request resolves while the item is restorable, held or waiting out
a rule change's hour, when a cancelled change leaves a request reading as being removed,
when the stored action loses the address the hook finds it by or a read serves it, when a
hook reads without a privacy record, and when a failing hook fails the removal."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import ValidationError
from server.knowledge.app import document_removals
from server.knowledge.app import removal_requests as app
from server.knowledge.app import reports as reports_app
from server.knowledge.domain import reports as rules
from server.knowledge.store import document_removals as removal_store
from server.knowledge.store import reports as reports_store
from tests.unit.test_removal_requests import (
    ADDRESS,
    NS,
    OLGA,
    ORG,
    _record,
    _refused,
    _update,
    _World,
    world,
)

__all__ = ["world"]  # the fixture, imported for this module's tests


def _action(w: _World) -> dict[str, Any]:
    return json.loads(w.rows["rep-1"]["resolution_action"] or "{}")


async def test_deleted_for_good_on_a_removed_item_resolves_at_once(world: _World) -> None:
    world.report()
    world.records[ADDRESS] = _record("removed")
    out = await _update(
        action="resolve", resolution_action={"kind": "deleted_for_good", "ref": "r_7"}
    )
    assert out.state == "resolved"
    assert _action(world) == {
        "kind": "deleted_for_good",
        "ref": "r_7",
        "reason": "",
        "address": ADDRESS,
    }
    served = reports_app.served_action(world.rows["rep-1"]["resolution_action"])
    assert served is not None and served.model_dump() == {
        "kind": "deleted_for_good",
        "ref": "r_7",
        "reason": "",
    }


async def test_a_held_item_stays_taken_until_its_release_removes_it(world: _World) -> None:
    world.report()
    world.person = OLGA
    world.records[ADDRESS] = _record("deferred")
    out = await _update(action="resolve", resolution_action={"kind": "deleted_for_good"})
    assert out.state == "taken"
    assert world.rows["rep-1"]["assignee"] == OLGA
    # The hold is released: the record is removed, and the hook settles the request.
    world.records[ADDRESS] = _record("removed")
    assert await app.after_removals(ORG, NS, [world.records[ADDRESS]]) == 1
    assert world.rows["rep-1"]["state"] == "resolved"


async def test_a_removal_settles_every_page_of_its_requests(world: _World) -> None:
    """Fails when the hook reads one page of the requests taken until the item is
    removed: past the page, the rest read as being removed for good."""
    action = rules.resolution_action_text("deleted_for_good", "", "", ADDRESS)
    for i in range(reports_store.TAKEN_PAGE + 1):
        world.report(f"rep-{i:03d}", state="taken", assignee=OLGA, resolution_action=action)
    world.records[ADDRESS] = _record("removed")
    written = await app.after_removals(ORG, NS, [world.records[ADDRESS]])
    assert written == reports_store.TAKEN_PAGE + 1
    assert {r["state"] for r in world.rows.values()} == {"resolved"}


async def test_a_rule_change_s_hour_keeps_it_taken_until_the_removal(world: _World) -> None:
    world.report()
    world.records[ADDRESS] = _record("candidate")
    out = await _update(action="resolve", resolution_action={"kind": "rule_added", "ref": "r_12"})
    assert out.state == "taken"
    world.records[ADDRESS] = _record("removed")
    await app.after_removals(ORG, NS, [world.records[ADDRESS]])
    assert world.rows["rep-1"]["state"] == "resolved"


async def test_a_cancelled_change_puts_the_request_back_with_no_action(world: _World) -> None:
    world.report()
    world.person = OLGA
    world.records[ADDRESS] = _record("candidate")
    await _update(action="resolve", resolution_action={"kind": "rule_added", "ref": "r_12"})
    cancelled = _record("cancelled")
    world.records.pop(ADDRESS)  # `removal_of` reads no record that is not cancelled
    assert await app.after_removals(ORG, NS, [cancelled]) == 1
    row = world.rows["rep-1"]
    assert (row["state"], row["resolution_action"], row["assignee"]) == ("taken", "", OLGA)


@pytest.mark.parametrize("record", [None, "restorable"])
async def test_no_privacy_record_is_not_recorded(world: _World, record: str | None) -> None:
    world.report()
    if record:
        world.records[ADDRESS] = _record("removed", kind=record)
    for kind in ("deleted_for_good", "rule_added"):
        ref = "r_1" if kind == "rule_added" else ""
        with pytest.raises(ValidationError) as refused:
            await _update(action="resolve", resolution_action={"kind": kind, "ref": ref})
        assert _refused(refused) == "removal_not_recorded"
        assert "do that first, then resolve" in str(refused.value)
    assert world.inserts == []


async def test_a_decision_target_acts_on_the_document_it_cites(world: _World) -> None:
    world.report(target_kind="memory", target_key="decisions/pricing", agent="support")
    with pytest.raises(ValidationError) as refused:
        await _update(action="resolve", resolution_action={"kind": "deleted_for_good"})
    assert _refused(refused) == "removal_not_recorded"
    world.cited["decisions/pricing"] = ADDRESS
    world.records[ADDRESS] = _record("removed")
    out = await _update(action="resolve", resolution_action={"kind": "deleted_for_good"})
    assert out.state == "resolved" and _action(world)["address"] == ADDRESS


async def test_a_record_removed_between_the_read_and_the_write_is_settled(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.report()
    world.records[ADDRESS] = _record("candidate")
    real = app.settle_removal

    async def removed_meanwhile(org: str, namespace: str, report_id: str) -> Any:
        world.records[ADDRESS] = _record("removed")
        return await real(org, namespace, report_id)

    monkeypatch.setattr(app, "settle_removal", removed_meanwhile)
    out = await _update(action="resolve", resolution_action={"kind": "rule_added", "ref": "r_3"})
    assert out.state == "resolved"


async def test_the_hook_reads_only_for_privacy_records_it_may_settle(world: _World) -> None:
    assert await app.after_removals(ORG, NS, [_record("removed", kind="restorable")]) == 0
    assert world.reads == 0
    assert await app.after_removals(ORG, NS, [_record("removed", uri="zoom://acme/other")]) == 0
    assert world.reads == 1 and world.inserts == []


async def test_a_claim_another_change_holds_writes_nothing(world: _World) -> None:
    world.report(
        state="taken",
        assignee=OLGA,
        resolution_action=rules.resolution_action_text("rule_added", "r_1", "", ADDRESS),
    )
    world.records[ADDRESS] = _record("removed")
    world.held = False
    assert await app.after_removals(ORG, NS, [world.records[ADDRESS]]) == 0
    assert world.inserts == []
    world.held = True
    assert await app.after_removals(ORG, NS, [world.records[ADDRESS]]) == 1


# ---- the call sites in document_removals ---------------------------------------------


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    spy = AsyncMock(return_value=0)
    monkeypatch.setattr(app, "after_removals", spy)
    return spy


@pytest.mark.parametrize(
    ("before", "state", "called"),
    [
        ("deferred", "removed", True),
        ("removed", "purged", True),
        ("candidate", "cancelled", True),
        ("candidate", "deferred", False),
    ],
)
async def test_set_state_settles_requests_on_settling_states(
    monkeypatch: pytest.MonkeyPatch, hook: AsyncMock, before: str, state: str, called: bool
) -> None:
    record = _record(before)

    async def rewrite(org: str, ns: str, rows: Any, **_: Any) -> set[tuple[str, str]]:
        return {(r.address_sha256, r.removal_id) for r in rows}

    monkeypatch.setattr(removal_store, "rewrite", rewrite)
    written = await document_removals.set_state(ORG, NS, [record], state, hold_ids=(1,))
    assert written == [record]
    if called:
        hook.assert_awaited_once_with(ORG, NS, [record])
    else:
        hook.assert_not_awaited()


def _candidate(i: int) -> Any:
    return replace(_record("candidate", uri=f"zoom://acme/{i}"), address_sha256=f"h{i}")


async def test_cancel_candidates_settles_each_page(
    monkeypatch: pytest.MonkeyPatch, hook: AsyncMock
) -> None:
    pages = [[_candidate(0), _candidate(1)], [_candidate(2)]]

    async def where(org: str, ns: str, **_: Any) -> Any:
        return pages.pop(0)

    async def rewrite(org: str, ns: str, rows: Any, **_: Any) -> set[tuple[str, str]]:
        return {(r.address_sha256, r.removal_id) for r in rows}

    monkeypatch.setattr(removal_store, "removals_where", where)
    monkeypatch.setattr(removal_store, "rewrite", rewrite)
    monkeypatch.setattr(removal_store, "WHERE_MAX", 2)
    assert await document_removals.cancel_candidates(ORG, NS, "chg-1") == 3
    assert [len(call.args[2]) for call in hook.await_args_list] == [2, 1]


async def test_a_failing_hook_leaves_the_removal_and_logs_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(app, "after_removals", AsyncMock(side_effect=RuntimeError("down")))

    async def rewrite(org: str, ns: str, rows: Any, **_: Any) -> set[tuple[str, str]]:
        return {(r.address_sha256, r.removal_id) for r in rows}

    monkeypatch.setattr(removal_store, "rewrite", rewrite)
    record = _record("deferred")
    with caplog.at_level(logging.WARNING, logger=document_removals.log.name):
        written = await document_removals.set_state(ORG, NS, [record], "removed")
    assert written == [record]
    warnings = [r for r in caplog.records if "not settled" in r.getMessage()]
    assert len(warnings) == 1 and "RuntimeError" in warnings[0].getMessage()
