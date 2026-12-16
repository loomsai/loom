"""skill.delete records the act, voids the revision at once and removes its rows after.

A delete writes its audit row, then a `delete` row (and an `archive` row when it stops
the skill being served), then starts one removal nobody waits for. These tests fail
when a number a deleted revision held is given again, when deleting the published
revision serves an older one, on the call or on its repeat after a removal that did
not start, when a delete un-archives a skill or changes what a skill it leaves alone
serves, when the state of a name saved again changes once the removal finishes, when
a failed audit insert leaves a skill row changed or a repeat writes a second audit
row, when a removal is started with no row left or beside one that is still running,
and when a delete says the text is gone while a row of it is in the table.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.identity.api.models_skills import SkillDeleteInput, SkillDeleteOutput
from server.identity.app.skill_delete import handle_skill_delete
from server.identity.app.skill_save import handle_skill_save, lease_name
from server.identity.domain.skill_delete import REVISION_ACTS
from server.identity.domain.skill_state import (
    ARCHIVED,
    PUBLISHED,
    UNPUBLISHED,
    SkillState,
    fold,
)
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

ADMIN = principal("admin", subject="ada@example.com", service_account=False)
NAME = "deploy-notes"
SHA = {n: f"{n}" * 64 for n in (1, 2, 3)}


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


async def _delete(revision: int = 0, name: str = NAME) -> SkillDeleteOutput:
    with acting_as(ADMIN):
        return await handle_skill_delete(
            SkillDeleteInput(org=ORG, namespace=NAMESPACE, name=name, revision=revision)
        )


def _answer(out: SkillDeleteOutput) -> tuple[int, bool, bool]:
    return out.deleted_revisions, out.archived, out.text_removed


def _state(store: Skills, name: str = NAME) -> SkillState:
    return fold([r for r in store.rows if r["name"] == name])


def _acts(store: Skills, name: str = NAME) -> list[tuple[int, str, int]]:
    rows = sorted((r for r in store.rows if r["name"] == name), key=lambda r: r["seq"])
    return [(r["seq"], r["act"], r["revision"]) for r in rows]


def _published_twice(store: Skills) -> None:
    """Revision 1 was published, then revision 2, which is the served one."""
    store.add(NAME, 1, "save", 1, SHA[1], content="first text")
    store.add(NAME, 2, "publish", 1, SHA[1])
    store.add(NAME, 3, "save", 2, SHA[2], content="second text")
    store.add(NAME, 4, "publish", 2, SHA[2])


async def test_skill_delete_numbers(store: Skills) -> None:
    """Fails when a save after deleting the latest revision reuses its number, when a
    save with the deleted number as `expected_revision` does not conflict, or when a
    name saved again after a whole-skill delete starts over at revision 1."""
    with acting_as(ADMIN):
        await handle_skill_save(save_input(folder()))
        await handle_skill_save(save_input(folder(body="Second."), 1))
    assert _answer(await _delete(2)) == (1, False, False)
    # The revision below is the latest again, with its own state.
    state = _state(store)
    assert (state.latest_revision, state.open_draft, state.next_revision) == (1, 1, 3)
    for finished in (False, True):
        if finished:
            store.finish()
        with acting_as(ADMIN):
            stale = await handle_skill_save(save_input(folder(body="Third."), 2))
        assert (stale.written, stale.conflict) == (False, True), finished
        assert stale.current is not None and stale.current.revision == 1
    with acting_as(ADMIN):
        third = await handle_skill_save(save_input(folder(body="Third."), 1))
    assert (third.written, third.revision) == (True, 3)
    assert _acts(store) == [(1, "save", 1), (3, "delete", 2), (4, "save", 3)]

    # The whole skill: one row is left, and the name starts above it.
    assert _answer(await _delete()) == (2, False, False)
    store.finish()
    assert _acts(store) == [(5, "delete", 3)]
    assert store.rows[-1]["content_sha256"] == ""
    assert _state(store).latest_revision == 0
    with acting_as(ADMIN):
        again = await handle_skill_save(save_input(folder(body="Fourth.")))
    assert (again.written, again.revision) == (True, 4)
    assert _acts(store)[-1] == (6, "save", 4)


async def test_skill_delete_never_serves_older(store: Skills) -> None:
    """Fails when deleting the published revision, with an older `publish` row in the
    table, serves anything: after the call, after a call whose removal was not
    queued, after its repeat, and after the removal finished."""
    _published_twice(store)
    store.removal_fails = True
    with pytest.raises(RuntimeError, match="not queued"), acting_as(ADMIN):
        await handle_skill_delete(
            SkillDeleteInput(org=ORG, namespace=NAMESPACE, name=NAME, revision=2)
        )
    # The acts landed before the removal was asked for: nothing is served.
    assert _acts(store)[-2:] == [(5, "delete", 2), (6, "archive", 2)]
    assert (_state(store).served, _state(store).state) == (None, ARCHIVED)

    store.removal_fails = False
    assert _answer(await _delete(2)) == (0, False, False)
    assert len(store.rows) == 6 and len(store.audit) == 1
    assert (_state(store).served, _state(store).state) == (None, ARCHIVED)
    store.finish()
    # Revision 1's `publish` row is still there, below the `archive` row that decides.
    assert _acts(store) == [(1, "save", 1), (2, "publish", 1), (5, "delete", 2), (6, "archive", 2)]
    state = _state(store)
    assert (state.served, state.state, state.latest_revision) == (None, ARCHIVED, 1)
    assert state.revisions[1].state == "withdrawn"
    assert _answer(await _delete(2)) == (0, False, True)


async def test_skill_delete_first_call_archives_a_served_skill(store: Skills) -> None:
    """Fails when the call that deletes the published revision, or the whole of a
    served skill, does not answer `archived` or leaves the skill served."""
    _published_twice(store)
    assert _answer(await _delete(2)) == (1, True, False)
    assert _state(store).served is None
    store.add("other-notes", 1, "save", 1, SHA[1])
    store.add("other-notes", 2, "publish", 1, SHA[1])
    assert _answer(await _delete(name="other-notes")) == (1, True, False)
    store.finish()
    assert _acts(store, "other-notes") == [(3, "delete", 1), (4, "archive", 1)]
    assert _state(store, "other-notes").latest_revision == 0


@pytest.mark.parametrize("revision", [1, 2])
async def test_skill_delete_keeps_archive(store: Skills, revision: int) -> None:
    """Fails when deleting any revision of an archived skill un-archives it."""
    store.add(NAME, 1, "save", 1, SHA[1])
    store.add(NAME, 2, "publish", 1, SHA[1])
    store.add(NAME, 3, "save", 2, SHA[2])
    store.add(NAME, 4, "archive", 1, SHA[1], note="retired")
    assert _answer(await _delete(revision)) == (1, False, False)
    store.finish()
    state = _state(store)
    assert (state.served, state.state) == (None, ARCHIVED)
    # The `archive` row and its note stay; the call wrote no second one.
    assert [(r["seq"], r["note"]) for r in store.rows if r["act"] == "archive"] == [(4, "retired")]


@pytest.mark.parametrize("revision", [1, 3])
async def test_skill_delete_leaves_served(store: Skills, revision: int) -> None:
    """Fails when deleting a draft (3) or a superseded revision (1) changes the served
    revision, archives the skill, or removes a row of another revision."""
    _published_twice(store)
    store.add(NAME, 5, "save", 3, SHA[3], content="third text")
    assert _answer(await _delete(revision)) == (1, False, False)
    for finished in (False, True):
        if finished:
            store.finish()
        state = _state(store)
        assert state.state == PUBLISHED and state.served is not None, finished
        assert (state.served.revision, state.served.content_sha256) == (2, SHA[2])
        assert sorted(state.revisions) == sorted({1, 2, 3} - {revision})
    assert "archive" not in {r["act"] for r in store.rows}
    kept = [a for a in _acts(store) if a[2] != revision]
    assert len(kept) == 5 - (2 if revision == 1 else 1)


async def test_skill_delete_audit_first(store: Skills) -> None:
    """Fails when a failing audit insert leaves `loom.skills` changed or starts a
    removal, when the audit row is written after a skill row, when it holds text or a
    note, or when a repeat of the delete writes a second audit row."""
    with acting_as(ADMIN):
        # A sentinel, so "nothing changed" is not an empty table read as empty.
        await handle_skill_save(save_input(folder("kept"), note="a note zq7"))
    _published_twice(store)
    before = [dict(r) for r in store.rows]
    store.audit_fails = True
    with pytest.raises(BackendUnavailableError, match="nothing was deleted"):
        await _delete(2)
    assert store.rows == before and store.removals == [] and store.audit == []

    store.audit_fails = False
    store.events.clear()
    assert _answer(await _delete(2)) == (1, True, False)
    assert store.events == ["audit", "insert", "remove"]
    assert store.claims[-1] == lease_name(ORG, NAMESPACE)
    [row] = store.audit
    assert row == {
        "event_type": "skill.delete",
        "org": ORG,
        "namespace": NAMESPACE,
        "actor": "human:ada@example.com",
        "subject": {
            "name": NAME,
            "revision": 2,
            "deleted_revisions": 1,
            "published_revision": 2,
            "published_content_sha256": SHA[2],
        },
    }
    # The repeat, while the removal runs and after it: the first row is the record.
    assert _answer(await _delete(2)) == (0, False, False)
    store.finish()
    assert _answer(await _delete(2)) == (0, False, True)
    assert len(store.audit) == 1
    # A delete that removes nothing published names no published revision.
    await _delete(name="kept")
    assert store.audit[-1]["subject"] == {"name": "kept", "revision": 0, "deleted_revisions": 1}
    assert "zq7" not in str(store.audit) and "second text" not in str(store.audit)


async def test_skill_delete_rows_hold_the_act_and_no_text(store: Skills) -> None:
    """Fails when a `delete` or `archive` row holds text, is filed under a user, or
    names another revision or hash than the one deleted; and when the `delete` row of
    a whole skill names a hash, or its `archive` row another revision than the served
    one, or a hash when the skill was archived and served nothing."""
    _published_twice(store)
    await _delete(2)
    await _delete()
    for row, act, seq, revision, sha in (
        (store.rows[-4], "delete", 5, 2, SHA[2]),
        (store.rows[-3], "archive", 6, 2, SHA[2]),
        # Revision 2 is the highest number any row holds; 1 is all that is left.
        (store.rows[-2], "delete", 7, 2, ""),
        # The skill was archived: the row that says so is above the removal.
        (store.rows[-1], "archive", 8, 2, ""),
    ):
        assert (row["seq"], row["act"], row["revision"]) == (seq, act, revision)
        assert row["content_sha256"] == sha
        assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
        assert (row["actor"], row["source_class"]) == ("human:ada@example.com", "asserted")
        assert (row["content"], row["files"], row["note"], row["description"]) == ("", {}, "", "")
    store.add("other-notes", 1, "save", 1, SHA[1])
    store.add("other-notes", 2, "publish", 1, SHA[1])
    store.add("other-notes", 3, "save", 2, SHA[2])
    await _delete(name="other-notes")
    delete, archive = store.rows[-2:]
    assert (delete["act"], delete["revision"], delete["content_sha256"]) == ("delete", 2, "")
    assert (archive["act"], archive["revision"], archive["content_sha256"]) == (
        "archive",
        1,
        SHA[1],
    )


async def test_skill_delete_of_nothing_writes_nothing(store: Skills) -> None:
    """Fails when a delete of a skill that does not exist, of a revision that was never
    saved, or of a skill every revision of which was deleted writes a row, an audit row
    or a removal, or when the last of them says the text is gone while the removal of
    a revision still runs."""
    with acting_as(ADMIN):
        await handle_skill_save(save_input(folder()))
    before = [dict(r) for r in store.rows]
    assert _answer(await _delete(name="no-such-skill")) == (0, False, True)
    assert _answer(await _delete(7)) == (0, False, True)
    assert store.rows == before and store.audit == [] and store.removals == []
    await _delete(1)
    for finished in (False, True):
        if finished:
            store.finish()
        rows = [dict(r) for r in store.rows]
        # The `save` row of revision 1 is in the table until its removal finishes.
        assert _answer(await _delete()) == (0, False, finished), finished
        assert store.rows == rows and len(store.audit) == 1 and len(store.removals) == 1


async def test_skill_delete_of_the_whole_skill_restarts_each_revisions_removal(
    store: Skills,
) -> None:
    """Fails when a delete of the whole skill, after its revisions were deleted by
    number, says the text is gone while a row of one is in the table, leaves such a
    row with no removal running, or starts a second removal beside one that runs:
    with no `delete` row of the whole skill, and above one."""
    with acting_as(ADMIN):
        await handle_skill_save(save_input(folder()))
        await handle_skill_save(save_input(folder(body="Second."), 1))
    await _delete(1)
    await _delete(2)
    started = [(1, 3), (2, 4)]
    assert [(r["revision"], r["seq"]) for r in store.removals] == started
    # The removal of revision 1 was killed; the one of revision 2 runs.
    del store.running[0]
    assert _answer(await _delete()) == (0, False, False)
    assert [(r["revision"], r["seq"]) for r in store.removals] == [*started, (1, 3)]
    assert store.removals[-1]["acts"] == REVISION_ACTS
    store.finish()
    # The `delete` rows stay: they keep the next save above both numbers.
    assert _acts(store) == [(3, "delete", 1), (4, "delete", 2)]
    assert _answer(await _delete()) == (0, False, True)
    assert len(store.removals) == 3 and len(store.audit) == 2

    # A name saved again above the `delete` row of the whole skill, then deleted by
    # number: that row's removal is done, and the revision's is not.
    store.add("other-notes", 1, "save", 1, SHA[1])
    await _delete(name="other-notes")
    store.finish()
    store.add("other-notes", 3, "save", 2, SHA[2], content="second text")
    await _delete(2, name="other-notes")
    assert _acts(store, "other-notes") == [(2, "delete", 1), (3, "save", 2), (4, "delete", 2)]
    assert _answer(await _delete(name="other-notes")) == (0, False, False)
    store.running.clear()
    assert _answer(await _delete(name="other-notes")) == (0, False, False)
    assert [(r["revision"], r["seq"]) for r in store.removals[-2:]] == [(2, 4), (2, 4)]
    store.finish()
    assert _acts(store, "other-notes") == [(2, "delete", 1), (4, "delete", 2)]
    assert _answer(await _delete(name="other-notes")) == (0, False, True)


@pytest.mark.parametrize(
    ("acts", "by_number", "state", "archived"),
    [
        # Never decided.
        ([(1, "save", 1)], 0, UNPUBLISHED, False),
        # Served when it was deleted.
        ([(1, "save", 1), (2, "publish", 1)], 0, ARCHIVED, True),
        # Archived, and nothing served.
        ([(1, "save", 1), (2, "publish", 1), (3, "archive", 1)], 0, ARCHIVED, False),
        # Its served revision was deleted by number first, which archived it.
        ([(1, "save", 1), (2, "save", 2), (3, "publish", 2)], 2, ARCHIVED, False),
    ],
)
async def test_a_name_saved_after_a_whole_skill_delete_reads_one_state(
    store: Skills, acts: list[tuple[int, str, int]], by_number: int, state: str, archived: bool
) -> None:
    """Fails when the state of a name saved again after a delete of the whole skill
    changes once the removal finishes: a skill that was served or archived reads
    `archived`, and one that was neither reads `unpublished`."""
    for seq, act, revision in acts:
        store.add(NAME, seq, act, revision, SHA[revision])
    if by_number:
        await _delete(by_number)
    assert _answer(await _delete()) == (1, archived, False)
    with acting_as(ADMIN):
        again = await handle_skill_save(save_input(folder()))
    assert again.written
    for finished in (False, True):
        if finished:
            store.finish()
        found = _state(store)
        assert (found.state, found.served, found.latest_revision) == (
            state,
            None,
            again.revision,
        ), finished


async def test_skill_delete_statement_is_issued_once(store: Skills) -> None:
    """Fails when a removal is started with no row left to remove, when a repeat starts
    a second one beside the one still running, when a repeat while rows remain answers
    `text_removed`, or when the removal names a row it must leave: one at or above the
    `delete` row, or an `archive` or `delete` row of a revision delete."""
    _published_twice(store)
    store.add(NAME, 5, "archive", 2, SHA[2], note="paused")
    store.add(NAME, 6, "publish", 2, SHA[2])
    assert _answer(await _delete(2)) == (1, True, False)
    removal: dict[str, Any] = {
        "org": ORG,
        "namespace": NAMESPACE,
        "name": NAME,
        "seq": 7,
        "revision": 2,
        "acts": REVISION_ACTS,
    }
    assert store.removals == [removal] and REVISION_ACTS == ("save", "publish", "reject")
    # A repeat while the removal runs: rows remain, and no second removal.
    assert _answer(await _delete(2)) == (0, False, False)
    assert store.removals == [removal]
    store.finish()
    assert _acts(store) == [
        (1, "save", 1),
        (2, "publish", 1),
        (5, "archive", 2),
        (7, "delete", 2),
        (8, "archive", 2),
    ]
    # A repeat after it finished: nothing is left, and nothing is issued.
    assert _answer(await _delete(2)) == (0, False, True)
    assert store.removals == [removal]

    # The whole skill: every row below its `delete` row, and that row stays, with the
    # `archive` row the call wrote above it for a skill that was archived.
    assert _answer(await _delete()) == (1, False, False)
    whole = {**removal, "seq": 9, "revision": 0}
    assert store.removals == [removal, whole]
    assert _answer(await _delete()) == (0, False, False)
    store.finish()
    assert _acts(store) == [(9, "delete", 2), (10, "archive", 2)]
    assert _answer(await _delete()) == (0, False, True)
    assert store.removals == [removal, whole]


async def test_skill_delete_restarts_a_removal_that_is_gone(store: Skills) -> None:
    """Fails when a repeat that finds rows left and no removal running starts none: a
    removal that was never queued, or one an operator killed, would leave the text."""
    _published_twice(store)
    await _delete(1)
    store.running.clear()
    assert _answer(await _delete(1)) == (0, False, False)
    assert [r["seq"] for r in store.removals] == [5, 5]
    store.finish()
    assert _answer(await _delete(1)) == (0, False, True)
    assert _state(store).served is not None and _state(store).served.revision == 2


def test_skill_delete_is_an_administrators_op_with_its_own_rate_class() -> None:
    """Fails when the op is admitted below ADMIN, when the transport also writes an
    audit row for it (a second, fail-open one), when it shares a rate bucket with the
    ops filed under `default`, or when its bucket admits more than ten in a burst and
    one a minute after."""
    from server.core.ratelimit import DEFAULT_LIMITS, Limit, op_class_for
    from server.operations.base import Role
    from server.operations.dashboard import NOT_IN_DASHBOARD
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["skill.delete"]
    assert (op.required_role, op.idempotent, op.audit) == (Role.ADMIN, True, False)
    assert (op.maturity, op.read_only, op.budget_p99_ms) == ("experimental", False, 600)
    assert op_class_for("skill.delete") == "skill.delete"
    assert DEFAULT_LIMITS["skill.delete"] == Limit(capacity=10, rate=1 / 60)
    # The Skills page's delete dialog calls it.
    assert "dashboard" in op.reach and "skill.delete" not in NOT_IN_DASHBOARD
