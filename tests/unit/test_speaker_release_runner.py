"""The speaker release runner: once a legal hold is released, `erase_released` erases what
the hold kept, by the entry's person and choices, and answers `ReleaseLeft` for what it
could not finish, so those wait rows stay waiting.

A defect these fail on: a runner hold_waits does not find, a document still held or
conflicted twice reported done, a narrowed label or a kept title erased, a decision
outside the entry's reach purged, a document rewritten or reported done before its
quoting decisions are confirmed purged, a key an unconfirmed purge left that no later
pass purges (its head is gone, so no read finds it again), also once a namespace erasure
removed the entry, a deleted document whose removal a hold deferred purged, and a silent
attendee left on a document reported done.
"""

from __future__ import annotations

import inspect
import re
from typing import Any

import pytest

from server.erasure.app import hold_waits, speaker_entries, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.store.speaker_items import key_text
from server.knowledge.app import removal_requests
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.speaker_text import PLACEHOLDER
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import BEN, DEMO, NS, ORG, SHIP, World

PLANNING = "zoom://acme/meetings/planning"
STANDUP = "zoom://acme/meetings/standup"
ENTRY = speaker_entries.entry_id_of(sw.ERASURE_ID, NS)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


def _entry(monkeypatch: pytest.MonkeyPatch, entry: sm.SuppressionEntry | None) -> None:
    async def read(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        assert entry_id == ENTRY
        return entry

    monkeypatch.setattr(speaker_entries, "entry", read)


def _scope(**req: Any) -> str:
    reach = req.pop("reach", "scope")
    return sw.stored(sw.request(**req), reach=reach)


async def _release(world: World, *uris: str) -> list[str]:
    """The addresses the runner leaves waiting."""
    rows = world.rows(uris, ENTRY)
    try:
        await speaker_saga.erase_released(ORG, NS, list(uris), erasure_id=sw.ERASURE_ID, rows=rows)
    except hold_waits.ReleaseLeft as e:
        return sorted(e.left)
    return []


def test_the_runner_is_registered_and_hold_waits_does_not_import_the_saga() -> None:
    runner = hold_waits.RELEASE_RUNNERS["speaker"]
    assert runner.run is speaker_saga.erase_released
    assert runner.finished is removal_requests.after_waits_done
    assert "server.erasure.app.speaker_saga" in hold_waits.RUNNER_MODULES
    imports = re.findall(r"^\s*(?:from|import) .*$", inspect.getsource(hold_waits), re.M)
    assert not [line for line in imports if "speaker_saga" in line]


async def test_a_released_meeting_is_erased_with_its_quoting_decisions_and_versions(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.stored_keys.add(d.key)
    assert await _release(world, PLANNING) == []
    head = world.head(PLANNING)
    assert SHIP not in head.text and DEMO in head.text and PLACEHOLDER in head.text
    assert world.purged_keys == [[d.key]]
    assert world.below[(NS, PLANNING)] == 0
    assert world.calls.index("purge_decisions") < world.calls.index(f"rewrite:{PLANNING}")


async def test_a_removed_entry_erases_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, None)
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    assert await _release(world, PLANNING) == []
    assert world.rewritten == [] and world.calls == []


async def test_a_missing_entry_still_purges_the_keys_its_rows_name_in_other_namespaces(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace erasure removes the entry with its namespace's rows, not a quoting
    decision of the entry's org-wide reach that an earlier purge left unconfirmed."""
    _entry(monkeypatch, None)
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    key = sw.decision("k1", PLANNING, ns="repo").key
    world.stored_keys.add(key)
    world.unconfirmed.add(key)
    world.rows([PLANNING, STANDUP], ENTRY)[0]["decision_keys"] = [key_text(key)]
    assert await _release(world, PLANNING, STANDUP) == [PLANNING]
    world.unconfirmed.clear()
    assert await _release(world, PLANNING, STANDUP) == []
    assert world.purged_keys == [[key], [key]]
    assert world.rewritten == [] and not world.stored_keys


async def test_a_document_still_held_waits(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    world.holds[(NS, PLANNING)] = (8,)
    assert await _release(world, PLANNING) == [PLANNING]
    assert world.rewritten == []


async def test_a_narrowed_label_and_a_kept_title_stay(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = _scope(
        names=["Ana Ruiz", "Ana R."], retitle_later=True, titles={NS: {PLANNING: "keep"}}
    )
    selected = {address_sha256(PLANNING): frozenset({person_hash(ORG, "name", "Ana Ruiz")})}
    _entry(monkeypatch, sw.entry_of(scope, selected=selected))
    other = "The budget goes to the board next week for approval"
    world.add(
        sw.meeting(
            PLANNING,
            [("Ana Ruiz", SHIP), ("Ana R.", other), ("Ben Ode", DEMO)],
            title="1:1 Ana Ruiz",
        )
    )
    assert await _release(world, PLANNING) == []
    head = world.head(PLANNING)
    assert SHIP not in head.text
    assert f"Ana R.: {other}" in head.text
    assert head.row.title == "1:1 Ana Ruiz"


async def test_a_decision_outside_the_entrys_reach_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    here, there = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING, ns="repo")
    world.quoting[PLANNING] = [here, there]
    assert await _release(world, PLANNING) == []
    assert world.purged_keys == [[here.key]]


async def test_decisions_left_unconfirmed_are_purged_again_by_key_before_the_text_goes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first purge deletes the decision's head, so the next pass cannot find it
    again: the key it wrote on the wait row before that purge is purged again, and only
    then is the text rewritten and the row done."""
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.stored_keys.add(d.key)
    world.unconfirmed.add(d.key)
    assert await _release(world, PLANNING) == [PLANNING]
    assert world.rewritten == []
    assert world.wait_rows[PLANNING]["decision_keys"] == [key_text(d.key)]
    assert world.calls.index("wait_row") < world.calls.index("purge_decisions")
    assert await _release(world, PLANNING) == [PLANNING]
    world.unconfirmed.clear()
    assert await _release(world, PLANNING) == []
    assert world.purged_keys == [[d.key], [d.key], [d.key]]
    assert world.rewritten == [PLANNING]
    assert not world.stored_keys
    assert len(world.wait_writes) == 1  # a key already on the row is not written again


async def test_a_document_purged_whole_since_still_has_its_recorded_decisions_purged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    key = sw.decision("k1", PLANNING).key
    world.stored_keys.add(key)
    world.unconfirmed.add(key)
    world.rows([PLANNING], ENTRY)[0]["decision_keys"] = [key_text(key)]
    assert await _release(world, PLANNING) == [PLANNING]
    world.unconfirmed.clear()
    assert await _release(world, PLANNING) == []
    assert world.purged_keys == [[key], [key]]


async def test_a_second_conflict_leaves_that_document_and_erases_the_other(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(
        sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]),
        sw.meeting(STANDUP, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]),
    )
    world.conflicts[PLANNING] = 2
    assert await _release(world, PLANNING, STANDUP) == [PLANNING]
    assert world.rewritten == [STANDUP]


async def test_a_silent_attendee_is_taken_off_and_the_row_is_done(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    silent = sw.meeting(STANDUP, [("Ben Ode", DEMO)])
    world.add(silent)
    assert await _release(world, STANDUP) == []
    head = world.head(STANDUP)
    assert head.text == silent.text
    assert head.turn_map.participants == (BEN,)


async def test_a_deleted_document_is_removed_for_good_unless_a_hold_defers_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(
        sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]),
        sw.meeting(STANDUP, [("Ana Ruiz", SHIP)]),
        deleted=True,
    )
    world.deferred.add(STANDUP)
    assert await _release(world, PLANNING, STANDUP) == [STANDUP]
    assert (NS, PLANNING) not in world.gone
    assert (NS, STANDUP) in world.gone
    assert [c for c in world.calls if c.startswith("purge_deleted")] == [
        "purge_deleted:" + PLANNING
    ]


async def test_document_residue_flags_a_returned_turn_and_a_row_below_the_head(
    world: World,
) -> None:
    se = sw.entry_of(_scope())
    nameless = sw.Participant("Ana Ruiz", "", "")
    back = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)], participants=(nameless,))
    clean = sw.meeting(STANDUP, [("Ben Ode", DEMO)], participants=(BEN,))
    world.add(back, clean)
    removed = {PLANNING: frozenset(sm.removed_turn_keys(back.turn_map, back.text, (1,)))}
    assert await speaker_saga.document_residue(ORG, NS, se, [PLANNING, STANDUP], removed) == {
        PLANNING
    }
    world.below[(NS, STANDUP)] = 1
    assert await speaker_saga.document_residue(ORG, NS, se, [STANDUP], {}) == {STANDUP}
