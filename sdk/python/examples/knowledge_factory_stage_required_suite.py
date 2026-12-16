"""The opt-in stage `required-suite` of the knowledge factory example: a required
regression suite holds the acceptance of a proposal until the exact text proposed has
passing results.

`knowledge_factory.py run --stage required-suite` loads this module and runs
`required_suite` after the stages of the default loop. The reviewer, a person who
administers the team namespace, publishes a suite of one case that covers one key and
is required. The curator proposes a note under that key, and the reviewer's acceptance
of it is held three times with the code `checks_required`: while the text has no
results, after a failed result, and, once the curator rewrote the pending proposal,
while the only passing result is for the first text. A passing result for the second
text admits its acceptance, and the reader is then served that text.

No case is run and no call reaches a model: every outcome is the fixture's script,
which the reviewer records. A write that got no usable answer is settled by a read and
is never sent again. The module imports the standard library only, and takes
everything else from the run it is given.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).resolve().parent / "knowledge_factory_fixture"
# Relative to `knowledge_factory_fixture/`: the suite, its one case, the key and the two
# texts, and what a run with `--stage required-suite` adds to the default loop's
# expected result.
NOTES = "stage-required-suite/notes.json"
FIXTURE_FILES = (NOTES, "stage-required-suite/expected.json")
PUBLISH, SUBMIT, RESULTS = (
    f"knowledge.suites.{name}" for name in ("publish", "submit_results", "results")
)
SET, GET, PROPOSALS, DECIDE = (
    f"memory.{name}" for name in ("set", "get", "proposals", "proposal_decide")
)
# Every op the stage calls, with the request fields it sends beside the identity. A run
# that selects the stage asks the deployment for each in preflight. The search is the
# loop's own, with the fields the entry sends.
NEEDS: dict[str, list[str]] = {
    PUBLISH: [
        "suite",
        "expected_revision",
        "memory_keys",
        "memory_key_prefixes",
        "cases",
        "required",
    ],
    SUBMIT: ["suite", "revision", "memory_key", "content_sha256", "outcomes", "config"],
    RESULTS: ["memory_key", "content_sha256"],
    SET: ["memory_key", "value", "proposed"],
    GET: ["memory_key"],
    PROPOSALS: ["memory_keys"],
    DECIDE: ["memory_keys", "decision", "approved_sha256"],
    "memory.search": [
        "query",
        "namespace_scope",
        "search_mode",
        "rerank",
        "bodies",
        "retrieval_budget",
    ],
}
REVIEWER, CURATOR, REPORTER = "reviewer", "curator", "reporter"
# What produced each outcome: the fixture's script, and no model.
CONFIG = {"model": "scripted"}
MISSING, FAILED, OUTDATED, SATISFIED = "missing", "failed", "outdated", "satisfied"
PROPOSED, ACTIVE = "proposed", "active"
# The code of an acceptance that a required suite holds.
CHECKS_REQUIRED = "checks_required"
NOT_RECORDED = "not_recorded"
# The results read names a content hash. The read that settles a publish asks only which
# suite covers the key, before any text is proposed: this hash names no content.
NO_CONTENT = "0" * 64
Read = Callable[[], Awaitable[Any]]


def load(run: Any) -> dict[str, Any]:
    """The suite, the key, the case and the two texts, read before the stage's first
    call: the stage fails on a file that is absent or malformed."""
    names = ("suite", "memory_key", "case", "text_a", "text_b")
    try:
        notes = json.loads((FOLDER / NOTES).read_text())
        held = {name: notes[name] for name in names}
        texts = [held["case"]["case_id"], held["text_a"]["note"], held["text_b"]["note"]]
        if not all(isinstance(text, str) and text for text in texts):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as error:
        detail = f"the fixture of the stage did not load: {type(error).__name__}"
        raise run.Stop("failed", detail) from None
    return held


async def required_suite(run: Any) -> None:
    """Publish the required suite, propose the first text and the second over it, and
    send the reviewer's acceptance before each result and after the last."""
    notes = load(run)
    key, first, second = notes["memory_key"], notes["text_a"], notes["text_b"]
    suite = {"name": notes["suite"], "revision": 0, "required": False}
    run.entry().update(suite=suite, attempts=[], served={})
    await publish(run, notes)
    sha256 = await propose(run, key, first, "suite_note_proposed")
    waiting = await run.reads_proposal(key)
    served = await run.search_returns(key, first["note"])
    run.check("suite_note_not_served_before_acceptance", waiting and not served)
    read = await pending(run, key, sha256)
    await attempt(run, key, read, "a", MISSING, "acceptance_without_results_refused")
    recorded = await record(run, notes, read, "fail", FAILED)
    name = "acceptance_after_a_failed_result_refused"
    await attempt(run, key, read, "a", FAILED, name, recorded)
    recorded = await record(run, notes, read, "pass", SATISFIED)
    shown = await results(run, key, read, SATISFIED)
    passing = recorded and shown.get("state") == SATISFIED
    run.check("passing_result_recorded_for_text_a", passing, str(shown.get("state") or ""))
    # The second text is proposed while the first is pending: a proposal over an
    # accepted key is refused, so no acceptance is admitted before this write.
    sha256 = await propose(run, key, second, "proposal_rewritten_to_text_b", read)
    read = await pending(run, key, sha256)
    name = "acceptance_with_results_for_other_text_refused"
    await attempt(run, key, read, "b", OUTDATED, name)
    recorded = await record(run, notes, read, "pass", SATISFIED)
    name = "acceptance_with_results_for_the_exact_text_admitted"
    await attempt(run, key, read, "b", SATISFIED, name, recorded, admitted=True)
    await reader_served(run, key, second)


async def settled(
    run: Any, role: str, op: str, answer: Any, read: Read, done: Callable[[Any], bool]
) -> Any:
    """The body of `answer` to a write, or what `read` shows of it when the write got no
    usable answer: the write is never sent again, and the stage fails when the wait is
    spent before `done` holds for the read. A refusal stops the stage, as
    `unavailable` for an op the build does not serve."""
    if answer.status == 200 or answer.refused:
        return run.accepted(answer, f"{op} as {role}")
    got, _, seen = await run.until(read, done)
    if not seen:
        detail = f"{op} as {role} got no usable answer: {answer.text}"
        raise run.Stop("failed", detail, answer.request_id)
    run.say(f"{op} got no usable answer; a read shows the write")
    return got


def results_read(run: Any, key: str, sha256: str) -> Read:
    """The reviewer's read of the suite results for one content of the key."""
    return lambda: run.call(REVIEWER, RESULTS, memory_key=key, content_sha256=sha256)


async def results(run: Any, key: str, sha256: str, state: str) -> dict[str, Any]:
    """The results of one content of the key, read until they say `state`."""
    return dict(
        await run.shown(results_read(run, key, sha256), lambda got: got.get("state") == state)
    )


async def publish(run: Any, notes: dict[str, Any]) -> None:
    """The reviewer publishes the suite's first revision, once: one case, the one key and
    `required`. A server that ignores `required` answers false, and the stage stops: no
    acceptance would be held."""
    suite, key = notes["suite"], notes["memory_key"]
    covers = {"memory_keys": [key], "memory_key_prefixes": [], "cases": [notes["case"]]}
    answer = await run.send(
        REVIEWER, PUBLISH, suite=suite, expected_revision=0, required=True, **covers
    )

    def covered(got: dict[str, Any]) -> bool:
        held = (got.get("covered"), got.get("suite"), got.get("required"))
        return held == (True, suite, True)

    got = await settled(run, REVIEWER, PUBLISH, answer, results_read(run, key, NO_CONTENT), covered)
    # A settled publish is read as the results of the key, which name the suite that
    # covers it, its revision and whether it is required.
    written = got.get("written") is True or covered(got)
    revision, required = got.get("revision"), got.get("required") is True
    run.entry()["suite"].update(revision=revision, required=required)
    detail = "conflict" if got.get("conflict") else ""
    published = written and revision == 1 and required
    if not run.check("required_suite_published", published, detail, answer.request_id):
        raise run.Stop("failed", f"{PUBLISH} published no required revision 1 of {suite}")


async def propose(run: Any, key: str, value: dict[str, Any], check: str, other: str = "") -> str:
    """The curator proposes `value` under the key, once. Returns the hash the write
    answered, which must differ from `other`, the hash of the text proposed before. The
    stage stops on a write that is not stored as a proposal."""
    answer = await run.send(CURATOR, SET, memory_key=key, value=value, proposed=True)
    got = await settled(
        run,
        CURATOR,
        SET,
        answer,
        lambda: run.call(CURATOR, GET, memory_key=key),
        lambda got: got.get("value") == value,
    )
    sha256, status = str(got.get("content_sha256") or ""), str(got.get("status") or "")
    stored = status == PROPOSED and sha256 not in ("", other)
    if not run.check(check, stored, status, answer.request_id):
        raise run.Stop("failed", f"{SET} as {CURATOR} stored no proposal of the text")
    return sha256


async def pending(run: Any, key: str, sha256: str) -> str:
    """The hash of the pending text of the key, as the reviewer's list of proposals
    holds it, read until it is the hash the curator's write answered. An acceptance
    names the hash this read answered. The stage stops when the list does not hold
    that text: an acceptance would then name another."""

    def listed(got: dict[str, Any]) -> str:
        rows = [row for row in got.get("proposals") or [] if row.get("memory_key") == key]
        return str(rows[0].get("content_sha256") or "") if rows else ""

    got, _, seen = await run.until(
        lambda: run.call(REVIEWER, PROPOSALS, memory_keys=[key]),
        lambda got: listed(got) == sha256,
    )
    if not seen:
        raise run.Stop("failed", "the reviewer's list does not hold the text the curator proposed")
    return listed(got)


async def record(run: Any, notes: dict[str, Any], sha256: str, outcome: str, state: str) -> bool:
    """The reviewer records `outcome` for the suite's one case and one content of the
    key, once, as the fixture scripts it: no case is run. Whether the stored set says
    `state`, by the answer or by the results read that settled it."""
    key, case_id = notes["memory_key"], notes["case"]["case_id"]
    named = {"suite": notes["suite"], "revision": 1, "memory_key": key, "content_sha256": sha256}
    outcomes = [{"case_id": case_id, "candidate": outcome}]
    answer = await run.send(REVIEWER, SUBMIT, outcomes=outcomes, config=CONFIG, **named)
    got = await settled(
        run,
        REVIEWER,
        SUBMIT,
        answer,
        results_read(run, key, sha256),
        lambda got: got.get("state") == state,
    )
    return bool(got.get("state") == state)


async def attempt(
    run: Any,
    key: str,
    sha256: str,
    text: str,
    state: str,
    check: str,
    recorded: bool = True,
    admitted: bool = False,
) -> None:
    """One acceptance of the pending text by the reviewer, sent once, with the hash the
    reviewer read. The results read before it must say `state` for a covered key of a
    required suite, and the acceptance must be admitted when `admitted`, and otherwise
    held with the code `checks_required` while the row stays proposed. The stage stops
    on any other outcome: an acceptance that was admitted leaves an accepted fact
    under the key, and the stage never proposes over one."""
    read = await results(run, key, sha256, state)
    answer = await run.send(
        REVIEWER, DECIDE, memory_keys=[key], decision="accept", approved_sha256={key: sha256}
    )
    got = await settled(
        run,
        REVIEWER,
        DECIDE,
        answer,
        lambda: run.call(REVIEWER, GET, agent=run.AGENTS[CURATOR], memory_key=key),
        lambda got: got.get("status") == ACTIVE,
    )
    if "results" not in got:
        # The read that settled the acceptance shows the row active: it was admitted.
        result = {"memory_key": key, "decided": True, "status": got.get("status"), "code": ""}
        got = {"decided": 1, "results": [result]}
    found = [dict(result) for result in got["results"] or [] if result.get("memory_key") == key]
    result = found[0] if found else {}
    decided = result.get("decided") is True
    code, reason = str(result.get("code") or ""), str(result.get("reason") or "")
    said = read.get("state") or NOT_RECORDED
    entry = {"text": text, "results_state": said, "decided": decided}
    run.entry()["attempts"].append({**entry, "code": code, "reason": reason})
    outcome = "accepted" if decided else f"not accepted ({code}): {reason}"
    run.say(f"required-suite: text {text} {outcome}")
    held = (read.get("covered"), read.get("required"), read.get("state")) == (True, True, state)
    expected = (1, True, ACTIVE, "") if admitted else (0, False, PROPOSED, CHECKS_REQUIRED)
    as_expected = (got.get("decided"), decided, result.get("status"), code) == expected
    detail = f"results {said}; " + ("accepted" if decided else f"not accepted ({code})")
    if not run.check(check, recorded and held and as_expected, detail, answer.request_id):
        ended = "was admitted" if decided and not admitted else f"ended as: {detail}"
        raise run.Stop("failed", f"the acceptance of text {text} {ended}", answer.request_id)


async def reader_served(run: Any, key: str, value: dict[str, Any]) -> None:
    """The reader reads the accepted row under the curator's agent: the second text,
    active, with the curator as its actor, which the server set. Its search for the
    text then returns the key."""
    fields = {"agent": run.AGENTS[CURATOR], "memory_key": key}
    row = await run.shown(
        lambda: run.call(REPORTER, GET, **fields), lambda got: got.get("status") == ACTIVE
    )
    run.entry()["served"] = {"key": key, "sha256": str(row.get("content_sha256") or "")}
    own = row.get("actor") == f"process:{run.subjects[CURATOR]}"
    held = (row.get("value"), row.get("status")) == (value, ACTIVE)
    _, _, found = await run.until(lambda: run.search_returns(key, value["note"]), bool)
    run.check("reader_served_text_b", held and own and found, str(row.get("status") or ""))
