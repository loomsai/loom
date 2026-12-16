"""The opt-in stage `recurrence` of the knowledge factory example: a problem comes back
after the correction, and the failure is tied to the revision the run was served.

`knowledge_factory.py run --stage recurrence` loads this module and runs `recurrence`
after the stages of the default loop, before every other opt-in stage. A third run of
the reader is served the published definition and closes with no reflection: the agent
saw nothing fail. A person then says that the figure still looks wrong. The reviewer
grades the run `fail` with the person's words as the reason, and the reader, who filed
the first report, files a second one against the published revision and names the first
as related. The first report stays resolved, with its own reporter, evidence, run and
revisions. The reviewer's `run.revision_runs` then lists the failed run and the open
report under the revision the third run's receipt names, beside the fresh run that
passed.

The stage corrects nothing: it opens no correction, publishes nothing and updates
neither report. The module imports the standard library and the SDK only, and takes
everything else from the run it is given.
"""

from __future__ import annotations

from typing import Any

# Relative to `knowledge_factory_fixture/`: what a run with `--stage recurrence` adds to
# the default loop's expected result.
FIXTURE_FILES = ("stage-recurrence/expected.json",)
BEGIN, COMPLETE, RUN_GET, GRADE, RELIANCE, REVISION_RUNS = (
    f"run.{name}" for name in ("begin", "complete", "get", "grade", "reliance", "revision_runs")
)
SUBMIT, REPORT_GET, REPORT_LIST = (
    f"knowledge.reports.{name}" for name in ("submit", "get", "list")
)
# Every op the stage calls, with the request fields it sends beside the identity. A run
# that selects the stage asks the deployment for each in preflight. The search is the
# loop's own, with the fields the entry sends. The list is read only to settle a submit
# that got no usable answer.
NEEDS: dict[str, list[str]] = {
    BEGIN: ["goal"],
    "memory.search": [
        "query",
        "namespace_scope",
        "search_mode",
        "rerank",
        "bodies",
        "retrieval_budget",
    ],
    COMPLETE: ["run_id", "status", "outcome", "memories_used"],
    RUN_GET: ["run_id"],
    GRADE: ["run_id", "grade", "source", "reason"],
    RELIANCE: ["run_id"],
    "memory.get": ["memory_key"],
    SUBMIT: [
        "run_id",
        "kind",
        "target_kind",
        "target_key",
        "target_version",
        "target_sha256",
        "problem",
        "evidence",
        "related",
    ],
    REPORT_GET: ["report_id"],
    REPORT_LIST: ["reporter", "target_key"],
    REVISION_RUNS: ["kind", "key"],
}
REVIEWER, REPORTER = "reviewer", "reporter"
# The stages of the loop whose entries hold the published revision and the fresh run.
PUBLICATION, FRESH_RUN = "publication", "run_2"
# The name of the stage's run in its checks, and the two grades.
NAME, FAIL, PASS = "run_3", "fail", "pass"
# The second report's kind: the published text is current and a person says its
# result is wrong.
KIND = "incorrect"
NOT_RECORDED = "not_recorded"


def report_of(got: dict[str, Any]) -> dict[str, Any]:
    """The report of one `knowledge.reports.get` answer; empty when it found none."""
    return dict(got.get("report") or {})


async def recurrence(run: Any) -> None:
    """Grade a run of the published revision `fail`, file a second report that names
    the resolved one as related, and read both under the published revision."""
    turn = str(run.fixture["curation.json"]["recurrence_turn"])
    first_id = str(run.result["ids"]["report_id"])
    run_id, revision = await third_run(run, turn)
    # The first report as it is before the second is filed, whole.
    before = report_of(await run.call(REVIEWER, REPORT_GET, report_id=first_id))
    second_id = await file_second(run, turn, run_id, first_id, before)
    second = report_of(await run.call(REVIEWER, REPORT_GET, report_id=second_id))
    after = report_of(await run.call(REVIEWER, REPORT_GET, report_id=first_id))
    related = list(second.get("related") or [])
    linked = (
        second.get("state") == "open"
        and related == [first_id]
        and second.get("run_id") == run_id
        and second.get("evidence") == [f"run:{run_id}"]
        and bool(second.get("reporter"))
        and second.get("reporter") == before.get("reporter")
    )
    run.check("second_report_names_the_first_as_related", linked)
    # Reporter, evidence, run, target revision, resolving revision and version stand.
    unchanged = bool(before) and after == before and before.get("state") == "resolved"
    run.check("first_report_unchanged", unchanged, str(after.get("state") or NOT_RECORDED))
    run.entry()["reports"] = {
        "resolved": {"report_id": first_id, "state": after.get("state") or NOT_RECORDED},
        "recurrence": {
            "report_id": second_id,
            "state": second.get("state") or NOT_RECORDED,
            "related_to": {"report_id": related[0] if len(related) == 1 else NOT_RECORDED},
        },
    }
    await by_revision(run, run_id, revision, second_id, second)
    run.say("recurrence: the failed run and the open report are under the published revision")


async def third_run(run: Any, turn: str) -> tuple[str, Any]:
    """A third run of the reader with a new client, served the published definition and
    closed with no reflection, then graded `fail` by the reviewer with the person's
    words as the reason. Returns the run's id and the revision its receipt names."""
    stale = run.agents[REPORTER]
    run.agents[REPORTER] = run.client(REPORTER)
    await stale.close()
    session = f"kf-{run.run_id}-run-3"
    began = await run.call(REPORTER, BEGIN, session_id=session, goal=run.GOAL)
    run_id = str(began["run_id"])
    served, _ = await run.served(NAME, run_id, run.fixture["curation.json"]["amended"])
    # The agent saw nothing fail: it reports the definition and no reflection.
    await run.call(
        REPORTER,
        COMPLETE,
        session_id=session,
        run_id=run_id,
        status="completed",
        outcome="none",
        memories_used=[run.DEFINITION_KEY],
    )
    # `run.grade` skips an active run, so the reviewer first reads the run as closed.
    _, _, closed = await run.until(
        lambda: run.call(REVIEWER, RUN_GET, run_id=run_id),
        lambda got: (got.get("run") or {}).get("status") not in (None, "active"),
    )
    if not closed:
        raise run.Stop("failed", "not_visible_in_time: the closed run as the reviewer reads it")
    answer = await run.send(
        REVIEWER, GRADE, run_id=run_id, grade=FAIL, source=run.GRADER, reason=turn
    )
    graded = answer.data.get("graded") == 1
    if not run.check(f"{NAME}_graded_fail_once", graded, answer.text, answer.request_id):
        # A grade that got no usable answer is not sent again.
        run.accepted(answer, f"{GRADE} as {REVIEWER}")
        raise run.Stop("failed", f"{GRADE} as {REVIEWER} graded no run", answer.request_id)
    revision = await run.recorded(NAME, run_id)
    run.entry()["run"] = {"run_id": run_id, "served": served, "revision": revision, "grade": FAIL}
    return run_id, revision


async def file_second(
    run: Any, turn: str, run_id: str, first_id: str, before: dict[str, Any]
) -> str:
    """The reader files the second report against the revision its own read served,
    with the third run as evidence and the first report as related: a report names as
    related only a report its filer reads, and the reader filed the first. A reader
    that is not served the published revision within the wait files nothing. The submit
    is sent once. One that got no usable answer is settled by the reviewer's list of
    the reader's reports on the definition. Returns the second report's id."""
    key = run.DEFINITION_KEY
    published = str(run.entry(PUBLICATION)["revision"]["sha256"])
    # A report against any other revision would name the text the correction replaced.
    row = await run.visible(
        REPORTER,
        "the published revision",
        lambda got: got.get("content_sha256") == published,
        agent="-",
        memory_key=key,
    )
    answer = await run.send(
        REPORTER,
        SUBMIT,
        agent="-",
        run_id=run_id,
        kind=KIND,
        target_kind="memory",
        target_key=key,
        target_version=str(row.get("version_text") or ""),
        target_sha256=str(row.get("content_sha256") or ""),
        problem=turn,
        evidence=[f"run:{run_id}"],
        related=[first_id],
    )
    filed = answer.data
    if answer.refused:
        # The server filed nothing: a related report the filer cannot read and one
        # that does not exist are refused alike.
        run.accepted(answer, f"{SUBMIT} as {REPORTER}")
    elif answer.status != 200:
        filed = await settled(run, answer, first_id, str(before.get("reporter") or ""))
    second_id = str(filed.get("report_id") or "")
    new = bool(second_id) and second_id != first_id
    opened = (filed.get("state"), filed.get("version")) == ("open", 1)
    if not run.check("second_report_is_a_new_report", new and opened, request_id=answer.request_id):
        raise run.Stop("failed", f"{SUBMIT} as {REPORTER} filed no new report", answer.request_id)
    return second_id


async def settled(run: Any, answer: Any, first_id: str, reporter: str) -> dict[str, Any]:
    """The report a submit that got no usable answer filed, as the reviewer's list of
    the reader's reports on the definition shows it: the one that is not the first.
    The submit is never sent again, and the stage stops when the list shows none."""

    def others(got: dict[str, Any]) -> list[dict[str, Any]]:
        return [found for found in got.get("reports") or [] if found.get("report_id") != first_id]

    got, _, seen = await run.until(
        lambda: run.call(REVIEWER, REPORT_LIST, reporter=reporter, target_key=run.DEFINITION_KEY),
        lambda got: bool(others(got)),
    )
    if not seen:
        detail = f"{SUBMIT} as {REPORTER} got no usable answer: {answer.text}"
        raise run.Stop("failed", detail, answer.request_id)
    run.say(f"{SUBMIT} got no usable answer; the reviewer's list shows the report it filed")
    return dict(others(got)[0])


async def by_revision(
    run: Any, run_id: str, revision: Any, second_id: str, second: dict[str, Any]
) -> None:
    """The reviewer's `run.revision_runs` of the definition, repeated until the third
    run is listed with its grade and the second report is named: a receipt is written
    after its read and a grade is read when the call is made. The published revision is
    the element that holds the version the third run's receipt named."""
    version = str(revision["version"]) if isinstance(revision, dict) else ""
    fresh = str(run.result["runs"][FRESH_RUN]["run_id"])

    def reports(element: dict[str, Any] | None) -> dict[str, Any] | None:
        return (element or {}).get("reports")

    def shown(got: dict[str, Any]) -> bool:
        published = run.revision_of(got, version)
        graded = bool((run.listed_run(published, run_id) or {}).get("grade"))
        held = reports(published)
        return graded and (held is None or second_id in (held.get("ids") or []))

    got = await run.shown(run.revisions_read, shown)
    published = run.revision_of(got, version)
    failed, detail = run.listed_outcome(published, run_id, FAIL)
    run.check(f"{NAME}_listed_failed_under_the_published_revision", failed, detail)
    passed, detail = run.listed_outcome(published, fresh, PASS)
    run.check(f"{FRESH_RUN}_still_listed_passed_under_the_published_revision", passed, detail)
    held, read = reports(published), run.OUTCOMES_READ
    named = held is not None and second_id in (held.get("ids") or [])
    named = named and int((held or {}).get("open") or 0) >= 1
    if published is not None and held is None:
        # The answer serves this caller no reports: the second report says which
        # version it names, and the published revision must hold that version.
        target = str(second.get("target_version_text") or "")
        named = bool(target) and second.get("state") == "open"
        named = named and target in (published.get("versions") or [])
        read = run.OUTCOMES_READ_REPORT
    absent = "" if named else ("no_revision" if published is None else "not_named")
    run.check("published_revision_names_the_second_report_as_open", named, absent)
    listed = [run.listed_run(published, found) or {} for found in (fresh, run_id)]
    run.entry()["revision_outcomes"] = {
        "read": read,
        "published": {
            "version": version or NOT_RECORDED,
            "runs": [
                {
                    "run_id": found.get("run_id") or NOT_RECORDED,
                    "grade": found.get("grade") or NOT_RECORDED,
                }
                for found in listed
            ],
        },
        "report_id": second_id if named else NOT_RECORDED,
    }
