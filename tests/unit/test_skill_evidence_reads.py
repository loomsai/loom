"""`skill.get` answers a revision's evidence to those who can read it, and `skill.usage`
checks the evidence of open drafts within a cap.

The handlers run over the in-memory skills of `tests/unit/skill_store.py`, whose run
and memory readers record what each call asked. Each test says in its docstring which
defect fails it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import PastTimeUnsupportedError
from server.identity.api.models_skills import (
    SkillDecideInput,
    SkillEvidence,
    SkillGetInput,
    SkillGetOutput,
    SkillUsageInput,
)
from server.identity.app import skill_usage, skills
from server.identity.app.skill_decide import handle_skill_decide
from server.identity.app.skill_save import handle_skill_save
from server.identity.domain import skill_usage as usage
from server.memory.store import LIVE_HEADS_IDS_MAX
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

NAME = "deploy-notes"
NOTES = "journal"
# A namespace the saver reads and no reviewer of these tests does.
VAULT = "vault"
ALICE = principal(
    "writer",
    subject="alice@example.com",
    service_account=False,
    namespaces=(NAMESPACE, NOTES, VAULT),
)
# An administrator of the skill's namespace who also reads `NOTES`.
BOB = principal(
    "admin", subject="bob@example.com", service_account=False, namespaces=(NAMESPACE, NOTES)
)
# A writer of the skill's namespace with no grant on a cited namespace.
CAROL = principal("writer", subject="carol@example.com", service_account=False)
VIEWER = principal(
    "viewer", subject="vera@example.com", service_account=False, namespaces=(NAMESPACE, NOTES)
)
RUN_ID = "run-2f4d8f0c"
MEMORY_ID = "0b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a11"
VAULT_ID = "7c1d9e3a-5b2f-4a8c-8e61-9d0f3b7a2c44"
NOW = datetime(2030, 3, 1, 12, 0, 0)


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    store = skill_store.install(monkeypatch)
    store.runs.add((NOTES, RUN_ID))
    store.memories |= {(NOTES, MEMORY_ID), (VAULT, VAULT_ID)}
    return store


@pytest.fixture()
def asked(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The namespaces each role check of a read asked about, in order."""
    found: list[list[str]] = []
    reach = skills.reach

    async def recording(org: str, namespaces: Sequence[str], **kwargs: Any) -> Any:
        found.append(list(namespaces))
        return await reach(org, namespaces, **kwargs)

    monkeypatch.setattr(skills, "reach", recording)
    return found


def _run(id: str = RUN_ID, namespace: str = NOTES) -> SkillEvidence:
    return SkillEvidence(kind="run", namespace=namespace, id=id)


def _memory(id: str = MEMORY_ID, namespace: str = NOTES) -> SkillEvidence:
    return SkillEvidence(kind="memory", namespace=namespace, id=id)


async def _save(evidence: list[SkillEvidence], expected: int = 0, body: str = "First.") -> str:
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(folder(body=body), expected, evidence=evidence))
    assert out.written, out
    return out.content_sha256


async def _publish(sha: str, revision: int = 1) -> None:
    with acting_as(BOB):
        await handle_skill_decide(
            SkillDecideInput(
                org=ORG,
                namespace=NAMESPACE,
                name=NAME,
                decision="publish",
                revision=revision,
                approved_sha256=sha,
            )
        )


async def _get(auth: AuthInfo | None, **fields: Any) -> SkillGetOutput:
    with acting_as(auth):
        return await skills.handle_skill_get(
            SkillGetInput(**{"org": ORG, "namespace": NAMESPACE, "name": NAME, **fields})
        )


def _evidence(out: SkillGetOutput) -> tuple[int, list[dict[str, Any]], bool]:
    return out.evidence_count, [e.model_dump() for e in out.evidence], out.evidence_withheld


async def test_get_reads_no_evidence_unless_asked(store: Skills, asked: list[list[str]]) -> None:
    """Fails if a reader or a role check for an entry's namespace runs on a plain
    `skill.get`, if a revision that names no evidence costs a read with the flag, or
    if a built-in or a missing skill answers a field."""
    await _save([_run(), _memory()])
    store.evidence_reads.clear()
    asked.clear()

    plain = await _get(ALICE, revision=1)

    assert plain.found and _evidence(plain) == (0, [], False)
    assert asked == [[NAMESPACE]] and store.evidence_reads == []

    with_flag = await _get(ALICE, revision=1, include_evidence=True)
    assert _evidence(with_flag) == (
        2,
        [
            {"position": 1, "kind": "run", "namespace": NOTES, "id": RUN_ID, "available": True},
            {
                "position": 2,
                "kind": "memory",
                "namespace": NOTES,
                "id": MEMORY_ID,
                "available": True,
            },
        ],
        False,
    )
    # One role check for the entries' namespaces, one call of each reader.
    assert asked[1:] == [[NAMESPACE], [NOTES]]
    assert store.evidence_reads == [("run", False), ("memory", False)]
    assert store.strong_asked == [True, True], "the save's read and this one are sequential"

    # A revision that names none: the flag adds no role check and no read.
    await _save([], 1, body="Second.")
    asked.clear()
    store.evidence_reads.clear()
    none = await _get(ALICE, revision=2, include_evidence=True)
    assert none.found and _evidence(none) == (0, [], False)
    assert asked == [[NAMESPACE]] and store.evidence_reads == []

    builtin = await _get(ALICE, name="loom", kind="builtin", include_evidence=True)
    assert builtin.found
    assert _evidence(builtin) == (0, [], False)
    missing = await _get(ALICE, revision=9, include_evidence=True)
    assert not missing.found and _evidence(missing) == (0, [], False)
    assert store.evidence_reads == []


async def test_get_withholds_entries_of_an_unreadable_namespace(store: Skills) -> None:
    """Fails if an id, a namespace or a position of an entry in a namespace the caller
    cannot read is answered, if `evidence_withheld` is false, or if a row of that
    namespace is looked up."""
    await _save([_memory(VAULT_ID, VAULT), _run()])
    store.runs_asked.clear()
    store.memories_asked.clear()

    out = await _get(BOB, revision=1, include_evidence=True)

    count, entries, withheld = _evidence(out)
    assert (count, withheld) == (2, True)
    assert entries == [
        {"position": 2, "kind": "run", "namespace": NOTES, "id": RUN_ID, "available": True}
    ]
    answer = out.model_dump_json()
    assert VAULT not in answer and VAULT_ID not in answer
    # Existence is read of the kept entry alone.
    assert store.runs_asked == [[(NOTES, RUN_ID)]] and store.memories_asked == []
    # Who could read every entry when they saved is on the answer already.
    assert out.contributors == ["alice@example.com"]


async def test_get_with_every_entry_withheld_answers_the_count_and_no_entry(
    store: Skills,
) -> None:
    """Fails if a caller with no grant on any entry's namespace is answered an entry,
    loses the count, or costs a read of a cited row."""
    await _save([_run(), _memory(), _memory(VAULT_ID, VAULT)])
    store.evidence_reads.clear()

    out = await _get(CAROL, revision=1, include_evidence=True)

    assert out.found and _evidence(out) == (3, [], True)
    assert store.evidence_reads == []
    answer = out.model_dump_json()
    assert not any(value in answer for value in (NOTES, VAULT, RUN_ID, MEMORY_ID, VAULT_ID))


async def test_get_answers_each_entry_its_stored_position(store: Skills) -> None:
    """Fails if the entries left after one is withheld are numbered from their place in
    the answer: with the second of three withheld, the positions are 1 and 3, the
    numbers a refused publish names."""
    await _save([_run(), _memory(VAULT_ID, VAULT), _memory()])
    store.memories.discard((NOTES, MEMORY_ID))

    count, entries, withheld = _evidence(await _get(BOB, revision=1, include_evidence=True))

    assert (count, withheld) == (3, True)
    assert [(e["position"], e["kind"], e["available"]) for e in entries] == [
        (1, "run", True),
        (3, "memory", False),
    ]


async def test_a_reader_below_writer_gets_the_evidence_of_a_published_revision_only(
    store: Skills,
) -> None:
    """Fails if a reader below writer is answered the evidence, or its count, of a
    draft, or a read of a cited row runs for a revision that reader is not answered."""
    first = await _save([_run()])
    await _publish(first)
    await _save([_memory()], 1, body="Second.")

    served = await _get(VIEWER, include_evidence=True)
    assert served.revision == 1
    assert _evidence(served) == (
        1,
        [{"position": 1, "kind": "run", "namespace": NOTES, "id": RUN_ID, "available": True}],
        False,
    )

    store.evidence_reads.clear()
    draft = await _get(VIEWER, revision=2, include_evidence=True)
    assert not draft.found and _evidence(draft) == (0, [], False)
    assert store.evidence_reads == []
    # The draft's writer reads its evidence.
    as_writer = await _get(ALICE, revision=2, include_evidence=True)
    assert [e.id for e in as_writer.evidence] == [MEMORY_ID]


async def test_get_refuses_evidence_at_a_past_record_time(store: Skills) -> None:
    """Fails if a read at a past record time answers evidence, which is read as it is
    now, or reads a row before it refuses."""
    first = await _save([_run()])
    await _publish(first)
    store.read.clear()
    store.evidence_reads.clear()

    with pytest.raises(PastTimeUnsupportedError) as refused:
        await _get(ALICE, include_evidence=True, known_as_of=datetime(2030, 1, 1, tzinfo=UTC))

    assert refused.value.status_code == 422
    assert "evidence is read as it is now: ask for it without `known_as_of`" in str(refused.value)
    assert store.read == [] and store.evidence_reads == []


def _draft(store: Skills, name: str, entries: list[tuple[str, str, str]]) -> None:
    """An open draft of `name` that cites `entries`."""
    origin = {"evidence": [{"kind": k, "namespace": ns, "id": i} for k, ns, i in entries]}
    sha = uuid.uuid5(uuid.NAMESPACE_OID, name).hex * 2
    store.add(name, 1, "save", 1, sha, origin=json.dumps(origin), at=NOW)


async def _report(auth: AuthInfo | None = ALICE) -> dict[str, Any]:
    with acting_as(auth):
        out = await skill_usage.handle_skill_usage(SkillUsageInput(org=ORG, namespace=NAMESPACE))
    return out.model_dump()


def _entries(draft: int) -> list[tuple[str, str, str]]:
    """Fifty rows only the draft numbered `draft` cites: 25 runs and 25 memories."""
    runs = [("run", NOTES, f"run-{draft}-{n}") for n in range(25)]
    memories = [("memory", NOTES, str(uuid.UUID(int=draft * 100 + n + 1))) for n in range(25)]
    return [*runs, *memories]


async def test_usage_caps_evidence_checks_and_says_so(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """200 drafts of 50 entries. Fails if more than 1,000 entries are checked, the
    number of reader calls grows with the drafts, a draft past the cap is given the
    code, or the report's statement omits the count left out."""
    monkeypatch.setattr(skill_usage, "naive_utc_now", lambda: NOW)
    store.weak_reads = True
    cited = {n: _entries(n) for n in range(200)}
    for entries in cited.values():
        store.runs |= {(ns, i) for kind, ns, i in entries if kind == "run"}
        store.memories |= {(ns, i) for kind, ns, i in entries if kind == "memory"}
    # One row is gone under the cap and one past it.
    store.runs.discard((NOTES, "run-5-0"))
    store.runs.discard((NOTES, "run-150-0"))
    for n in range(2):
        _draft(store, f"notes-{n:03d}", cited[n])
    few = await _report()
    calls = (len(store.origins_asked), len(store.runs_asked), len(store.memories_asked))
    assert calls == (1, 1, 1) and "not checked" not in few["statement"]
    for n in range(2, 200):
        _draft(store, f"notes-{n:03d}", cited[n])

    answer = await _report()

    many = (len(store.origins_asked), len(store.runs_asked), len(store.memories_asked))
    assert many == (2, 2, 2), "one point read and one call of each reader, as for two drafts"
    assert len(store.origins_asked[-1]) == 200
    checked = len(store.runs_asked[-1]) + len(store.memories_asked[-1])
    assert checked == usage.EVIDENCE_CHECKS_MAX == 1_000
    assert store.strong_asked == [False, False], "a report's reads are not sequential"
    stale = {s["name"]: s["stale"] for s in answer["skills"]}
    assert [name for name, codes in stale.items() if codes] == ["notes-005"]
    assert stale["notes-005"] == ["draft_evidence_gone"]
    assert answer["statement"].endswith(
        "180 drafts were not checked for evidence that is gone: a report checks at most "
        "1,000 entries."
    )


def test_the_cap_takes_whole_drafts_in_the_order_of_names() -> None:
    """Fails if a draft is checked in part, a draft after the first one left out is
    checked, a draft without evidence is counted, or one draft left out is said in
    the plural."""
    cited = {f"s{n:02d}": ["entry"] * 400 for n in range(3)}
    cited["s01b"] = ["entry"] * 10
    cited["none"] = []
    assert usage.drafts_checked(cited) == (["s00", "s01", "s01b"], 1)
    assert usage.drafts_checked({"a": ["entry"] * 50, "none": []}) == (["a"], 0)
    # One call of the memory reader takes the entries of a whole report.
    assert usage.EVIDENCE_CHECKS_MAX <= LIVE_HEADS_IDS_MAX
    said = usage.report_statement(days=30, kept_days=0, listed=0, cut=False, evidence_unchecked=1)
    assert said.endswith(
        "1 draft was not checked for evidence that is gone: a report checks at most 1,000 entries."
    )


async def test_get_and_usage_fail_when_the_liveness_read_fails(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head read raises. Fails if `skill.get` answers an entry `available`, or
    `skill.usage` answers at all, as if nothing were gone."""
    monkeypatch.setattr(skill_usage, "naive_utc_now", lambda: NOW)
    store.weak_reads = True
    await _save([_run(), _memory()])
    store.memories_fail = True

    with pytest.raises(RuntimeError, match="the memory head read failed"):
        await _get(ALICE, revision=1, include_evidence=True)
    with pytest.raises(RuntimeError, match="the memory head read failed"):
        await _report()

    # The run ledger's read failing fails both the same way.
    store.memories_fail, store.runs_fail = False, True
    with pytest.raises(RuntimeError, match="the run ledger read failed"):
        await _get(ALICE, revision=1, include_evidence=True)
    with pytest.raises(RuntimeError, match="the run ledger read failed"):
        await _report()
    # The plain read asks for none of it and is answered.
    assert (await _get(ALICE, revision=1)).found
