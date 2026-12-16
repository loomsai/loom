"""The opt-in stage `use-guidance` of the knowledge factory example: the reader checks
the use guidance on what a search serves, and a person's review changes a note's step.

`knowledge_factory.py run --stage use-guidance` loads this module and runs
`use_guidance` after the stages of the default loop. Every search hit of a stored row
carries `use_guidance`: a next step, the reasons for it and the facts they were decided
from. The curator, a service account, writes a note of the stage's own as an active
team row. The reader's two searches, `memory.search` and `search.query`, serve it as a
lead to validate, with the reason `no_attestation`. The curator's own `memory.verify`
leaves it a lead, with `process_review_current`, and the reviewer's, a person's, makes
it a row to follow where it applies, with `human_review_current`. A review changes no
text: the row holds the hash of its write after both.

The reader then searches the loop's question with both reads. Every hit carries
guidance with one of the six steps, and a key both reads return carries the same
guidance on both. The corrected definition's guidance is printed as served and no step
is asserted for it: the definition is served from its published copy, and its step is
the server's to decide from other facts than a review. The scripted reader builds its
reply from the published definition and the hits it may follow, and lists the leads
apart. The reply is a value of the result: nothing is written for it.

The stage reviews a note of its own because the loop's team note was accepted from a
proposal, and an accepted proposal carries its acceptor's review. The server decides
every step from stored facts, with no model call, and the stage sends no actor. A write
or a review that got no usable answer is settled by a read and never sent again. The
module imports the standard library only, and takes everything else from the run it is
given.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).resolve().parent / "knowledge_factory_fixture"
# Relative to `knowledge_factory_fixture/`: the note the stage writes and reviews, and
# what a run with `--stage use-guidance` adds to the default loop's expected result.
NOTE = "stage-use-guidance/note.json"
FIXTURE_FILES = (NOTE, "stage-use-guidance/expected.json")
SEARCH, QUERY = "memory.search", "search.query"
VERIFY, SET, GET = (f"memory.{name}" for name in ("verify", "set", "get"))
# Every op the stage calls, with the request fields it sends beside the identity. A run
# that selects the stage asks the deployment for each in preflight. The first search is
# the loop's own, with the fields the entry sends.
NEEDS: dict[str, list[str]] = {
    SEARCH: ["query", "namespace_scope", "search_mode", "rerank", "bodies", "retrieval_budget"],
    QUERY: ["query", "top_k", "namespace_scope", "recipe", "explain"],
    VERIFY: ["memory_key", "agent", "if_match_sha256"],
    SET: ["memory_key", "value", "if_match_sha256"],
    GET: ["memory_key"],
}
# The second read of a reading: this namespace, the fast preset, which calls no
# reranker, and `explain`, under which the answer-first rules withhold no memory hit.
# The memory section still leaves out a hit the calibration flags below its threshold,
# so only a key both reads return is compared.
ACROSS: dict[str, Any] = {"top_k": 10, "namespace_scope": "this", "recipe": "fast", "explain": True}
# The next steps a hit's guidance can name, in the server's order.
STEPS = (
    "inspect_only",
    "clarify_dispute",
    "recheck_source",
    "obtain_review",
    "validate_lead",
    "follow_if_applicable",
)
LEAD, FOLLOW = STEPS[4], STEPS[5]
# The kinds of hit the server gives guidance for: a stored row.
SOURCES = ("fact", "anchor")
REVIEWER, CURATOR, REPORTER = "reviewer", "curator", "reporter"
ABSENT, ACTIVE = "absent", "active"
NOT_RECORDED = "not_recorded"
# Each reading of the note, by the write it follows: how a line names that write, the
# step, the reason and the review both reads must serve, and the check that says so.
# The other reasons on the hit are recorded and not compared.
READINGS: dict[str, tuple[str, str, str, str, str]] = {
    "write": ("its write", LEAD, "no_attestation", "none", "unreviewed_note_is_a_lead"),
    "process_review": (
        "a service account's review",
        LEAD,
        "process_review_current",
        "process",
        "process_reviewed_note_is_a_lead",
    ),
    "person_review": (
        "a person's review",
        FOLLOW,
        "human_review_current",
        "human",
        "person_reviewed_note_may_be_followed",
    ),
}
# What the reader does with a hit: it uses the published definition as published,
# follows a hit whose step allows it, and treats every other hit as a lead.
PUBLISHED, FOLLOWED, A_LEAD = "published_definition", "followed", "lead"


def load(run: Any) -> tuple[str, dict[str, Any]]:
    """The key and the value of the stage's note, read before the stage's first call:
    the stage fails on a file that is absent or malformed."""
    try:
        note = json.loads((FOLDER / NOTE).read_text())
        key, value = note["memory_key"], note["value"]
        if not (isinstance(key, str) and key and isinstance(value["note"], str) and value["note"]):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as error:
        detail = f"the fixture of the stage did not load: {type(error).__name__}"
        raise run.Stop("failed", detail) from None
    return key, dict(value)


def hit_of(hits: list[dict[str, Any]], key: str) -> dict[str, Any]:
    """The first hit of `key` among `hits`; empty when none holds it."""
    return next((dict(hit) for hit in hits if hit.get("memory_key") == key), {})


def guidance_of(hits: list[dict[str, Any]], key: str) -> dict[str, Any]:
    """The use guidance on the hit of `key` among `hits`; empty when it carries none."""
    found = hit_of(hits, key).get("use_guidance")
    return dict(found) if isinstance(found, dict) else {}


def said(guidance: dict[str, Any]) -> str:
    """A guidance as a line prints it: the step, and the reasons in the server's order."""
    if not guidance:
        return "no guidance"
    reasons = ", ".join(str(reason) for reason in guidance.get("reasons") or [])
    return f"{guidance.get('next_step') or NOT_RECORDED} ({reasons})"


async def reading(run: Any, query: str) -> dict[str, list[dict[str, Any]]]:
    """One pair of reads by the reader for `query`, the hits of each by its op:
    `memory.search` as the entry sends it, and the memory hits of `search.query`."""
    first = (await run.search(query)).data
    second = await run.call(REPORTER, QUERY, query=query, **ACROSS)
    across = second.get("memory") or {}
    return {SEARCH: list(first.get("results") or []), QUERY: list(across.get("results") or [])}


async def settled(run: Any, role: str, key: str, op: str, answer: Any, shows: Any) -> Any:
    """The note as `role` reads it once `shows` holds for the row: what settles a write
    or a review that got no usable answer, which is never sent again. The stage fails
    when the read does not show it."""
    row = {"agent": run.AGENTS[CURATOR], "memory_key": key}
    got, _, seen = await run.until(lambda: run.call(role, GET, **row), shows)
    if not seen:
        detail = f"{op} as {role} got no usable answer: {answer.text}"
        raise run.Stop("failed", detail, answer.request_id)
    run.say(f"{op} got no usable answer; a read shows it")
    return got


async def use_guidance(run: Any) -> None:
    """Write the stage's note, read it before and after each of its two reviews, and
    then read the guidance on every hit of the loop's question."""
    key, value = load(run)
    none = {"next_step": NOT_RECORDED, "reasons": [], "review": NOT_RECORDED}
    run.entry().update(
        note={"key": key, "readings": []},
        hits=[],
        definition={"key": run.DEFINITION_KEY, **none},
        reply={"built_from": [], "leads": []},
    )
    sha256 = await written(run, key, value)
    await note_reading(run, key, value["note"], "write")
    await review(run, CURATOR, key, sha256, "process_review_recorded")
    await note_reading(run, key, value["note"], "process_review")
    await review(run, REVIEWER, key, sha256, "person_review_recorded")
    await note_reading(run, key, value["note"], "person_review")
    await question(run)


async def written(run: Any, key: str, value: dict[str, Any]) -> str:
    """The curator writes the note as an active team row, under a key nothing else
    writes: no `proposed`, no source and no memory type. Returns the hash of the write.
    The stage stops on a note that is not stored active: a row that waits for review
    has no step to read."""
    answer = await run.send(CURATOR, SET, memory_key=key, value=value, if_match_sha256=ABSENT)
    if answer.status == 200 or answer.refused:
        row = run.accepted(answer, f"{SET} as {CURATOR}")
    else:
        row = await settled(run, CURATOR, key, SET, answer, lambda got: bool(got.get("found")))
    status = str(row.get("status") or NOT_RECORDED)
    if not run.check("guidance_note_written", status == ACTIVE, status, answer.request_id):
        raise run.Stop("failed", f"{SET} as {CURATOR} did not store the note active")
    return str(row.get("content_sha256") or "")


async def review(run: Any, role: str, key: str, sha256: str, check: str) -> None:
    """`role` reads the note and attests the hash of its own read with `memory.verify`,
    once. The server names the attester from the token: a service account's review
    reads `process` and a person's `human`. A review changes no text, so the answer
    holds `sha256`, the hash of the note's write. A refusal stops the stage: nothing
    else writes the note's key."""
    kind = "process" if role == CURATOR else "human"
    row = {"agent": run.AGENTS[CURATOR], "memory_key": key}
    # A review that names no hash checks none, so the note is read until it is found.
    held = await run.visible(role, "the note", lambda got: bool(got.get("found")), **row)
    read = str(held.get("content_sha256") or "")

    def attested(got: dict[str, Any]) -> bool:
        by = str(got.get("verified_by") or "")
        return got.get("verification") == kind and by.startswith(kind + ":")

    answer = await run.send(role, VERIFY, **row, if_match_sha256=read)
    if answer.status == 200 or answer.refused:
        got = run.accepted(answer, f"{VERIFY} as {role}")
        recorded = got.get("found") is True and got.get("changed") is True and attested(got)
    else:
        got = await settled(run, role, key, VERIFY, answer, attested)
        recorded = True
    same = got.get("content_sha256") == read == sha256
    verification = str(got.get("verification") or NOT_RECORDED)
    run.check(check, recorded and same, verification, answer.request_id)


async def note_reading(run: Any, key: str, sentence: str, after: str) -> None:
    """The reader reads the note's own sentence with both reads until each serves the
    note with the step, the reason and the review of `READINGS[after]`. The guidance
    read has a short budget of its own, and a hit can be served from the index row of
    the version before, so the pair is repeated within the visibility wait. A check
    that fails holds what each read served last."""
    named, step, reason, kind, check = READINGS[after]

    def reads_so(guidance: dict[str, Any]) -> bool:
        held = (guidance.get("next_step"), guidance.get("review")) == (step, kind)
        return held and reason in (guidance.get("reasons") or [])

    def shows(found: dict[str, list[dict[str, Any]]]) -> bool:
        return all(reads_so(guidance_of(hits, key)) for hits in found.values())

    found, _, seen = await run.until(lambda: reading(run, sentence), shows)
    served = {op: guidance_of(hits, key) for op, hits in found.items()}
    first = served[SEARCH]
    reasons = [str(name) for name in first.get("reasons") or []]
    row = {
        "after": after,
        "next_step": str(first.get("next_step") or NOT_RECORDED),
        "reason": reason if reason in reasons else (reasons or [NOT_RECORDED])[0],
        "review": str(first.get("review") or NOT_RECORDED),
        "reasons": reasons,
    }
    run.entry()["note"]["readings"].append(row)
    detail = "" if seen else "; ".join(f"{op}: {said(held)}" for op, held in served.items())
    run.check(check, seen, detail)
    run.say(f"use-guidance: note after {named}: {row['next_step']} ({row['reason']})")


def unguided(found: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Each hit of the two reads that is no stored row, carries no guidance, or names a
    step that is not listed or no reason: the read, the key and what was served."""
    out = []
    for op, hits in found.items():
        for hit in hits:
            guidance = hit.get("use_guidance") if isinstance(hit.get("use_guidance"), dict) else {}
            listed = guidance.get("next_step") in STEPS and bool(guidance.get("reasons"))
            if hit.get("source") not in SOURCES or not listed:
                served = f"source {hit.get('source')}, {said(guidance)}"
                out.append(f"{op} {hit.get('memory_key')}: {served}")
    return out


def differing(found: dict[str, list[dict[str, Any]]]) -> list[str]:
    """The keys both reads returned whose two hits do not carry equal guidance."""
    first, second = found[SEARCH], found[QUERY]
    keys = dict.fromkeys(str(hit.get("memory_key")) for hit in first)
    both = [key for key in keys if hit_of(second, key)]
    return [key for key in both if guidance_of(first, key) != guidance_of(second, key)]


def used_as(row: dict[str, Any], definition_key: str) -> str:
    """What the reader does with one hit: the governed hit of the definition is used as
    published, a hit whose step is `follow_if_applicable` is followed, and any other
    hit is a lead."""
    if row["governed"] and row["key"] == definition_key:
        return PUBLISHED
    return FOLLOWED if row["next_step"] == FOLLOW else A_LEAD


def hit_rows(found: dict[str, list[dict[str, Any]]], definition_key: str) -> list[dict[str, Any]]:
    """One row per key the two reads returned, in the order served: the guidance of its
    first hit, the reads that returned it and what the reader does with it."""
    rows: dict[str, dict[str, Any]] = {}
    for op, hits in found.items():
        for hit in hits:
            key = str(hit.get("memory_key"))
            guidance = guidance_of([hit], key)
            row = rows.setdefault(
                key,
                {
                    "key": key,
                    "governed": hit.get("governed") is True,
                    "next_step": str(guidance.get("next_step") or NOT_RECORDED),
                    "reasons": [str(reason) for reason in guidance.get("reasons") or []],
                    "review": str(guidance.get("review") or NOT_RECORDED),
                    "reads": [],
                },
            )
            if op not in row["reads"]:
                row["reads"].append(op)
    for row in rows.values():
        row["used_as"] = used_as(row, definition_key)
    return list(rows.values())


def reply_of(rows: list[dict[str, Any]]) -> dict[str, list[str]]:
    """The scripted reader's reply to the question: the keys it is built from, and the
    leads it lists apart."""
    relied = [row["key"] for row in rows if row["used_as"] != A_LEAD]
    return {"built_from": relied, "leads": [row["key"] for row in rows if row["used_as"] == A_LEAD]}


async def question(run: Any) -> None:
    """The reader reads the loop's question with both reads, repeated within the
    visibility wait until the keys both return carry equal guidance. Every hit must
    carry guidance with a listed step. The definition's guidance is printed as served,
    and the reader's reply is built from no lead."""
    key = run.DEFINITION_KEY
    found, _, _ = await run.until(
        lambda: reading(run, run.QUESTION), lambda got: not differing(got)
    )
    bad = unguided(found)
    run.check("guidance_on_every_hit", not bad, "; ".join(bad))
    apart = differing(found)
    run.check("guidance_equal_on_both_reads", not apart, ", ".join(apart))
    served = {op: guidance_of(hits, key) for op, hits in found.items()}
    governed = all(hit_of(hits, key).get("governed") is True for hits in found.values())
    printed = governed and bool(served[SEARCH]) and served[SEARCH] == served[QUERY]
    detail = "" if printed else "; ".join(f"{op}: {said(held)}" for op, held in served.items())
    run.check("definition_guidance_printed", printed, detail)
    rows = hit_rows(found, key)
    reply = reply_of(rows)
    by_key = {row["key"]: row for row in rows}
    # The reply rests on the published definition and on rows the reader may follow.
    relied = [by_key[name] for name in reply["built_from"]]
    sound = key in reply["built_from"] and all(
        (row["governed"] and row["key"] == key) or row["next_step"] == FOLLOW for row in relied
    )
    leads = [row["key"] for row in relied if row["next_step"] != FOLLOW and row["key"] != key]
    run.check("reply_built_from_no_lead", sound, ", ".join(leads))
    held = by_key.get(key, {})
    run.entry().update(
        hits=rows,
        definition={
            "key": key,
            "next_step": held.get("next_step", NOT_RECORDED),
            "reasons": held.get("reasons", []),
            "review": held.get("review", NOT_RECORDED),
        },
        reply=reply,
    )
    run.say(f"use-guidance: {key} as served: {said(served[SEARCH])}")
