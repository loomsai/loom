"""A draft's answer says when the grants name nobody who may publish it.

`no_publisher` on `skill.save`, `skill.fork` and `skill.get` is `sign_in_off` on a
server without sign-in that has no single user, `no_other_admin` when no live admin
grant of the namespace names someone other than the draft's contributors, and empty
otherwise. It is a hint: it is computed only for a draft, after the namespace's claim is
released, and a grants read that fails leaves the answer without it. Each test says in
its docstring which defect fails it.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.identity.api.models_skills import SkillGetInput, SkillGetOutput, SkillSaveOutput
from server.identity.app.skill_fork import handle_skill_fork
from server.identity.app.skill_save import handle_skill_save
from server.identity.app.skills import handle_skill_get
from server.identity.domain.skill_decide import NO_OTHER_ADMIN, SIGN_IN_OFF, no_publisher
from tests.unit import single_user, skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import ORIGINAL, Skills, folder, fork_input, save_input

BOTH = (NAMESPACE, ORIGINAL)
ALICE = principal("writer", subject="alice@example.com", service_account=False, namespaces=BOTH)
BOB = principal("writer", subject="bob@example.com", service_account=False)
# A token Alice minted for a job: its subject is the job's, its creator is Alice.
JOB = principal("writer", subject="sa:nightly", creator="Alice@Example.com")
VIEWER = principal("viewer", subject="vera@example.com", service_account=False)
NAME = "deploy-notes"


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


async def _save(auth: AuthInfo, body: str = "one", expected: int = 0) -> SkillSaveOutput:
    with acting_as(auth):
        return await handle_skill_save(save_input(folder(body=body), expected))


async def _get(auth: AuthInfo, revision: int = 0, **fields: Any) -> SkillGetOutput:
    with acting_as(auth):
        return await handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name=NAME, revision=revision, **fields)
        )


def test_no_publisher_is_pure_and_total() -> None:
    """Fails when sign-in off answers anything but its code whatever the count, when a
    count of 0 with sign-in answers no code, or when one other grant still answers
    one."""
    assert [no_publisher(False, n) for n in (0, 1, 7)] == [SIGN_IN_OFF] * 3
    assert no_publisher(True, 0) == NO_OTHER_ADMIN
    assert [no_publisher(True, n) for n in (1, 7)] == ["", ""]
    assert (SIGN_IN_OFF, NO_OTHER_ADMIN) == ("sign_in_off", "no_other_admin")


async def test_save_answers_sign_in_off_without_sign_in(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the code is empty on a server without sign-in that others reach, or
    when a grants statement is issued there."""
    single_user.serve(monkeypatch, bind_host="0.0.0.0")
    out = await _save(ALICE)
    assert (out.written, out.no_publisher) == (True, SIGN_IN_OFF)
    assert (await _get(ALICE, 1)).no_publisher == SIGN_IN_OFF
    assert store.admins_asked == []


async def test_the_single_user_of_a_local_server_is_answered_no_code(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the one user of a server only this machine reaches, who publishes its
    own drafts, is told that nobody can, or when a grant is read for it."""
    single_user.serve(monkeypatch)
    out = await _save(ALICE)
    assert (out.written, out.no_publisher) == (True, "")
    assert (await _get(ALICE, 1)).no_publisher == ""
    assert store.admins_asked == []


async def test_the_count_excludes_the_revisions_contributors_whatever_their_case(
    store: Skills,
) -> None:
    """Fails when the author's own grant, or the grant of the principal that created the
    author's token, counts as another administrator, or when the count is asked to
    leave out anyone but the written row's contributors."""
    store.admins = ["SA:Nightly", "alice@example.com"]
    out = await _save(JOB)
    assert (out.written, out.no_publisher) == (True, NO_OTHER_ADMIN)
    assert store.admins_asked == [(("sa:nightly", "Alice@Example.com"), False)]
    # Bob saves on top of the job's draft: the draft has three contributors, and the
    # count leaves out all of them.
    store.admins.append("Bob@example.com")
    again = await _save(BOB, "two", 1)
    assert (again.written, again.no_publisher) == (True, NO_OTHER_ADMIN)
    assert store.admins_asked[-1][0] == ("sa:nightly", "Alice@Example.com", "bob@example.com")
    store.admins.append("carol@example.com")
    assert (await _get(BOB, 2)).no_publisher == ""


async def test_get_of_a_draft_answers_the_code_to_its_writer(store: Skills) -> None:
    """Fails when a writer's read of a draft carries no code while only its author
    holds an admin grant, when the code stays once another administrator holds one, or
    when a reader below writer is answered the draft or a count is made for it."""
    store.admins = ["alice@example.com"]
    await _save(ALICE)
    asked = len(store.admins_asked)
    got = await _get(BOB, 1)
    assert (got.revision_state, got.no_publisher) == ("draft", NO_OTHER_ADMIN)
    assert store.admins_asked[asked:] == [(("alice@example.com",), False)]
    store.admins.append("bob@example.com")
    assert (await _get(BOB, 1)).no_publisher == ""
    asked = len(store.admins_asked)
    hidden = await _get(VIEWER, 1)
    assert (hidden.found, hidden.no_publisher) == (False, "")
    assert store.admins_asked[asked:] == []


async def test_get_of_a_published_revision_reads_no_grants(store: Skills) -> None:
    """Fails when the count runs on a session's fetch of the published revision, on a
    rejected revision, on an answer with no revision or on a built-in."""
    first = await _save(ALICE)
    store.add(NAME, 2, "publish", 1, first.content_sha256)
    second = await _save(ALICE, "two", 1)
    store.add(NAME, 4, "reject", 2, second.content_sha256)
    asked = len(store.admins_asked)
    for auth, revision in ((VIEWER, 0), (ALICE, 1), (ALICE, 2), (ALICE, 0)):
        got = await _get(auth, revision)
        assert (got.found, got.no_publisher) == (True, ""), (auth.subject, revision)
    assert (await _get(ALICE, 2)).revision_state == "rejected"
    store.rows.clear()
    await _save(ALICE)
    asked_after_save = len(store.admins_asked)
    # Nothing is published and no revision is named: the skill, and no revision.
    bare = await _get(ALICE)
    assert (bare.found, bare.revision, bare.no_publisher) == (True, 0, "")
    assert (await _get(ALICE, kind="builtin")).no_publisher == ""
    assert asked_after_save == asked + 1 and len(store.admins_asked) == asked_after_save


async def test_the_count_runs_after_the_lease_is_released(store: Skills) -> None:
    """Fails when the grants statement is issued while the namespace's claim is held,
    where it would keep the next writer waiting."""
    out = await _save(ALICE)
    assert out.written and store.claims
    assert store.admins_asked == [(("alice@example.com",), False)]


async def test_a_save_that_wrote_nothing_answers_no_code(store: Skills) -> None:
    """Fails when unchanged files, a conflict or a refused folder answers a code or
    reads a grant: the hint is of the draft a call wrote."""
    await _save(ALICE)
    asked = len(store.admins_asked)
    unchanged = await _save(ALICE, "one", 1)
    conflict = await _save(BOB, "two", 0)
    with acting_as(ALICE):
        refused = await handle_skill_save(save_input(folder(name="Not A Name"), 0))
    assert (unchanged.written, unchanged.conflict, unchanged.refusals) == (False, False, [])
    assert (conflict.written, conflict.conflict) == (False, True)
    assert not refused.written and refused.refusals
    assert [o.no_publisher for o in (unchanged, conflict, refused)] == ["", "", ""]
    assert len(store.admins_asked) == asked


async def test_a_fork_answers_the_code_as_a_save_does(store: Skills) -> None:
    """Fails when a fork that wrote a draft answers no code, when its count leaves out
    anyone but the fork's own contributors, or when a fork that wrote nothing answers
    one."""
    store.original(folder(), contributors=["olga@example.com"])
    store.admins = ["alice@example.com"]
    with acting_as(ALICE):
        out = await handle_skill_fork(fork_input(NAME))
    assert (out.written, out.no_publisher) == (True, NO_OTHER_ADMIN)
    assert store.admins_asked == [(("alice@example.com",), False)]
    with acting_as(ALICE):
        same = await handle_skill_fork(fork_input(NAME, 1))
    assert (same.written, same.no_publisher) == (False, "")
    assert len(store.admins_asked) == 1
    # The original's contributor saved no part of the fork: her grant clears the code.
    store.admins.append("olga@example.com")
    assert (await _get(ALICE, 1)).no_publisher == ""


async def test_save_is_answered_written_when_the_grants_read_fails(store: Skills) -> None:
    """Fails when a save whose row is written answers an error because the grants could
    not be read, or answers a code it did not compute."""
    store.admins_fail = True
    out = await _save(ALICE)
    assert (out.written, out.revision, out.revision_state, out.no_publisher) == (
        True,
        1,
        "draft",
        "",
    )
    assert [row["act"] for row in store.rows] == ["save"]
    assert len(store.admins_asked) == 1


async def test_get_is_answered_when_the_grants_read_fails(store: Skills) -> None:
    """Fails when a read of a draft answers an error, or a code, because the grants
    could not be read."""
    await _save(ALICE)
    store.admins_fail = True
    got = await _get(ALICE, 1)
    assert (got.found, got.revision_state, got.no_publisher) == (True, "draft", "")
    assert got.unserved_content
