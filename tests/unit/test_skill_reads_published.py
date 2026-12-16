"""What `skill.get` and `skill.list` answer once a revision is published.

A reader below WRITER reads the served revision, and by number a revision that was
served before it, and nothing else of the skill. A fetch that answers the served text
notes a read receipt, unless an inspector made it. Each test says in its docstring
which defect fails it.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core.ch import sequential_reads_active
from server.identity.api.models_skills import (
    SkillDecideInput,
    SkillDeleteInput,
    SkillGetInput,
    SkillGetOutput,
    SkillListInput,
)
from server.identity.app import skills
from server.identity.app.skill_decide import handle_skill_decide
from server.identity.app.skill_delete import handle_skill_delete
from server.identity.app.skill_save import handle_skill_save
from server.identity.store import skills as repo
from server.observability import consumer
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
BOB = principal("admin", subject="bob@example.com", service_account=False)
VIEWER = principal("viewer", subject="vera@example.com", service_account=False)
NAME = "runbook"
MISSING = SkillGetOutput().model_dump_json()


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


@pytest.fixture()
def noted(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str, int, str]]]:
    """Each receipt note a read made, and no consumer named when the test starts."""
    notes: list[tuple[str, str, int, str]] = []

    def note_skill(namespace: str, name: str, *, revision: int, sha256: str) -> None:
        notes.append((namespace, name, revision, sha256))

    monkeypatch.setattr(skills, "note_skill", note_skill)
    consumer.set_current_consumer("")
    yield notes
    consumer.set_current_consumer("")


async def _save(body: str, expected: int = 0, name: str = NAME) -> str:
    with acting_as(ALICE):
        saved = await handle_skill_save(save_input(folder(name, body), expected))
    assert saved.written, saved
    return saved.content_sha256


async def _decide(decision: str, revision: int = 0, name: str = NAME, **fields: Any) -> None:
    with acting_as(BOB):
        await handle_skill_decide(
            SkillDecideInput(
                org=ORG,
                namespace=NAMESPACE,
                name=name,
                decision=decision,
                revision=revision,
                **fields,
            )
        )


async def _get(auth: AuthInfo | None, name: str = NAME, **fields: Any) -> SkillGetOutput:
    with acting_as(auth):
        return await skills.handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name=name, **fields)
        )


async def _list(auth: AuthInfo | None, **fields: Any) -> dict[str, Any]:
    with acting_as(auth):
        out = await skills.handle_skill_list(
            SkillListInput(org=ORG, namespace=NAMESPACE, kind="team", **fields)
        )
    return out.model_dump()


async def _history(store: Skills) -> dict[int, str]:
    """Revision 1 published then superseded by 2, 3 rejected, 4 an open draft. Answers
    each revision's hash."""
    shas = {1: await _save("canary-one")}
    await _decide("publish", 1, approved_sha256=shas[1])
    shas[2] = await _save("canary-two", 1)
    await _decide("publish", 2, approved_sha256=shas[2])
    shas[3] = await _save("canary-three", 2)
    await _decide("reject", 3, note="canary-note")
    shas[4] = await _save("canary-four", 3)
    return shas


async def test_skill_reads_published(store: Skills, noted: list[Any]) -> None:
    """Fails when a reader gets text for any state but `published`, a superseded number
    of an archived skill, a body whose hash differs from the deciding row's, or any
    field that names a draft, a rejected revision or the history."""
    shas = await _history(store)
    publish = next(r for r in store.rows if r["act"] == "publish" and r["revision"] == 2)

    served = await _get(VIEWER, include_files=True)
    assert (served.found, served.revision, served.content_sha256) == (True, 2, shas[2])
    assert (served.state, served.revision_state) == ("published", "published")
    assert "canary-two" in served.content and served.unserved_content == ""
    assert [(f.path, bool(f.text)) for f in served.files] == [("reference.md", True)]
    assert (served.approved_by, served.published_at) == ("human:bob@example.com", publish["at"])
    assert (served.open_draft, served.history) == (None, [])
    for hidden in ("canary-three", "canary-four", "canary-note", shas[3], shas[4]):
        assert hidden not in served.model_dump_json()
    # The same answer by its number.
    assert (await _get(VIEWER, revision=2, include_files=True)) == served

    # A number published before: its text, never where a reader looks for a skill to
    # follow, under a notice that names the served revision.
    older = await _get(VIEWER, revision=1, include_files=True)
    assert (older.found, older.revision, older.revision_state) == (True, 1, "superseded")
    assert (older.content, older.files) == ("", [])
    assert "canary-one" in older.unserved_content
    assert [f.path for f in older.unserved_files] == ["reference.md"]
    assert "revision 2 is the published revision" in older.notice
    assert (older.approved_by, older.published_at, older.open_draft) == ("", None, None)

    # A rejected number, a draft, a number never saved, and the history: one body.
    for fields in ({"revision": 3}, {"revision": 4}, {"revision": 9}, {"history": True}):
        assert (await _get(VIEWER, **fields)).model_dump_json() == MISSING, fields
    # A void number: revision 1 deleted.
    with acting_as(BOB):
        await handle_skill_delete(
            SkillDeleteInput(org=ORG, namespace=NAMESPACE, name=NAME, revision=1)
        )
    assert (await _get(VIEWER, revision=1)).model_dump_json() == MISSING

    # A writer of the namespace still reads every revision, the draft and the history.
    writer = await _get(ALICE, revision=3, history=True)
    assert (writer.revision_state, writer.open_draft is not None) == ("rejected", True)
    assert [h.act for h in writer.history][-3:] == ["reject", "save", "delete"]
    assert next(h.note for h in writer.history if h.act == "reject") == "canary-note"

    # Archived: every revision of the skill is the one missing body.
    await _decide("archive")
    for fields in ({}, {"revision": 2}, {"revision": 4}):
        assert (await _get(VIEWER, **fields)).model_dump_json() == MISSING, fields
    assert (await _get(ALICE, revision=2)).revision_state == "withdrawn"


async def test_a_publish_row_of_another_hash_serves_no_text(
    store: Skills, noted: list[Any]
) -> None:
    """Fails when a reader is answered a body whose hash is not the deciding row's: a
    `publish` row that names other bytes than the `save` row of its number holds."""
    await _save("canary-one")
    store.add(NAME, 2, "publish", 1, "f" * 64, description="How this team deploys.")
    assert (await _get(VIEWER)).model_dump_json() == MISSING
    assert (await _get(VIEWER, revision=1)).model_dump_json() == MISSING
    assert (await _list(VIEWER))["total"] == 0 and noted == []


async def test_a_fetch_reads_sequentially_and_by_revision_and_hash(
    store: Skills, noted: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the deciding rows or the body are read without sequential
    consistency, so a lagging replica could serve an archived skill, or when the body
    is read by anything but the `save` row's place, number and hash."""
    shas = await _history(store)
    reads: list[tuple[str, bool, tuple[Any, ...]]] = []
    acts, body = repo.skill_acts, repo.body

    async def skill_acts(*args: Any, **kwargs: Any) -> Any:
        reads.append(("acts", sequential_reads_active(), ()))
        return await acts(*args, **kwargs)

    async def read_body(*args: Any, **kwargs: Any) -> Any:
        reads.append(("body", sequential_reads_active(), args[3:]))
        return await body(*args, **kwargs)

    monkeypatch.setattr(repo, "skill_acts", skill_acts)
    monkeypatch.setattr(repo, "body", read_body)
    assert (await _get(VIEWER)).revision == 2
    save_seq = next(r["seq"] for r in store.rows if r["act"] == "save" and r["revision"] == 2)
    assert reads == [("acts", True, ()), ("body", True, (save_seq, 2, shas[2]))]


async def test_a_reader_lists_the_served_revision_alone(store: Skills, noted: list[Any]) -> None:
    """Fails when a reader's row names a later revision, an open draft or the time of a
    later act, when `query` or `total` see a draft's description, or when an archived
    skill or one with nothing published is listed."""
    shas = await _history(store)
    await _save("canary-draft-alone", name="deploy-notes")
    publish = next(r for r in store.rows if r["act"] == "publish" and r["revision"] == 2)
    # The served row's description, and the ones only a writer of the namespace reads:
    # the superseded revision's, the next draft's, and a skill's with a draft alone.
    publish["description"] = "canary-served-words"
    for row in store.rows:
        if row["name"] == NAME and row["revision"] == 1:
            row["description"] = "canary-superseded-words"
    store.rows[-2]["description"] = "canary-next-words"
    store.rows[-1]["description"] = "canary-draft-words"

    [row] = (await _list(VIEWER, state="all"))["skills"]
    assert (row["name"], row["state"]) == (NAME, "published")
    assert (row["published_revision"], row["latest_revision"]) == (2, 2)
    assert (row["content_sha256"], row["open_draft"]) == (shas[2], None)
    assert (row["updated_at"], row["description"]) == (publish["at"], "canary-served-words")
    assert (await _list(VIEWER, state="all", query="canary-served"))["total"] == 1
    for fields in (
        {"state": "all", "query": "canary-draft"},
        {"state": "all", "open_draft_only": True},
        {"state": "unpublished"},
        {"state": "all", "query": "canary-draft", "count_only": True},
    ):
        assert (await _list(VIEWER, **fields))["total"] == 0, fields
        # The namespace's writer is answered a row, so there was one to hide.
        assert (await _list(ALICE, **fields))["total"] > 0, fields
    for words in ("canary-superseded", "canary-next"):
        assert (await _list(VIEWER, state="all", query=words))["total"] == 0, words

    # The writer's row of the same skill names the draft.
    mine = next(s for s in (await _list(ALICE, state="all"))["skills"] if s["name"] == NAME)
    assert (mine["latest_revision"], mine["open_draft"]["revision"]) == (4, 4)

    await _decide("archive")
    assert (await _list(VIEWER, state="all"))["total"] == 0
    assert (await _list(VIEWER, state="archived"))["total"] == 0


async def test_a_served_fetch_notes_a_receipt_and_an_inspection_notes_none(
    store: Skills, noted: list[tuple[str, str, int, str]]
) -> None:
    """Fails when a fetch that answered the served text notes no receipt, when a read
    that answered no served text notes one, or when an inspector's look is noted."""
    shas = await _history(store)
    for auth in (VIEWER, ALICE):
        await _get(auth)
    assert noted == [(NAMESPACE, NAME, 2, shas[2])] * 2
    noted.clear()

    # No served text: a superseded number, a draft, a missing read, a built-in.
    await _get(VIEWER, revision=1)
    await _get(ALICE, revision=4)
    await _get(VIEWER, revision=4)
    await _get(VIEWER, name="loom", kind="builtin")
    assert noted == []

    # The dashboard, the assistant and the command line's inspection commands look.
    for inspector in consumer.INSPECTOR_CONSUMERS:
        consumer.set_current_consumer(inspector, consumer.SOURCE_SELF_REPORTED)
        assert (await _get(VIEWER)).revision == 2
    assert noted == []
    # Any other named consumer fetches.
    consumer.set_current_consumer("deploy-bot", consumer.SOURCE_CLAIMED)
    await _get(VIEWER)
    assert noted == [(NAMESPACE, NAME, 2, shas[2])]
