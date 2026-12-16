"""A skill revision names the runs and memories it was built from, and is published
only while they exist.

A save stores the entries as ids in the row's `origin` after checking that its caller
can read each; a publish reads them again with the server's own reach. Each test says
in its docstring which defect fails it.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError as WireValidationError

from server.auth.jwt import AuthInfo
from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.identity.api.models_skills import (
    SkillDecideInput,
    SkillEvidence,
    SkillSaveInput,
    SkillSaveOutput,
)
from server.identity.app import skill_evidence
from server.identity.app.skill_decide import handle_skill_decide
from server.identity.app.skill_fork import handle_skill_fork
from server.identity.app.skill_save import handle_skill_save, save_audit_subject
from server.identity.domain import skill_decide
from server.memory.app.id_liveness import MERGE_HOPS_MAX, live_or_merged
from server.memory.store import IdHead
from server.memory.store import reads as memory_reads
from server.transport.arg_check import closest_field
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import ORIGINAL, Skills, folder, fork_input, save_input

NOTES = "journal"
# A namespace no caller of these tests reads.
ELSEWHERE = "elsewhere"
REACH = (NAMESPACE, ORIGINAL, NOTES)
ALICE = principal("writer", subject="alice@example.com", service_account=False, namespaces=REACH)
# An administrator of the skill's namespace alone: no grant on a cited namespace.
BOB = principal("admin", subject="bob@example.com", service_account=False)
MEMORY_ID = "0b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a11"
RUN_ID = "run-2f4d8f0c"


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    store = skill_store.install(monkeypatch)
    store.memories.add((NOTES, MEMORY_ID))
    store.runs.add((NOTES, RUN_ID))
    return store


def _memory(id: str = MEMORY_ID, namespace: str = NOTES) -> SkillEvidence:
    return SkillEvidence(kind="memory", namespace=namespace, id=id)


def _run(id: str = RUN_ID, namespace: str = NOTES) -> SkillEvidence:
    return SkillEvidence(kind="run", namespace=namespace, id=id)


async def _save(
    evidence: list[SkillEvidence], expected: int = 0, body: str = "First.", auth: AuthInfo = ALICE
) -> SkillSaveOutput:
    with acting_as(auth):
        return await handle_skill_save(save_input(folder(body=body), expected, evidence=evidence))


async def _publish(sha: str, revision: int = 1) -> Any:
    with acting_as(BOB):
        return await handle_skill_decide(
            SkillDecideInput(
                org=ORG,
                namespace=NAMESPACE,
                name="deploy-notes",
                decision="publish",
                revision=revision,
                approved_sha256=sha,
            )
        )


async def test_save_stores_ids_and_no_text(store: Skills) -> None:
    """Fails if the origin holds anything but the kind, namespace and id of each entry,
    in the order sent."""
    out = await _save([_run(), _memory()])
    assert (out.written, out.revision, out.refusals) == (True, 1, [])
    [row] = store.rows
    assert json.loads(row["origin"]) == {
        "evidence": [
            {"kind": "run", "namespace": NOTES, "id": RUN_ID},
            {"kind": "memory", "namespace": NOTES, "id": MEMORY_ID},
        ]
    }
    assert skill_decide.evidence_of(row["origin"]) == [
        ("run", NOTES, RUN_ID),
        ("memory", NOTES, MEMORY_ID),
    ]


async def test_save_refuses_an_unreadable_namespace_a_missing_row_and_a_bad_id_alike(
    store: Skills,
) -> None:
    """Fails if the three refusals differ in anything but the position, if a row of a
    namespace the caller cannot read is looked up, or if a refused save writes."""
    # A sentinel, so "nothing written" is not an empty table read as empty.
    assert (await _save([], body="Kept.")).written
    store.memories.add((ELSEWHERE, MEMORY_ID))
    sent = [
        _memory(namespace=ELSEWHERE),  # exists, in a namespace the caller cannot read
        _memory(str(uuid.UUID(int=7))),  # no such row
        _memory("not-a-memory-id"),  # cannot be a memory's id
        _run("run-missing"),
        _run(),  # readable
    ]
    out = await _save(sent, 1, body="Second.")
    assert (out.written, out.revision, out.conflict) == (False, 0, False)
    assert [(r.code, r.path, r.line) for r in out.refusals] == [("evidence_unreadable", "", 0)] * 4
    assert [r.message for r in out.refusals] == [
        f"evidence entry {n} names no row this token can read: it does not exist, or its "
        "namespace is not this token's to read"
        for n in (1, 2, 3, 4)
    ]
    assert len(store.rows) == 1
    # The same answer when the unreadable namespace holds no such row.
    store.memories.discard((ELSEWHERE, MEMORY_ID))
    again = await _save(sent, 1, body="Second.")
    assert again == out


async def test_existence_is_not_asked_of_a_namespace_the_caller_cannot_read(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if a save asks a store about a row in a namespace its caller cannot read."""
    asked: list[Any] = []

    async def available(org: str, entries: list[Any], *, strong: bool) -> dict[Any, bool]:
        asked.append((list(entries), strong))
        return dict.fromkeys(entries, True)

    monkeypatch.setattr(skill_evidence, "available", available)
    out = await _save([_memory(namespace=ELSEWHERE), _run(), _run(namespace=ELSEWHERE)])
    assert [r.message.split(" names")[0] for r in out.refusals] == [
        "evidence entry 1",
        "evidence entry 3",
    ]
    assert asked == [([("run", NOTES, RUN_ID)], True)]


def test_a_fifty_first_entry_is_a_validation_error() -> None:
    """Fails if a save takes more than 50 entries, an empty namespace or id, or a kind
    other than a run and a memory."""
    entries = [{"kind": "run", "namespace": NOTES, "id": f"run-{n}"} for n in range(51)]
    body: dict[str, Any] = {"org": ORG, "namespace": NAMESPACE, "files": []}
    assert len(SkillSaveInput(**body, evidence=entries[:50]).evidence) == 50
    with pytest.raises(WireValidationError, match="at most 50 items"):
        SkillSaveInput(**body, evidence=entries)
    for bad in (
        {"kind": "document", "namespace": NOTES, "id": "d1"},
        {"kind": "run", "namespace": "", "id": "r1"},
        {"kind": "run", "namespace": NOTES, "id": ""},
        {"kind": "run", "namespace": "n" * 129, "id": "r1"},
        {"kind": "run", "namespace": NOTES, "id": "r" * 129},
    ):
        with pytest.raises(WireValidationError):
            SkillSaveInput(**body, evidence=[bad])


async def test_each_entry_is_stored_once(store: Skills) -> None:
    """Fails if two spellings of one memory id are two entries, if a memory's id is not
    stored in its canonical lower-case form, or if a run's id is changed."""
    spellings = [MEMORY_ID.upper(), MEMORY_ID.replace("-", ""), "{" + MEMORY_ID + "}"]
    store.runs.add((NOTES, "Run-A"))
    out = await _save([*(_memory(s) for s in spellings), _run("Run-A"), _run("Run-A"), _run()])
    assert out.written, out
    assert skill_decide.evidence_of(store.rows[-1]["origin"]) == [
        ("memory", NOTES, MEMORY_ID),
        ("run", NOTES, "Run-A"),
        ("run", NOTES, RUN_ID),
    ]


async def test_a_refused_folder_reads_no_evidence(store: Skills) -> None:
    """Fails if a role check or a reader runs for a folder the package check refuses."""
    refused = folder()
    refused[1] = refused[1].model_copy(update={"path": "run.sh"})
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(refused, evidence=[_memory(), _run("gone")]))
    assert [r.code for r in out.refusals] == ["file_type"]
    assert (store.scopes_asked, store.evidence_reads, store.rows) == ([], [], [])


async def test_the_audit_row_holds_the_count_and_no_id(store: Skills) -> None:
    """Fails if the audit subject of a save lacks the number of entries sent, counts a
    repeated entry twice, or holds an entry's id or namespace."""
    input = save_input(folder(), evidence=[_memory(), _memory(MEMORY_ID.upper()), _run()])
    with acting_as(ALICE):
        out = await handle_skill_save(input)
    subject = save_audit_subject(input, out.model_dump())
    assert subject["evidence_count"] == 2
    text = json.dumps(subject)
    assert MEMORY_ID not in text and RUN_ID not in text and NOTES not in text
    without = save_input(folder())
    assert save_audit_subject(without, out.model_dump())["evidence_count"] == 0


async def test_a_later_save_without_evidence_has_none(store: Skills) -> None:
    """Fails if a save without the field stores the key, or carries the entries of the
    revision before it."""
    assert (await _save([_memory()])).written
    out = await _save([], 1, body="Second.")
    assert (out.written, out.revision) == (True, 2)
    assert [json.loads(r["origin"]) for r in store.rows][1] == {}
    assert skill_decide.evidence_of(store.rows[1]["origin"]) == []
    assert store.rows[1]["origin"] == "{}"


async def test_a_fork_carries_no_evidence(store: Skills) -> None:
    """Fails if a fork copies the original's evidence, or reads any."""
    files = folder()
    store.original(
        files, origin=json.dumps({"evidence": [{"kind": "run", "namespace": NOTES, "id": RUN_ID}]})
    )
    with acting_as(ALICE):
        out = await handle_skill_fork(fork_input())
    assert out.written, out
    fork = store.rows[-1]
    assert fork["namespace"] == NAMESPACE and list(json.loads(fork["origin"])) == ["forked_from"]
    assert store.evidence_reads == []


def test_the_dashboard_reads_the_place_a_refusal_names() -> None:
    """Fails when the refusal is reworded so that the dashboard can no longer place it: the
    editor reads the refused entry's place from the sentence, which carries it in no
    field, and would mark no entry."""
    src = (Path(__file__).resolve().parents[2] / "frontend/src/api/skills.ts").read_text()
    m = re.search(r"export const EVIDENCE_REFUSAL_AT = /(.+)/;", src)
    assert m, "EVIDENCE_REFUSAL_AT not found in frontend/src/api/skills.ts"
    pattern = re.compile(m.group(1))
    for n in (1, 12, 50):
        placed = pattern.match(skill_evidence.unreadable_note(n).message)
        assert placed is not None, n
        assert int(placed.group(1)) == n


def test_evidence_is_no_close_match_of_a_save_field() -> None:
    """Fails if a build without the field would refuse a save that sends it: a key
    close to a field is refused, any other is served and named in `ignored_args`."""
    before = sorted(set(SkillSaveInput.model_fields) - {"evidence"})
    assert closest_field("evidence", before) is None


async def test_publish_is_refused_while_an_entry_is_gone_and_passes_without_it(
    store: Skills,
) -> None:
    """Fails if a revision is published after a row it names is gone, if the refusal
    writes a row or an audit row, or if the same files saved without the entry are not
    a revision that publishes."""
    saved = await _save([_run(), _memory()])
    store.memories.clear()
    before = (len(store.rows), len(store.audit))
    with pytest.raises(PreconditionFailedError) as refused:
        await _publish(saved.content_sha256)
    assert refused.value.extra["positions"] == [2]
    assert (len(store.rows), len(store.audit)) == before
    again = await _save([_run()], 1)
    assert (again.written, again.revision, again.content_sha256) == (
        True,
        2,
        saved.content_sha256,
    )
    out = await _publish(saved.content_sha256, 2)
    assert (out.revision, out.revision_state, out.published_revision) == (2, "published", 2)


async def test_a_reviewer_without_a_grant_on_the_entry_namespace_publishes(store: Skills) -> None:
    """Fails if a publish asks the reviewer's role on an entry's namespace."""
    saved = await _save([_run(), _memory()])
    store.scopes_asked.clear()
    store.evidence_reads.clear()
    out = await _publish(saved.content_sha256)
    assert out.revision_state == "published"
    assert store.scopes_asked == []
    assert store.evidence_reads == [("run", True), ("memory", True)]


async def test_fifty_entries_in_five_namespaces_cost_a_fixed_number_of_statements(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if the role checks or the reader calls of a save grow with its entries
    beyond one check a namespace, one run statement and the bounded memory reads, or
    if the save's check runs while the namespace's claim is held."""
    spaces = [f"notes-{n}" for n in range(5)]
    wide = principal(
        "writer",
        subject="alice@example.com",
        service_account=False,
        namespaces=(NAMESPACE, *spaces),
    )
    entries = []
    for n in range(25):
        space = spaces[n % 5]
        memory, run = str(uuid.UUID(int=n + 1)), f"run-{n}"
        store.memories.add((space, memory))
        store.runs.add((space, run))
        entries += [_memory(memory, space), _run(run, space)]
    assert len(entries) == 50
    saved = await _save(entries, auth=wide)
    assert saved.written, saved
    assert sorted(store.scopes_asked) == spaces
    # One call of each reader, before the claim was taken.
    assert store.evidence_reads == [("run", False), ("memory", False)]

    # The memory reader itself: at most four head reads and three ledger reads.
    heads: list[int] = []
    ledger: list[int] = []

    async def live_heads(org: str, ids: Any, namespaces: Any, *, strong: bool) -> list[Any]:
        heads.append(len(ids))
        return [
            IdHead(ns, i, None, "active", False)
            for ns, i in store.memories
            if i in ids and ns in namespaces
        ]

    async def merged_into(org: str, triples: Any, *, strong: bool) -> dict[Any, str]:
        ledger.append(len(triples))
        return {}

    monkeypatch.setattr("server.memory.app.id_liveness.memory_repo.live_heads", live_heads)
    monkeypatch.setattr("server.memory.app.id_liveness.consolidation_runs.merged_into", merged_into)
    monkeypatch.setattr(skill_evidence.id_liveness, "live_or_merged", live_or_merged)
    store.evidence_reads.clear()
    exists = await skill_evidence.available(
        ORG, skill_decide.evidence_of(store.rows[-1]["origin"]), strong=True
    )
    assert len(exists) == 50 and all(exists.values())
    assert store.evidence_reads == [("run", False)]
    assert len(heads) <= MERGE_HOPS_MAX + 1 and len(ledger) <= MERGE_HOPS_MAX
    assert heads == [25]


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_publish_fails_closed_when_the_evidence_read_fails(
    store: Skills, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The head read raises, under the reader of each storage authority. Fails if the
    revision is published, an audit row of a publish is written, or the answer is the
    409 of a gone entry instead of the backend error."""
    saved = await _save([_memory()])
    before = (len(store.rows), len(store.audit))

    class _Down:
        async def query_all(self, *_: Any, **__: Any) -> list[Any]:
            raise RuntimeError("the head read failed")

    async def pg_heads(*_: Any, **__: Any) -> list[Any]:
        raise RuntimeError("the head read failed")

    monkeypatch.setattr(memory_reads.pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(memory_reads.pg_memory, "live_heads", pg_heads)
    monkeypatch.setattr(memory_reads, "_default_client", lambda: _Down())
    # The reader itself, over the failing store.
    monkeypatch.setattr(skill_evidence.id_liveness, "live_or_merged", live_or_merged)
    with pytest.raises(BackendUnavailableError, match="could not be read; nothing was published"):
        await _publish(saved.content_sha256)
    assert (len(store.rows), len(store.audit)) == before
    # The run ledger's read failing refuses the same way.
    second = await _save([_run()], 1, body="Second.")
    assert second.written
    store.runs_fail = True
    with pytest.raises(BackendUnavailableError, match="could not be read; nothing was published"):
        await _publish(second.content_sha256, 2)
    assert [r["act"] for r in store.rows] == ["save", "save"] and len(store.audit) == before[1]
