"""skill.fork copies the published revision of another namespace's skill into the
caller's namespace as a draft that records where it came from.

The caller reads `ORIGINAL` and writes `NAMESPACE`. The copy holds the original's bytes
under the target namespace's rules, an original that cannot be forked answers one 404,
and only a reader of the original is told which skill a fork came from. Each test says
in its docstring which defect fails it.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import LoomServerError, NotFoundError, OverloadedError, ValidationError
from server.identity.api.models_skills import (
    SkillFile,
    SkillForkOutput,
    SkillGetInput,
    SkillGetOutput,
)
from server.identity.app import skill_fork
from server.identity.app.skill_fork import fork_audit_subject, handle_skill_fork
from server.identity.app.skill_save import handle_skill_save, lease_name
from server.identity.app.skills import handle_skill_get
from server.identity.domain import skill_decide, skill_drafts
from server.identity.domain.skill_format import NAMESPACE_TOKEN, content_sha256
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import ORIGINAL, Skills, folder, fork_input, save_input

BOTH = (NAMESPACE, ORIGINAL)
ALICE = principal("writer", subject="alice@example.com", service_account=False, namespaces=BOTH)
BOB = principal("writer", subject="bob@example.com", service_account=False, namespaces=BOTH)
ROBOT = principal("writer", subject="sa:robot", namespaces=BOTH)
# A writer of the target with no role on the namespace that holds the original.
OUTSIDER = principal("writer", subject="olga@example.com", service_account=False)
NAME = "deploy-notes"
SHA = "a" * 64


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


def _target(store: Skills) -> list[dict[str, Any]]:
    return [row for row in store.rows if row["namespace"] == NAMESPACE]


async def _fork(auth: AuthInfo, expected_revision: int = 0, **fields: Any) -> SkillForkOutput:
    with acting_as(auth):
        return await handle_skill_fork(fork_input(NAME, expected_revision, **fields))


async def _get(auth: AuthInfo, revision: int = 0) -> SkillGetOutput:
    with acting_as(auth):
        return await handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name=NAME, revision=revision)
        )


async def test_fork_writes_a_draft_with_the_originals_hash(store: Skills) -> None:
    """Fails when the draft's hash differs from the original's published hash, the
    row's class is not `imported`, its `origin` holds anything but `forked_from`, or
    anything else of the original's row is copied."""
    files = folder()
    sha = store.original(
        files,
        actor="human:olga@example.com",
        note="the original's note",
        origin=json.dumps({"source": {"repo": "example.test/platform", "path": "", "commit": ""}}),
        contributors=["olga@example.com"],
    )
    out = await _fork(ALICE, note="for the apps team")
    lineage = {"namespace": ORIGINAL, "name": NAME, "revision": 1, "content_sha256": sha}
    assert (out.written, out.conflict, out.revision, out.revision_state) == (
        True,
        False,
        1,
        "draft",
    )
    assert (out.namespace, out.name, out.content_sha256) == (NAMESPACE, NAME, sha)
    assert out.forked_from is not None and out.forked_from.model_dump() == lineage
    assert store.claims == [lease_name(ORG, NAMESPACE)]
    [row] = _target(store)
    assert (row["seq"], row["act"], row["revision"], row["content_sha256"]) == (1, "save", 1, sha)
    assert row["content"] == files[0].text and row["files"] == {"reference.md": files[1].text}
    assert content_sha256([("SKILL.md", row["content"]), *row["files"].items()]) == sha
    assert (row["actor"], row["source_class"]) == ("human:alice@example.com", "imported")
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    assert json.loads(row["origin"]) == {"forked_from": lineage}
    assert (row["note"], row["contributors"]) == ("for the apps team", ["alice@example.com"])
    assert row["description"] == "How this team deploys." and row["listed"] == 1
    assert row["op_names"] == ["memory.search"]
    # The fork is the target's draft: nothing of it is served.
    assert [r["act"] for r in _target(store)] == ["save"]


async def test_fork_answers_missing_for_each_unreadable_original(store: Skills) -> None:
    """Fails when any of the five answers differs from the others in status, code or
    message, or a row is written."""
    answers = []

    async def refused(auth: AuthInfo) -> None:
        with pytest.raises(NotFoundError) as caught:
            await _fork(auth)
        answers.append((caught.value.status_code, caught.value.code, caught.value.message))
        assert _target(store) == []
        store.rows.clear()

    # No viewer role on the namespace that holds a published skill of the name.
    store.original(folder())
    await refused(OUTSIDER)
    assert store.read == [], "the original was read before the role was checked"
    # No skill of that name.
    store.original(folder("other-notes"), name="other-notes")
    await refused(ALICE)
    # A draft and no published revision.
    store.original(folder(), published=False)
    await refused(ALICE)
    # Published, then archived.
    sha = store.original(folder())
    store.add(NAME, 3, "archive", 1, sha, namespace=ORIGINAL)
    await refused(ALICE)
    # A namespace of another kind holds no skill row: the answer of an absent name.
    await refused(ALICE)

    assert len(answers) == 5 and len(set(answers)) == 1
    status, code, message = answers[0]
    assert (status, code) == (404, "RESOURCE_NOT_FOUND")
    assert message == (
        f"No published skill {NAME} in {ORIGINAL} that this token reads. It may not exist, "
        "may have no published revision, may be in a namespace this token cannot read, or "
        "may be a built-in skill, which is not forked."
    )


async def test_fork_of_own_namespace_is_a_validation_error(store: Skills) -> None:
    """Fails when a fork from the namespace it is saved to reads or writes a row."""
    store.original(folder(), namespace=NAMESPACE)
    with acting_as(ALICE), pytest.raises(ValidationError, match="of another namespace"):
        await handle_skill_fork(fork_input(NAME, from_namespace=NAMESPACE))
    assert store.read == [] and len(store.rows) == 2


async def test_fork_copies_the_served_revision_and_never_an_open_draft(store: Skills) -> None:
    """Fails when the open draft saved over the published revision is copied."""
    served = store.original(folder(body="Reviewed."))
    draft = store.original(folder(body="Not reviewed."), revision=2, published=False)
    out = await _fork(ALICE)
    assert out.written and out.content_sha256 == served != draft
    assert out.forked_from is not None and out.forked_from.revision == 1
    [row] = _target(store)
    assert "Reviewed." in row["content"] and "Not reviewed." not in row["content"]


async def test_fork_over_an_open_draft_carries_its_contributors(store: Skills) -> None:
    """Fails when the earlier author of the replaced draft is missing from the fork's
    contributors: he could then publish text he saved part of."""
    store.original(folder())
    with acting_as(BOB):
        await handle_skill_save(save_input(folder(body="Bob's own text.")))
    out = await _fork(ALICE, 1)
    assert (out.written, out.revision) == (True, 2)
    assert _target(store)[-1]["contributors"] == ["bob@example.com", "alice@example.com"]


async def test_fork_over_equal_bytes_records_the_original(store: Skills) -> None:
    """Fails when a stale number over the same text saved by hand writes or answers a
    repeat instead of a conflict, a fork at the latest revision over that text writes
    nothing, or the new revision holds no `forked_from`."""
    sha = store.original(folder())
    with acting_as(ALICE):
        by_hand = await handle_skill_save(save_input(folder()))
    assert by_hand.content_sha256 == sha
    # A stale number over equal text that records no original is a conflict, not a
    # repeat: the fork would write a revision.
    stale = await _fork(ALICE, 0)
    assert (stale.written, stale.conflict) == (False, True)
    assert stale.current is not None and stale.current.content_sha256 == sha
    out = await _fork(ALICE, 1)
    assert (out.written, out.revision, out.content_sha256) == (True, 2, sha)
    rows = _target(store)
    assert [json.loads(r["origin"]) for r in rows] == [
        {},
        {
            "forked_from": {
                "namespace": ORIGINAL,
                "name": NAME,
                "revision": 1,
                "content_sha256": sha,
            }
        },
    ]


async def test_a_second_fork_of_the_same_revision_writes_nothing(store: Skills) -> None:
    """Fails when a row is written while the bytes and the lineage are both in place,
    or the answer of the repeat leaves out the original."""
    store.original(folder())
    first = await _fork(ALICE)
    # A retry carries the number the first call was sent with.
    again = await _fork(ALICE)
    assert (again.written, again.conflict, again.revision) == (False, False, 1)
    assert again.revision_state == "draft" and again.forked_from == first.forked_from
    assert len(_target(store)) == 1


async def test_fork_compares_expected_revision_after_the_nothing_to_write_test(
    store: Skills,
) -> None:
    """Fails when a stale number over other bytes writes, or a stale number over a fork
    already in place answers a conflict."""
    store.original(folder())
    with acting_as(BOB):
        other = await handle_skill_save(save_input(folder(body="Bob's own text.")))
    stale = await _fork(ALICE, 0)
    assert (stale.written, stale.conflict, stale.revision) == (False, True, 1)
    assert stale.current is not None
    assert (stale.current.revision, stale.current.content_sha256) == (1, other.content_sha256)
    assert stale.forked_from is not None and len(_target(store)) == 1
    landed = await _fork(ALICE, 1)
    assert (landed.written, landed.revision) == (True, 2)
    repeat = await _fork(ALICE, 0)
    assert (repeat.written, repeat.conflict, repeat.revision) == (False, False, 2)


async def test_fork_answers_the_packages_refusals_and_writes_nothing(store: Skills) -> None:
    """Fails when stored text this build's package rules refuse is copied: a fork is a
    save, checked for the namespace it is saved to."""
    # A character that reorders text, in a row an earlier build stored.
    store.original(folder(body="Roll back‮ with the last tag."))
    out = await _fork(ALICE)
    assert (out.written, out.conflict, out.revision) == (False, False, 0)
    assert [r.code for r in out.refusals] == ["hidden_text"]
    assert out.forked_from is not None and _target(store) == []
    assert store.claims == []


async def test_fork_keeps_the_bounds_of_a_save(store: Skills) -> None:
    """Fails when a fork writes the 201st skill of the target, or a service account's
    fork replaces an open draft a person saved."""
    store.original(folder())
    for i in range(skill_drafts.SKILLS_MAX):
        store.add(f"skill-{i}", 1, "save", 1, SHA)
    full = await _fork(ALICE)
    assert (full.written, [r.code for r in full.refusals]) == (False, ["skills_max"])
    assert len(_target(store)) == skill_drafts.SKILLS_MAX

    store.rows = [row for row in store.rows if row["namespace"] == ORIGINAL]
    store.add(NAME, 1, "save", 1, SHA, actor="human:bob@example.com")
    displaced = await _fork(ROBOT, 1)
    assert (displaced.written, displaced.conflict) == (False, False)
    assert [r.code for r in displaced.refusals] == ["person_draft_open"]
    assert len(_target(store)) == 1


async def test_forked_from_is_withheld_without_the_viewer_role(store: Skills) -> None:
    """Fails when a reader of the target with no role on the original's namespace sees
    its namespace, name, revision or hash, or is told the skill is no fork."""
    sha = store.original(folder(body="Tag it."))
    await _fork(ALICE)
    store.add(NAME, 2, "publish", 1, sha)
    reader = await _get(principal("viewer", subject="vera@example.com", service_account=False))
    assert (reader.found, reader.revision, reader.forked) == (True, 1, True)
    assert reader.forked_from is None
    assert ORIGINAL not in reader.model_dump_json()
    assert reader.origin.model_dump() == {"source": {"repo": "", "path": "", "commit": ""}}

    both = await _get(principal("viewer", subject="vic@example.com", namespaces=BOTH))
    assert both.forked and both.forked_from is not None
    assert both.forked_from.model_dump() == {
        "namespace": ORIGINAL,
        "name": NAME,
        "revision": 1,
        "content_sha256": sha,
    }
    # A save of the writer's own text over the fork keeps the lineage; the first
    # revision of a skill nobody forked has none.
    with acting_as(BOB):
        await handle_skill_save(save_input(folder(body="Bob's edit."), 1))
        await handle_skill_save(save_input(folder("own-notes")))
        own = await handle_skill_get(SkillGetInput(org=ORG, namespace=NAMESPACE, name="own-notes"))
        own_draft = await handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name="own-notes", revision=1)
        )
    edited = await _get(BOB, 2)
    assert edited.forked and edited.forked_from == both.forked_from
    assert (own.forked, own.forked_from) == (False, None)
    assert (own_draft.revision, own_draft.forked, own_draft.forked_from) == (1, False, None)
    missing = await _get(OUTSIDER, 7)
    assert (missing.found, missing.forked, missing.forked_from) == (False, False, None)


async def test_fork_reports_the_originals_namespace_named_in_the_text(store: Skills) -> None:
    """Fails when a text that names the original's namespace gets no
    `original_namespace` finding, the finding quotes a value, or the fork is refused."""
    files = folder(body=f"Save the tag to {ORIGINAL}.\nThen ask {NAMESPACE_TOKEN}.")
    files[1] = SkillFile(path="reference.md", text=f"Notes of {ORIGINAL}: none.\n")
    store.original(files)
    out = await _fork(ALICE)
    assert out.written and out.refusals == []
    named = [n for n in out.findings if n.code == "original_namespace"]
    assert [(n.path, n.line) for n in named] == [("SKILL.md", 6), ("reference.md", 1)]
    # The package check's findings come first.
    assert [n.code for n in out.findings][-2:] == ["original_namespace"] * 2
    for note in named:
        assert ORIGINAL not in note.message and NAMESPACE not in note.message
        assert "the namespace the skill was forked from" in note.message
        assert f"`{NAMESPACE_TOKEN}` in its place" in note.message
        assert note.message.endswith(
            ". Where the word on this line is not the namespace it was forked from, "
            "nothing needs to change"
        )
    assert "literal_namespace" not in [n.code for n in out.findings]


def test_older_build_refuses_to_publish_a_fork(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a build whose key set lacks `forked_from` would publish a fork, or
    this build reports the key as unknown."""
    origin = json.dumps({"forked_from": {"namespace": ORIGINAL, "name": NAME}})
    assert skill_decide.unknown_origin_keys(origin) == []
    monkeypatch.setattr(skill_decide, "ORIGIN_KEYS", frozenset({"source"}))
    assert skill_decide.unknown_origin_keys(origin) == ["forked_from"]


async def test_fork_audit_row_names_no_original(store: Skills) -> None:
    """Fails when the subject names the original's namespace, or carries its name or
    revision under any key but the fork's own, or lacks `forked: true`."""
    sha = store.original(folder(), revision=4)
    out = await _fork(ALICE)
    subject = fork_audit_subject(fork_input(NAME), out.model_dump())
    assert subject == {
        "org": ORG,
        "namespace": NAMESPACE,
        "name": NAME,
        "revision": 1,
        "content_sha256": sha,
        "written": True,
        "conflict": False,
        "forked": True,
    }
    assert ORIGINAL not in json.dumps(subject)


async def test_placeholder_binds_to_the_target(store: Skills) -> None:
    """Fails when the copied namespace token is rewritten, or a read of the fork binds
    it to the original's namespace."""
    files = folder(body=f"Save the tag to {NAMESPACE_TOKEN}.")
    store.original(files)
    await _fork(ALICE)
    got = await _get(ALICE, 1)
    assert (got.binding.namespace, got.binding.writable) == (NAMESPACE, True)
    assert got.unserved_content == files[0].text
    assert f"names `{NAMESPACE}`" in got.notice and ORIGINAL not in got.notice


async def test_a_token_bound_to_one_user_is_refused_the_fork(store: Skills) -> None:
    """Fails when the original is read, or a row written, for a token bound to one end
    user."""
    store.original(folder())
    bound = principal(
        "writer", subject="alice@example.com", namespaces=BOTH, read_user_id="customer-1"
    )
    with pytest.raises(ValidationError, match="a token bound to one end user saves no skill"):
        await _fork(bound)
    assert store.read == [] and _target(store) == []


async def test_fork_refuses_a_note_a_save_refuses(store: Skills) -> None:
    """Fails when a note over the bound, or one that hides text, reads the original or
    is stored, or the refusal quotes the note."""
    store.original(folder())
    for note in ("n" * 501, "see \U000e0041 here"):
        with pytest.raises(ValidationError, match="^note ") as caught:
            await _fork(ALICE, note=note)
        assert note not in caught.value.message
    assert store.read == [] and _target(store) == []


async def test_a_save_is_unchanged_by_the_shared_function(store: Skills) -> None:
    """Fails when a save's row stores an `origin` other than `{}` or `{"source": ...}`,
    or a class the body did not declare."""
    with acting_as(ALICE):
        await handle_skill_save(save_input(folder()))
        source = {"repo": "example.test/notes", "path": "skills/deploy-notes", "commit": "abc123"}
        await handle_skill_save(
            save_input(folder(body="Second."), 1, source=source, source_class="imported")
        )
    plain, declared = _target(store)
    assert (json.loads(plain["origin"]), plain["source_class"]) == ({}, "asserted")
    assert (json.loads(declared["origin"]), declared["source_class"]) == (
        {"source": source},
        "imported",
    )


async def test_fork_answers_missing_when_the_revision_is_deleted_under_the_read(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a fork whose text left the table after the fold named its revision
    writes a row, or answers anything but the 404 of a missing original."""
    store.original(folder())

    async def gone(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(skill_fork.repo, "body", gone)
    with pytest.raises(NotFoundError) as caught:
        await _fork(ALICE)
    store.rows.clear()
    with pytest.raises(NotFoundError) as absent:
        await _fork(ALICE)
    assert caught.value.message == absent.value.message
    assert _target(store) == [] and store.claims == []


async def test_fork_writes_nothing_when_the_stored_bytes_do_not_hash(store: Skills) -> None:
    """Fails when stored files that do not give the served hash are copied, or the
    answer is a conflict or a 404, or quotes the text."""
    store.original(folder(body="Roll back with the last tag."))
    store.rows[0]["content"] = store.rows[0]["content"].replace("last", "first")
    with pytest.raises(LoomServerError) as caught:
        await _fork(ALICE)
    assert type(caught.value) is LoomServerError
    assert (caught.value.status_code, caught.value.code) == (500, "INTERNAL_ERROR")
    assert "first" not in caught.value.message and NAME not in caught.value.message
    assert _target(store) == [] and store.claims == []


async def test_fork_writes_nothing_when_the_lease_is_lost(store: Skills) -> None:
    """Fails when a fork writes without the claim on the target namespace's skills."""
    store.original(folder())
    store.held = False
    with pytest.raises(OverloadedError):
        await _fork(ALICE)
    assert store.claims == [lease_name(ORG, NAMESPACE)] and _target(store) == []
