"""Unit tests of `run --stage review-policy` of the knowledge factory example: the
reviewer turns the team namespace's review policy on, and the server then stores a
service account's new row as a proposal, refuses its write over the published
definition and stores a person's write as before, on a scripted server. No ClickHouse
and no server."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid
from tests.knowledge_factory_scripted import (
    CURATOR,
    HELD_WRITE_SAYS_NOTHING,
    MODEL_WRITTEN,
    ORG,
    POLICY_HOLDS_A_PERSON,
    POLICY_HOLDS_NOTHING,
    POLICY_SET_DROPS_TAGS,
    READS,
    REPORTER,
    REVIEW_REQUIRED,
    REVIEWER,
    TEAM,
    WRITE_OVER_FACT_LANDS,
    WRITER_SETS_POLICY,
    ScriptedLoom,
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

MODULE = "knowledge_factory_stage_review_policy.py"
STAGE = "review-policy"
COVERAGE = "review_policy"
SELECTED = ("--stage", STAGE)
REGISTER, NAMESPACE = "namespace.register", "namespace.get"
SET, GET, PROPOSALS, DECIDE, DEFINITIONS, SEARCH = (
    f"memory.{name}"
    for name in ("set", "get", "proposals", "proposal_decide", "definitions.list", "search")
)
# The calls of one passing stage, in order, with the role that sends each.
CALLS = [
    (GET, REVIEWER),
    (NAMESPACE, REVIEWER),
    (REGISTER, CURATOR),
    (NAMESPACE, REVIEWER),
    (REGISTER, REVIEWER),
    (NAMESPACE, REVIEWER),
    (SET, CURATOR),
    (GET, REPORTER),
    (SEARCH, REPORTER),
    (PROPOSALS, REVIEWER),
    (DECIDE, REVIEWER),
    (SEARCH, REPORTER),
    (GET, CURATOR),
    (SET, CURATOR),
    (GET, REVIEWER),
    (DEFINITIONS, REVIEWER),
    (SET, REVIEWER),
    (SEARCH, REPORTER),
]
# The reviewer's set of the policy, as the script names it: the one write of the stage
# that a read settles when it got no usable answer.
POLICY_SET = (STAGE, REGISTER, 2)
# Each write of the stage, as the script names it.
WRITES = {
    "the curator's set": (STAGE, REGISTER, 1),
    "the reviewer's set": POLICY_SET,
    "the curator's note": (STAGE, SET, 1),
    "the acceptance": (STAGE, DECIDE, 1),
    "the write over the definition": (STAGE, SET, 2),
    "the reviewer's note": (STAGE, SET, 3),
}
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id"}
DEFINITION = "definition/active-account"
CURATOR_KEY, REVIEWER_KEY = "note/review-policy-curator", "note/review-policy-reviewer"
RULES = [
    ("curator_policy_set_refused", "403 AUTH_INSUFFICIENT"),
    ("curator_new_key_stored_as_proposal", "review_required"),
    ("curator_write_over_the_definition_refused", "409 KEY_HOLDS_FACT"),
]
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
    assert name == load_example(MODULE).FIXTURE_FILES[-1]
    return dict(json.loads((kf.FIXTURE / name).read_text())["result"])


def definition(loom: ScriptedLoom) -> dict[str, Any]:
    """The namespace-wide row of the definition, as the scripted server holds it."""
    return dict(loom.state["rows"][f"{TEAM}|-|{DEFINITION}"])


# ---- the passing run -------------------------------------------------------------------


async def test_the_review_policy_stage_passes_and_lists_the_rules_enforced_by_the_server(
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
    assert "  review-policy: independent, 3 rules enforced" in said
    assert said[-1] == "16 of 28 coverage entries exercised; qualified: true"
    assert result["stages_selected"] == [STAGE]
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, STAGE]
    entry = stage(result, STAGE)
    # One row per rule, each enforced by the server, with the check that shows it and
    # what the server answered.
    assert entry["policy"] == "independent"
    assert [(row["check"], row["code"]) for row in entry["enforcement"]] == RULES
    assert {row["enforced_by"] for row in entry["enforcement"]} == {"server"}
    assert all(row["rule"] and checks(result)[row["check"]] for row in entry["enforcement"])
    assert result["coverage"][COVERAGE] == {
        "kind": "criterion",
        "exercised": True,
        "gates_qualified": False,
    }
    # The overlay holds what the flag adds and nothing the default result holds as is.
    assert set(over) == {"stages_selected", "stages", "coverage", "checks"}
    assert [found["stage"] for found in over["stages"]] == [STAGE]
    assert {check["stage"] for check in over["checks"]} == {STAGE}
    assert list(over["coverage"]) == [COVERAGE]
    assert [(call["op"], call["subject"]) for call in staged(server)] == CALLS
    # The policy is left on, and the two notes are served.
    assert server.state["namespaces"][TEAM]["review_policy"] == "independent"
    rows = server.state["rows"]
    assert rows[f"{TEAM}|kf-curator|{CURATOR_KEY}"]["status"] == "active"
    assert rows[f"{TEAM}|kf-reviewer|{REVIEWER_KEY}"]["status"] == "active"


async def test_a_run_without_the_stage_does_not_set_the_policy(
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
    assert result["coverage"][COVERAGE] == {
        "kind": "criterion",
        "exercised": False,
        "gates_qualified": False,
        "needs": "--stage review-policy",
    }
    # No request of a default run holds the field, and its module is not loaded.
    assert server.ops(REGISTER) and not staged(server) and loaded == []
    assert not [call["op"] for call in server.calls if "review_policy" in call["body"]]
    assert STAGE not in [entry["stage"] for entry in result["stages"]]
    assert {held["review_policy"] for held in server.state["namespaces"].values()} == {"off"}
    # A run of another case reads it as a flag of the default loop.
    assert kf.coverage("two-source", [])[COVERAGE]["needs"] == "--case correction"


# ---- what the stage sends ---------------------------------------------------------------


async def test_the_policy_set_keeps_the_runs_marker_and_cleanup_erases_the_namespace(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    code, result = await run_stage(kf, path)
    assert code == 0
    marker = result["run"]["marker"]
    # Each set is the registration the run sent in `setup`, with the policy beside it:
    # a registration replaces the stored tags, and `cleanup` reads the marker from them.
    (first,) = (c["body"] for c in server.ops(REGISTER, REVIEWER) if c["stage"] == "setup")
    sets = staged(server, REGISTER)
    assert [call["subject"] for call in sets] == [CURATOR, REVIEWER]
    for call in sets:
        sent = {name: value for name, value in call["body"].items() if name != "agent"}
        registered = {name: value for name, value in first.items() if name != "agent"}
        assert sent == {**registered, "review_policy": "independent"}
        assert call["body"]["tags"] == [marker]
    held = server.state["namespaces"][TEAM]
    assert (held["tags"], held["review_policy"]) == ([marker], "independent")
    # `cleanup` recognises the namespace as the run's and erases it.
    assert await clean(kf, server, path) == 0 and read(path)["cleanup"] == "completed"
    assert not server.state["rows"]


async def test_the_curators_writes_send_no_proposed_field(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, _ = await run_stage(kf, tmp_path / "result.json")
    assert code == 0
    # A held write whose request asked for a proposal would show nothing of the policy.
    writes = staged(server, SET)
    assert [call["subject"] for call in writes] == [CURATOR, CURATOR, REVIEWER]
    assert not [call for call in writes if "proposed" in call["body"]]
    assert "proposed" not in module.NEEDS[SET]
    new, over, own = (call["body"] for call in writes)
    notes = json.loads((kf.FIXTURE / module.NOTES).read_text())
    assert (new["memory_key"], new["value"]) == (CURATOR_KEY, notes["curator_note"])
    assert (own["memory_key"], own["value"]) == (REVIEWER_KEY, notes["reviewer_note"])
    # The write over the definition names the namespace-wide row and the hash the
    # curator just read, so its refusal is not one of a stale read.
    held = definition(server)
    assert (over["agent"], over["memory_key"], over["memory_type"]) == (
        "-",
        DEFINITION,
        "definition",
    )
    assert over["if_match_sha256"] == held["content_sha256"]
    assert over["value"] == notes["overwrite"] != held["value"]
    assert over["value"]["term"] == held["value"]["term"]
    # The acceptance names the hash of the entry the reviewer read in the list.
    (accept,) = staged(server, DECIDE)
    row = server.state["rows"][f"{TEAM}|kf-curator|{CURATOR_KEY}"]
    assert accept["body"]["approved_sha256"] == {CURATOR_KEY: row["content_sha256"]}
    assert (accept["body"]["decision"], accept["body"]["memory_keys"]) == ("accept", [CURATOR_KEY])


# ---- failures ---------------------------------------------------------------------------


async def test_a_policy_set_by_the_curator_that_is_admitted_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.wrong.add(WRITER_SETS_POLICY)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == {"curator_policy_set_refused"}
    assert entry["detail"] == "namespace.register as curator was admitted"
    # The row carries what the server answered, and the reviewer sends no set after it.
    (row,) = entry["enforcement"]
    assert (row["check"], row["code"]) == ("curator_policy_set_refused", "200")
    assert [call["subject"] for call in staged(server, REGISTER)] == [CURATOR]
    assert not staged(server, SET)


async def test_a_curator_write_that_is_served_without_review_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The scripted server stores the policy and holds nothing: the write is `active`.
    server.wrong.add(POLICY_HOLDS_NOTHING)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {
        "curator_new_key_stored_as_proposal",
        "curator_new_key_says_review_required",
    }
    assert entry["detail"] == "memory.set as curator was stored without review"
    assert entry["policy"] == "independent"
    assert [(row["check"], row["code"]) for row in entry["enforcement"]] == [
        RULES[0],
        ("curator_new_key_stored_as_proposal", "active"),
    ]
    # Nothing waits for the reviewer, so no acceptance is sent.
    assert len(staged(server, SET)) == 1 and not staged(server, DECIDE)


async def test_a_curator_write_without_the_review_required_line_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.wrong.add(HELD_WRITE_SAYS_NOTHING)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"curator_new_key_says_review_required"}
    assert entry["detail"] == "failed checks: curator_new_key_says_review_required"
    # The row holds the status the write answered where it named no code.
    assert entry["enforcement"][1]["code"] == "proposed"
    assert len(staged(server)) == len(CALLS)


async def test_a_curator_write_stored_as_a_fact_that_says_review_required_holds_its_status(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # An answer that names the code beside a write it stored as a fact.
    server.script[(STAGE, SET, 1)] = answered(status="active", advisories=[REVIEW_REQUIRED])
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"curator_new_key_stored_as_proposal"}
    assert entry["detail"] == "memory.set as curator was stored without review"
    # The row of the failed check holds the status that failed it, and not the code a
    # row whose check passed holds.
    assert entry["enforcement"][1]["code"] == "active"


def moved(loom: ScriptedLoom) -> None:
    """Scripted after the refused write over the definition: the row holds other text."""
    loom.state["rows"][f"{TEAM}|-|{DEFINITION}"]["content_sha256"] = "0" * 64


@pytest.mark.parametrize("how", ["the write lands", "the hash moved after the refusal"])
async def test_a_curator_write_over_the_published_definition_that_lands_fails_the_stage(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    how: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    landed = how == "the write lands"
    if landed:
        server.wrong.add(WRITE_OVER_FACT_LANDS)
    else:
        server.script[(STAGE, SET, 2)] = moved
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    unchanged = "definition_unchanged_by_the_refused_write"
    refused = "curator_write_over_the_definition_refused"
    assert failed(result) == ({refused, unchanged} if landed else {unchanged})
    assert entry["enforcement"][2]["code"] == ("200" if landed else "409 KEY_HOLDS_FACT")
    # The printed line counts a rule only where its check passed.
    count = 2 if landed else 3
    assert f"  review-policy: independent, {count} rules enforced" in capsys.readouterr().err
    # The definition reads lapsed: the row no longer holds the approved text.
    last = next(check for check in result["checks"] if check["name"] == unchanged)
    assert last["detail"] == "lapsed"
    notes = json.loads((kf.FIXTURE / load_example(MODULE).NOTES).read_text())
    assert (definition(server)["value"] == notes["overwrite"]) is landed


async def test_a_persons_write_that_is_held_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.wrong.add(POLICY_HOLDS_A_PERSON)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"reviewer_write_served_without_review"}
    held = next(check for check in result["checks"] if check["name"] in failed(result))
    assert held["detail"] == "proposed"
    # The three rules were shown before it, and no search is sent for a row that waits.
    assert [(row["check"], row["code"]) for row in entry["enforcement"]] == RULES
    assert len(staged(server, SEARCH)) == 2


@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_a_policy_set_without_a_usable_answer_is_settled_by_a_read_and_never_resent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, how: str
) -> None:
    # A lost answer and a proxy's page come after the server stored the policy; a 503
    # comes in its place.
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "OVERLOADED")}
    server.script[POLICY_SET] = ends[how]
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    # The set is sent once, whatever its answer.
    assert [call["subject"] for call in staged(server, REGISTER)] == [CURATOR, REVIEWER]
    if how == "a 503":
        assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
        said = "namespace.register as reviewer got no usable answer: 503 OVERLOADED"
        assert entry["detail"] == said
        # The namespace was read for the whole wait, and no write followed.
        assert len(staged(server, NAMESPACE)) == 2 + kf.VISIBILITY_READS
        assert not staged(server, SET) and entry["policy"] == "not_recorded"
        assert "policy_set_by_the_reviewer" not in checks(result)
    else:
        assert code == 0 and (result["status"], entry["status"]) == ("passed", "passed")
        # One more read of the namespace: the one that settled the set.
        assert len(staged(server, NAMESPACE)) == 4
        assert entry["policy"] == "independent" and len(entry["enforcement"]) == 3


async def test_an_answer_that_ignored_review_policy_ends_unavailable_at_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    # A build that does not know the field: it registers and names the field it ignored.
    ignored = answered(namespace=TEAM, review_policy="off", ignored_args=["review_policy"])
    server.script[POLICY_SET] = ignored
    code, result = await run_stage(kf, path)
    entry = stage(result, STAGE)
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"] == "namespace.register ignored review_policy"
    # Never "set": no check says so, and no write is sent under a policy that is off.
    assert "policy_set_by_the_reviewer" not in checks(result) and not staged(server, SET)
    assert entry["policy"] == "not_recorded"
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    assert await clean(kf, server, path) == 0 and read(path)["cleanup"] == "completed"


# ---- every check has a fault -----------------------------------------------------------


def policy_on(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after a read of the namespace: it reads the policy on."""
    held = loom.state["namespaces"][TEAM]
    return answered(found=True, **{**held, "review_policy": "independent"})


def nothing_decided() -> httpx.Response:
    """Scripted in place of the acceptance: the server decided no key."""
    return answered(decided=0, results=[])


DROPS_THE_TAGS = "a set that drops the tags"
FAULTS: list[tuple[str, tuple[str, str, int], Any, set[str]]] = [
    (
        "a policy that is on before the stage",
        (STAGE, NAMESPACE, 1),
        policy_on,
        {"policy_off_before_the_stage"},
    ),
    (
        "a policy a writer is admitted to set",
        ("evidence", "run.get", 1),
        wrong(WRITER_SETS_POLICY),
        {"curator_policy_set_refused"},
    ),
    (
        "a refused set that reads stored",
        (STAGE, NAMESPACE, 2),
        policy_on,
        {"policy_off_after_the_refused_set"},
    ),
    (
        "a set that answers the policy off",
        POLICY_SET,
        lambda loom: answered(namespace=TEAM, review_policy="off"),
        {"policy_set_by_the_reviewer"},
    ),
    (
        DROPS_THE_TAGS,
        ("evidence", "run.get", 1),
        wrong(POLICY_SET_DROPS_TAGS),
        {"policy_reads_independent_and_the_marker_is_kept"},
    ),
    (
        "a policy that holds nothing",
        ("evidence", "run.get", 1),
        wrong(POLICY_HOLDS_NOTHING),
        {"curator_new_key_stored_as_proposal", "curator_new_key_says_review_required"},
    ),
    (
        "a held write that names no review_required",
        ("evidence", "run.get", 1),
        wrong(HELD_WRITE_SAYS_NOTHING),
        {"curator_new_key_says_review_required"},
    ),
    (
        "a search that serves a proposal",
        (STAGE, SET, 1),
        wrong("search serves proposals"),
        {"curator_new_key_not_served_while_proposed"},
    ),
    (
        "an acceptance that decides nothing",
        (STAGE, DECIDE, 1),
        nothing_decided(),
        {"curator_new_key_served_once_accepted"},
    ),
    (
        "a write over a fact that lands",
        ("evidence", "run.get", 1),
        wrong(WRITE_OVER_FACT_LANDS),
        {"curator_write_over_the_definition_refused", "definition_unchanged_by_the_refused_write"},
    ),
    (
        "a definition that moved after the refusal",
        (STAGE, SET, 2),
        moved,
        {"definition_unchanged_by_the_refused_write"},
    ),
    (
        "a policy that holds a person's write",
        ("evidence", "run.get", 1),
        wrong(POLICY_HOLDS_A_PERSON),
        {"reviewer_write_served_without_review"},
    ),
]


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_review_policy_check_fails_when_the_server_gets_its_property_wrong(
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
    assert len(staged(server, REGISTER)) <= 2 and len(staged(server, SET)) <= 3
    assert len(staged(server, DECIDE)) <= 1
    # A set that dropped the run's marker leaves a namespace `cleanup` refuses to
    # erase, which the failed check tells the operator; any other fault is cleaned up.
    dropped = fault == DROPS_THE_TAGS
    assert await clean(kf, server, path) == (3 if dropped else 0)
    assert bool(server.state["rows"]) is dropped


def test_every_check_of_the_review_policy_expected_result_has_a_fault(kf: ModuleType) -> None:
    over = overlay(kf)
    checked = {check["name"] for check in over["checks"]}
    assert set().union(*(failing for *_, failing in FAULTS)) == checked
    assert all(check["passed"] for check in over["checks"])
    assert len(checked) == len(over["checks"]) == 12
    # Each rule of the entry names a check of the stage, and each such check has a
    # fault that fails it alone or with the check it implies.
    (entry,) = over["stages"]
    assert [(row["check"], row["code"]) for row in entry["enforcement"]] == RULES
    assert {check for check, _ in RULES} <= checked


# ---- what every module of the example keeps --------------------------------------------


async def test_every_op_review_policy_calls_is_registered_and_is_in_its_needs(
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
    # The stage calls no op the loop does not, and adds one request field to the probe.
    assert set(module.NEEDS) <= set(kf.NEEDS)
    added = {(op, name) for op, names in module.NEEDS.items() for name in names}
    added -= {(op, name) for op, names in kf.NEEDS.items() for name in names}
    assert added == {(REGISTER, "review_policy")}
    asked = kf.merged(kf.NEEDS, module.NEEDS)
    assert asked[REGISTER] == [*kf.NEEDS[REGISTER], "review_policy"]
    assert {op: asked[op] for op in asked if op != REGISTER} == {
        op: kf.NEEDS[op] for op in kf.NEEDS if op != REGISTER
    }
    assert server.ops("ops.capabilities")


async def test_every_call_of_review_policy_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    keys = {DEFINITION, CURATOR_KEY, REVIEWER_KEY}
    for call in staged(server):
        body, op = call["body"], call["op"]
        # Every call is in the team namespace of the run's org, with no user or session.
        assert (body["org"], body["namespace"]) == (ORG, TEAM), op
        assert (body["user_id"], body["session_id"]) == ("-", "-"), op
        assert call["subject"] in (REVIEWER, CURATOR, REPORTER), op
        assert body.get("memory_key", DEFINITION) in keys, op
        assert set(body.get("memory_keys", [])) <= keys, op
        # No call sends who wrote a row or where it came from: the server sets both.
        assert not {"actor", "source_class", "source_trace"} & set(body), op
    # The cleanup erased the two notes with the team namespace.
    assert not server.state["rows"]


async def test_review_policy_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    await run_stage(kf, tmp_path / "result.json")
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(module.NEEDS))
    # Three searches in the stage, each the loop's own: this namespace, no reranker.
    searches = [call["body"] for call in staged(server, SEARCH)]
    assert len(searches) == 3 and not [c for c in staged(server) if c["op"] == "search.query"]
    for body in searches:
        assert (body["rerank"], body["retrieval_budget"]) == ("none", "fast")
        assert (body["namespace_scope"], body["search_mode"]) == ("this", "rrf")
        assert not {"explain", "live"} & set(body)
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
async def test_an_op_or_field_of_review_policy_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 4 and result["status"] == "unavailable"
    # Preflight reads the namespace itself: without `namespace.get` it also names the
    # role whose read the deployment did not serve.
    own_read = {("op", "reviewer")} if (op, name) == (NAMESPACE, "") else set()
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)} | own_read
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert stage(result, STAGE)["status"] == "not_run" and not staged(server)


AFTER_THE_PROBE = [
    (STAGE, op, 1 + sum(1 for found, _ in CALLS[:at] if found == op))
    for at, (op, _) in enumerate(CALLS)
]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at)) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_review_policy_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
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
    assert not server.state["rows"]


async def test_the_default_run_passes_when_only_an_op_of_review_policy_is_missing(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The stage calls no op the loop does not: what only it needs is one request field.
    assert not set(module.NEEDS) - set(kf.NEEDS)
    only = set(module.NEEDS[REGISTER]) - set(kf.NEEDS[REGISTER])
    assert only == {"review_policy"}
    server.lacks_fields.add((REGISTER, "review_policy"))
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_review_policy_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def namespace_lags(loom: ScriptedLoom) -> None:
        # The first read after the set reaches a replica without the policy.
        loom.lag(REVIEWER, NAMESPACE, 1)

    def proposal_lags(loom: ScriptedLoom) -> None:
        # The reader's and the reviewer's first reads reach a replica without the note.
        loom.lag(REPORTER, GET, 1)
        loom.lag(REVIEWER, PROPOSALS, 1)

    def search_lags(loom: ScriptedLoom) -> None:
        # The first search after the write reaches a replica without it.
        loom.lag(REPORTER, SEARCH, 1)

    server.script[POLICY_SET] = namespace_lags
    server.script[(STAGE, SET, 1)] = proposal_lags
    server.script[(STAGE, DECIDE, 1)] = search_lags
    server.script[(STAGE, SET, 3)] = search_lags
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(reads == 0 for _, reads in server.lagging.values())
    # One more read for each lag that hid a write, and each write once.
    assert len(staged(server, NAMESPACE)) == 4 and len(staged(server, GET)) == 5
    assert len(staged(server, PROPOSALS)) == 2 and len(staged(server, SEARCH)) == 5
    assert len(staged(server, REGISTER)) == 2 and len(staged(server, SET)) == 3
    assert len(staged(server, DECIDE)) == 1
    assert all(check["passed"] for check in result["checks"])


@pytest.mark.parametrize("write", list(WRITES))
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_review_policy_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, write: str, how: str
) -> None:
    path = tmp_path / "result.json"
    at = WRITES[write]
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[at] = ends[how]
    code, result = await run_stage(kf, path)
    entry, (_, op, number) = stage(result, STAGE), at
    # The set of the policy that the server stored is settled by a read, and the run
    # goes on; every other write that got no usable answer stops the stage.
    settled = at == POLICY_SET and how != "a 503"
    assert code == (0 if settled else 1)
    assert (result["status"], entry["status"]) == (("passed",) * 2 if settled else ("failed",) * 2)
    if not settled:
        assert entry["detail"].startswith(f"{op} as ")
        # The write was the last call of its op, and no later write followed it.
        assert len(staged(server, op)) == number
        later = list(WRITES.values())[list(WRITES.values()).index(at) + 1 :]
        assert not [key for key in later if len(staged(server, key[1])) >= key[2]]
    sent = [(call["subject"], json.dumps(call["body"])) for call in staged(server, op)]
    assert len(sent) == len(set(sent))
    assert await clean(kf, server, path) == 0 and not server.state["rows"]


async def test_a_failure_at_each_call_of_review_policy_leaves_a_result_cleanup_can_finish(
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
            assert not loom.state["rows"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_review_policy(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err
