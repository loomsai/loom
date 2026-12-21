"""`knowledge_factory.py run --stage NAME` against a live server, one case per opt-in
stage of the default loop: the stage's entry and checks, the default stages beside it,
and the cleanup; then, for the recurrence stage, the two reports as the reviewer reads
them and ten copies of the second report filed at once,
for the stewardship stage, two reviews of the item sent at once,
for the use-guidance stage, thirty readers that search while its note is reviewed twice,
for the skill stage, ten runs that fetch the published skill at once, and for the
required-suite stage, ten acceptances sent at once before any result exists and a
passing and a failed result for one text submitted at once. The review-policy stage runs
against a second server that requires sign-in, where the policy can be turned on: alone,
with every other opt-in stage, and with forty writes of the curator sent while the
reviewer turns the policy on.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.memory.domain.temporal_sql import SERVED_STATUSES
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit
from tests.integration._spawn import loom_server
from tests.integration.test_sdk_example_knowledge_factory import (
    Setup,
    holding,
    searched_and_closed,
)
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid

pytestmark = pytest.mark.slow

FLAG = "--stage "
# Each opt-in stage of the default loop that has an expected result of its own.
STAGES = sorted(flag.removeprefix(FLAG) for flag in OVERLAYS["correction"] if flag.startswith(FLAG))
DEFINITION = "definition/active-account"
TARGET = {"target_kind": "memory", "target_key": DEFINITION, "agent": "-"}
# How long a review is sent again while the server answers that it is busy.
BUSY_S = 60.0
RECURRENCE = "recurrence"
# The copies of the second report that the reader's clients file at once.
COPIES = 10
# The runs that fetch the published skill at once, inside the rate bucket of a read.
FETCHING_RUNS = 10
# The acceptances of one pending text sent at once while it has no results.
ACCEPTANCES = 10
# The module of the stage that reads use guidance, and the readers that send its two
# reads in a loop while the two reviews of its note land.
USE_GUIDANCE = "knowledge_factory_stage_use_guidance.py"
READERS = 30
# The seconds between two readings of one reader. The readers start spread over one
# pause, so the reads keep coming while a review lands, and thirty readers stay inside
# the 17 searches a second a namespace's bucket refills.
READER_PAUSE_S = 4.0
# The readings a reader begins after the person's review was answered, of which one
# must serve the note as a row to follow, and the readers that make such a reading at
# once: the server reads a hit's review under a short budget, which thirty searches at
# once can spend, and a hit then reads `validate_lead` for another reason.
READINGS_AFTER_THE_REVIEW = 5
READERS_AT_ONCE_AFTER_THE_REVIEW = 3
# An accepted note of the suite stage's namespace under a key no suite covers: a search
# that returns it shows that the search reads the namespace.
SENTINEL_KEY = "note/report-layout"
SENTINEL = {"note": "The weekly account report shows each rate as a percent."}
HELD = (0, False, "proposed", "checks_required")
ADMITTED = (1, True, "active", "")
# The stage that turns a namespace's review policy on. The server turns the policy on
# only where it requires sign-in, so the stage's runs are sent to a second server.
REVIEW_POLICY = "review-policy"
# A test that starts that server: the Lite harness skips it while a second process on
# its store cannot prove its session.
SECOND_SERVER = pytest.mark.lite_zero_server_uuid
# The curator's writes of new keys sent one after another while the policy turns on,
# and how many of them are answered before the reviewer sends the set.
WRITES_WHILE_TURNING_ON = 40
WRITES_BEFORE_THE_SET = 10
# The word every such note holds, which the reader then searches for.
TURNING_ON_WORD = "turnstile"


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("knowledge-factory-stages")


@pytest.fixture(scope="module")
def signed_in(control_plane_url: str) -> Iterator[str]:
    """A second server on the same store that requires sign-in."""
    posture = {"LOOM_AUTH_REQUIRED": "true", "LOOM_BACKGROUND_WORKERS": "off"}
    with loom_server("kf-review-policy", posture) as url:
        yield url


def selecting(base: str, path: Path, name: str) -> Setup:
    return Setup(base, path, options=("--stage", name))


def not_passed(result: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Each stage of a run that did not pass, with its status and its detail. A stage
    that a refused call stopped has no failed check: its detail names the call."""
    return [
        (entry["stage"], entry["status"], entry.get("detail", ""))
        for entry in result["stages"]
        if entry["status"] != "passed"
    ]


@pytest.mark.parametrize(
    "name",
    [pytest.param(name, marks=SECOND_SERVER) if name == REVIEW_POLICY else name for name in STAGES],
)
async def test_the_stage_passes_against_a_live_server(
    example: ModuleType,
    control_plane_url: str,
    results: Path,
    name: str,
    request: pytest.FixtureRequest,
) -> None:
    base = request.getfixturevalue("signed_in") if name == REVIEW_POLICY else control_plane_url
    setup = await selecting(base, results / f"{name}.json", name).run(example)
    result = setup.result
    assert setup.code == 0, not_passed(result)
    opt_in = [stage for stage, _, _ in example.CASES[example.DEFAULT_CASE].opt_in]
    assert STAGES == sorted(opt_in)
    expected = json.loads((example.FIXTURE / "expected.json").read_text())["result"]
    file_name = OVERLAYS[example.DEFAULT_CASE][FLAG + name]
    over = json.loads((example.FIXTURE / file_name).read_text())["result"]
    # The stage's entry and checks are the stage's expected file, and every stage of
    # the default loop reads as in a run without the flag.
    assert comparable(result) == overlaid(expected, over)
    assert result["stages_selected"] == [name]
    assert [entry["stage"] for entry in result["stages"]] == [*example.STAGES, name]
    assert result["stages"][-1]["status"] == "passed"
    if name == RECURRENCE:
        await the_reports_read_as_the_stage_says(setup)
    code, cleaned = await setup.cleanup(example)
    assert code == 0 and cleaned["cleanup"] == "completed", cleaned["erasures"]


async def report(setup: Setup, report_id: str) -> dict[str, Any]:
    """One report as the reviewer reads it."""
    got = await setup.call("reviewer", "knowledge.reports.get", report_id=report_id)
    assert got["found"] is True, report_id
    return dict(got["report"])


async def the_reports_read_as_the_stage_says(setup: Setup) -> None:
    """The two reports of a run with the stage `recurrence` and the definition's runs by
    revision, read without the script."""
    result = setup.result
    entry, runs = result["stages"][-1], result["runs"]
    first_id, third = result["ids"]["report_id"], entry["run"]["run_id"]
    second_id = entry["reports"]["recurrence"]["report_id"]
    assert entry["reports"]["resolved"]["report_id"] == first_id != second_id
    first, second = await report(setup, first_id), await report(setup, second_id)
    published = next(s for s in result["stages"] if s["stage"] == "publication")["revision"]
    # The second report: open, about the published revision, with the third run as its
    # evidence and the first report as its one related report.
    assert (second["state"], second["version"], second["kind"]) == ("open", 1, "incorrect")
    assert (second["related"], second["run_id"]) == ([first_id], third)
    assert second["evidence"] == [f"run:{third}"]
    assert second["target_version_text"] == published["version"]
    assert second["reporter"] == first["reporter"] == "sa:kf-reporter"
    # The first report stands as the loop left it: resolved by the published revision,
    # with its own run and evidence, and no link.
    failed = runs["run_1"]["run_id"]
    assert (first["state"], first["version"], first["related"]) == ("resolved", 3, [])
    assert (first["run_id"], first["evidence"]) == (
        failed,
        [f"run:{failed}", f"reflection:{failed}"],
    )
    assert first["resolution_revision"] == published["version"]
    assert first["target_version_text"] != published["version"]
    # By revision: the third run failed and the fresh run passed under the revision
    # that holds the published version, whose one open report is the second, and the
    # first run failed under the revision the first report names.
    named = {"kind": "memory", "key": DEFINITION}
    listing = await setup.call("reviewer", "run.revision_runs", **named)
    (newest,) = holding(listing, third, "fail")
    assert holding(listing, runs["run_2"]["run_id"], "pass") == [newest]
    assert {published["version"], entry["run"]["revision"]["version"]} <= set(newest["versions"])
    assert newest["reports"] == {"open": 1, "closed": 0, "ids": [second_id]}
    assert newest["resolved_reports"] == [first_id]
    assert newest["grades"] == {"pass": 1, "fail": 1, "ungraded": 0}
    (reported,) = holding(listing, failed, "fail")
    assert reported is not newest
    assert reported["reports"] == {"open": 0, "closed": 1, "ids": [first_id]}
    assert first["target_version_text"] in reported["versions"]
    assert listing["reports_on_other_revisions"] == 0


@pytest_asyncio.fixture(scope="module")
async def corrected(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run of the default loop, whose resolved report stays for the copies."""
    return await Setup(control_plane_url, results / "corrected.json").run(example)


async def filed(setup: Setup, body: dict[str, Any]) -> dict[str, Any]:
    """One submit of `body` by a client of the reader's. A submit the server answers 503
    with a wait, while another copy holds the report, is sent again after that wait."""
    deadline = time.monotonic() + BUSY_S
    while True:
        got = await past_rate_limit(
            lambda: setup.send("reporter", "knowledge.reports.submit", **body)
        )
        if got.status_code == 200:
            return dict(got.json())
        detail = got.json().get("detail") or {}
        busy = got.status_code == 503 and "retry_after_s" in detail
        assert busy and time.monotonic() < deadline, f"{got.status_code} {got.text}"
        await asyncio.sleep(float(detail["retry_after_s"]))


async def test_ten_copies_of_the_second_report_are_one_report_and_one_link(
    example: ModuleType, corrected: Setup
) -> None:
    assert corrected.code == 0, not_passed(corrected.result)
    first_id = corrected.result["ids"]["report_id"]
    before = await report(corrected, first_id)
    assert (before["state"], before["related"]) == ("resolved", [])
    # The second report as the stage files it: against the revision the reader's own
    # read serves, with a third run as evidence and the first report as related.
    third = await searched_and_closed(corrected, example, 0)
    row = await corrected.call("reporter", "memory.get", agent="-", memory_key=DEFINITION)
    body = {
        "agent": "-",
        "run_id": third,
        "kind": "incorrect",
        "target_kind": "memory",
        "target_key": DEFINITION,
        "target_version": row["version_text"],
        "target_sha256": row["content_sha256"],
        "problem": example.load_fixture()[0]["curation.json"]["recurrence_turn"],
        "evidence": [f"run:{third}"],
        "related": [first_id],
    }
    answers = await asyncio.gather(*(filed(corrected, body) for _ in range(COPIES)))
    # One report, which is not the first: every copy is answered its id.
    ids = {found["report_id"] for found in answers}
    assert len(ids) == 1 and first_id not in ids
    (second_id,) = ids
    assert {(found["state"], found["version"]) for found in answers} == {("open", 1)}
    # One link, on the second report, and one version of it: no copy wrote a second.
    second = await report(corrected, second_id)
    assert (second["related"], second["version"], second["state"]) == ([first_id], 1, "open")
    assert (second["run_id"], second["evidence"]) == (third, [f"run:{third}"])
    # The first report is as it was, field for field.
    assert await report(corrected, first_id) == before
    about = {"reporter": before["reporter"], "target_key": DEFINITION}
    listed = (await corrected.call("reviewer", "knowledge.reports.list", **about))["reports"]
    assert sorted(found["report_id"] for found in listed) == sorted([first_id, second_id])

    async def counted() -> dict[str, Any] | None:
        # The published revision counts the one report once, however many copies came.
        named = {"kind": "memory", "key": DEFINITION}
        listing = await corrected.call("reviewer", "run.revision_runs", **named)
        held = [found for found in listing["revisions"] if row["version_text"] in found["versions"]]
        return held[0] if held and held[0]["reports"]["ids"] else None

    newest = await eventually(counted, description="the second report under its revision")
    assert newest["reports"] == {"open": 1, "closed": 0, "ids": [second_id]}


@pytest_asyncio.fixture(scope="module")
async def reviewed(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run with the stewardship stage, whose rows stay for the reviews."""
    return await selecting(control_plane_url, results / "reviewed.json", "stewardship").run(example)


async def review(setup: Setup, sha256: str) -> dict[str, Any]:
    """One confirmed review of the definition by the reviewer; the item's last review as
    the answer holds it. A call the server answers 503 with a wait is sent again after
    that wait, as a client does."""
    body = {**TARGET, "result": "confirmed", "if_match_sha256": sha256}
    deadline = time.monotonic() + BUSY_S
    while True:
        got = await past_rate_limit(lambda: setup.send("reviewer", "stewardship.review", **body))
        if got.status_code == 200:
            return dict(got.json()["item"]["last_review"])
        detail = got.json().get("detail") or {}
        busy = got.status_code == 503 and "retry_after_s" in detail
        assert busy and time.monotonic() < deadline, f"{got.status_code} {got.text}"
        await asyncio.sleep(float(detail["retry_after_s"]))


async def test_two_reviews_sent_at_once_leave_one_live_review(reviewed: Setup) -> None:
    assert reviewed.code == 0, [c for c in reviewed.result["checks"] if not c["passed"]]
    row = await reviewed.call("reviewer", "memory.get", agent="-", memory_key=DEFINITION)
    sha256 = row["content_sha256"]
    before = await reviewed.call("reviewer", "stewardship.get", **TARGET)
    first = before["item"]["last_review"]
    answers = await asyncio.gather(review(reviewed, sha256), review(reviewed, sha256))

    def at(found: dict[str, Any]) -> datetime:
        # The date and not its text: a stamp on a whole second is written without a
        # fraction, and as text it sorts after a later stamp of the same second.
        return datetime.fromisoformat(found["reviewed_at"])

    later = max(answers, key=at)
    assert all(found["result"] == "confirmed" for found in answers)
    assert all(at(found) > at(first) for found in answers)

    def listed(got: dict[str, Any], review: dict[str, Any]) -> list[dict[str, Any]]:
        return [found for found in got["reviews"] if {**found, **review} == found]

    async def both_listed() -> dict[str, Any] | None:
        got = await reviewed.call("reviewer", "stewardship.get", **TARGET)
        return got if all(listed(got, found) for found in answers) else None

    # Neither review is lost: each answer's review is listed, of the current content,
    # beside the one the stage recorded.
    got = await eventually(both_listed, description="both reviews listed")
    for found in (first, *answers):
        held = listed(got, found)
        assert held and all(row["of_current_content"] for row in held)
    # One live review: the item's last review is the later of the two, and it is current.
    item = got["item"]
    assert item["state"] == "current" and item["last_review"] == later
    assert got["reviews"][0] == {**later, "of_current_content": True}
    # The reviews changed no text: the row holds the hash that was reviewed.
    after = await reviewed.call("reporter", "memory.get", agent="-", memory_key=DEFINITION)
    assert after["content_sha256"] == sha256


async def test_guidance_is_the_same_under_thirty_readers_at_once(
    example: ModuleType, control_plane_url: str, results: Path
) -> None:
    guided = load_example(USE_GUIDANCE)
    setup = Setup(control_plane_url, results / "readers-at-once.json")
    about = {"owner_email": example.OWNER, "kind": "memory", "tags": [], "description": ""}
    await setup.call("reviewer", "namespace.register", **about)
    note = json.loads((example.FIXTURE / guided.NOTE).read_text())
    key, sentence = note["memory_key"], note["value"]["note"]
    wrote = await setup.call(
        "curator", "memory.set", memory_key=key, value=note["value"], if_match_sha256="absent"
    )
    assert wrote["status"] == "active", wrote
    row = {"agent": "kf-curator", "memory_key": key}
    # Set when the person's review is sent, and when its answer returned.
    sent, answered = asyncio.Event(), asyncio.Event()
    # The readings each reader finished, which a review waits on.
    finished = [0] * READERS
    progress = asyncio.Condition()
    turns = asyncio.Semaphore(READERS_AT_ONCE_AFTER_THE_REVIEW)

    async def reading() -> dict[str, dict[str, Any]]:
        """One pair of reads by the reader for the note's sentence: the guidance each
        read served on the note, empty for a read that did not return it. A read the
        server answers 503 with a wait is sent again after that wait, as a client does."""
        asked = {guided.SEARCH: example.SEARCH, guided.QUERY: guided.ACROSS}
        served = {}
        deadline = time.monotonic() + BUSY_S
        for op, fields in asked.items():
            while True:
                got = await past_rate_limit(
                    lambda op=op, fields=fields: setup.send(
                        "reporter", op, query=sentence, **fields
                    )
                )
                detail = (got.json().get("detail") or {}) if got.status_code == 503 else {}
                if "retry_after_s" not in detail or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(float(detail["retry_after_s"]))
            assert got.status_code == 200, f"{op}: {got.status_code} {got.text}"
            found = got.json() if op == guided.SEARCH else got.json()["memory"]
            served[op] = guided.guidance_of(found["results"], key)
        return served

    def followable(served: dict[str, dict[str, Any]]) -> bool:
        """Whether both reads serve the note as a row to follow, for a person's review."""
        return all(
            (held.get("next_step"), held.get("review")) == (guided.FOLLOW, "human")
            and "human_review_current" in held.get("reasons", [])
            for held in served.values()
        )

    async def reader(number: int) -> tuple[list[Any], dict[str, Any]]:
        """Reads in a loop until a reading begun after the person's review was answered
        serves the note as a row to follow, or the readings after that answer are
        spent. Returns each reading that served `follow_if_applicable` and was answered
        before the person's review was sent, and the last reading."""
        early: list[Any] = []
        after = 0
        await asyncio.sleep(number * READER_PAUSE_S / READERS)
        while True:
            began_after = answered.is_set()
            if began_after:
                async with turns:
                    served = await reading()
            else:
                served = await reading()
            steps = [held.get("next_step") for held in served.values()]
            if not sent.is_set() and guided.FOLLOW in steps:
                early.append(served)
            async with progress:
                finished[number] += 1
                progress.notify_all()
            after += int(began_after)
            if (began_after and followable(served)) or after == READINGS_AFTER_THE_REVIEW:
                return early, served
            await asyncio.sleep(READER_PAUSE_S)

    async def every_reader_read(times: int) -> None:
        """Until every reader finished `times` more readings than it has now. The second
        of two began after this wait did."""
        wanted = [count + times for count in finished]
        async with progress:
            await progress.wait_for(
                lambda: all(have >= want for have, want in zip(finished, wanted, strict=True))
            )

    async def review(who: str, kind: str) -> None:
        """One review of the note by `who`, of the hash its own read served."""
        read = await setup.call(who, "memory.get", **row)
        if kind == "human":
            sent.set()
        got = await setup.call(who, "memory.verify", **row, if_match_sha256=read["content_sha256"])
        assert (got["found"], got["changed"], got["verification"]) == (True, True, kind), got
        assert got["content_sha256"] == wrote["content_sha256"]

    async def reviews() -> None:
        """The two reviews, each while the readers read: the service account's once
        every reader read the unreviewed note, and the person's once every reader made
        a whole reading after the service account's review was answered."""
        await every_reader_read(1)
        await review("curator", "process")
        await every_reader_read(2)
        await review("reviewer", "human")
        answered.set()

    *readers, _ = await asyncio.gather(*(reader(number) for number in range(READERS)), reviews())
    # No reader was served the note as a row to follow before the person's review was
    # sent: neither with no review nor with the service account's.
    assert [early for early, _ in readers if early] == []
    # Every reader is served it as one within its readings after that review's answer.
    assert [served for _, served in readers if not followable(served)] == []
    # The reviews changed no text.
    after = await setup.call("reporter", "memory.get", **row)
    assert (after["content_sha256"], after["verification"]) == (wrote["content_sha256"], "human")


@pytest_asyncio.fixture(scope="module")
async def published(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run with the skill stage, whose skill stays published for the fetches."""
    return await selecting(control_plane_url, results / "published.json", "skill").run(example)


async def begun(setup: Setup, number: int) -> str:
    """The id of a run the reader opens, the `number`-th of the fetching runs."""
    session = f"kf-{setup.result['run']['id']}-skill-at-once-{number}"
    opened = {"session_id": session, "goal": "Fetch the published skill"}
    began = await past_rate_limit(lambda: setup.send("reporter", "run.begin", **opened))
    assert began.status_code == 200, began.text
    return str(began.json()["run_id"])


async def labelled(setup: Setup, run_id: str, name: str) -> httpx.Response:
    """One fetch of the skill by the reader, labelled with the run `run_id`."""
    body = {"org": setup.org, "namespace": setup.team, "agent": "kf-reporter", "name": name}
    headers = {"Authorization": f"Bearer {setup.keys['reporter']}", "X-Loom-Run-Id": run_id}
    async with httpx.AsyncClient(base_url=setup.base, timeout=120, headers=headers) as client:
        return await past_rate_limit(lambda: client.post("/v1/skill.get", json=body))


async def test_ten_labelled_runs_fetching_at_once_leave_ten_receipts_of_one_revision(
    published: Setup,
) -> None:
    assert published.code == 0, [c for c in published.result["checks"] if not c["passed"]]
    name = published.result["stages"][-1]["skill"]["name"]
    served = await published.call("reporter", "skill.get", name=name)
    revision = served["revision"]
    assert (revision, served["revision_state"]) == (2, "published")
    run_ids = [await begun(published, number) for number in range(FETCHING_RUNS)]
    assert len(set(run_ids)) == FETCHING_RUNS
    # Every run fetches under its own label, all at once.
    fetches = await asyncio.gather(*(labelled(published, run_id, name) for run_id in run_ids))
    for fetch in fetches:
        assert fetch.status_code == 200, fetch.text
        got = fetch.json()
        assert (got["revision"], got["content"]) == (revision, served["content"])

    def skill_items(got: dict[str, Any]) -> list[dict[str, Any]]:
        return [item for item in got["items"] if item["kind"] == "skill"]

    for run_id in run_ids:

        async def receipt(run_id: str = run_id) -> dict[str, Any] | None:
            got = await past_rate_limit(
                lambda: published.send("reporter", "run.reliance", run_id=run_id)
            )
            assert got.status_code == 200, got.text
            return got.json() if skill_items(got.json()) else None

        # A receipt is written after its fetch answered. Each run holds one skill item,
        # of the skill, at the published revision alone: no run holds another's fetch.
        got = await eventually(receipt, description=f"the receipt of the run {run_id}")
        (item,) = skill_items(got)
        assert (item["key"], item["state"]) == (name, "returned")
        assert [found["versions"] for found in item["revisions"]] == [[str(revision)]]


def suite_notes(example: ModuleType) -> dict[str, Any]:
    """The suite, the key, the case and the two texts of the required-suite stage."""
    return dict(json.loads((example.FIXTURE / "stage-required-suite/notes.json").read_text()))


async def pending_text(setup: Setup, notes: dict[str, Any]) -> str:
    """The stage's required suite published and its first text proposed in the org of
    `setup`: the hash of the pending text as the reviewer's list holds it."""
    key = notes["memory_key"]
    covers = {"memory_keys": [key], "memory_key_prefixes": [], "cases": [notes["case"]]}
    published = await setup.call(
        "reviewer",
        "knowledge.suites.publish",
        suite=notes["suite"],
        expected_revision=0,
        required=True,
        **covers,
    )
    assert (published["written"], published["revision"], published["required"]) == (True, 1, True)
    wrote = await setup.call(
        "curator", "memory.set", memory_key=key, value=notes["text_a"], proposed=True
    )
    assert wrote["status"] == "proposed", wrote

    async def listed() -> str | None:
        got = await setup.call("reviewer", "memory.proposals", memory_keys=[key])
        hashes = [row["content_sha256"] for row in got["proposals"] if row["memory_key"] == key]
        return hashes[0] if hashes == [wrote["content_sha256"]] else None

    return await eventually(listed, description="the proposal in the reviewer's list")


async def accept(setup: Setup, key: str, sha256: str) -> tuple[Any, ...]:
    """One acceptance of the pending text by the reviewer, as the call and the key's
    result answered it: the keys decided, and the result's `decided`, `status`, `code`."""
    body = {"memory_keys": [key], "decision": "accept", "approved_sha256": {key: sha256}}
    got = await past_rate_limit(lambda: setup.send("reviewer", "memory.proposal_decide", **body))
    assert got.status_code == 200, got.text
    (result,) = got.json()["results"]
    return (got.json()["decided"], result["decided"], result["status"], result["code"])


async def test_acceptances_sent_at_once_before_the_results_publish_nothing(
    example: ModuleType, control_plane_url: str, results: Path
) -> None:
    setup = Setup(control_plane_url, results / "acceptances-at-once.json")
    notes = suite_notes(example)
    key = notes["memory_key"]
    sha256 = await pending_text(setup, notes)
    await setup.call("curator", "memory.set", memory_key=SENTINEL_KEY, value=SENTINEL)
    answers = await asyncio.gather(*(accept(setup, key, sha256) for _ in range(ACCEPTANCES)))
    # Every acceptance is held: none decided the key, whichever was read first.
    assert answers == [HELD] * ACCEPTANCES
    row = await setup.call("reporter", "memory.get", agent="kf-curator", memory_key=key)
    assert (row["found"], row["status"], row["value"]) == (True, "proposed", notes["text_a"])
    listed = await setup.call("reviewer", "memory.proposals", memory_keys=[key])
    assert [found["content_sha256"] for found in listed["proposals"]] == [sha256]

    async def served() -> list[str] | None:
        query = {"query": notes["text_a"]["note"], **example.SEARCH}
        found = await setup.call("reporter", "memory.search", **query)
        keys = [hit["memory_key"] for hit in found["results"]]
        return keys if SENTINEL_KEY in keys else None

    # The reader's search for the pending text returns the accepted note of the
    # namespace, and no row of the key the suite holds.
    keys = await eventually(served, description="the search to return the accepted note")
    assert key not in keys


async def test_two_results_for_one_text_sent_at_once_leave_one_state(
    example: ModuleType, control_plane_url: str, results: Path
) -> None:
    setup = Setup(control_plane_url, results / "results-at-once.json")
    notes = suite_notes(example)
    key = notes["memory_key"]
    sha256 = await pending_text(setup, notes)
    named = {"suite": notes["suite"], "revision": 1, "memory_key": key, "content_sha256": sha256}

    async def submit(outcome: str) -> str:
        outcomes = [{"case_id": notes["case"]["case_id"], "candidate": outcome}]
        body = {**named, "outcomes": outcomes, "config": {"model": "scripted"}}
        got = await past_rate_limit(
            lambda: setup.send("reviewer", "knowledge.suites.submit_results", **body)
        )
        assert got.status_code == 200, got.text
        return str(got.json()["state"])

    async def read() -> dict[str, Any]:
        asked = {"memory_key": key, "content_sha256": sha256}
        return await setup.call("reviewer", "knowledge.suites.results", **asked)

    async def both_stored() -> dict[str, Any] | None:
        got = await read()
        return got if got["earlier"] == 1 else None

    # Each answer says what its own set holds, and both sets are stored.
    assert await asyncio.gather(submit("pass"), submit("fail")) == ["satisfied", "failed"]
    first = await eventually(both_stored, description="both result sets in the results read")
    second = await read()
    # One set decides, and every read names the same one.
    state = first["state"]
    assert state in ("satisfied", "failed") and second["state"] == state
    assert (first["covered"], first["required"], first["earlier"]) == (True, True, 1)
    assert first["earlier_failed"] == (1 if state == "satisfied" else 0)
    # The acceptance follows the state the reads give: admitted when it is satisfied,
    # and held when it is failed.
    assert await accept(setup, key, sha256) == (ADMITTED if state == "satisfied" else HELD)
    assert (await read())["state"] == state
    row = await setup.call("reporter", "memory.get", agent="kf-curator", memory_key=key)
    assert row["status"] == ("active" if state == "satisfied" else "proposed")


@SECOND_SERVER
async def test_every_opt_in_stage_together_passes_against_a_live_server(
    example: ModuleType, signed_in: str, results: Path
) -> None:
    names = [stage for stage, _, _ in example.CASES[example.DEFAULT_CASE].opt_in]
    # A flag order that differs from the fixed order: the registry's, reversed.
    typed = names[::-1]
    assert len(names) > 1 and typed != names and names[-1] == REVIEW_POLICY
    options = tuple(word for name in typed for word in ("--stage", name))
    setup = await Setup(signed_in, results / "together.json", options=options).run(example)
    result = setup.result
    assert setup.code == 0, not_passed(result)
    assert result["stages_selected"] == names
    assert [entry["stage"] for entry in result["stages"]] == [*example.STAGES, *names]
    assert all(entry["status"] == "passed" for entry in result["stages"])
    # The entries and the checks of the default stages equal those of a default run.
    expected = json.loads((example.FIXTURE / "expected.json").read_text())["result"]
    held, own = comparable(result), set(example.STAGES)
    assert held["stages"][: len(example.STAGES)] == expected["stages"]
    assert [check for check in held["checks"] if check["stage"] in own] == expected["checks"]
    code, cleaned = await setup.cleanup(example)
    assert code == 0 and cleaned["cleanup"] == "completed", cleaned["erasures"]


@SECOND_SERVER
async def test_writes_sent_while_the_policy_turns_on_are_held_after_its_answer(
    example: ModuleType, signed_in: str, results: Path
) -> None:
    setup = Setup(signed_in, results / "turning-on.json")
    about = {"owner_email": example.OWNER, "kind": "memory", "tags": [], "description": ""}
    await setup.call("reviewer", "namespace.register", **about)
    enough, answered = asyncio.Event(), asyncio.Event()
    # Each write: its key, whether it was sent after the set's answer returned, and
    # the status its own answer gave.
    sent: list[tuple[str, bool, str]] = []

    async def write(number: int) -> None:
        key = f"note/turning-on-{number:02d}"
        note = {"note": f"The {TURNING_ON_WORD} at gate {number} counts each visitor once."}
        after = answered.is_set()
        got = await past_rate_limit(
            lambda: setup.send("curator", "memory.set", memory_key=key, value=note)
        )
        assert got.status_code == 200, got.text
        sent.append((key, after, str(got.json()["status"])))

    async def writes() -> None:
        for number in range(WRITES_WHILE_TURNING_ON):
            await write(number)
            if len(sent) == WRITES_BEFORE_THE_SET:
                enough.set()

    async def turn_on() -> None:
        # Once, while the curator's later writes are on their way.
        await enough.wait()
        got = await setup.call(
            "reviewer", "namespace.register", **about, review_policy="independent"
        )
        assert got["review_policy"] == "independent"
        answered.set()

    await asyncio.gather(writes(), turn_on())
    held = [key for key, after, _ in sent if after]
    # The notes differ only in their gate's number, so a later one may be stored
    # `conflicted` with an earlier one, which a search serves as it does `active`.
    served = [key for key, after, status in sent if not after and status in SERVED_STATUSES]
    # Both sides of the answer hold writes: the first ten were answered before the set
    # was sent, and the writer was still sending when its answer returned.
    assert len(sent) == WRITES_WHILE_TURNING_ON and held
    assert len(served) >= WRITES_BEFORE_THE_SET
    # A write sent after the set's answer is a proposal, by its answer and by a read.
    assert {status for _, after, status in sent if after} == {"proposed"}, sent
    for key in held:
        row = await setup.call("reporter", "memory.get", agent="kf-curator", memory_key=key)
        assert (row["found"], row["status"]) == (True, "proposed"), key
    # A write sent before it was stored one way or the other.
    stored = {status for _, after, status in sent if not after}
    assert stored <= {*SERVED_STATUSES, "proposed"}, sent

    async def found() -> list[str] | None:
        query = {"query": TURNING_ON_WORD, **example.SEARCH, "top_k": 2 * len(sent)}
        got = await past_rate_limit(lambda: setup.send("reporter", "memory.search", **query))
        assert got.status_code == 200, got.text
        keys = [hit["memory_key"] for hit in got.json()["results"]]
        return keys if set(served) <= set(keys) else None

    # The reader's search returns every note that was served before the set, and none
    # that was sent after its answer.
    keys = await eventually(found, max_wait=30, description="the served notes in the search")
    assert not set(held) & set(keys)
