"""Unit tests of `run --stage use-guidance` of the knowledge factory example: the reader
checks the use guidance on every hit of its two searches, and a note of the stage's own
reads a lead until a person reviews it, on a scripted server. No ClickHouse and no
server."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType
from typing import Any, get_args

import httpx
import pytest

from server.memory.domain.use_guidance import NextStep
from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid
from tests.knowledge_factory_scripted import (
    CURATOR,
    MODEL_WRITTEN,
    ORG,
    READS,
    REPORTER,
    REVIEWER,
    TEAM,
    ScriptedLoom,
    actor,
    checks,
    cleanup,
    coded,
    follow_stages,
    garbled,
    lost,
    misses,
    not_routed,
    patched_example,
    read,
    refusal,
    run,
    scripted_server,
    stage,
    tokens,
)

MODULE = "knowledge_factory_stage_use_guidance.py"
STAGE = "use-guidance"
COVERAGE = "use_guidance"
SELECTED = ("--stage", STAGE)
SEARCH, QUERY = "memory.search", "search.query"
VERIFY, SET, GET = (f"memory.{name}" for name in ("verify", "set", "get"))
# One reading: the reader's pair of reads.
PAIR = [(SEARCH, REPORTER), (QUERY, REPORTER)]
# The calls of one passing stage, in order, with the role that sends each: the note's
# write and its reading, each review with the reviewer's own read before it and the
# reading after it, and the reading of the question.
CALLS = [
    (SET, CURATOR),
    *PAIR,
    (GET, CURATOR),
    (VERIFY, CURATOR),
    *PAIR,
    (GET, REVIEWER),
    (VERIFY, REVIEWER),
    *PAIR,
    *PAIR,
]
# Each write of the stage, as the script names it.
WRITES = {
    "the note's write": (STAGE, SET, 1),
    "the curator's review": (STAGE, VERIFY, 1),
    "the reviewer's review": (STAGE, VERIFY, 2),
}
# The last read of the note's third reading: what is scripted after it changes the
# reading of the question alone.
BEFORE_THE_QUESTION = (STAGE, QUERY, 3)
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id"}
DEFINITION = "definition/active-account"
NOTE_KEY = "note/report-timezone"
NOTE_ROW = f"{TEAM}|kf-curator|{NOTE_KEY}"
LEAD, FOLLOW = "validate_lead", "follow_if_applicable"
# The step and the reason the server decides from a row's review, and the three
# readings of the stage's note in order.
DECIDED = {
    "none": (LEAD, "no_attestation"),
    "process": (LEAD, "process_review_current"),
    "human": (FOLLOW, "human_review_current"),
}
READINGS = [
    {"after": "write", "next_step": LEAD, "reason": "no_attestation", "review": "none"},
    {
        "after": "process_review",
        "next_step": LEAD,
        "reason": "process_review_current",
        "review": "process",
    },
    {
        "after": "person_review",
        "next_step": FOLLOW,
        "reason": "human_review_current",
        "review": "human",
    },
]
# The reasons the server serves on the governed hit of a published definition.
OF_THE_COPY = ["required_evidence_unknown", "review_unknown", "freshness_unknown"]
# What this scripted server can get wrong of use guidance: a row that may be followed
# with no review or with a service account's, a person's review that leaves a row a
# lead, a hit without guidance, with a step that is not listed or of another source, a
# second read that serves other guidance for a stored row, and a review that rewrites
# the text it attests.
UNREVIEWED_FOLLOWABLE = "an unreviewed row may be followed"
PROCESS_FOLLOWABLE = "a service account's review makes a row followable"
PERSON_LEAD = "a person's review leaves a row a lead"
NO_GUIDANCE = "a hit carries no guidance"
UNLISTED_STEP = "a hit names a step that is not listed"
ANOTHER_SOURCE = "a hit is no stored row"
READS_DIFFER = "search.query serves other guidance for a row"
REVIEW_REWRITES = "a review rewrites the text"
REFUSES_REVIEW = "a review is refused for the hash it names"


class GuidedLoom(ScriptedLoom):
    """The scripted server with what the stage reads: `memory.verify`, and on every hit
    of a search the use guidance the server decides from the row's review. The governed
    hit of a definition is served from its published copy, whose review is not read:
    its step is `definition_step`."""

    definition_step = LEAD

    def decided(self, namespace: str, hit: dict[str, Any]) -> dict[str, Any]:
        if hit.get("governed"):
            return {"next_step": self.definition_step, "reasons": OF_THE_COPY, "review": "unknown"}
        row = self.state["rows"][f"{namespace}|{hit['agent']}|{hit['memory_key']}"]
        review = str(row.get("verification") or "none")
        step, reason = DECIDED[review]
        if review == "none" and UNREVIEWED_FOLLOWABLE in self.wrong:
            step = FOLLOW
        if review == "process" and PROCESS_FOLLOWABLE in self.wrong:
            step = FOLLOW
        if review == "human" and PERSON_LEAD in self.wrong:
            step = LEAD
        reasons = [reason, "source_asserted", "dispute_unknown"]
        return {"next_step": step, "reasons": reasons, "review": review}

    def on_memory_search(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        status, found = super().on_memory_search(who, body, call)
        if body.get("scope") == "shared":
            return status, found
        for hit in found["results"]:
            hit["source"] = "fact"
            hit["use_guidance"] = self.decided(body["namespace"], hit)
            if hit.get("governed"):
                continue
            if NO_GUIDANCE in self.wrong:
                del hit["use_guidance"]
            if UNLISTED_STEP in self.wrong:
                hit["use_guidance"]["next_step"] = "rely_on_it"
            if ANOTHER_SOURCE in self.wrong:
                hit["source"] = "derived"
        return status, found

    def on_search_query(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        assert (body["recipe"], body["explain"], body["top_k"]) == ("fast", True, 10), body
        status, found = super().on_search_query(who, body, call)
        for hit in found["memory"]["results"] if READS_DIFFER in self.wrong else []:
            if not hit.get("governed"):
                hit["use_guidance"] = {**hit["use_guidance"], "reasons": ["review_unknown"]}
        return status, found

    def on_memory_verify(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """An attestation of the row a body names by its key and its writer's agent, by
        the caller: refused for another hash than the row's, and a new version of the
        row with the same text."""
        row = self.row(body)
        if row is None:
            return 200, {"found": False, "changed": False}
        held = row["content_sha256"]
        if body.get("if_match_sha256") != held or REFUSES_REVIEW in self.wrong:
            return 409, refusal("PRECONDITION_FAILED", current_sha256=held)
        by = actor(who)
        changed = row.get("verified_by") != by
        if changed:
            self.clock += 1001
            row.update(verified_by=by, verification=by.partition(":")[0], version=self.clock)
        if REVIEW_REWRITES in self.wrong:
            row["content_sha256"] = held[::-1]
        names = ("memory_key", "verified_by", "verification", "version", "content_sha256")
        answer = {name: row[name] for name in names}
        return 200, {"found": True, "changed": changed, "namespace": body["namespace"], **answer}


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def module() -> ModuleType:
    return load_example(MODULE)


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch) -> GuidedLoom:
    loom = scripted_server(patch, GuidedLoom)
    assert isinstance(loom, GuidedLoom)
    follow_stages(kf, loom, patch)
    return loom


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> GuidedLoom:
    return fresh(kf, monkeypatch)


async def run_stage(kf: ModuleType, path: Path) -> tuple[int, dict[str, Any]]:
    return await run(kf, path, flags=SELECTED)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path) -> int:
    loom.stage = "cleanup"
    return await cleanup(kf, path)


def staged(loom: ScriptedLoom, op: str = "") -> list[dict[str, Any]]:
    """The calls the stage sent, all of them or those of `op`."""
    return [call for call in loom.calls if call["stage"] == STAGE and op in ("", call["op"])]


def wrong(what: str) -> Any:
    """Scripted after a call: from here on the server gets `what` wrong."""
    return lambda loom: loom.wrong.add(what)


def failed(result: dict[str, Any]) -> set[str]:
    return {name for name, passed in checks(result).items() if not passed}


def detail_of(result: dict[str, Any], name: str) -> str:
    return str(next(check for check in result["checks"] if check["name"] == name)["detail"])


def overlay(kf: ModuleType) -> dict[str, Any]:
    """What the flag adds to the default loop's expected result."""
    name = OVERLAYS[kf.DEFAULT_CASE][" ".join(SELECTED)]
    assert name == load_example(MODULE).FIXTURE_FILES[-1]
    return dict(json.loads((kf.FIXTURE / name).read_text())["result"])


def note(kf: ModuleType) -> dict[str, Any]:
    """The stage's note, as its fixture holds it."""
    return dict(json.loads((kf.FIXTURE / load_example(MODULE).NOTE).read_text()))


# ---- the passing run -------------------------------------------------------------------


async def test_the_use_guidance_stage_passes_and_its_entry_reads_exercised(
    kf: ModuleType,
    server: GuidedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json")
    printed = capsys.readouterr()
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())["result"]
    over = overlay(kf)
    assert code == 0 and result["status"] == "passed"
    assert comparable(result) == overlaid(expected, over)
    assert json.loads(printed.out) == result
    said = printed.err.splitlines()
    copy = ", ".join(OF_THE_COPY)
    assert [line for line in said if line.startswith("  use-guidance: ")] == [
        "  use-guidance: note after its write: validate_lead (no_attestation)",
        "  use-guidance: note after a service account's review: validate_lead"
        " (process_review_current)",
        "  use-guidance: note after a person's review: follow_if_applicable (human_review_current)",
        f"  use-guidance: definition/active-account as served: validate_lead ({copy})",
    ]
    assert said[-1] == "16 of 28 coverage entries exercised; qualified: true"
    assert result["stages_selected"] == [STAGE]
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, STAGE]
    entry = stage(result, STAGE)
    # The three readings of the note, each with every reason as served.
    assert entry["note"]["key"] == NOTE_KEY == note(kf)["memory_key"]
    readings = entry["note"]["readings"]
    assert [{k: v for k, v in row.items() if k != "reasons"} for row in readings] == READINGS
    assert all(row["reasons"][0] == row["reason"] and len(row["reasons"]) == 3 for row in readings)
    assert entry["definition"] == {
        "key": DEFINITION,
        "next_step": LEAD,
        "reasons": OF_THE_COPY,
        "review": "unknown",
    }
    # One row per key the question's two reads returned, the definition's first.
    hits = entry["hits"]
    assert hits[0]["key"] == DEFINITION and hits[0]["used_as"] == "published_definition"
    assert all(hit["reads"] == [SEARCH, QUERY] for hit in hits)
    assert {hit["used_as"] for hit in hits[1:]} <= {"followed", "lead"}
    assert set(hits[0]) == {"key", "governed", "next_step", "reasons", "review", "used_as", "reads"}
    assert result["coverage"][COVERAGE] == {
        "kind": "extension",
        "exercised": True,
        "gates_qualified": False,
    }
    # The overlay holds what the flag adds and nothing the default result holds as is.
    assert set(over) == {"stages_selected", "stages", "coverage", "checks"}
    assert [found["stage"] for found in over["stages"]] == [STAGE]
    assert {check["stage"] for check in over["checks"]} == {STAGE}
    assert list(over["coverage"]) == [COVERAGE]
    assert [(call["op"], call["subject"]) for call in staged(server)] == CALLS
    # The note is served, attested by the person, with the text of its write.
    row = server.state["rows"][NOTE_ROW]
    assert (row["status"], row["verified_by"], row["value"]) == (
        "active",
        "human:kf-reviewer",
        note(kf)["value"],
    )
    # A run without the flag sends none of the stage's calls and names the flag.
    with monkeypatch.context() as patch:
        loaded: list[str] = []
        sibling = kf.sibling
        patch.setattr(kf, "sibling", lambda name: loaded.append(name) or sibling(name))
        plain = fresh(kf, patch)
        code, result = await run(kf, tmp_path / "plain.json")
        assert code == 0 and result["stages_selected"] == [] and loaded == []
        assert result["coverage"][COVERAGE] == {
            "kind": "extension",
            "exercised": False,
            "gates_qualified": False,
            "needs": "--stage use-guidance",
        }
        assert not plain.ops(VERIFY) and not plain.ops(QUERY)
        assert STAGE not in [entry["stage"] for entry in result["stages"]]
    # A run of another case reads it as a flag of the default loop.
    assert kf.coverage("two-source", [])[COVERAGE]["needs"] == "--case correction"


async def test_the_reply_is_built_from_the_definition_and_the_followed_hits(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 0
    hits = {hit["key"]: hit for hit in entry["hits"]}
    reply = entry["reply"]
    # The scripted server holds no review of the loop's own rows: each is a lead.
    leads = [key for key, hit in hits.items() if hit["used_as"] == "lead"]
    assert leads and all(hits[key]["next_step"] == LEAD for key in leads)
    assert reply == {"built_from": [DEFINITION], "leads": leads}
    assert sorted([*reply["built_from"], *reply["leads"]]) == sorted(hits)
    # Nothing is written for the reply: the stage's one write is the note.
    assert [call["body"]["memory_key"] for call in staged(server, SET)] == [NOTE_KEY]


# ---- failures ---------------------------------------------------------------------------


@pytest.mark.parametrize("what", [NO_GUIDANCE, UNLISTED_STEP, ANOTHER_SOURCE])
async def test_a_hit_without_guidance_or_with_an_unlisted_step_fails_the_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path, what: str
) -> None:
    server.script[BEFORE_THE_QUESTION] = wrong(what)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == {"guidance_on_every_hit"}
    assert entry["detail"] == "failed checks: guidance_on_every_hit"
    # The detail names each read, the key and what was served.
    detail = detail_of(result, "guidance_on_every_hit")
    lead = next(hit["key"] for hit in entry["hits"] if hit["key"] != DEFINITION)
    served = {
        NO_GUIDANCE: "source fact, no guidance",
        UNLISTED_STEP: "source fact, rely_on_it (no_attestation, source_asserted, dispute_unknown)",
        ANOTHER_SOURCE: "source derived, validate_lead"
        " (no_attestation, source_asserted, dispute_unknown)",
    }[what]
    assert f"{SEARCH} {lead}: {served}" in detail and f"{QUERY} {lead}: {served}" in detail
    assert DEFINITION not in detail


async def test_guidance_that_differs_between_the_two_reads_fails_the_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    server.script[BEFORE_THE_QUESTION] = wrong(READS_DIFFER)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"guidance_equal_on_both_reads"}
    # The detail names each key the two reads disagree on, and the pair of reads was
    # repeated for the whole wait.
    apart = detail_of(result, "guidance_equal_on_both_reads").split(", ")
    assert apart == [hit["key"] for hit in entry["hits"] if hit["key"] != DEFINITION]
    assert len(staged(server, QUERY)) == 3 + kf.VISIBILITY_READS


async def test_the_two_reads_are_repeated_until_they_agree(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    def late(loom: ScriptedLoom) -> None:
        # The next read derives no dispute in time: its hits read other guidance.
        loom.wrong.add(READS_DIFFER)
        loom.script[(STAGE, QUERY, 4)] = lambda loom: loom.wrong.discard(READS_DIFFER)

    server.script[BEFORE_THE_QUESTION] = late
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    # One more pair of reads: the one that agreed.
    assert len(staged(server, QUERY)) == len(staged(server, SEARCH)) == 5


async def test_a_note_that_reads_followable_before_any_review_fails_the_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    server.wrong.add(UNREVIEWED_FOLLOWABLE)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"unreviewed_note_is_a_lead"}
    # The check holds what each read served last, and the reading records it.
    served = "follow_if_applicable (no_attestation, source_asserted, dispute_unknown)"
    assert detail_of(result, "unreviewed_note_is_a_lead") == (
        f"{SEARCH}: {served}; {QUERY}: {served}"
    )
    first = entry["note"]["readings"][0]
    assert (first["after"], first["next_step"], first["review"]) == ("write", FOLLOW, "none")
    # The pair of reads was repeated for the whole wait, and the reviews followed.
    assert len(staged(server, SEARCH)) == kf.VISIBILITY_READS + 3
    assert len(staged(server, VERIFY)) == 2


async def test_a_process_review_that_makes_the_note_followable_fails_the_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    server.wrong.add(PROCESS_FOLLOWABLE)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"process_reviewed_note_is_a_lead"}
    second = entry["note"]["readings"][1]
    assert (second["after"], second["next_step"]) == ("process_review", FOLLOW)
    assert (second["reason"], second["review"]) == ("process_review_current", "process")


async def test_a_persons_review_that_leaves_the_note_a_lead_fails_the_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    server.wrong.add(PERSON_LEAD)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"person_reviewed_note_may_be_followed"}
    third = entry["note"]["readings"][2]
    assert (third["after"], third["next_step"]) == ("person_review", LEAD)
    assert (third["reason"], third["review"]) == ("human_review_current", "human")
    # The note is then a lead of the reader's, and its reply is built from no lead.
    assert checks(result)["reply_built_from_no_lead"]


@pytest.mark.parametrize("step", get_args(NextStep))
async def test_the_definitions_step_is_printed_and_not_asserted(
    kf: ModuleType,
    server: GuidedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    step: str,
) -> None:
    server.definition_step = step
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 0 and (result["status"], entry["status"]) == ("passed", "passed")
    copy = ", ".join(OF_THE_COPY)
    line = f"  use-guidance: {DEFINITION} as served: {step} ({copy})"
    assert line in capsys.readouterr().err.splitlines()
    assert entry["definition"]["next_step"] == step
    # Whatever its step, the reader uses the governed definition as published.
    first = entry["hits"][0]
    assert (first["key"], first["used_as"]) == (DEFINITION, "published_definition")
    assert entry["reply"]["built_from"] == [DEFINITION]


async def test_a_question_that_is_not_served_the_governed_definition_fails_the_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    def ungoverned(loom: ScriptedLoom) -> None:
        # The published copy is gone: the question's reads return stored rows alone.
        loom.state["shared"].clear()

    server.script[BEFORE_THE_QUESTION] = ungoverned
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, STAGE)["status"] == "failed"
    assert failed(result) == {"definition_guidance_printed", "reply_built_from_no_lead"}


async def test_the_reader_builds_its_report_from_no_lead(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A reader that follows every hit, whatever its step.
    monkeypatch.setattr(kf.sibling(MODULE), "used_as", lambda row, key: "followed")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"reply_built_from_no_lead"}
    # The detail names each key the reply rests on whose step does not allow it.
    leads = [hit["key"] for hit in entry["hits"] if hit["next_step"] != FOLLOW]
    assert leads[0] == DEFINITION and len(leads) > 1
    assert detail_of(result, "reply_built_from_no_lead") == ", ".join(leads[1:])
    assert entry["reply"]["built_from"] == [hit["key"] for hit in entry["hits"]]


async def test_the_stage_reviews_only_its_own_note(
    kf: ModuleType, module: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    before: dict[str, Any] = {}

    def held(loom: ScriptedLoom) -> None:
        before.update({key: row.get("verified_by") for key, row in loom.state["rows"].items()})

    server.script[("evidence", "run.get", 1)] = held
    code, _ = await run_stage(kf, tmp_path / "result.json")
    assert code == 0
    key, value = note(kf)["memory_key"], note(kf)["value"]
    # One write, of the fixture's note: active, of no memory type and with no source.
    (write,) = (call["body"] for call in staged(server, SET))
    assert {name: write[name] for name in module.NEEDS[SET]} == {
        "memory_key": key,
        "value": value,
        "if_match_sha256": "absent",
    }
    assert not {"proposed", "memory_type", "source_trace", "source_resource_id"} & set(write)
    # Two reviews, of that key alone, each of the hash its sender just read.
    reviews = staged(server, VERIFY)
    assert [call["subject"] for call in reviews] == [CURATOR, REVIEWER]
    sha256 = server.state["rows"][NOTE_ROW]["content_sha256"]
    for call in reviews:
        sent = {name: call["body"][name] for name in module.NEEDS[VERIFY]}
        assert sent == {"memory_key": key, "agent": "kf-curator", "if_match_sha256": sha256}
        assert not {"actor", "revoke", "memory_id"} & set(call["body"])
    assert {call["body"]["memory_key"] for call in staged(server, GET)} == {key}
    # No other row's review state changed.
    after = {name: row.get("verified_by") for name, row in server.state["rows"].items()}
    assert {name: by for name, by in after.items() if name != NOTE_ROW} == before
    assert after[NOTE_ROW] == "human:kf-reviewer" and NOTE_ROW not in before


def moved(loom: ScriptedLoom) -> None:
    """Scripted after the curator's review: the note holds other text."""
    loom.state["rows"][NOTE_ROW]["content_sha256"] = "0" * 64


@pytest.mark.parametrize("how", ["each review rewrites it", "it moved between the reviews"])
async def test_a_review_that_changes_the_notes_hash_fails_the_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path, how: str
) -> None:
    each = how == "each review rewrites it"
    if each:
        server.wrong.add(REVIEW_REWRITES)
    else:
        server.script[(STAGE, VERIFY, 1)] = moved
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, STAGE)["status"] == "failed"
    person = {"person_review_recorded"}
    assert failed(result) == ({"process_review_recorded"} | person if each else person)
    # Each review was sent once, and named the hash its sender read.
    assert [call["subject"] for call in staged(server, VERIFY)] == [CURATOR, REVIEWER]


async def test_a_review_refused_for_its_hash_fails_the_stage_and_is_not_sent_again(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    server.wrong.add(REFUSES_REVIEW)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert entry["detail"] == "memory.verify as curator: 409 PRECONDITION_FAILED"
    assert len(staged(server, VERIFY)) == 1 and len(entry["note"]["readings"]) == 1


async def test_a_note_that_is_not_stored_active_stops_the_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    held = httpx.Response(200, json={"status": "proposed", "content_sha256": "0" * 64})
    server.script[(STAGE, SET, 1)] = held
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"guidance_note_written"}
    assert detail_of(result, "guidance_note_written") == "proposed"
    assert entry["detail"] == "memory.set as curator did not store the note active"
    assert len(staged(server)) == 1


def test_the_stages_listed_steps_are_the_servers(module: ModuleType) -> None:
    assert module.STEPS == get_args(NextStep)
    assert (module.LEAD, module.FOLLOW) == (LEAD, FOLLOW)
    # Each reading names a step of the list and a reason the server can serve.
    for _, step, reason, review, _ in module.READINGS.values():
        assert step in module.STEPS and DECIDED[review] == (step, reason)


# ---- every check has a fault -----------------------------------------------------------


def lost_copy(loom: ScriptedLoom) -> None:
    loom.state["shared"].clear()


FAULTS: list[tuple[str, tuple[str, str, int], Any, set[str]]] = [
    (
        "a note stored as a proposal",
        (STAGE, SET, 1),
        httpx.Response(200, json={"status": "proposed", "content_sha256": "0" * 64}),
        {"guidance_note_written"},
    ),
    (
        "an unreviewed row that may be followed",
        ("evidence", "run.get", 1),
        wrong(UNREVIEWED_FOLLOWABLE),
        {"unreviewed_note_is_a_lead"},
    ),
    (
        "a review that rewrites the text",
        ("evidence", "run.get", 1),
        wrong(REVIEW_REWRITES),
        {"process_review_recorded", "person_review_recorded"},
    ),
    (
        "a service account's review that makes a row followable",
        ("evidence", "run.get", 1),
        wrong(PROCESS_FOLLOWABLE),
        {"process_reviewed_note_is_a_lead"},
    ),
    (
        "a note that moved between the reviews",
        (STAGE, VERIFY, 1),
        moved,
        {"person_review_recorded"},
    ),
    (
        "a person's review that leaves a row a lead",
        ("evidence", "run.get", 1),
        wrong(PERSON_LEAD),
        {"person_reviewed_note_may_be_followed"},
    ),
    (
        "a hit without guidance",
        BEFORE_THE_QUESTION,
        wrong(NO_GUIDANCE),
        {"guidance_on_every_hit"},
    ),
    (
        "a second read that serves other guidance",
        BEFORE_THE_QUESTION,
        wrong(READS_DIFFER),
        {"guidance_equal_on_both_reads"},
    ),
    (
        "a question that is not served the governed definition",
        BEFORE_THE_QUESTION,
        lost_copy,
        {"definition_guidance_printed", "reply_built_from_no_lead"},
    ),
]


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_use_guidance_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: GuidedLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Any,
    failing: set[str],
) -> None:
    path = tmp_path / "result.json"
    server.script[after] = change
    code, result = await run_stage(kf, path)
    assert failed(result) == failing, fault
    assert code == 1 and stage(result, STAGE)["status"] == "failed"
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    # A write is sent once whatever the server got wrong.
    assert len(staged(server, SET)) == 1 and len(staged(server, VERIFY)) <= 2
    assert await clean(kf, server, path) == 0 and not server.state["rows"]


def test_every_check_of_the_stage_use_guidance_expected_result_has_a_fault(
    kf: ModuleType,
) -> None:
    over = overlay(kf)
    checked = [check["name"] for check in over["checks"]]
    assert set().union(*(failing for *_, failing in FAULTS)) == set(checked)
    assert all(check["passed"] for check in over["checks"])
    assert len(set(checked)) == len(checked) == 10
    # The checks of the three readings are the ones the module names, in its order.
    module = load_example(MODULE)
    named = [check for *_, check in module.READINGS.values()]
    assert [name for name in checked if name in named] == named
    (entry,) = over["stages"]
    assert entry["note"] == {
        "key": NOTE_KEY,
        "readings": [{**row, "reasons": "<reasons>"} for row in READINGS],
    }
    assert {name: entry[name] for name in ("hits", "definition", "reply")} == {
        "hits": "<hits>",
        "definition": "<definition>",
        "reply": "<reply>",
    }


# ---- what every module of the example keeps --------------------------------------------


async def test_every_op_stage_use_guidance_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, module: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    code, _ = await run_stage(kf, tmp_path / "result.json")
    sent = staged(server)
    assert code == 0 and {call["op"] for call in sent} == set(module.NEEDS)
    assert set(module.NEEDS) == {op for op, _ in CALLS}
    # What the SDK puts under the fields of a call.
    identity = set(server.ops("namespace.list_mine")[0]["body"])
    assert IDENTITY <= identity
    for op, fields in module.NEEDS.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        # Every field a call sends beside the identity is one preflight asked for.
        for call in sent:
            if call["op"] == op:
                assert set(call["body"]) - identity <= set(fields), op
    # The two ops only this stage calls, and the fields it adds to the loop's probe.
    assert set(module.NEEDS) - set(kf.NEEDS) == {QUERY, VERIFY}
    asked = kf.merged(kf.NEEDS, module.NEEDS)
    assert {op: asked[op] for op in kf.NEEDS} == kf.NEEDS
    assert (asked[QUERY], asked[VERIFY]) == (module.NEEDS[QUERY], module.NEEDS[VERIFY])
    # The first read is the entry's own search, with the fields the entry sends.
    assert set(module.NEEDS[SEARCH]) == {"query", *kf.SEARCH} - {"agent", "session_id"}
    assert server.ops("ops.capabilities")


async def test_every_call_of_stage_use_guidance_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    for call in staged(server):
        body, op = call["body"], call["op"]
        # Every call is in the team namespace of the run's org, with no user or session.
        assert (body["org"], body["namespace"]) == (ORG, TEAM), op
        assert (body["user_id"], body["session_id"]) == ("-", "-"), op
        assert call["subject"] in (REVIEWER, CURATOR, REPORTER), op
        assert body.get("memory_key", NOTE_KEY) == NOTE_KEY, op
        # No call sends who wrote or attested a row or where it came from: the server
        # sets each.
        assert not {"actor", "source_class", "source_trace"} & set(body), op
    # The cleanup erased the note and its attestations with the team namespace.
    assert not server.state["rows"]


async def test_stage_use_guidance_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, module: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    await run_stage(kf, tmp_path / "result.json")
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(module.NEEDS))
    # Four readings: each one search of the entry's own, this namespace, no reranker.
    searches = [call["body"] for call in staged(server, SEARCH)]
    assert len(searches) == 4
    for body in searches:
        assert (body["rerank"], body["retrieval_budget"]) == ("none", "fast")
        assert (body["namespace_scope"], body["search_mode"]) == ("this", "rrf")
        assert not {"explain", "live"} & set(body)
    # And one search across sources: this namespace, the fast preset, `explain` set,
    # and no live source.
    across = [call["body"] for call in staged(server, QUERY)]
    assert len(across) == 4
    for body in across:
        assert (body["namespace_scope"], body["recipe"]) == ("this", "fast")
        assert (body["explain"], body["top_k"]) == (True, 10)
        assert not {"live", "reviewed_only", "bodies"} & set(body)
    assert [body["query"] for body in across] == [body["query"] for body in searches]
    assert [body["query"] for body in across] == [note(kf)["value"]["note"]] * 3 + [kf.QUESTION]
    # The stage sends nothing over MCP.
    assert not server.posts


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_stage_use_guidance_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert stage(result, STAGE)["status"] == "not_run" and not staged(server)


AFTER_THE_PROBE = [
    (STAGE, op, 1 + sum(1 for found, _ in CALLS[:at] if found == op))
    for at, (op, _) in enumerate(CALLS)
]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at)) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_stage_use_guidance_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    # A build that does not serve the op: a 404 without a code.
    server.script[at] = not_routed()
    code, result = await run_stage(kf, path)
    entry, op = stage(result, STAGE), at[1]
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"].startswith(f"{op} as ") and entry["detail"].endswith("404")
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    # The result file lists what the run created, and `cleanup` removes it.
    assert await clean(kf, server, path) == 0 and read(path)["cleanup"] == "completed"
    assert not server.state["rows"]


async def test_the_default_run_passes_when_only_an_op_of_stage_use_guidance_is_missing(
    kf: ModuleType, module: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    only = set(module.NEEDS) - set(kf.NEEDS)
    assert only == {QUERY, VERIFY}
    server.lacks_ops |= only
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_stage_use_guidance_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path
) -> None:
    def search_lags(loom: ScriptedLoom) -> None:
        # The reader's next search reaches a replica without the write.
        loom.lag(REPORTER, SEARCH, 1)

    def across_lags(loom: ScriptedLoom) -> None:
        # The reader's next search across sources serves the row of the version before.
        loom.lag(REPORTER, QUERY, 1)

    def row_lags(loom: ScriptedLoom) -> None:
        # The reviewer's read of the note reaches a replica without the curator's review:
        # the hash is the same, since a review changes no text.
        loom.lag(REVIEWER, GET, 1)
        loom.lag(REPORTER, QUERY, 1)

    server.script[(STAGE, SET, 1)] = search_lags
    server.script[(STAGE, VERIFY, 1)] = row_lags
    server.script[(STAGE, VERIFY, 2)] = across_lags
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(reads == 0 for _, reads in server.lagging.values())
    # One more pair of reads for each lag that hid a write, and each write once.
    assert len(staged(server, SEARCH)) == len(staged(server, QUERY)) == 7
    assert len(staged(server, SET)) == 1 and len(staged(server, VERIFY)) == 2
    assert len(staged(server, GET)) == 2
    assert all(check["passed"] for check in result["checks"])
    readings = stage(result, STAGE)["note"]["readings"]
    assert [{k: v for k, v in row.items() if k != "reasons"} for row in readings] == READINGS


@pytest.mark.parametrize("write", list(WRITES))
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_stage_use_guidance_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path, write: str, how: str
) -> None:
    path = tmp_path / "result.json"
    at = WRITES[write]
    # A lost answer and a proxy's page come after the server stored the write; a 503
    # comes in its place.
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[at] = ends[how]
    code, result = await run_stage(kf, path)
    entry, (_, op, number) = stage(result, STAGE), at
    # A write the server stored is settled by one read of the note, and the run goes
    # on; one it did not store is read for the whole wait, and the stage fails.
    settled = how != "a 503"
    assert code == (0 if settled else 1)
    assert (result["status"], entry["status"]) == (("passed",) * 2 if settled else ("failed",) * 2)
    reads = len(staged(server, GET))
    if settled:
        assert reads == 3 and all(check["passed"] for check in result["checks"])
    else:
        role = "reviewer" if number == 2 else "curator"
        said = f"{op} as {role} got no usable answer: 503 BACKEND_UNAVAILABLE"
        assert entry["detail"] == said
        assert reads == kf.VISIBILITY_READS + (0 if op == SET else number)
    # The write is sent once, whatever its answer, and no later write follows a failure.
    sent = [(call["subject"], json.dumps(call["body"])) for call in staged(server, op)]
    assert len(sent) == len(set(sent)) == (number if not settled else len(staged(server, op)))
    assert len(staged(server, SET)) == 1 and len(staged(server, VERIFY)) <= 2
    assert await clean(kf, server, path) == 0 and not server.state["rows"]


async def test_a_failure_at_each_call_of_stage_use_guidance_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_stage(kf, tmp_path / "passing.json")
        assert code == 0
    # Each call of the stage in a passing run, as the script names it.
    each: list[tuple[str, str, int]] = []
    for call in staged(passing):
        key = (STAGE, call["op"])
        each.append((*key, 1 + sum(1 for found in each if found[:2] == key)))
    assert each == AFTER_THE_PROBE and len(each) == len(set(each)) == len(CALLS)
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[failing] = coded(500, "INTERNAL")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_stage(kf, path)
            assert code == 1 and result["status"] == "failed", failing
            assert stage(result, STAGE)["status"] == "failed", failing
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert not loom.state["rows"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_stage_use_guidance(
    kf: ModuleType, server: GuidedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err
