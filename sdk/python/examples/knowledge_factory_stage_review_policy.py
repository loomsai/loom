"""The opt-in stage `review-policy` of the knowledge factory example: the team
namespace's review policy is turned on, and the server then holds a service account's
writes to the rows the whole namespace is served.

`knowledge_factory.py run --stage review-policy` loads this module and runs
`review_policy` after every other stage of the run. The curator's set of the policy is
refused for its role. The reviewer, a person who administers the team namespace, sets
`review_policy: "independent"` with the registration the run sent, so the stored tags
keep the run's marker. The curator's write of a new note is then stored as a proposal
with the advisory `review_required`, and is served once the reviewer accepted it. The
curator's write over the published definition is refused with 409 `KEY_HOLDS_FACT`,
and the definition reads as before. The reviewer's own write is stored active.

The curator sends no `proposed` field, so each outcome is the server's. The policy is
left on: the stage is the run's last, and the namespace's registry row keeps the policy
after `cleanup` erased its rows. The set of the policy is sent once: one that got no
usable answer is settled by a read. The module imports the standard library only, and
takes everything else from the run it is given.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).resolve().parent / "knowledge_factory_fixture"
# Relative to `knowledge_factory_fixture/`: the two notes and the text the curator sends
# over the definition, and what a run with `--stage review-policy` adds to the default
# loop's expected result.
NOTES = "stage-review-policy/notes.json"
FIXTURE_FILES = (NOTES, "stage-review-policy/expected.json")
REGISTER, NAMESPACE = "namespace.register", "namespace.get"
SET, GET, PROPOSALS, DECIDE, DEFINITIONS = (
    f"memory.{name}" for name in ("set", "get", "proposals", "proposal_decide", "definitions.list")
)
# Every op the stage calls, with the request fields it sends beside the identity. A run
# that selects the stage asks the deployment for each in preflight. The registration is
# the run's own with the policy beside it, and the search is the loop's own.
NEEDS: dict[str, list[str]] = {
    REGISTER: ["owner_email", "kind", "tags", "description", "review_policy"],
    NAMESPACE: [],
    SET: ["memory_key", "value", "memory_type", "if_match_sha256"],
    GET: ["memory_key"],
    PROPOSALS: [],
    DECIDE: ["memory_keys", "decision", "approved_sha256"],
    DEFINITIONS: [],
    "memory.search": [
        "query",
        "namespace_scope",
        "search_mode",
        "rerank",
        "bodies",
        "retrieval_budget",
    ],
}
REVIEWER, CURATOR = "reviewer", "curator"
# The keys of the two notes, which no other stage writes.
CURATOR_KEY, REVIEWER_KEY = "note/review-policy-curator", "note/review-policy-reviewer"
OFF, INDEPENDENT = "off", "independent"
PROPOSED, ACTIVE = "proposed", "active"
# The code of the advisory line of a write the policy stored as a proposal: the text
# before the line's first colon.
REVIEW_REQUIRED = "review_required"
# The code of a write over a key that holds an accepted fact, with its status.
KEY_HOLDS_FACT = (409, "KEY_HOLDS_FACT")
NOT_RECORDED = "not_recorded"
# Each rule the stage shows the server enforcing, with the check that shows it.
SET_NEEDS_ADMIN = (
    "Setting the review policy needs `admin` on the namespace",
    "curator_policy_set_refused",
)
NEW_ROW_WAITS = (
    "A service account's new team row waits for a person's review",
    "curator_new_key_stored_as_proposal",
)
NO_WRITE_OVER = (
    "A service account cannot write over a published team row",
    "curator_write_over_the_definition_refused",
)


def load(run: Any) -> dict[str, Any]:
    """The two notes and the text sent over the definition, read before the stage's
    first call: the stage fails on a file that is absent or malformed."""
    try:
        notes = json.loads((FOLDER / NOTES).read_text())
        held = {name: notes[name] for name in ("curator_note", "reviewer_note", "overwrite")}
        texts = [held["curator_note"]["note"], held["reviewer_note"]["note"]]
        if not all(isinstance(text, str) and text for text in texts):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as error:
        detail = f"the fixture of the stage did not load: {type(error).__name__}"
        raise run.Stop("failed", detail) from None
    return held


def policy_of(got: dict[str, Any]) -> str:
    """The review policy one answer names; `not_recorded` when it names none."""
    return str(got.get("review_policy") or NOT_RECORDED)


def says_review_required(wrote: dict[str, Any]) -> bool:
    """Whether a line of a write's `advisories` begins with the code `review_required`."""
    lines = [str(line) for line in wrote.get("advisories") or []]
    return any(line.startswith(REVIEW_REQUIRED + ":") for line in lines)


def enforced(run: Any, rule: tuple[str, str], code: str) -> None:
    """Add one rule to the entry's `enforcement`, with what the server answered in this
    run: a row whose check failed holds the answer that failed it."""
    said, check = rule
    row = {"rule": said, "enforced_by": "server", "check": check, "code": code}
    run.entry()["enforcement"].append(row)


async def review_policy(run: Any) -> None:
    """Turn the review policy on as the reviewer, then send the curator's two writes
    and the reviewer's one."""
    notes = load(run)
    run.entry().update(policy=NOT_RECORDED, enforcement=[])
    before = await run.definition(REVIEWER)
    got = await run.call(REVIEWER, NAMESPACE)
    if not run.check("policy_off_before_the_stage", policy_of(got) == OFF, policy_of(got)):
        raise run.Stop("failed", "the team namespace has a review policy before the stage")
    await turn_on(run)
    await new_key(run, notes["curator_note"])
    await over_the_definition(run, notes["overwrite"], before)
    await persons_write(run, notes["reviewer_note"])
    entry = run.entry()
    # A row whose check failed holds an answer that did not enforce its rule.
    passed = {check["name"] for check in run.result["checks"] if check["passed"]}
    held = sum(row["check"] in passed for row in entry["enforcement"])
    run.say(f"review-policy: {entry['policy']}, {held} rules enforced")


async def turn_on(run: Any) -> None:
    """The curator's set of the policy is refused for its role, and the reviewer's is
    stored. Each sends the registration the run sent with the policy beside it: a
    registration replaces the stored tags, and `cleanup` erases only a namespace whose
    tags hold the run's marker. The reviewer's set is sent once. One that got no usable
    answer is settled by a read of the namespace, and an answer that ignored the field
    ends the run `unavailable`: the build does not know the policy."""
    refused = await run.register(CURATOR, run.team, review_policy=INDEPENDENT)
    enforced(run, SET_NEEDS_ADMIN, refused.text)
    if not run.refusal(SET_NEEDS_ADMIN[1], refused):
        run.accepted(refused, f"{REGISTER} as {CURATOR}")
        raise run.Stop("failed", f"{REGISTER} as {CURATOR} was admitted", refused.request_id)
    got = await run.call(REVIEWER, NAMESPACE)
    run.check("policy_off_after_the_refused_set", policy_of(got) == OFF, policy_of(got))
    answer = await run.register(REVIEWER, run.team, review_policy=INDEPENDENT)

    def on(got: dict[str, Any]) -> bool:
        return policy_of(got) == INDEPENDENT

    if answer.status == 200 or answer.refused:
        stored = run.accepted(answer, f"{REGISTER} as {REVIEWER}")
        if "review_policy" in (stored.get("ignored_args") or []):
            detail = f"{REGISTER} ignored review_policy"
            raise run.Stop("unavailable", detail, answer.request_id)
    else:
        stored, _, seen = await run.until(lambda: run.call(REVIEWER, NAMESPACE), on)
        if not seen:
            detail = f"{REGISTER} as {REVIEWER} got no usable answer: {answer.text}"
            raise run.Stop("failed", detail, answer.request_id)
        run.say(f"{REGISTER} got no usable answer; a read shows the policy")
    name = "policy_set_by_the_reviewer"
    if not run.check(name, on(stored), policy_of(stored), answer.request_id):
        raise run.Stop("failed", f"{REGISTER} as {REVIEWER} stored no review policy")
    got = await run.shown(lambda: run.call(REVIEWER, NAMESPACE), on)
    run.entry()["policy"] = policy_of(got)
    kept = run.result["run"]["marker"] in (got.get("tags") or [])
    name = "policy_reads_independent_and_the_marker_is_kept"
    if not run.check(name, on(got) and kept, policy_of(got)):
        raise run.Stop("failed", "the namespace does not read the policy with the run's marker")


async def new_key(run: Any, note: dict[str, Any]) -> None:
    """The curator writes a new note with no `proposed` field. The server stores it as a
    proposal and says so in `advisories`; the reader is not served it until the reviewer
    accepted the hash of the entry it read. The stage stops on a write that is stored
    without review: nothing would wait for the reviewer."""
    key = CURATOR_KEY
    answer = await run.send(CURATOR, SET, memory_key=key, value=note)
    wrote = run.accepted(answer, f"{SET} as {CURATOR}")
    status, said = str(wrote.get("status") or ""), says_review_required(wrote)
    enforced(run, NEW_ROW_WAITS, REVIEW_REQUIRED if said and status == PROPOSED else status)
    stored = run.check(NEW_ROW_WAITS[1], status == PROPOSED, status, answer.request_id)
    run.check("curator_new_key_says_review_required", said, "", answer.request_id)
    if not stored:
        raise run.Stop("failed", f"{SET} as {CURATOR} was stored without review")
    waiting = await run.reads_proposal(key)
    served = await run.search_returns(key, note["note"])
    run.check("curator_new_key_not_served_while_proposed", waiting and not served)
    read = await run.proposal(key)
    decided = await run.call(
        REVIEWER,
        DECIDE,
        memory_keys=[key],
        decision="accept",
        approved_sha256={key: read.get("content_sha256", "")},
    )
    _, _, served = await run.until(lambda: run.search_returns(key, note["note"]), bool)
    run.check("curator_new_key_served_once_accepted", decided.get("decided") == 1 and served)


async def over_the_definition(run: Any, value: dict[str, Any], before: dict[str, Any]) -> None:
    """The curator writes another text over the published definition, naming the hash
    it just read, so a refusal is not one of a stale read. The server refuses the write
    with 409 `KEY_HOLDS_FACT`, and the definition then reads as `before`, the read made
    before the policy was set: the same hash and version, and still governed."""
    key = run.DEFINITION_KEY
    read = await run.definition(CURATOR)
    answer = await run.send(
        CURATOR,
        SET,
        agent="-",
        memory_key=key,
        memory_type="definition",
        value=value,
        if_match_sha256=str(read.get("content_sha256") or ""),
    )
    refused = (answer.status, answer.code) == KEY_HOLDS_FACT
    enforced(run, NO_WRITE_OVER, answer.text)
    if not run.check(NO_WRITE_OVER[1], refused, answer.text, answer.request_id):
        # A write that landed is read below; any other answer stops the stage.
        run.accepted(answer, f"{SET} as {CURATOR}")
    after, listed = await run.definition(REVIEWER), await run.listed()
    names = ("content_sha256", "version_text")
    same = [after.get(name) for name in names] == [before.get(name) for name in names]
    verdict = str(listed.get("verdict") or "")
    name = "definition_unchanged_by_the_refused_write"
    run.check(name, same and verdict == "governed", verdict)


async def persons_write(run: Any, note: dict[str, Any]) -> None:
    """The reviewer, a person, writes a new note with no `proposed` field. The policy
    does not hold it: it is stored active with no `review_required` line, and the
    reader's search returns it."""
    key = REVIEWER_KEY
    answer = await run.send(REVIEWER, SET, memory_key=key, value=note)
    wrote = run.accepted(answer, f"{SET} as {REVIEWER}")
    status = str(wrote.get("status") or "")
    served = status == ACTIVE and not says_review_required(wrote)
    if served:
        _, _, served = await run.until(lambda: run.search_returns(key, note["note"]), bool)
    run.check("reviewer_write_served_without_review", served, status, answer.request_id)
