"""The opt-in stage `stewardship` of the knowledge factory example: the definition the
loop corrected gets a steward and a dated review that is bound to the text that was read.

`knowledge_factory.py run --stage stewardship` loads this module and runs `stewardship`
after the stages of the default loop. The curator's assignment is refused for its role.
The reviewer, a person who administers the team namespace, assigns itself as steward
with a review interval of 90 days, finds the definition in its own list as never
reviewed, and confirms the text with the hash its own read served. The item then reads
current, reviewed of the current content, with its next review 90 days after the
review. A review changes no text: the reader is served the definition as governed, with
the content hash it had before.

The target is the namespace-wide row, so every stewardship call names the agent `-`: a
client otherwise puts the caller's agent on the call. The module imports the standard
library and the SDK only, and takes everything else from the run it is given.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

# Relative to `knowledge_factory_fixture/`: what a run with `--stage stewardship` adds
# to the default loop's expected result.
FIXTURE_FILES = ("stage-stewardship/expected.json",)
ASSIGN, LIST, REVIEW, GET = (f"stewardship.{name}" for name in ("assign", "list", "review", "get"))
# Every op the stage calls, with the request fields it sends beside the identity. A run
# that selects the stage asks the deployment for each in preflight. The search is the
# loop's own, with the fields the entry sends.
NEEDS: dict[str, list[str]] = {
    ASSIGN: ["target_kind", "target_key", "agent", "steward", "review_every_days"],
    LIST: ["mine"],
    REVIEW: ["target_kind", "target_key", "agent", "result", "if_match_sha256"],
    GET: ["target_kind", "target_key", "agent"],
    "memory.get": ["memory_key"],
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
# The stage of the loop whose entry holds the published revision.
PUBLICATION = "publication"
# The interval the steward is assigned, and the range of days from a review to the
# next one that the stage accepts. Both dates are the server's.
INTERVAL_DAYS = 90
NEXT_REVIEW_DAYS = (89, 91)
NEVER_REVIEWED, CURRENT, CONFIRMED = "never_reviewed", "current", "confirmed"
NOT_RECORDED = "not_recorded"


def days_between(earlier: Any, later: Any) -> float | None:
    """The days from one date of an answer to another; None when either is no date."""
    try:
        span = datetime.fromisoformat(str(later)) - datetime.fromisoformat(str(earlier))
    except (TypeError, ValueError):
        return None
    return span.total_seconds() / 86400


def listed(found: dict[str, Any], target: dict[str, str]) -> dict[str, Any]:
    """The item of `target` in one `stewardship.list` answer; empty when it holds none."""
    for item in found.get("items") or []:
        if all(item.get(name) == value for name, value in target.items()):
            return dict(item)
    return {}


async def stewardship(run: Any) -> None:
    """Assign the reviewer as steward of the published definition, record its review of
    the text it read, and read that the reader is served the definition as before."""
    published = run.entry(PUBLICATION)["revision"]
    key, sha256 = str(published["key"]), str(published["sha256"])
    target = {"target_kind": "memory", "target_key": key, "agent": "-"}
    row = {"agent": "-", "memory_key": key}

    def is_published(got: dict[str, Any]) -> bool:
        return got.get("content_sha256") == sha256

    # The text to review is the published text, as the steward and the reader read it.
    read = await run.shown(lambda: run.call(REVIEWER, "memory.get", **row), is_published)
    before = await run.shown(lambda: run.call(REPORTER, "memory.get", **row), is_published)
    same = is_published(read) and is_published(before)
    if not run.check("text_to_review_is_the_published_text", same):
        raise run.Stop("failed", "the definition does not hold the published text")
    await assign(run, target)
    await review(run, target, str(read["content_sha256"]))
    # A review changes no text: the reader is served the definition as governed, with
    # the hash it had before the review.
    amended = run.fixture["curation.json"]["amended"]
    answer = await run.shown(
        run.search, lambda answer: run.governed_definition(answer.data) == amended
    )
    governed = run.governed_definition(answer.data) == amended
    name = "definition_still_governed_after_the_review"
    run.check(name, governed, request_id=answer.request_id)
    after = await run.call(REPORTER, "memory.get", **row)
    unchanged = after.get("content_sha256") == before.get("content_sha256")
    run.check("definition_hash_unchanged_by_the_review", unchanged)
    entry = run.entry()
    days = entry["next_review_in_days"]
    said = f"{days} days" if days != NOT_RECORDED else NOT_RECORDED
    run.say(
        f"stewardship: {entry['state_before']} -> {entry['state_after']}, next review in {said}"
    )


async def assign(run: Any, target: dict[str, str]) -> None:
    """The curator's assignment is refused for its role and the reviewer's is accepted;
    the steward's own list then holds the definition as never reviewed. An assignment
    that got no usable answer is not sent again, and the reviewer sends none for a
    definition that has a steward: the stage runs once in a namespace the run made."""
    steward = run.subjects[REVIEWER]
    assignment = {**target, "steward": steward, "review_every_days": INTERVAL_DAYS}
    refused = await run.send(CURATOR, ASSIGN, **assignment)
    if not run.refusal("curator_stewardship_assign_refused", refused):
        run.accepted(refused, f"{ASSIGN} as {CURATOR}")
        raise run.Stop("failed", f"{ASSIGN} as {CURATOR} was admitted", refused.request_id)
    held = await run.call(REVIEWER, GET, **target)
    if not run.check("definition_has_no_steward_before_the_assign", held.get("found") is False):
        raise run.Stop("failed", "the definition has a steward before the assign")
    assigned = await run.call(REVIEWER, ASSIGN, **assignment)
    item = assigned.get("item") or {}
    named = (item.get("steward"), item.get("review_every_days")) == (steward.lower(), INTERVAL_DAYS)
    run.check("reviewer_assigned_as_steward", assigned.get("changed") is True and named)
    names = ("target_kind", "target_key", "steward", "review_every_days")
    run.entry()["assignment"] = {name: item.get(name) for name in names}
    found = await run.shown(
        lambda: run.call(REVIEWER, LIST, mine=True),
        lambda found: listed(found, target).get("state") == NEVER_REVIEWED,
    )
    state = listed(found, target).get("state") or NOT_RECORDED
    run.entry()["state_before"] = state
    if not run.check("new_assignment_reads_never_reviewed", state == NEVER_REVIEWED, state):
        raise run.Stop("failed", "the definition does not wait for its first review")


async def review(run: Any, target: dict[str, str], sha256: str) -> None:
    """The steward confirms the text whose hash its own read served, once: a review
    that is refused or got no usable answer is not sent again, and the text is not read
    again to be reviewed unseen. The item then reads current, its newest review is of
    the current content, and its next review is 90 days after the review."""
    answer = await run.send(REVIEWER, REVIEW, **target, result=CONFIRMED, if_match_sha256=sha256)
    recorded = answer.status == 200
    name = "review_recorded_for_the_published_text"
    if not run.check(name, recorded, answer.text, answer.request_id):
        run.accepted(answer, f"{REVIEW} as {REVIEWER}")
    got = await run.shown(
        lambda: run.call(REVIEWER, GET, **target),
        lambda got: (got.get("item") or {}).get("state") == CURRENT,
    )
    item = got.get("item") or {}
    state = item.get("state") or NOT_RECORDED
    run.check("item_reads_current_after_the_review", state == CURRENT, str(state))
    newest = dict((got.get("reviews") or [{}])[0])
    of_current = (newest.get("result"), newest.get("of_current_content")) == (CONFIRMED, True)
    run.check("review_is_of_the_current_content", of_current)
    # Both dates are of the one answer, so the check reads no clock of the client.
    reviewed_at = (item.get("last_review") or {}).get("reviewed_at")
    days = days_between(reviewed_at, item.get("next_review_at"))
    low, high = NEXT_REVIEW_DAYS
    due = days is not None and low <= days <= high
    detail = NOT_RECORDED if days is None else f"{days:.2f} days"
    run.check("next_review_is_90_days_after_the_review", due, detail)
    # No stewardship answer carries a content hash: the one recorded is the one sent.
    reviewed = {"sha256": sha256, "result": newest.get("result")}
    reviewed["of_current_content"] = newest.get("of_current_content")
    run.entry().update(
        state_after=state,
        reviewed=reviewed,
        next_review_in_days=NOT_RECORDED if days is None else round(days),
    )
