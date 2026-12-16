"""skill.save refuses what a namespace's bounds do not hold.

A namespace holds at most 200 skills, a skill at most 500 saved revisions, and a
namespace at most 20 open drafts saved by service accounts; a service account never
replaces an open draft a person saved. Each refusal names its bound and writes nothing.
A service-account refusal calls the draft open, never waiting: nothing reviews a draft.
These tests fail when the 201st skill, the 501st revision, a service account's save
over a person's open draft, or its 21st open draft is written, and when a deleted
skill or revision still counts under its bound.
"""

from __future__ import annotations

import pytest

from server.identity.app.skill_save import handle_skill_save
from server.identity.domain import skill_drafts
from tests.unit import skill_store
from tests.unit.principals import acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
ROBOT = principal("writer", subject="sa:robot")
SHA = "a" * 64


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


async def _refused(store: Skills, auth: object, code: str, expected: int = 0) -> str:
    before = len(store.rows)
    with acting_as(auth):  # type: ignore[arg-type]
        out = await handle_skill_save(save_input(folder(), expected))
    assert (out.written, out.conflict) == (False, False)
    assert [r.code for r in out.refusals] == [code]
    assert len(store.rows) == before
    return out.refusals[0].message


async def test_the_201st_skill_is_refused_and_a_revision_of_a_held_one_is_not(
    store: Skills,
) -> None:
    for i in range(skill_drafts.SKILLS_MAX):
        store.add(f"skill-{i}", 1, "save", 1, SHA)
    message = await _refused(store, ALICE, "skills_max")
    assert "200 skills" in message and "`skill.delete`" in message
    # A skill the namespace holds takes another revision at the bound.
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(folder("skill-0"), 1))
    assert (out.written, out.revision) == (True, 2)


async def test_a_deleted_skill_frees_room_under_the_skill_bound(store: Skills) -> None:
    """A skill whose every revision is void does not exist, so it does not count."""
    for i in range(skill_drafts.SKILLS_MAX):
        store.add(f"skill-{i}", 1, "save", 1, SHA)
    store.add("skill-0", 2, "delete", 1, "")
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(folder()))
    assert out.written


async def test_the_501st_saved_revision_of_a_skill_is_refused(store: Skills) -> None:
    for i in range(1, skill_drafts.SAVES_MAX + 1):
        store.add("deploy-notes", i, "save", i, f"{i:064x}")
    message = await _refused(store, ALICE, "revisions_max", expected=skill_drafts.SAVES_MAX)
    assert "500 saved revisions" in message and "`skill.delete`" in message


async def test_a_deleted_revision_frees_room_under_the_revision_bound(store: Skills) -> None:
    """A void revision does not count, and its `save` row is still in the table: the
    room is free at the `delete` row, not when the removal finishes."""
    most = skill_drafts.SAVES_MAX
    for i in range(1, most + 1):
        store.add("deploy-notes", i, "save", i, f"{i:064x}")
    store.add("deploy-notes", most + 1, "delete", 7, f"{7:064x}")
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(folder(body="One more."), most))
    assert (out.written, out.revision) == (True, most + 1)
    # The skill holds 500 revisions again, in 501 `save` rows.
    await _refused(store, ALICE, "revisions_max", expected=most + 1)
    # The whole skill deleted: the name starts again, above every number given.
    store.add("deploy-notes", most + 3, "delete", most + 1, "")
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(folder()))
    assert (out.written, out.revision) == (True, most + 2)


async def test_a_service_account_does_not_replace_a_persons_open_draft(store: Skills) -> None:
    with acting_as(ALICE):
        await handle_skill_save(save_input(folder(body="Alice's draft.")))
    message = await _refused(store, ROBOT, "person_draft_open", expected=1)
    assert "a person saved the open draft" in message and "wait" not in message
    # A person replaces it, and a service account replaces its own draft.
    with acting_as(ALICE):
        assert (await handle_skill_save(save_input(folder(body="Again."), 1))).written
    with acting_as(ROBOT):
        own = await handle_skill_save(save_input(folder("robot-notes")))
        again = await handle_skill_save(save_input(folder("robot-notes", "v2"), 1))
    assert own.written and again.written


async def test_a_service_account_saves_over_a_persons_decided_revision(store: Skills) -> None:
    """Only an open draft is protected: a rejected revision is not one."""
    with acting_as(ALICE):
        first = await handle_skill_save(save_input(folder()))
    store.add("deploy-notes", 2, "reject", 1, first.content_sha256)
    with acting_as(ROBOT):
        out = await handle_skill_save(save_input(folder(body="A fix."), 1))
    assert out.written


async def test_the_21st_open_draft_of_service_accounts_is_refused(store: Skills) -> None:
    for i in range(skill_drafts.SERVICE_DRAFTS_MAX):
        store.add(f"skill-{i}", 1, "save", 1, SHA, actor="process:sa:robot")
    message = await _refused(store, ROBOT, "service_drafts_max")
    assert "20 open drafts saved by service accounts" in message and "wait" not in message
    # A person's save is not bound by it.
    with acting_as(ALICE):
        assert (await handle_skill_save(save_input(folder()))).written


async def test_a_decided_or_a_persons_draft_does_not_count_as_a_service_draft(
    store: Skills,
) -> None:
    for i in range(skill_drafts.SERVICE_DRAFTS_MAX):
        store.add(f"skill-{i}", 1, "save", 1, SHA, actor="process:sa:robot")
    # One of the twenty is rejected, so nineteen are open.
    store.add("skill-0", 2, "reject", 1, SHA)
    store.add("by-a-person", 1, "save", 1, SHA, actor="human:alice@example.com")
    with acting_as(ROBOT):
        out = await handle_skill_save(save_input(folder()))
    assert out.written
