"""Unit tests of `run --stage recurrence` of the knowledge factory example: a run of the
published revision is graded `fail`, a second report names the resolved one as related,
and both are listed under the published revision, on a scripted server. No ClickHouse
and no server."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid
from tests.knowledge_factory_scripted import (
    ADDS_EVIDENCE_TO_THE_RELATED,
    ANSWERS_THE_RELATED_ID,
    CURATOR,
    DROPS_THE_LINK,
    LISTS_NO_GRADE,
    MODEL_WRITTEN,
    ORG,
    OWN,
    READS,
    REOPENS_THE_RELATED,
    REPORTER,
    REPORTS_UNDER_OLDEST,
    RESOLVES_THE_RELATED_AGAIN,
    REVIEWER,
    SERVES_NO_REPORTS,
    TEAM,
    ScriptedLoom,
    arguments,
    checks,
    cleanup,
    coded,
    follow_stages,
    garbled,
    lost,
    misfiled,
    misses,
    not_routed,
    patched_example,
    read,
    run,
    scripted_server,
    stage,
    tokens,
    unlisted,
)

MODULE = "knowledge_factory_stage_recurrence.py"
STAGE = "recurrence"
SELECTED = ("--stage", STAGE)
BEGIN, COMPLETE, RUN_GET, GRADE, RELIANCE, REVISION_RUNS = (
    f"run.{name}" for name in ("begin", "complete", "get", "grade", "reliance", "revision_runs")
)
SUBMIT, REPORT_GET, REPORT_LIST = (
    f"knowledge.reports.{name}" for name in ("submit", "get", "list")
)
MEMORY_GET, SEARCH = "memory.get", "memory.search"
# The calls of one passing stage, in order, with the role that sends each.
CALLS = [
    (BEGIN, REPORTER),
    (SEARCH, REPORTER),
    (COMPLETE, REPORTER),
    (RUN_GET, REVIEWER),
    (GRADE, REVIEWER),
    (RELIANCE, REPORTER),
    (REPORT_GET, REVIEWER),
    (MEMORY_GET, REPORTER),
    (SUBMIT, REPORTER),
    (REPORT_GET, REVIEWER),
    (REPORT_GET, REVIEWER),
    (REVISION_RUNS, REVIEWER),
]
# Each write of the stage but the submit, as the script names it. A submit that got no
# usable answer is settled by a read, so it has a test of its own.
WRITES = [(STAGE, BEGIN, 1), (STAGE, COMPLETE, 1), (STAGE, GRADE, 1)]
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id"}
DEFINITION = "definition/active-account"
# The first call of the stage: a fault scripted after it leaves the default loop as it is.
FIRST = (STAGE, BEGIN, 1)
LISTED_FAILED = "run_3_listed_failed_under_the_published_revision"
STILL_PASSED = "run_2_still_listed_passed_under_the_published_revision"
NAMES_THE_SECOND = "published_revision_names_the_second_report_as_open"
Fault = Callable[[ScriptedLoom], Any]


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def module() -> ModuleType:
    return load_example(MODULE)


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch) -> ScriptedLoom:
    loom = scripted_server(patch)
    follow_stages(kf, loom, patch)
    return loom


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ScriptedLoom:
    return fresh(kf, monkeypatch)


async def run_stage(kf: ModuleType, path: Path) -> tuple[int, dict[str, Any]]:
    return await run(kf, path, flags=SELECTED)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path) -> int:
    loom.stage = "cleanup"
    return await cleanup(kf, path)


def staged(loom: ScriptedLoom, op: str = "") -> list[dict[str, Any]]:
    """The calls the stage sent, all of them or those of `op`."""
    return [call for call in loom.calls if call["stage"] == STAGE and op in ("", call["op"])]


def wrong(what: str) -> Fault:
    """Scripted after a call: from here on the server gets `what` wrong."""
    return lambda loom: loom.wrong.add(what)


def answered(**body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def failed(result: dict[str, Any]) -> set[str]:
    return {name for name, passed in checks(result).items() if not passed}


def detail_of(result: dict[str, Any], name: str) -> str:
    return next(str(check["detail"]) for check in result["checks"] if check["name"] == name)


def overlay(kf: ModuleType) -> dict[str, Any]:
    """What the flag adds to the default loop's expected result."""
    name = OVERLAYS[kf.DEFAULT_CASE][" ".join(SELECTED)]
    assert (name,) == load_example(MODULE).FIXTURE_FILES
    return dict(json.loads((kf.FIXTURE / name).read_text())["result"])


def reports(loom: ScriptedLoom) -> list[dict[str, Any]]:
    """The reports the server holds, in the order filed."""
    return list(loom.state["reports"].values())


def listing(loom: ScriptedLoom) -> list[dict[str, Any]]:
    """The revisions of the definition as the reviewer reads them, the newest first."""
    who = {"sub": REVIEWER, "namespaces": [TEAM], "roles": ["admin"]}
    _, got = loom.on_run_revision_runs(who, {"namespace": TEAM, "key": DEFINITION}, {})
    return list(got["revisions"])


# ---- the passing run -------------------------------------------------------------------


async def test_the_failed_run_is_listed_under_the_published_revision(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json")
    printed = capsys.readouterr()
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())["result"]
    over = overlay(kf)
    assert code == 0 and result["status"] == "passed"
    assert comparable(result) == overlaid(expected, over)
    assert json.loads(printed.out) == result
    said = printed.err.splitlines()
    assert (
        "  recurrence: the failed run and the open report are under the published revision" in said
    )
    assert said[-1] == "16 of 28 coverage entries exercised; qualified: true"
    assert result["stages_selected"] == [STAGE]
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, STAGE]
    entry = stage(result, STAGE)
    third, fresh_run = entry["run"]["run_id"], result["runs"]["run_2"]["run_id"]
    # The third run was served the copy the fresh run was served, and is a run of its own.
    assert entry["run"]["revision"] == stage(result, "run_2")["revision"]
    assert third not in {found["run_id"] for found in result["runs"].values()}
    assert (entry["run"]["grade"], entry["run"]["served"]["governed"]) == ("fail", True)
    version = entry["run"]["revision"]["version"]
    assert entry["revision_outcomes"] == {
        "read": "run.revision_runs: runs_listed, reports",
        "published": {
            "version": version,
            "runs": [{"run_id": fresh_run, "grade": "pass"}, {"run_id": third, "grade": "fail"}],
        },
        "report_id": entry["reports"]["recurrence"]["report_id"],
    }
    # As the server lists it: both runs under the newest revision, the first run and
    # no other under the reported one.
    newest, oldest = listing(server)
    assert version in newest["versions"] and version not in oldest["versions"]
    assert {found["run_id"]: found["grade"] for found in newest["runs_listed"]} == {
        third: "fail",
        fresh_run: "pass",
    }
    assert [found["run_id"] for found in oldest["runs_listed"]] == [
        result["runs"]["run_1"]["run_id"]
    ]
    assert result["coverage"][STAGE] == {
        "kind": "criterion",
        "exercised": True,
        "gates_qualified": False,
    }
    # The overlay holds what the flag adds and nothing the default result holds as is.
    assert set(over) == {"stages_selected", "stages", "coverage", "checks"}
    assert [found["stage"] for found in over["stages"]] == [STAGE]
    assert {check["stage"] for check in over["checks"]} == {STAGE}
    assert list(over["coverage"]) == [STAGE]
    assert [(call["op"], call["subject"]) for call in staged(server)] == CALLS


@pytest.mark.parametrize(
    "fault,failing,detail",
    [
        (misfiled(3), {LISTED_FAILED}, "not_listed"),
        (LISTS_NO_GRADE, {LISTED_FAILED, STILL_PASSED}, "not_recorded"),
        (unlisted(2), {STILL_PASSED}, "not_listed"),
    ],
    ids=["the third run listed elsewhere", "no grade listed", "the fresh run not listed"],
)
async def test_a_run_listed_elsewhere_or_ungraded_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, fault: str, failing: set[str], detail: str
) -> None:
    server.script[FIRST] = wrong(fault)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == failing
    assert {detail_of(result, name) for name in failing} == {detail}
    # A value the answer does not hold is printed as such and is filled from no other read.
    listed = entry["revision_outcomes"]["published"]["runs"]
    lacking = [found for found in listed if "not_recorded" in found.values()]
    assert len(lacking) == len(failing)


async def test_the_second_report_is_new_and_names_the_first_as_related(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    before: list[dict[str, Any]] = []
    server.script[FIRST] = lambda loom: before.append(copy.deepcopy(reports(loom)[0]))
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0
    first, second = reports(server)
    entry = stage(result, STAGE)
    assert entry["reports"] == {
        "resolved": {"report_id": first["report_id"], "state": "resolved"},
        "recurrence": {
            "report_id": second["report_id"],
            "state": "open",
            "related_to": {"report_id": first["report_id"]},
        },
    }
    assert first["report_id"] == result["ids"]["report_id"] != second["report_id"]
    # The second report is about the published revision, with the third run as its
    # evidence, in the person's words, and the link is on it alone.
    turn = kf.load_fixture()[0]["curation.json"]["recurrence_turn"]
    row = server.state["rows"][f"{TEAM}|-|{DEFINITION}"]
    third = entry["run"]["run_id"]
    assert (second["kind"], second["problem"], second["state"]) == ("incorrect", turn, "open")
    assert (second["target_version"], second["target_sha256"]) == (
        row["version"],
        row["content_sha256"],
    )
    assert (second["run_id"], second["evidence"]) == (third, [f"run:{third}"])
    assert second["related"] == [first["report_id"]] and second["reporter"] == first["reporter"]
    # The first report stands as it was: state, reporter, evidence, run and revisions.
    assert first == before[0] and first["state"] == "resolved" and first["related"] == []
    # Nothing was corrected: no correction, promotion or report update in the stage.
    written = {call["op"] for call in staged(server) if call["op"] not in READS}
    assert written == {BEGIN, COMPLETE, GRADE, SUBMIT}


async def test_the_reader_files_the_second_report(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        code, result = await run_stage(kf, tmp_path / "result.json")
        assert code == 0
        (submit,) = staged(loom, SUBMIT)
        body = submit["body"]
        # The reader, who filed the first report, and the namespace-wide row.
        assert submit["subject"] == REPORTER == reports(loom)[0]["reporter"]
        assert (body["agent"], body["target_key"], body["kind"]) == ("-", DEFINITION, "incorrect")
        assert body["related"] == [result["ids"]["report_id"]]
        # The revision is the one the reader's own read served in the stage.
        (own,) = staged(loom, MEMORY_GET)
        assert (own["subject"], own["body"]["agent"]) == (REPORTER, "-")
        published = stage(result, "publication")["revision"]
        assert (body["target_version"], body["target_sha256"]) == (
            published["version"],
            published["sha256"],
        )
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        # A first report another subject filed: the reader does not read it, and a
        # report names as related only a report its filer reads.
        loom.script[FIRST] = lambda loom: reports(loom)[0].update(reporter=CURATOR)
        code, result = await run_stage(kf, tmp_path / "unreadable.json")
        entry = stage(result, STAGE)
        assert code == 1 and entry["status"] == "failed"
        assert entry["detail"] == f"{SUBMIT} as reporter: 422 VALIDATION_FAILED"
        assert len(reports(loom)) == 1 and len(staged(loom, SUBMIT)) == 1
        assert not staged(loom, REVISION_RUNS)


async def test_a_reader_that_is_not_served_the_published_revision_files_no_report(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def behind(loom: ScriptedLoom) -> None:
        # Every read of the row by the reader reaches a replica that holds the revision
        # the correction replaced.
        old = copy.deepcopy(loom.state)
        row = old["rows"][f"{TEAM}|-|{DEFINITION}"]
        row.update(content_sha256="0" * 64, version=row["version"] - 1)
        loom.lagging[(REPORTER, MEMORY_GET)] = [old, kf.VISIBILITY_READS + 1]

    server.script[FIRST] = behind
    path = tmp_path / "result.json"
    code, result = await run_stage(kf, path)
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert entry["detail"] == "not_visible_in_time: the published revision as the reporter reads it"
    # The read was repeated for the whole wait, and no report names the replaced text.
    assert len(staged(server, MEMORY_GET)) == kf.VISIBILITY_READS
    assert not staged(server, SUBMIT) and len(reports(server)) == 1
    assert "reports" not in entry and not staged(server, REVISION_RUNS)
    assert await clean(kf, server, path) == 0 and not server.state["reports"]


@pytest.mark.parametrize(
    "fault,state",
    [
        (REOPENS_THE_RELATED, "open"),
        (ADDS_EVIDENCE_TO_THE_RELATED, "resolved"),
        (RESOLVES_THE_RELATED_AGAIN, "resolved"),
    ],
    ids=["reopened", "its evidence changed", "its resolving revision changed"],
)
async def test_a_first_report_that_is_reopened_or_changed_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, fault: str, state: str
) -> None:
    server.script[FIRST] = wrong(fault)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"first_report_unchanged"}
    assert entry["reports"]["resolved"]["state"] == state
    # The stage updates neither report, whatever it read.
    assert not staged(server, "knowledge.reports.update") and len(staged(server, SUBMIT)) == 1


async def test_a_second_report_that_answers_the_first_reports_id_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[FIRST] = wrong(ANSWERS_THE_RELATED_ID)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"second_report_is_a_new_report"}
    assert entry["detail"] == f"{SUBMIT} as reporter filed no new report"
    assert len(reports(server)) == 1 and len(staged(server, SUBMIT)) == 1
    assert "reports" not in entry and not staged(server, REVISION_RUNS)


async def test_a_second_report_listed_under_the_reported_revision_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[FIRST] = wrong(REPORTS_UNDER_OLDEST)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {NAMES_THE_SECOND}
    assert detail_of(result, NAMES_THE_SECOND) == "not_named"
    assert entry["revision_outcomes"]["report_id"] == "not_recorded"
    # The read was repeated for the whole wait, and the runs are listed as they are.
    assert len(staged(server, REVISION_RUNS)) == kf.VISIBILITY_READS
    grades = [found["grade"] for found in entry["revision_outcomes"]["published"]["runs"]]
    assert grades == ["pass", "fail"]


async def test_reports_the_listing_does_not_serve_are_read_from_the_second_report(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[FIRST] = wrong(SERVES_NO_REPORTS)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 0 and not failed(result)
    assert entry["revision_outcomes"]["read"] == (
        "run.revision_runs: runs_listed; knowledge.reports.get: target_version_text"
    )
    assert entry["revision_outcomes"]["report_id"] == entry["reports"]["recurrence"]["report_id"]
    # The version the second report names is one the published revision holds.
    assert str(reports(server)[1]["target_version"]) in listing(server)[0]["versions"]


async def test_a_listing_that_ignored_an_input_ends_unavailable_at_recurrence(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # An answer that ignored the key is not an answer about the definition.
    ignoring = answered(found=False, revisions=[], ignored_args=["key"])
    server.script[(STAGE, REVISION_RUNS, 1)] = ignoring
    path = tmp_path / "result.json"
    code, result = await run_stage(kf, path)
    entry = stage(result, STAGE)
    assert (code, result["status"], entry["status"]) == (4, "unavailable", "unavailable")
    assert entry["detail"] == "run.revision_runs ignored key"
    # The read is not repeated, and no check reads the answer.
    assert len(staged(server, REVISION_RUNS)) == 1 and "revision_outcomes" not in entry
    assert not {LISTED_FAILED, STILL_PASSED, NAMES_THE_SECOND} & set(checks(result))
    assert await clean(kf, server, path) == 0 and not server.state["reports"]


@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_a_lost_submit_is_settled_by_the_reviewers_list_and_never_resent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, how: str
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[(STAGE, SUBMIT, 1)] = ends[how]
    code, result = await run_stage(kf, path)
    entry = stage(result, STAGE)
    lists = staged(server, REPORT_LIST)
    # The submit is sent once, and the reviewer lists the reader's reports on the definition.
    assert len(staged(server, SUBMIT)) == 1 and lists
    for sent in lists:
        assert sent["subject"] == REVIEWER
        assert (sent["body"]["reporter"], sent["body"]["target_key"]) == (REPORTER, DEFINITION)
    if how == "a 503":
        # The server filed nothing: the list never shows a second report.
        assert code == 1 and entry["status"] == "failed"
        assert (
            entry["detail"] == f"{SUBMIT} as reporter got no usable answer: 503 BACKEND_UNAVAILABLE"
        )
        assert len(lists) == kf.VISIBILITY_READS and len(reports(server)) == 1
    else:
        # The server filed the report: the list shows it, and its id is taken.
        assert code == 0 and not failed(result) and len(lists) == 1
        second = reports(server)[1]
        assert entry["reports"]["recurrence"]["report_id"] == second["report_id"]
    assert await clean(kf, server, path) == 0 and not server.state["reports"]


def test_the_turn_holds_no_figure_no_column_and_no_fix(kf: ModuleType) -> None:
    fixture, _ = kf.load_fixture()
    turn = fixture["curation.json"]["recurrence_turn"]
    assert isinstance(turn, str) and turn.count(".") == 1 and turn.endswith(".")
    # No number at all, so no figure of the numbers source or of a report.
    assert not re.search(r"\d", turn)
    weeks = [fixture[name] for name in kf.FIXTURE_FILES if name.startswith("numbers/")]
    columns = {column for week in weeks for column in week}
    columns |= {fixture[name]["source_column"] for name in ("definition.json",)}
    columns |= {
        fixture["curation.json"][name]["source_column"] for name in ("candidate", "amended")
    }
    assert {"accounts", "active_accounts", "active_users"} <= columns
    words = set(re.findall(r"[a-z_]+", turn.lower()))
    assert not columns & words and "column" not in words
    # It says that the result looks wrong, and proposes nothing.
    assert "wrong" in words and "correction" in words
    assert not {"should", "instead", "replace", "use", "count"} & words
    # It is another text than the first report's problem, so it files another report.
    problem = fixture["curation.json"][kf.PROBLEM_TURN]
    assert " ".join(turn.split()) != " ".join(problem.split())


async def test_a_run_without_the_stage_grades_no_run_of_the_published_revision_fail(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded: list[str] = []
    sibling = kf.sibling

    def recorded(file_name: str) -> ModuleType:
        loaded.append(file_name)
        return sibling(file_name)

    monkeypatch.setattr(kf, "sibling", recorded)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["stages_selected"] == [] and loaded == []
    assert result["coverage"][STAGE] == {
        "kind": "criterion",
        "exercised": False,
        "gates_qualified": False,
        "needs": "--stage recurrence",
    }
    assert STAGE not in [entry["stage"] for entry in result["stages"]] and not staged(server)
    # Two runs and one report: the failed run is the first, under the reported revision.
    assert len(server.ops(BEGIN)) == 2 and len(reports(server)) == 1
    assert [call["body"]["grade"] for call in server.ops(GRADE)] == ["fail", "pass"]
    newest, oldest = listing(server)
    assert [found["grade"] for found in newest["runs_listed"]] == ["pass"]
    assert [found["grade"] for found in oldest["runs_listed"]] == ["fail"]
    # A run of another case reads the entry as a flag of the default loop.
    assert kf.coverage("two-source", [])[STAGE]["needs"] == "--case correction"


async def test_the_default_entries_and_the_top_level_read_the_same_with_the_stage(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = []
    for number, flags in enumerate([(), SELECTED]):
        with monkeypatch.context() as patch:
            scripted_server(patch)
            code, result = await run(kf, tmp_path / f"result-{number}.json", flags=flags)
            assert code == 0
            results.append(comparable(result))
    plain, selected = results

    def of_the_loop(result: dict[str, Any]) -> dict[str, Any]:
        kept = {name: value for name, value in result.items() if name != "stages_selected"}
        kept["stages"] = [entry for entry in result["stages"] if entry["stage"] in kf.STAGES]
        kept["checks"] = [check for check in result["checks"] if check["stage"] in kf.STAGES]
        kept["coverage"] = {k: v for k, v in result["coverage"].items() if k != STAGE}
        return kept

    assert of_the_loop(selected) == of_the_loop(plain)
    # The stage's output stays in its own entry: the top level holds no third run, no
    # link and no id of it.
    for name in ("runs", "links", "ids", "reach", "observations"):
        assert selected[name] == plain[name], name
    assert list(selected["runs"]) == ["run_1", "run_2"]
    assert len(selected["stages"]) == len(plain["stages"]) + 1
    assert len(selected["checks"]) == len(plain["checks"]) + 12


# ---- the flag -----------------------------------------------------------------------------


async def test_the_stage_is_the_first_opt_in_stage_and_is_refused_with_another_case(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = kf.CASES[kf.DEFAULT_CASE].opt_in
    name, line, file_name = registry[0]
    assert (name, file_name) == (STAGE, MODULE)
    assert line == "grade a run of the published revision fail and file a related report"
    assert kf.opt_in_of(kf.DEFAULT_CASE, ["stewardship", STAGE]) == [STAGE, "stewardship"]
    assert kf.stages_of(kf.DEFAULT_CASE, kf.MCP, [STAGE])[-2:] == (kf.MCP_STAGE, STAGE)
    path = tmp_path / "result.json"
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    for case in ("two-source", "dispute"):
        with pytest.raises(SystemExit) as stopped:
            await kf.main(["run", *arguments(path), *names, "--case", case, *SELECTED])
        said = capsys.readouterr().err.splitlines()[-1]
        assert stopped.value.code == 2 and not server.calls and not path.exists()
        assert "argument --stage: " in said and STAGE not in said.partition("valid:")[2]


# ---- every check has a fault -----------------------------------------------------------


def unpublish(loom: ScriptedLoom) -> None:
    loom.state["shared"].clear()


def another_text(loom: ScriptedLoom) -> None:
    held = next(iter(loom.state["shared"].values()))
    held["value"] = {**held["value"], "body": "Another text."}


FAULTS: list[tuple[str, tuple[str, str, int], Any, set[str]]] = [
    ("no governed hit", FIRST, unpublish, {"run_3_first_result_governed"}),
    (
        "a term leg that times out",
        FIRST,
        wrong("the term leg times out"),
        {"run_3_term_leg_complete"},
    ),
    (
        "another text than the approved one",
        FIRST,
        another_text,
        {"run_3_served_text_equals_approved"},
    ),
    (
        "a grade that is not recorded",
        (STAGE, GRADE, 1),
        answered(graded=0, skipped_active=1),
        {"run_3_graded_fail_once"},
    ),
    (
        "a search that leaves no receipt",
        FIRST,
        wrong("a search writes no receipt"),
        {"run_3_revision_recorded", "run_3_served_the_published_copy"},
    ),
    (
        "a receipt that names the source row",
        FIRST,
        wrong("a governed hit's receipt names the source row"),
        {"run_3_served_the_published_copy"},
    ),
    (
        "a submit that answers the first report's id",
        FIRST,
        wrong(ANSWERS_THE_RELATED_ID),
        {"second_report_is_a_new_report"},
    ),
    (
        "a second report without the link",
        FIRST,
        wrong(DROPS_THE_LINK),
        {"second_report_names_the_first_as_related"},
    ),
    ("a first report reopened", FIRST, wrong(REOPENS_THE_RELATED), {"first_report_unchanged"}),
    ("the third run under the reported revision", FIRST, wrong(misfiled(3)), {LISTED_FAILED}),
    ("the fresh run no longer listed", FIRST, wrong(unlisted(2)), {STILL_PASSED}),
    (
        "the second report under the reported revision",
        FIRST,
        wrong(REPORTS_UNDER_OLDEST),
        {NAMES_THE_SECOND},
    ),
]


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_recurrence_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Any,
    failing: set[str],
) -> None:
    path = tmp_path / "result.json"
    server.script[after] = change
    code, result = await run_stage(kf, path)
    assert failing <= failed(result), fault
    assert code == 1 and stage(result, STAGE)["status"] == "failed"
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    # A write is sent once whatever the server got wrong.
    for op in (BEGIN, COMPLETE, GRADE, SUBMIT):
        assert len(staged(server, op)) <= 1, op
    assert await clean(kf, server, path) == 0 and not server.state["reports"]


def test_every_check_of_the_recurrence_expected_result_has_a_fault(kf: ModuleType) -> None:
    over = overlay(kf)
    checked = {check["name"] for check in over["checks"]}
    assert set().union(*(failing for *_, failing in FAULTS)) == checked
    assert all(check["passed"] for check in over["checks"])
    assert len(checked) == len(over["checks"]) == 12


# ---- what every module of the example keeps --------------------------------------------


async def test_every_op_recurrence_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    # A passing run, and one whose submit is settled by the list, the stage's one
    # other op.
    for number, lose in enumerate((False, True)):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            if lose:
                loom.script[(STAGE, SUBMIT, 1)] = lost
            code, _ = await run_stage(kf, tmp_path / f"result-{number}.json")
            assert code == 0
            sent += staged(loom)
            identity = set(loom.ops("namespace.list_mine")[0]["body"])
            assert loom.ops("ops.capabilities")
    assert {call["op"] for call in sent} == set(module.NEEDS)
    assert set(module.NEEDS) == {op for op, _ in CALLS} | {REPORT_LIST}
    # What the SDK puts under the fields of a call.
    assert IDENTITY <= identity
    for op, fields in module.NEEDS.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        # Every field a call sends beside the identity is one preflight asked for.
        for call in sent:
            if call["op"] == op:
                assert set(call["body"]) - identity <= set(fields), op
    # The probe asked for the stage's operations beside the loop's, with every field
    # either of them sends.
    asked = kf.merged(kf.NEEDS, module.NEEDS)
    assert asked.keys() == {*kf.NEEDS, *module.NEEDS}
    for op in (MEMORY_GET, SEARCH, BEGIN, RUN_GET, GRADE, RELIANCE, REPORT_GET, REVISION_RUNS):
        assert set(module.NEEDS[op]) <= set(kf.NEEDS[op]) and asked[op] == kf.NEEDS[op]
    # `related` on the submit and the list's two filters are the stage's alone: the
    # loop lists the reports of a namespace whole.
    assert set(asked[SUBMIT]) - set(kf.NEEDS[SUBMIT]) == {"related"}
    assert set(asked[REPORT_LIST]) - set(kf.NEEDS[REPORT_LIST]) == {"reporter", "target_key"}
    assert asked[REPORT_LIST] == [*kf.NEEDS[REPORT_LIST], *module.NEEDS[REPORT_LIST]]


async def test_every_call_of_recurrence_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    code, result = await run_stage(kf, path)
    third = stage(result, STAGE)["run"]["run_id"]
    assert code == 0
    session = f"kf-{result['run']['id']}-run-3"
    for call in staged(server):
        body, op = call["body"], call["op"]
        # Every call is in the team namespace of the run's org, with no user, and only
        # the run's own two calls carry its session.
        assert (body["org"], body["namespace"], body["user_id"]) == (ORG, TEAM, "-"), op
        assert body["session_id"] == (session if op in (BEGIN, COMPLETE) else "-"), op
        assert call["subject"] in (REVIEWER, REPORTER), op
        named = [body[name] for name in ("target_key", "memory_key", "key") if name in body]
        assert all(name == DEFINITION for name in named), op
        # The run labels its one search and nothing else.
        assert call["run"] == (third if op == SEARCH else ""), op
    # The reports are read by their filer's administrator, and filed by the reader.
    assert {call["subject"] for call in staged(server, REPORT_GET)} == {REVIEWER}
    assert await clean(kf, server, path) == 0
    # The cleanup erased the run and both reports with the team namespace.
    assert not server.state["reports"] and not server.state["runs"] and not server.state["rows"]


async def test_recurrence_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    await run_stage(kf, tmp_path / "result.json")
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(module.NEEDS))
    # One search in the stage: the loop's own, in this namespace, with no reranker.
    searches = [call["body"] for call in staged(server, SEARCH)]
    assert len(searches) == 1 and not [c for c in staged(server) if c["op"] == "search.query"]
    for body in searches:
        assert (body["rerank"], body["retrieval_budget"]) == ("none", "fast")
        assert (body["namespace_scope"], body["search_mode"]) == ("this", "rrf")
        assert not {"explain", "live"} & set(body)


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_recurrence_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str, name: str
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
async def test_an_op_of_recurrence_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: tuple[str, str, int]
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
    assert not server.state["rows"] and not server.state["reports"]


async def test_the_default_run_passes_when_only_a_field_of_recurrence_is_missing(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The loop calls every op of the stage, so the stage's alone are request fields:
    # the link on the submit and the two filters of the list. A default run asks for
    # none of them.
    assert not set(module.NEEDS) - set(kf.NEEDS)
    only = {
        (op, name)
        for op, names in module.NEEDS.items()
        for name in names
        if name not in kf.NEEDS[op]
    }
    assert only == {(SUBMIT, "related"), (REPORT_LIST, "reporter"), (REPORT_LIST, "target_key")}
    server.lacks_fields |= only
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_recurrence_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def closed_run_lags(loom: ScriptedLoom) -> None:
        # The reviewer's first read of the run reaches a replica where it is active.
        loom.lag(REVIEWER, RUN_GET, 1)
        # The receipt of the run's search is written after the first read of them.
        loom.receipts_late = 1

    def report_lags(loom: ScriptedLoom) -> None:
        # The first listing reaches a replica without the second report and without the
        # third run's receipt, and the one after it lacks the run's grade.
        loom.lag(REVIEWER, REVISION_RUNS, 1)
        loom.listing_receipts_late, loom.listing_grades_late = 1, 1

    server.script[(STAGE, COMPLETE, 1)] = closed_run_lags
    server.script[(STAGE, SUBMIT, 1)] = report_lags
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(reads == 0 for _, reads in server.lagging.values())
    assert (server.receipts_late, server.listing_receipts_late, server.listing_grades_late) == (
        0,
        0,
        0,
    )
    # One more read for each lag that hid a write, and each write once.
    assert len(staged(server, RUN_GET)) == 2 and len(staged(server, RELIANCE)) == 2
    assert len(staged(server, REVISION_RUNS)) == 3
    for op in (BEGIN, COMPLETE, GRADE, SUBMIT):
        assert len(staged(server, op)) == 1, op
    assert all(check["passed"] for check in result["checks"])


@pytest.mark.parametrize("at", WRITES, ids=["the begin", "the complete", "the grade"])
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_recurrence_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: tuple[str, str, int], how: str
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[at] = ends[how]
    code, result = await run_stage(kf, path)
    entry, (_, op, number) = stage(result, STAGE), at
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert entry["detail"].startswith(f"{op} as ")
    # The write was the last call of its op, and no later write followed it.
    assert len(staged(server, op)) == number
    later = [BEGIN, COMPLETE, GRADE, SUBMIT]
    assert not [found for found in later[later.index(op) + 1 :] if staged(server, found)]
    assert await clean(kf, server, path) == 0 and not server.state["runs"]


async def test_a_failure_at_each_call_of_recurrence_leaves_a_result_cleanup_can_finish(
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
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_stage(kf, path)
            assert code == 1 and result["status"] == "failed", failing
            assert stage(result, STAGE)["status"] == "failed", failing
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert not loom.state["rows"] and not loom.state["reports"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_recurrence(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err
