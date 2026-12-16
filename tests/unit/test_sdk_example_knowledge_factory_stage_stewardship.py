"""Unit tests of `run --stage stewardship` of the knowledge factory example: the flag
and its refusals, and the stage, which assigns a steward to the corrected definition
and records a dated review of the text that was read, on a scripted server. No
ClickHouse and no server."""

from __future__ import annotations

import json
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid
from tests.knowledge_factory_scripted import (
    CURATOR,
    MODEL_WRITTEN,
    ORG,
    OWN,
    READS,
    REPORTER,
    REVIEWER,
    TEAM,
    ScriptedLoom,
    arguments,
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
    run,
    scripted_server,
    stage,
    tokens,
)

MODULE = "knowledge_factory_stage_stewardship.py"
STAGE = "stewardship"
SELECTED = ("--stage", STAGE)
# The stage in a run that also repeats the fresh run over MCP.
OVER_MCP = ("--transport", "mcp", *SELECTED)
ASSIGN, LIST, REVIEW, GET = (f"stewardship.{name}" for name in ("assign", "list", "review", "get"))
MEMORY_GET, SEARCH = "memory.get", "memory.search"
# The calls of one passing stage, in order, with the role that sends each.
CALLS = [
    (MEMORY_GET, REVIEWER),
    (MEMORY_GET, REPORTER),
    (ASSIGN, CURATOR),
    (GET, REVIEWER),
    (ASSIGN, REVIEWER),
    (LIST, REVIEWER),
    (REVIEW, REVIEWER),
    (GET, REVIEWER),
    (SEARCH, REPORTER),
    (MEMORY_GET, REPORTER),
]
# Each write of the stage, as the script names it: the curator's assign, the
# reviewer's, and the review.
WRITES = [(STAGE, ASSIGN, 1), (STAGE, ASSIGN, 2), (STAGE, REVIEW, 1)]
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id"}
DEFINITION = "definition/active-account"
TARGET = {"target_kind": "memory", "target_key": DEFINITION, "agent": "-"}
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


def overlay(kf: ModuleType) -> dict[str, Any]:
    """What the flag adds to the default loop's expected result."""
    name = OVERLAYS[kf.DEFAULT_CASE][" ".join(SELECTED)]
    assert (name,) == load_example(MODULE).FIXTURE_FILES
    return dict(json.loads((kf.FIXTURE / name).read_text())["result"])


# ---- the passing run -------------------------------------------------------------------


async def test_the_stewardship_stage_passes_and_its_entry_reads_exercised(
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
    assert "  stewardship: never_reviewed -> current, next review in 90 days" in said
    assert said[-1] == "16 of 28 coverage entries exercised; qualified: true"
    assert result["stages_selected"] == [STAGE]
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, STAGE]
    entry = stage(result, STAGE)
    assert entry["assignment"] == {
        "target_kind": "memory",
        "target_key": DEFINITION,
        "steward": REVIEWER,
        "review_every_days": 90,
    }
    assert (entry["state_before"], entry["state_after"]) == ("never_reviewed", "current")
    assert entry["next_review_in_days"] == 90
    assert result["coverage"][STAGE] == {
        "kind": "extension",
        "exercised": True,
        "gates_qualified": False,
    }
    # The overlay holds what the flag adds and nothing the default result holds as is.
    assert set(over) == {"stages_selected", "stages", "coverage", "checks"}
    assert [found["stage"] for found in over["stages"]] == [STAGE]
    assert {check["stage"] for check in over["checks"]} == {STAGE}
    assert list(over["coverage"]) == [STAGE]
    assert [(call["op"], call["subject"]) for call in staged(server)] == CALLS


async def test_a_default_run_reads_the_entry_not_exercised_and_names_the_flag(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded: list[str] = []
    sibling = kf.sibling

    def recorded(file_name: str) -> ModuleType:
        loaded.append(file_name)
        return sibling(file_name)

    monkeypatch.setattr(kf, "sibling", recorded)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["stages_selected"] == []
    assert result["coverage"][STAGE] == {
        "kind": "extension",
        "exercised": False,
        "gates_qualified": False,
        "needs": "--stage stewardship",
    }
    # No stage of it, no call of its ops, and its module is not loaded.
    assert STAGE not in [entry["stage"] for entry in result["stages"]]
    assert not [call["op"] for call in server.calls if call["op"].startswith("stewardship.")]
    assert not staged(server) and loaded == [] and not server.state["stewardship"]
    # A run of another case reads it as a flag of the default loop.
    assert kf.coverage("two-source", [])[STAGE]["needs"] == "--case correction"


async def test_the_stage_runs_after_the_mcp_stage_in_a_run_over_mcp(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run(kf, tmp_path / "result.json", flags=OVER_MCP)
    assert code == 0 and result["status"] == "passed"
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, kf.MCP_STAGE, STAGE]
    # The result is the default loop's under what each of the two flags adds.
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())["result"]
    name = OVERLAYS[kf.DEFAULT_CASE]["--transport mcp"]
    over_mcp = json.loads((kf.FIXTURE / name).read_text())["result"]
    assert comparable(result) == overlaid(overlaid(expected, over_mcp), overlay(kf))


async def test_a_run_over_mcp_with_the_stage_asks_for_the_ops_of_both_modules(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # One op that only the MCP stage calls and one that only this stage calls.
    only_mcp, only_stage = "search.query", REVIEW
    over = load_example(kf.MCP_MODULE).NEEDS
    assert only_mcp in over and only_mcp not in {*kf.NEEDS, *module.NEEDS}
    assert only_stage in module.NEEDS and only_stage not in {*kf.NEEDS, *over}
    server.lacks_ops |= {only_mcp, only_stage}
    code, result = await run(kf, tmp_path / "result.json", flags=OVER_MCP)
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("op", only_mcp), ("op", only_stage)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert not server.posts and not staged(server)
    for name in (kf.MCP_STAGE, STAGE):
        assert stage(result, name)["status"] == "not_run"


# ---- what the stage sends ---------------------------------------------------------------


async def test_the_review_sends_the_hash_the_steward_read_and_the_namespace_wide_agent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0
    # The hash is the one the reviewer's own read served, which is the published one.
    row = server.state["rows"][f"{TEAM}|-|{DEFINITION}"]
    published = stage(result, "publication")["revision"]
    (review,) = staged(server, REVIEW)
    assert review["subject"] == REVIEWER
    assert review["body"]["if_match_sha256"] == row["content_sha256"] == published["sha256"]
    assert review["body"]["result"] == "confirmed"
    assert stage(result, STAGE)["reviewed"]["sha256"] == review["body"]["if_match_sha256"]
    # Every call that names the target names the namespace-wide row: a client would
    # otherwise put the caller's agent on the call.
    named = [call for call in staged(server) if call["op"] in (ASSIGN, REVIEW, GET)]
    assert len(named) == 5
    for call in named:
        assert {name: call["body"][name] for name in TARGET} == TARGET, call["op"]
    for call in staged(server, MEMORY_GET):
        assert (call["body"]["agent"], call["body"]["memory_key"]) == ("-", DEFINITION)
    # Both assigns name the reviewer and 90 days; the list asks for the caller's own.
    for call in staged(server, ASSIGN):
        assert (call["body"]["steward"], call["body"]["review_every_days"]) == (REVIEWER, 90)
    (listing,) = staged(server, LIST)
    assert listing["body"]["mine"] is True and listing["subject"] == REVIEWER
    # A confirmed review attests the row at a new version with the same text.
    assert row["version"] > int(published["version"])
    assert row["value"] == kf.load_fixture()[0]["curation.json"]["amended"]
    # The row's history lists the attested version as its newest.
    newest = server.state["history"][f"{TEAM}|-|{DEFINITION}"][-1]
    assert (newest["version"], newest["content_sha256"]) == (row["version"], row["content_sha256"])


# ---- failures ---------------------------------------------------------------------------


async def test_a_new_assignment_that_does_not_read_never_reviewed_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.wrong.add("a new assignment reads current")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == {"new_assignment_reads_never_reviewed"}
    assert entry["detail"] == "the definition does not wait for its first review"
    assert entry["state_before"] == "current" and "state_after" not in entry
    # The list was read for the whole wait, and no review was sent.
    assert len(staged(server, LIST)) == kf.VISIBILITY_READS and not staged(server, REVIEW)


async def test_a_review_recorded_for_other_text_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The scripted server records the review against the hash of the reported text.
    reported = kf.load_fixture()[0]["definition.json"]
    server.review_binds = sha256(json.dumps(reported, sort_keys=True).encode()).hexdigest()
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert server.review_binds == stage(result, "setup")["revision"]["sha256"]
    assert failed(result) == {
        "item_reads_current_after_the_review",
        "review_is_of_the_current_content",
        "next_review_is_90_days_after_the_review",
    }
    assert entry["state_after"] == "out_of_date"
    assert entry["reviewed"]["of_current_content"] is False
    assert entry["next_review_in_days"] == "not_recorded"
    assert len(staged(server, REVIEW)) == 1


async def test_a_next_review_that_is_not_90_days_after_the_review_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, module: ModuleType
) -> None:
    server.wrong.add("the next review is 60 days after the review")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"next_review_is_90_days_after_the_review"}
    assert entry["next_review_in_days"] == 60 and entry["state_after"] == "current"
    late = next(c for c in result["checks"] if c["name"] in failed(result))
    assert late["detail"] == "60.00 days"
    # The check reads the two dates of one answer, at the bounds it names.
    day = "2000-01-01T00:00:00+00:00"
    assert module.days_between(day, "2000-03-31T00:00:00Z") == 90
    assert module.days_between(day, None) is None and module.days_between("", day) is None
    assert module.NEXT_REVIEW_DAYS == (89, 91) and module.INTERVAL_DAYS == 90


async def test_a_definition_no_longer_governed_after_the_review_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[(STAGE, REVIEW, 1)] = wrong("a reviewed definition lapses")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"definition_still_governed_after_the_review"}
    assert entry["detail"] == "failed checks: definition_still_governed_after_the_review"
    assert len(staged(server, SEARCH)) == kf.VISIBILITY_READS


async def test_an_assign_by_the_curator_that_is_accepted_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The role gate of the op is off: the server admits a writer's assign.
    server.wrong.add(ASSIGN)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"curator_stewardship_assign_refused"}
    assert entry["detail"] == "stewardship.assign as curator was admitted"
    # The reviewer sends no second assign for the steward the curator's call wrote.
    assert [call["subject"] for call in staged(server, ASSIGN)] == [CURATOR]
    assert not staged(server, REVIEW) and "assignment" not in entry


# ---- the flag -----------------------------------------------------------------------------


NO_STAGE = "argument --stage: the case dispute has no opt-in stage"
REFUSED = [
    (
        "",
        "",
        "argument --stage: not a stage of the case correction; valid: recurrence,"
        " use-guidance, stewardship, skill, required-suite, review-policy",
    ),
    ("dispute", "", NO_STAGE),
    # A stage of another case is no stage of this one.
    ("dispute", STAGE, NO_STAGE),
    (
        "two-source",
        STAGE,
        "argument --stage: not a stage of the case two-source; valid: revoked-access",
    ),
]


@pytest.mark.parametrize(
    "case,word,message",
    REFUSED,
    ids=[
        "the default case",
        "a case without one",
        "a stage of another case",
        "a stage of another case than the one named",
    ],
)
async def test_a_stage_the_case_does_not_have_is_refused_with_the_valid_names(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
    word: str,
    message: str,
) -> None:
    path = tmp_path / "result.json"
    typed = word or tokens()["curator"]
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    chosen = [*(["--case", case] if case else []), "--stage", typed]
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", *arguments(path), *names, *chosen])
    printed = capsys.readouterr()
    assert stopped.value.code == 2 and not server.calls and not path.exists()
    assert printed.err.splitlines()[-1].endswith(message)
    # The word typed may be a token: no stream holds it.
    assert word or typed not in printed.err + printed.out
    # A stage the case has, beside the one it lacks, does not change the refusal.
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", *arguments(path), *names, "--stage", STAGE, *chosen])
    assert stopped.value.code == 2 and not server.calls and not path.exists()
    assert capsys.readouterr().err.splitlines()[-1].endswith(message)


async def test_help_lists_the_opt_in_stages_of_each_case(
    kf: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def loaded(file_name: str) -> ModuleType:
        raise AssertionError(f"the help loaded {file_name}")

    monkeypatch.setattr(kf, "sibling", loaded)
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", "--help"])
    printed = capsys.readouterr().out
    assert stopped.value.code == 0 and "--stage NAME" in printed.partition("cases:")[0]
    listed = printed.partition("cases:")[2]
    for name, case in kf.CASES.items():
        head = f"  {name}: {case.line}\n    stages: {', '.join(case.stages)}\n"
        lines = "".join(f"    {flag} NAME: {text}\n" for flag, text in case.flags)
        lines += "".join(f"    --stage {stage}: {text}\n" for stage, text, _ in case.opt_in)
        assert head + lines in listed, name
    assert (
        listed.count("--stage ") == sum(len(case.opt_in) for case in kf.CASES.values())
        and (
            "    --stage stewardship: assign a steward to the corrected definition and record"
            " a dated review of its text\n"
        )
        in listed
    )
    # The registry names the stage's module, which the help did not load.
    files = {name: file_name for name, _, file_name in kf.CASES[kf.DEFAULT_CASE].opt_in}
    assert files[STAGE] == MODULE and not kf.CASES["dispute"].opt_in
    assert [stage for stage, _, _ in kf.CASES["two-source"].opt_in] == ["revoked-access"]
    with pytest.raises(SystemExit):
        await kf.main(["cleanup", "--help"])
    assert "--stage" not in capsys.readouterr().out


# ---- every check has a fault -----------------------------------------------------------


def another_hash(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after a read of the definition: the row with the hash of another text."""
    return answered(found=True, content_sha256="0" * 64)


def not_the_published_text(loom: ScriptedLoom) -> None:
    """Every read of the definition by its key in the stage serves another hash."""
    for number in range(1, 2 * 40):
        loom.script[(STAGE, MEMORY_GET, number)] = another_hash


def another_steward(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after the reviewer's assign: the server wrote it and answers another."""
    item = {**TARGET, "steward": "another", "review_every_days": 90}
    return answered(changed=True, item=item)


FAULTS: list[tuple[str, tuple[str, str, int], Any, set[str]]] = [
    (
        "another text than the published one",
        ("evidence", "run.get", 1),
        not_the_published_text,
        {"text_to_review_is_the_published_text"},
    ),
    (
        "an assign a writer is admitted to",
        ("evidence", "run.get", 1),
        wrong(ASSIGN),
        {"curator_stewardship_assign_refused"},
    ),
    (
        "a steward before the assign",
        (STAGE, GET, 1),
        answered(found=True, item={**TARGET, "steward": "another"}, reviews=[]),
        {"definition_has_no_steward_before_the_assign"},
    ),
    (
        "an assign that answers another steward",
        (STAGE, ASSIGN, 2),
        another_steward,
        {"reviewer_assigned_as_steward"},
    ),
    (
        "an assign that changed nothing",
        (STAGE, ASSIGN, 2),
        lambda loom: answered(changed=False, item={**TARGET, "steward": REVIEWER}),
        {"reviewer_assigned_as_steward"},
    ),
    (
        "a new assignment that reads current",
        ("evidence", "run.get", 1),
        wrong("a new assignment reads current"),
        {"new_assignment_reads_never_reviewed"},
    ),
    (
        "a text that changed before the review",
        (STAGE, REVIEW, 1),
        coded(409, "PRECONDITION_FAILED"),
        {"review_recorded_for_the_published_text"},
    ),
    (
        "a review recorded for other text",
        ("evidence", "run.get", 1),
        lambda loom: setattr(loom, "review_binds", "0" * 64),
        {
            "item_reads_current_after_the_review",
            "review_is_of_the_current_content",
            "next_review_is_90_days_after_the_review",
        },
    ),
    (
        "a next review 60 days after the review",
        ("evidence", "run.get", 1),
        wrong("the next review is 60 days after the review"),
        {"next_review_is_90_days_after_the_review"},
    ),
    (
        "a definition that lapses",
        (STAGE, REVIEW, 1),
        wrong("a reviewed definition lapses"),
        {"definition_still_governed_after_the_review"},
    ),
    (
        "a hash the review changed",
        (STAGE, MEMORY_GET, 3),
        another_hash,
        {"definition_hash_unchanged_by_the_review"},
    ),
]


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_stewardship_check_fails_when_the_server_gets_its_property_wrong(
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
    assert failed(result) == failing, fault
    assert code == 1 and stage(result, STAGE)["status"] == "failed"
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    # A write is sent once whatever the server got wrong.
    assert len(staged(server, ASSIGN)) <= 2 and len(staged(server, REVIEW)) <= 1
    assert await clean(kf, server, path) == 0 and not server.state["stewardship"]


def test_every_check_of_the_stewardship_expected_result_has_a_fault(kf: ModuleType) -> None:
    over = overlay(kf)
    checked = {check["name"] for check in over["checks"]}
    assert set().union(*(failing for *_, failing in FAULTS)) == checked
    assert all(check["passed"] for check in over["checks"])
    assert len(checked) == len(over["checks"]) == 11


# ---- what every module of the example keeps --------------------------------------------


async def test_every_op_stewardship_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, tmp_path: Path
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
    # The stage names the agent itself where the op takes one as a part of the target.
    for op in (ASSIGN, REVIEW, GET):
        assert "agent" in module.NEEDS[op]
    # The probe asked for the stage's operations beside the loop's, with the loop's own
    # fields of the two reads they share.
    asked = kf.merged(kf.NEEDS, module.NEEDS)
    assert asked.keys() == {*kf.NEEDS, *module.NEEDS}
    for op in (MEMORY_GET, SEARCH):
        assert set(module.NEEDS[op]) <= set(kf.NEEDS[op]) and asked[op] == kf.NEEDS[op]
    assert server.ops("ops.capabilities")


async def test_every_call_of_stewardship_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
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
        if "target_key" in body or "memory_key" in body:
            assert body.get("target_key", body.get("memory_key")) == DEFINITION, op
    # The cleanup erased the assignment and the review with the team namespace.
    assert not server.state["stewardship"] and not server.state["rows"]


async def test_stewardship_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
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
async def test_an_op_or_field_of_stewardship_missing_in_preflight_ends_unavailable_before_any_write(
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
async def test_an_op_of_stewardship_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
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
    assert not server.state["rows"] and not server.state["stewardship"]


async def test_the_default_run_passes_when_only_an_op_of_stewardship_is_missing(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    only = set(module.NEEDS) - set(kf.NEEDS)
    assert only == {ASSIGN, LIST, REVIEW, GET}
    server.lacks_ops |= only
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_stewardship_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def list_lags(loom: ScriptedLoom) -> None:
        # The steward's first list reaches a replica without the assignment.
        loom.lag(REVIEWER, LIST, 1)

    def reads_lag(loom: ScriptedLoom) -> None:
        # The first read of each kind after the review reaches a replica without it.
        loom.lag(REVIEWER, GET, 1)
        loom.lag(REPORTER, SEARCH, 1)
        loom.lag(REPORTER, MEMORY_GET, 1)

    server.script[(STAGE, ASSIGN, 2)] = list_lags
    server.script[(STAGE, REVIEW, 1)] = reads_lag
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(reads == 0 for _, reads in server.lagging.values())
    # One more read for each lag that hid a write, and each write once.
    assert len(staged(server, LIST)) == 2 and len(staged(server, GET)) == 3
    assert len(staged(server, ASSIGN)) == 2 and len(staged(server, REVIEW)) == 1
    assert all(check["passed"] for check in result["checks"])


@pytest.mark.parametrize("at", WRITES, ids=["the curator's assign", "the assign", "the review"])
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_stewardship_never_resends_a_write_that_got_no_usable_answer(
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
    assert not (op == ASSIGN and staged(server, REVIEW))
    sent = [(call["subject"], json.dumps(call["body"])) for call in staged(server, op)]
    assert len(sent) == len(set(sent))
    assert await clean(kf, server, path) == 0 and not server.state["stewardship"]


async def test_a_failure_at_each_call_of_stewardship_leaves_a_result_cleanup_can_finish(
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
            assert not loom.state["rows"] and not loom.state["stewardship"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_stewardship(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err
