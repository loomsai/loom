"""skill.save writes one revision when the writer saw the latest one.

`expected_revision` is the latest revision the writer saw, 0 for a new skill. These
tests fail when a stale `expected_revision` writes, when files equal to the latest
revision write a row or change its author, when a folder the package rules refuse
writes, or when the same files saved with other evidence over a draft write nothing.
"""

from __future__ import annotations

import pytest

from server.identity.api.models_skills import SkillDecideInput, SkillEvidence
from server.identity.app.skill_decide import handle_skill_decide
from server.identity.app.skill_save import handle_skill_save, lease_name, save_audit_subject
from server.identity.domain import skill_decide
from server.identity.domain.skill_format import content_sha256
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
BOB = principal("writer", subject="bob@example.com", service_account=False)
CARA = principal("admin", subject="cara@example.com", service_account=False)
RUN_A = SkillEvidence(kind="run", namespace=NAMESPACE, id="run-a")
RUN_B = SkillEvidence(kind="run", namespace=NAMESPACE, id="run-b")


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


async def test_a_new_skill_is_saved_as_revision_one_under_the_namespace_claim(
    store: Skills,
) -> None:
    files = folder()
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(files, note="first cut"))
    sha = content_sha256([(f.path, f.text) for f in files])
    assert (out.written, out.conflict, out.current) == (True, False, None)
    assert (out.namespace, out.name, out.revision) == (NAMESPACE, "deploy-notes", 1)
    assert (out.content_sha256, out.revision_state) == (sha, "draft")
    assert store.claims == [lease_name(ORG, NAMESPACE)] == [f'skills:["{ORG}", "{NAMESPACE}"]']
    [row] = store.rows
    assert (row["seq"], row["act"], row["revision"], row["content_sha256"]) == (1, "save", 1, sha)
    assert row["content"] == files[0].text
    assert row["files"] == {"reference.md": files[1].text}
    assert row["description"] == "How this team deploys." and row["listed"] == 1
    assert row["op_names"] == ["memory.search"] and row["note"] == "first cut"
    assert (row["actor"], row["source_class"]) == ("human:alice@example.com", "asserted")
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")


async def test_a_stale_expected_revision_conflicts_and_writes_nothing(store: Skills) -> None:
    with acting_as(ALICE):
        first = await handle_skill_save(save_input(folder()))
    with acting_as(BOB):
        # Bob read no revision: his save was made from nothing, and the skill has one.
        stale = await handle_skill_save(save_input(folder(body="Bob's edit."), 0))
        # A number above the latest is as stale as one below it.
        ahead = await handle_skill_save(save_input(folder(body="Bob's edit."), 2))
    for out in (stale, ahead):
        assert (out.written, out.conflict, out.revision) == (False, True, 1)
        assert out.current is not None
        assert (out.current.revision, out.current.content_sha256) == (1, first.content_sha256)
        assert out.revision_state == "draft"
    assert len(store.rows) == 1


async def test_a_save_made_from_the_latest_revision_writes_the_next(store: Skills) -> None:
    with acting_as(ALICE):
        await handle_skill_save(save_input(folder()))
        out = await handle_skill_save(save_input(folder(body="Second."), 1))
    assert (out.written, out.revision, out.revision_state) == (True, 2, "draft")
    assert [(r["seq"], r["revision"]) for r in store.rows] == [(1, 1), (2, 2)]


async def test_a_missing_skill_conflicts_with_a_number_above_zero(store: Skills) -> None:
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(folder(), 3))
    assert (out.written, out.conflict, out.revision) == (False, True, 0)
    assert out.current is not None
    assert (out.current.revision, out.current.content_sha256) == (0, "")
    assert store.rows == []


async def test_files_equal_to_the_latest_revision_write_no_row_and_keep_its_author(
    store: Skills,
) -> None:
    with acting_as(ALICE):
        first = await handle_skill_save(save_input(folder()))
        # The retry of a save that landed: its `expected_revision` is stale by now.
        retry = await handle_skill_save(save_input(folder(), 0))
    with acting_as(BOB):
        same = await handle_skill_save(save_input(folder(), 1, note="mine now"))
    for out in (retry, same):
        assert (out.written, out.conflict, out.current) == (False, False, None)
        assert (out.revision, out.content_sha256) == (1, first.content_sha256)
        assert out.revision_state == "draft"
    [row] = store.rows
    assert (row["actor"], row["note"]) == ("human:alice@example.com", "")
    assert row["contributors"] == ["alice@example.com"]


async def test_same_files_with_other_evidence_write_a_revision(store: Skills) -> None:
    """Fails if the text of a draft saved again with one entry more, with one less or
    with none is answered as unchanged, or skips the `expected_revision` compare."""
    store.runs |= {(NAMESPACE, "run-a"), (NAMESPACE, "run-b")}
    with acting_as(ALICE):
        first = await handle_skill_save(save_input(folder(), evidence=[RUN_A]))
        more = await handle_skill_save(save_input(folder(), 1, evidence=[RUN_A, RUN_B]))
        stale = await handle_skill_save(save_input(folder(), 1, evidence=[RUN_B]))
        fewer = await handle_skill_save(save_input(folder(), 2, evidence=[RUN_B]))
        none = await handle_skill_save(save_input(folder(), 3))
    assert [(o.written, o.revision) for o in (first, more, fewer, none)] == [
        (True, 1),
        (True, 2),
        (True, 3),
        (True, 4),
    ]
    assert (stale.written, stale.conflict, stale.revision) == (False, True, 2)
    assert {o.content_sha256 for o in (first, more, stale, fewer, none)} == {first.content_sha256}
    assert [skill_decide.evidence_of(r["origin"]) for r in store.rows] == [
        [("run", NAMESPACE, "run-a")],
        [("run", NAMESPACE, "run-a"), ("run", NAMESPACE, "run-b")],
        [("run", NAMESPACE, "run-b")],
        [],
    ]
    # A rejected revision can still be published, so it takes other evidence too.
    with acting_as(CARA):
        await handle_skill_decide(
            SkillDecideInput(
                org=ORG,
                namespace=NAMESPACE,
                name="deploy-notes",
                decision="reject",
                revision=4,
                note="Names no run.",
            )
        )
    with acting_as(ALICE):
        after = await handle_skill_save(save_input(folder(), 4, evidence=[RUN_A]))
    assert (after.written, after.revision) == (True, 5)


async def test_a_retry_with_the_same_evidence_writes_nothing(store: Skills) -> None:
    """Fails if a repeat of a save that landed writes a second revision: the same
    entries in another order, or one of them sent twice, are the same evidence."""
    store.runs |= {(NAMESPACE, "run-a"), (NAMESPACE, "run-b")}
    with acting_as(ALICE):
        first = await handle_skill_save(save_input(folder(), evidence=[RUN_A, RUN_B]))
        retry = await handle_skill_save(save_input(folder(), 0, evidence=[RUN_A, RUN_B]))
        reordered = await handle_skill_save(save_input(folder(), 1, evidence=[RUN_B, RUN_A, RUN_B]))
    assert first.written
    for out in (retry, reordered):
        assert (out.written, out.conflict, out.revision) == (False, False, 1)
        assert out.revision_state == "draft"
    assert len(store.rows) == 1


async def test_same_files_over_a_published_revision_write_nothing(store: Skills) -> None:
    """Fails if a folder saved again over its published revision writes a draft
    because the save names evidence, or names none where the revision does."""
    store.runs |= {(NAMESPACE, "run-a"), (NAMESPACE, "run-b")}
    with acting_as(ALICE):
        first = await handle_skill_save(save_input(folder(), evidence=[RUN_A]))
    with acting_as(CARA):
        await handle_skill_decide(
            SkillDecideInput(
                org=ORG,
                namespace=NAMESPACE,
                name="deploy-notes",
                decision="publish",
                revision=1,
                approved_sha256=first.content_sha256,
            )
        )
    before = len(store.rows)
    with acting_as(ALICE):
        other = await handle_skill_save(save_input(folder(), 1, evidence=[RUN_B]))
        none = await handle_skill_save(save_input(folder(), 1))
    for out in (other, none):
        assert (out.written, out.conflict, out.revision) == (False, False, 1)
        assert out.revision_state == "published"
    assert len(store.rows) == before


async def test_a_refused_folder_writes_nothing_and_takes_no_claim(store: Skills) -> None:
    # A sentinel, so "nothing written" is not an empty table read as empty.
    with acting_as(ALICE):
        await handle_skill_save(save_input(folder("kept")))
    refused = folder()
    refused[1] = refused[1].model_copy(update={"path": "run.sh"})
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(refused))
    assert (out.written, out.conflict, out.revision, out.revision_state) == (False, False, 0, "")
    assert [r.code for r in out.refusals] == ["file_type"]
    assert out.name == "deploy-notes"
    assert [r["name"] for r in store.rows] == ["kept"]
    assert len(store.claims) == 1


async def test_a_revision_number_is_not_reused_after_a_delete(store: Skills) -> None:
    """Rows a later build writes: revision 2 was saved and deleted. The latest revision
    is 1, so a save made from 1 writes, and it takes a number above the deleted one."""
    with acting_as(ALICE):
        first = await handle_skill_save(save_input(folder()))
    store.add("deploy-notes", 2, "delete", 2, "f" * 64)
    with acting_as(ALICE):
        from_deleted = await handle_skill_save(save_input(folder(body="Third."), 2))
        out = await handle_skill_save(save_input(folder(body="Third."), 1))
    assert (from_deleted.written, from_deleted.conflict) == (False, True)
    assert from_deleted.current is not None and from_deleted.current.revision == 1
    assert first.revision == 1 and (out.written, out.revision) == (True, 3)
    assert store.rows[-1]["seq"] == 3


async def test_the_audit_subject_holds_names_numbers_and_hashes_only(store: Skills) -> None:
    files = folder()
    input = save_input(files, note="a note that stays out of the audit log")
    with acting_as(ALICE):
        out = await handle_skill_save(input)
    subject = save_audit_subject(input, out.model_dump())
    assert subject == {
        "org": ORG,
        "namespace": NAMESPACE,
        "name": "deploy-notes",
        "revision": 1,
        "content_sha256": out.content_sha256,
        "bytes": sum(len(f.text.encode()) for f in files),
        "file_count": 2,
        "evidence_count": 0,
        "written": True,
        "conflict": False,
    }
