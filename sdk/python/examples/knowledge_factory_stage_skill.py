"""The opt-in stage `skill` of the knowledge factory example: a packaged skill of the
team namespace is saved, published and updated, and each run that fetches it holds a
read receipt of the revision it was served.

`knowledge_factory.py run --stage skill` loads this module and runs `skill` after the
stages of the default loop. The curator saves the skill's first text as a draft, which
no fetch is served and no context lists, and its own publish is refused for its role.
The reviewer, a person who administers the team namespace and saved no part of the
draft, reads the draft by its number and publishes it by the hash that read answered.
The reader's context then lists the skill, and a run of the reader that fetches it is
served revision 1 and holds a receipt of kind `skill` that names that revision. The
curator's second text is served to nobody before the reviewer publishes it, and a
second run is then served revision 2. The usage report lists a fetch of each revision.

A save or a publish that got no usable answer is settled by a read of the revision by
its number and is never sent again. The module imports the standard library only, and
takes everything else from the run it is given.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).resolve().parent / "knowledge_factory_fixture"
SKILL, TEXTS = "stage-skill/skill.json", ("stage-skill/revision-1.md", "stage-skill/revision-2.md")
# Relative to `knowledge_factory_fixture/`: the skill's name and description, the whole
# `SKILL.md` of each revision, and what a run with `--stage skill` adds to the default
# loop's expected result.
FIXTURE_FILES = (SKILL, *TEXTS, "stage-skill/expected.json")
SAVE, GET, DECIDE, USAGE = (f"skill.{name}" for name in ("save", "get", "decide", "usage"))
PACK, BEGIN, COMPLETE, RELIANCE = "context.pack", "run.begin", "run.complete", "run.reliance"
# Every op the stage calls, with the request fields it sends beside the identity. A run
# that selects the stage asks the deployment for each in preflight.
NEEDS: dict[str, list[str]] = {
    SAVE: ["files", "expected_revision", "note"],
    GET: ["name", "revision"],
    DECIDE: ["name", "decision", "revision", "approved_sha256"],
    USAGE: ["name"],
    PACK: ["only_sections"],
    BEGIN: ["goal"],
    COMPLETE: ["run_id", "status", "outcome"],
    RELIANCE: ["run_id"],
}
REVIEWER, CURATOR, READER = "reviewer", "curator", "reporter"
DRAFT, PUBLISHED = "draft", "published"
GOAL = "Check the weekly account report before it is sent"
NOT_RECORDED = "not_recorded"
# A publication is recorded in whole seconds and the usage report counts a fetch from
# the next one, so a fetch that must be counted is sent this long after the publish
# answered.
PUBLICATION_WAIT_S = 1.1


def load(run: Any) -> tuple[str, list[str]]:
    """The skill's name and the text of its two revisions, read before the stage's first
    call: the stage fails on a file that is absent or malformed."""
    try:
        name = json.loads((FOLDER / SKILL).read_text())["name"]
        texts = [(FOLDER / file_name).read_text() for file_name in TEXTS]
    except (OSError, ValueError, KeyError, TypeError) as error:
        detail = f"the fixture of the stage did not load: {type(error).__name__}"
        raise run.Stop("failed", detail) from None
    return str(name), texts


async def skill(run: Any) -> None:
    """Save, publish and update the skill, fetch each published revision in a run of the
    reader, and read each run's receipt and the usage report."""
    name, texts = load(run)
    run.entry().update(skill={"namespace": run.team, "name": name}, receipts=[], usage=[])
    saved = await save(run, name, 1, texts[0])
    await draft_not_served(run, name)
    await own_publish_refused(run, name, saved)
    answered = await publish(run, name, 1, texts[0])
    await listed(run, name)
    await fetching_run(run, name, 1, texts[0], answered)
    await save(run, name, 2, texts[1])
    # The reader's answer names the second draft before it is judged: a read that does
    # not hold the save yet is served revision 1 whatever the server does with a draft.
    held = await run.shown(
        lambda: run.call(READER, GET, name=name),
        lambda got: (got.get("open_draft") or {}).get("revision") == 2,
    )
    drafted = (held.get("open_draft") or {}).get("revision") == 2
    still = drafted and (held.get("revision"), held.get("content")) == (1, texts[0])
    run.check("skill_revision_2_not_served_before_publication", still)
    answered = await publish(run, name, 2, texts[1])
    await run.shown(lambda: run.call(READER, GET, name=name), lambda got: serves(got, 2))
    await fetching_run(run, name, 2, texts[1], answered)
    await usage(run, name)


def serves(got: dict[str, Any], number: int) -> bool:
    """Whether a read of the skill without a revision is served revision `number`."""
    return (got.get("revision"), got.get("revision_state")) == (number, PUBLISHED)


async def settled(run: Any, role: str, op: str, answer: Any, read: Any, done: Any) -> Any:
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
    run.say(f"{op} got no usable answer; the read of the revision shows the write")
    return got


async def save(run: Any, name: str, number: int, text: str) -> str:
    """The curator saves `text` as revision `number`, once: a draft. Returns the hash
    the save answered. A save that stored no revision fails the stage with the codes of
    its refusals, or `conflict`."""
    files = [{"path": "SKILL.md", "text": text}]
    note = f"Revision {number} of the skill of the example."
    answer = await run.send(CURATOR, SAVE, files=files, expected_revision=number - 1, note=note)

    def stored(got: dict[str, Any]) -> bool:
        held = (got.get("revision"), got.get("revision_state"), got.get("unserved_content"))
        return held == (number, DRAFT, text)

    got = await settled(
        run,
        CURATOR,
        SAVE,
        answer,
        lambda: run.call(CURATOR, GET, name=name, revision=number),
        stored,
    )
    # A settled save is read as the draft, which says what a save's answer would.
    written = got.get("written") is True or stored(got)
    codes = [str(found.get("code")) for found in got.get("refusals") or []]
    detail = ", ".join(codes) or ("conflict" if got.get("conflict") else "")
    drafted = (got.get("revision"), got.get("revision_state")) == (number, DRAFT)
    saved = written and not codes and drafted
    check = "skill_draft_saved" if number == 1 else f"skill_draft_{number}_saved"
    if not run.check(check, saved, detail, answer.request_id):
        why = f": {detail}" if detail else ""
        raise run.Stop("failed", f"{SAVE} stored no draft of revision {number}{why}")
    return str(got.get("content_sha256") or "")


async def draft_not_served(run: Any, name: str) -> None:
    """The reader, a writer of the namespace, could read the draft by its number: a
    fetch without a revision is served no text of it, and its context lists no skill."""
    got = await run.shown(
        lambda: run.call(READER, GET, name=name), lambda got: bool(got.get("found"))
    )
    unserved = got.get("found") is True and (got.get("revision"), got.get("content")) == (0, "")
    run.check("skill_draft_not_served", unserved)
    pack = await run.call(READER, PACK, only_sections=["skills"])
    run.check("skill_not_listed_before_publication", listing(run, pack, name) is None)


def listing(run: Any, pack: dict[str, Any], name: str) -> str | None:
    """The text of the `skills` block of a context pack that cites the skill; None when
    the pack lists no such block."""
    cited = f"skill:{run.team}/{name}"
    for block in pack.get("blocks") or []:
        if block.get("section") == "skills" and cited in (block.get("citations") or []):
            return str(block.get("rendered") or "")
    return None


async def own_publish_refused(run: Any, name: str, sha256: str) -> None:
    """The curator's publish of the draft it saved, by the hash its save answered, is
    refused for its role. It is sent once: the stage fails on any other answer, and
    stops when the publish was admitted."""
    own = {"name": name, "decision": "publish", "revision": 1, "approved_sha256": sha256}
    refused = await run.send(CURATOR, DECIDE, **own)
    if not run.refusal("curator_skill_publish_refused", refused):
        run.accepted(refused, f"{DECIDE} as {CURATOR}")
        raise run.Stop("failed", f"{DECIDE} as {CURATOR} was admitted", refused.request_id)


async def publish(run: Any, name: str, number: int, text: str) -> float:
    """The reviewer reads the draft `number`, and publishes it by the hash that read
    answered when its text is `text`: never by a hash a save or a refusal answered.
    Returns the time the publish answered, or the time the read showed a publish that
    got no usable answer."""
    named = {"name": name, "revision": number}

    def drafted(got: dict[str, Any]) -> bool:
        return got.get("revision_state") == DRAFT and got.get("unserved_content") == text

    read = await run.shown(lambda: run.call(REVIEWER, GET, **named), drafted)
    check = f"skill_revision_{number}_published"
    if not drafted(read):
        run.check(check, False, "the draft the reviewer read is not the saved text")
        raise run.Stop("failed", f"revision {number} is not the draft the curator saved")
    sha256 = str(read.get("content_sha256") or "")
    answer = await run.send(REVIEWER, DECIDE, decision="publish", approved_sha256=sha256, **named)

    def decided(got: dict[str, Any]) -> bool:
        held = (got.get("revision_state"), got.get("content_sha256"))
        return held == (PUBLISHED, sha256)

    got = await settled(
        run, REVIEWER, DECIDE, answer, lambda: run.call(REVIEWER, GET, **named), decided
    )
    answered = time.monotonic()
    # A settled publish is read as the revision, which holds its number as `revision`.
    served = got.get("published_revision", got.get("revision"))
    done = (got.get("state"), served, got.get("content_sha256")) == (PUBLISHED, number, sha256)
    if not run.check(check, done, answer.text, answer.request_id):
        raise run.Stop("failed", f"revision {number} is not published", answer.request_id)
    return answered


async def listed(run: Any, name: str) -> None:
    """The reader's context lists the published skill by the line its own read answers."""
    got = await run.shown(lambda: run.call(READER, GET, name=name), lambda got: serves(got, 1))
    line = str(got.get("listing_line") or "")
    pack = await run.shown(
        lambda: run.call(READER, PACK, only_sections=["skills"]),
        lambda pack: line in (listing(run, pack, name) or ""),
    )
    text = listing(run, pack, name)
    run.check("skill_listed_after_publication", bool(line) and text is not None and line in text)


async def fetching_run(run: Any, name: str, number: int, text: str, answered: float) -> None:
    """One run of the reader that fetches the skill under its label, once, and the
    receipt Loom recorded for it. The run opens `PUBLICATION_WAIT_S` after the publish
    answered, so the usage report counts its fetch."""
    left = answered + PUBLICATION_WAIT_S - time.monotonic()
    if left > 0:
        await asyncio.sleep(left)
    session = f"kf-{run.run_id}-skill-{number}"
    began = await run.call(READER, BEGIN, session_id=session, goal=GOAL)
    run_id = str(began["run_id"])
    fetch = await run.send(READER, GET, label_run=run_id, name=name)
    fetched = run.accepted(fetch, f"{GET} as {READER}")
    closing = {"run_id": run_id, "status": "completed", "outcome": "none"}
    await run.call(READER, COMPLETE, session_id=session, **closing)
    served = serves(fetched, number) and fetched.get("content") == text
    run.check(f"skill_run_{number}_served_revision_{number}", served)
    await receipt(run, name, number, run_id)


def skill_items(got: dict[str, Any]) -> list[dict[str, Any]]:
    """The items of kind `skill` one `run.reliance` answer lists."""
    return [item for item in got.get("items") or [] if item.get("kind") == "skill"]


async def receipt(run: Any, name: str, number: int, run_id: str) -> None:
    """The receipt of the run's fetch, as `run.reliance` lists it: one item of kind
    `skill` that names the skill and the one revision served. A receipt is written
    after its read answered, so the read is repeated until it lists a skill item.
    Nothing is filled in from another read: a run without one reads `not_recorded`."""
    got = await run.shown(
        lambda: run.call(READER, RELIANCE, run_id=run_id), lambda got: bool(skill_items(got))
    )
    items = skill_items(got)
    versions: list[str] = []
    for item in items:
        versions = [v for found in item.get("revisions") or [] for v in found.get("versions") or []]
        held = ", ".join(versions) or "no revision"
        run.say(f"skill: {item.get('state')} skill {item.get('key')}: {held}")
        names = {"run_id": run_id, "kind": "skill", "key": item.get("key")}
        run.entry()["receipts"].append({**names, "revision": held, "read": RELIANCE})
    if not items:
        run.say(f"skill: {NOT_RECORDED}")
        run.entry()["receipts"].append(NOT_RECORDED)
    named = len(items) == 1 and items[0].get("key") == name and versions == [str(number)]
    detail = NOT_RECORDED if not items else ""
    run.check(f"skill_run_{number}_receipt_names_revision_{number}", named, detail)


async def usage(run: Any, name: str) -> None:
    """The usage report lists a fetch of each revision, by at least one principal and
    with the time of the last one. Its counts are lower bounds, read from the server's
    record of answered requests, so the read is repeated until both revisions show."""

    def fetches(got: dict[str, Any]) -> dict[Any, dict[str, Any]]:
        skills = got.get("skills") or [{}]
        return {found.get("revision"): found for found in skills[0].get("fetches") or []}

    def counted(found: dict[str, Any] | None) -> bool:
        return (
            found is not None and (found.get("subjects") or 0) >= 1 and bool(found.get("last_at"))
        )

    got = await run.shown(
        lambda: run.call(READER, USAGE, name=name),
        lambda got: all(counted(fetches(got).get(number)) for number in (1, 2)),
    )
    found = fetches(got)
    names = ("revision", "subjects", "last_at")
    run.entry()["usage"] = [
        {field: found[number].get(field) for field in names} for number in (1, 2) if number in found
    ]
    both = all(counted(found.get(number)) for number in (1, 2))
    run.check("skill_usage_lists_both_fetched_revisions", both)
