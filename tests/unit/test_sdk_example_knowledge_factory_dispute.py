"""Unit tests of the dispute case of the knowledge factory example: `run --case dispute`
on a scripted server, with the three states the name reads, the retry and the edit that
select no winner, the allow, the definition the read withholds, the same read over MCP,
what the reader's search hit says in each state over HTTP and over MCP, and what every
module of the example keeps. No ClickHouse and no server."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import EXPECTED, comparable, load_example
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

CASE = "dispute"
MODULE = "knowledge_factory_dispute.py"
SETUP, DISPUTE, RESOLUTION, REOPEN = "setup", "dispute", "resolution", "reopen"
STAGES = ["preflight", SETUP, DISPUTE, RESOLUTION, REOPEN]
SET, GET, PROMOTE, SEARCH = "memory.set", "memory.get", "memory.promote", "memory.search"
DISPUTES, RESOLVE, ACROSS = "memory.definitions.disputes", "conflicts.resolve", "search.query"
LISTED, LINEAGE = "memory.definitions.list", "memory.lineage"
BEGIN, COMPLETE, RELIANCE = "run.begin", "run.complete", "run.reliance"
NAME = "active customer"
FIRST, SECOND = "definition/active-customer", "definition/active-customer-finance"
WITHHELD, SALES = "definition/active-customer-contracts", "definition/churned-customer-sales"
OVER_MCP = ("--transport", "mcp")
# Each stage with an MCP half: the state its check names and its first call over HTTP.
MCP_READS = [(DISPUTE, "suspected", DISPUTES), (RESOLUTION, "allowed", BEGIN)]
MCP_READS += [(REOPEN, "reopened", GET)]
# What the search hit of the published definition reads in each of the three stages.
HITS = [
    (DISPUTE, "clarify_dispute", "unresolved", "suspected"),
    (RESOLUTION, "validate_lead", "none", "allowed"),
    (REOPEN, "clarify_dispute", "unresolved", "suspected"),
]
# The check of each stage that reads the `memory.search` hit.
HIT_READS = {
    DISPUTE: "dispute_hit_reads_unresolved_with_the_other_claim",
    RESOLUTION: "resolution_hit_reads_no_dispute_and_carries_the_allowed_claim",
    REOPEN: "reopen_hit_reads_unresolved_with_the_edited_claim",
}
# The first write of the reviewer or the curator in each stage whose state a hit reads:
# a fault scripted after it is first met by that stage's searches.
STATE_WRITES = {DISPUTE: None, RESOLUTION: (RESOLUTION, RESOLVE, 1), REOPEN: (REOPEN, SET, 1)}
Fault = Callable[[Any], Any]
# A fault: its name, the call it is scripted after (None: from the start), what the
# server then gets wrong, and the checks that must fail on it.
Row = tuple[str, tuple[str, str, int] | None, Fault, set[str]]


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def dispute() -> ModuleType:
    return load_example(MODULE)


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch) -> ScriptedLoom:
    loom = scripted_server(patch)
    follow_stages(kf, loom, patch)
    return loom


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ScriptedLoom:
    return fresh(kf, monkeypatch)


async def run_case(kf: ModuleType, path: Path, *flags: str) -> tuple[int, dict[str, Any]]:
    return await run(kf, path, case=CASE, flags=flags)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path) -> int:
    """`cleanup`, whose calls the script names under the stage `cleanup`."""
    loom.stage = "cleanup"
    return await cleanup(kf, path)


def stored(loom: ScriptedLoom, key: str) -> dict[str, Any]:
    """The namespace-wide row `key` of the team namespace."""
    row: dict[str, Any] = loom.state["rows"][f"{TEAM}|-|{key}"]
    return row


def wrong(*what: str) -> Fault:
    return lambda loom: loom.wrong.update(what)


def answered(**body: Any) -> Fault:
    """Scripted after a call: the server did what it asked and answers `body`."""
    return lambda loom: httpx.Response(200, json=body)


def rewritten(key: str) -> Fault:
    """Scripted after a call: another write puts another text under `key`."""

    def change(loom: ScriptedLoom) -> None:
        row = stored(loom, key)
        body = {"namespace": TEAM, "agent": "-", "memory_key": key}
        kept = {"memory_type": "definition", "sensitivity": row.get("sensitivity", "")}
        loom.write({"sub": CURATOR, "sa": True}, body, {**row["value"], "body": "Other."}, **kept)

    return change


def promoted_again(loom: ScriptedLoom) -> None:
    """Scripted after a call: a second promotion of the published definition."""
    body = {"namespace": TEAM, "agent": "-", "memory_key": FIRST, "rationale": "Again."}
    loom.promote({"sub": REVIEWER, "sa": False}, body)


def renumbered(loom: ScriptedLoom) -> None:
    stored(loom, SECOND)["version"] += 1


async def fails(kf: ModuleType, server: ScriptedLoom, path: Path, row: Row) -> dict[str, Any]:
    """Run the case on a server with the fault of `row`: each check it names fails,
    and the stage that holds them ends the run."""
    fault, after, change, failing = row
    if after is None:
        change(server)
    else:
        server.script[after] = change
    code, result = await run_case(kf, path)
    failed = {name for name, passed in checks(result).items() if not passed}
    assert failing <= failed, fault
    stages = {check["stage"] for check in result["checks"] if check["name"] in failing}
    # A miss of preflight is the operator's to fix; a check that fails later fails the run.
    ended = ("not_ready", 3) if stages == {"preflight"} else ("failed", 1)
    assert [(stage(result, name)["status"], code) for name in stages] == [ended], fault
    return result


def served_run(name: str, after: tuple[str, str, int]) -> list[Row]:
    """The faults of one fresh run, scripted after the call before it."""
    return [
        (
            f"{name}: no governed hit",
            after,
            wrong("a reviewed definition lapses"),
            {f"{name}_first_result_governed", f"{name}_served_text_equals_approved"},
        ),
        (
            f"{name}: the term leg times out",
            after,
            wrong("the term leg times out"),
            {f"{name}_term_leg_complete"},
        ),
        (
            f"{name}: the search writes no receipt",
            after,
            wrong("a search writes no receipt"),
            {f"{name}_revision_recorded", f"{name}_served_the_published_copy"},
        ),
    ]


FAULTS: dict[str, list[Row]] = {
    "shared": [
        (
            "a writer's read of the definitions list is admitted",
            ("preflight", "namespace.get", 1),
            wrong(LISTED),
            {
                "curator_definitions_list_refused",
                "reporter_definitions_list_refused",
                "preflight_found_no_miss",
            },
        ),
        (
            "the reporter's namespace keeps no marker",
            (SETUP, "namespace.register", 1),
            lambda loom: loom.state["namespaces"][OWN].update(tags=[]),
            {"reporter_namespace_registered_with_the_marker"},
        ),
        (
            "the curator holds a grant on the reporter's namespace",
            (SETUP, "namespace.register", 1),
            lambda loom: loom.state["grants"][OWN].update({CURATOR: "viewer"}),
            {
                "reporter_holds_the_only_grant_on_its_namespace",
                "curator_reporter_namespace_refused",
            },
        ),
        (
            "the team namespace keeps no marker",
            (SETUP, "namespace.register", 2),
            lambda loom: loom.state["namespaces"][TEAM].update(tags=[]),
            {"reviewer_namespace_registered_with_the_marker"},
        ),
        (
            "the first definition holds another text",
            (SETUP, SET, 1),
            rewritten(FIRST),
            {"published_definition_written"},
        ),
        (
            "the promotion governs nothing",
            (SETUP, PROMOTE, 1),
            wrong("a reviewed definition lapses"),
            {"published_definition_governed"},
        ),
        (
            "a definition of the other name holds another text",
            (SETUP, SET, 3),
            rewritten(SALES),
            {"second_definition_and_alternatives_written"},
        ),
        (
            "the name lists one claim",
            None,
            wrong("a dispute keeps the newer claim alone"),
            {"dispute_listed_suspected_with_both_claims"},
        ),
        (
            "a claim names another version than its row",
            (DISPUTE, DISPUTES, 1),
            renumbered,
            {"claims_carry_the_rows_version_and_hash"},
        ),
        *served_run("before_allow", (DISPUTE, RESOLVE, 1)),
        *served_run("after_allow", (RESOLUTION, RESOLVE, 1)),
        (
            "the allow answers that it resolved nothing",
            (RESOLUTION, RESOLVE, 1),
            answered(resolved=False, decision="allow", affected_memory_ids=[]),
            {"allow_recorded"},
        ),
    ],
    "drops a claim": [
        (
            f"after the {what}",
            (DISPUTE, SET, number),
            wrong("a dispute keeps the newer claim alone"),
            {f"{what}_keeps_both_claims"},
        )
        for number, what in ((1, "retry"), (2, "edit"))
    ],
    "changes the published definition": [
        ("the retry", (DISPUTE, SET, 1), rewritten(FIRST), {"retry_keeps_both_claims"}),
        ("the edit", (DISPUTE, SET, 2), rewritten(FIRST), {"edit_keeps_both_claims"}),
        (
            "the edit promotes it again",
            (DISPUTE, SET, 2),
            promoted_again,
            {"published_definition_unchanged_by_retry_and_edit"},
        ),
    ],
    "the curator's allow": [
        (
            "is recorded",
            None,
            wrong(RESOLVE, "a writer's allow is recorded"),
            {"allow_by_the_curator_refused"},
        )
    ],
    "a withheld claim changes": [
        (
            what,
            None,
            wrong(flag),
            {"withheld_claim_changes_no_dispute_and_no_other_count"},
        )
        for what, flag in (
            ("the dispute", "a high row is compared"),
            ("another count", "a high row is compared too"),
        )
    ],
    "a withheld claim is served": [
        (
            what,
            None,
            wrong(f"a skipped row's {what} is served"),
            {"withheld_claim_absent_from_the_answer"},
        )
        for what in ("key", "hash", "words")
    ],
    "the skipped count": [
        (what, None, wrong(flag), {"withheld_claim_counted_once_as_skipped"})
        for what, flag in (
            ("does not rise", "a high row is not counted"),
            ("rises by two", "a high row is counted twice"),
        )
    ],
    "different teams": [
        (
            "read as suspected",
            None,
            wrong("applies_to separates nothing"),
            {"different_teams_read_as_alternatives"},
        )
    ],
    "an allowed entry": [
        (
            "is recorded for another pair",
            None,
            wrong("an allow is recorded for another pair"),
            {"dispute_reads_allowed", "exception_names_both_keys_and_the_reviewer"},
        ),
        (
            "lists a claim with another hash",
            None,
            wrong("an allowed claim lists another hash"),
            {"allowed_claims_hold_the_hashes_the_allow_named"},
        ),
    ],
    "a revision changes with the allow": [
        (
            "a second promotion",
            (RESOLUTION, RESOLVE, 1),
            promoted_again,
            {"after_allow_served_the_published_copy", "allow_changes_no_served_revision"},
        ),
        (
            "no receipt",
            (RESOLUTION, RESOLVE, 1),
            wrong("a search writes no receipt"),
            {"allow_changes_no_served_revision"},
        ),
        (
            "no governed hit",
            (RESOLUTION, RESOLVE, 1),
            wrong("a reviewed definition lapses"),
            {"allow_names_the_served_text"},
        ),
    ],
    "an allow after an edit": [
        (
            "is still current",
            None,
            wrong("an allow survives an edit"),
            {"dispute_listed_again_after_the_edit", "exception_no_longer_current"},
        ),
        (
            "and the published definition holds another text",
            (REOPEN, SET, 1),
            rewritten(FIRST),
            {"edited_claim_holds_a_hash_the_allow_did_not_name"},
        ),
    ],
    "the hit before the allow": [
        (what, None, wrong(flag), {HIT_READS[DISPUTE]})
        for what, flag in (
            ("carries no dispute object", "a hit carries no dispute object"),
            ("reads no dispute and another step", "a suspected hit reads none"),
            ("lists no other claim", "a hit leaves the other claim out"),
            ("lists the claim under another key", "a hit's other claim holds another memory_key"),
            ("lists the claim at another version", "a hit's other claim holds another version"),
            ("lists the claim with a stale hash", "a hit's other claim holds a stale hash"),
            ("lists the claim for another team", "a hit's other claim holds another applies_to"),
        )
    ],
    "the two HTTP reads": [
        (
            f"differ in {name}",
            STATE_WRITES[name],
            wrong("search.query serves another guidance"),
            {f"{name}_hit_agrees_on_both_http_reads"},
        )
        for name in (DISPUTE, RESOLUTION, REOPEN)
    ],
    "a withheld claim on a hit": [
        (
            "as a result",
            None,
            wrong("a high row is a hit"),
            {"withheld_claim_in_no_hit_and_no_guidance"},
        ),
        (
            "inside the other claims",
            None,
            wrong("a high row is a claim of a hit"),
            {"withheld_claim_in_no_hit_and_no_guidance", HIT_READS[DISPUTE]},
        ),
    ],
    "the hit after the allow and after the edit": [
        (
            "unresolved kept after the allow",
            STATE_WRITES[RESOLUTION],
            wrong("a hit stays unresolved after an allow"),
            {HIT_READS[RESOLUTION]},
        ),
        (
            "allowed kept after the edit",
            STATE_WRITES[REOPEN],
            wrong("a hit stays allowed after an edit"),
            {HIT_READS[REOPEN]},
        ),
        (
            "the text before the edit kept after it",
            STATE_WRITES[REOPEN],
            wrong("a hit's other claim holds a stale hash"),
            {HIT_READS[REOPEN]},
        ),
    ],
    "an allowed hit": [
        (
            "carries a claim whose hash the allow did not name",
            STATE_WRITES[RESOLUTION],
            wrong("a hit's other claim holds a stale hash"),
            {HIT_READS[RESOLUTION]},
        )
    ],
}


def rows(group: str) -> pytest.MarkDecorator:
    return pytest.mark.parametrize("row", FAULTS[group], ids=[row[0] for row in FAULTS[group]])


# ---- the passing run -------------------------------------------------------------------------


async def test_the_dispute_case_passes_and_prints_the_three_states(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0, [check for check in result["checks"] if not check["passed"]]
    assert [entry["stage"] for entry in result["stages"]] == STAGES
    # The name reads suspected, then nothing does, then the name again.
    listed = [stage(result, name)["suspected"] for name in (DISPUTE, RESOLUTION, REOPEN)]
    assert listed == [[NAME], [], [NAME]]
    states = [stage(result, name)["state"] for name in (DISPUTE, RESOLUTION, REOPEN)]
    assert states == ["suspected", "allowed", "suspected"]
    said = capsys.readouterr().err.splitlines()
    at = [said.index(f"{name}: passed") for name in (DISPUTE, RESOLUTION, REOPEN)]
    assert said[at[0] - 1] == f"  {NAME}: suspected; churned customer: alternatives"
    assert (said[at[1] - 1], said[at[2] - 1]) == (f"  {NAME}: allowed", f"  {NAME}: suspected")
    assert said[-2:] == [
        "1 of 28 coverage entries exercised",
        "case dispute: passed; qualified is read from a default run",
    ]
    # One allow is recorded, the reviewer's, and no write of the run named a winner.
    (allow,) = server.state["allows"].values()
    assert allow["allowed_by"] == f"human:{REVIEWER}"
    assert [call["subject"] for call in server.ops(RESOLVE)] == [CURATOR, REVIEWER]
    assert sorted(stored(server, key)["status"] for key in (FIRST, SECOND)) == ["active"] * 2


async def test_the_dispute_result_equals_the_expected_document(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    expected = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())
    assert code == 0 and comparable(result, CASE) == expected["result"]
    assert (result["qualified"], result["links"]) == (None, [])
    assert sorted(result["reach"]) == ["http", "role"]
    coverage = result["coverage"]
    assert coverage["disputes"] == {
        "kind": "extension",
        "exercised": True,
        "gates_qualified": False,
    }
    assert all(e["needs"] == "--case correction" for e in coverage.values() if e["gates_qualified"])
    # In a run of another case the entry names this one.
    assert kf.coverage("correction", [])["disputes"]["needs"] == "--case dispute"
    assert list(kf.CASES[CASE].stages) == STAGES and kf.CASES[CASE].module == MODULE


async def test_a_case_file_that_lacks_a_key_ends_not_ready_before_any_call_that_writes(
    kf: ModuleType,
    dispute: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "dispute"
    shutil.copytree(dispute.CASE_FOLDER, folder)
    case = json.loads((folder / "case.json").read_text())
    del case["claims"]["withheld"]["sensitivity"]
    (folder / "case.json").write_text(json.dumps(case))
    monkeypatch.setattr(kf.sibling(MODULE), "CASE_FOLDER", folder)
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 3 and result["status"] == "not_ready"
    detail = "case.json: lacks claims.withheld.sensitivity"
    assert stage(result, "preflight")["misses"] == [
        {"kind": "fixture", "what": "dispute/case.json", "detail": detail}
    ]
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    with pytest.raises(dispute.CaseError, match="cannot be read"):
        dispute.load_case(tmp_path / "absent")


# ---- what the case checks --------------------------------------------------------------------


@rows("drops a claim")
async def test_a_retry_or_an_edit_that_drops_a_claim_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    await fails(kf, server, tmp_path / "result.json", row)


@rows("changes the published definition")
async def test_a_retry_or_an_edit_that_changes_the_published_definition_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    await fails(kf, server, tmp_path / "result.json", row)


@rows("the curator's allow")
async def test_an_allow_by_the_curator_that_is_accepted_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    await fails(kf, server, tmp_path / "result.json", row)
    assert [allow["allowed_by"] for allow in server.state["allows"].values()] == [
        f"process:{CURATOR}"
    ]


async def test_a_curators_allow_answered_as_not_resolved_passes(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The transport admits the call, and the handler answers it as for an unknown memory.
    server.wrong.add(RESOLVE)
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and checks(result)["allow_by_the_curator_refused"] is True
    refused = next(c for c in result["checks"] if c["name"] == "allow_by_the_curator_refused")
    assert refused["detail"] == "200"
    assert [allow["allowed_by"] for allow in server.state["allows"].values()] == [
        f"human:{REVIEWER}"
    ]


@rows("a withheld claim changes")
async def test_a_withheld_claim_that_changes_a_dispute_or_another_count_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    await fails(kf, server, tmp_path / "result.json", row)


@rows("a withheld claim is served")
async def test_a_withheld_claims_key_hash_or_words_in_the_answer_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    passed = checks(result)
    # The counts are as expected: only the answer's text gives the row away.
    assert passed["withheld_claim_counted_once_as_skipped"]
    assert passed["withheld_claim_changes_no_dispute_and_no_other_count"]
    assert stage(result, DISPUTE)["withheld"]["in_answer"] is True


@rows("the skipped count")
async def test_a_skipped_count_that_does_not_rise_by_one_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    counted = next(c for c in result["checks"] if c["name"].endswith("counted_once_as_skipped"))
    assert (
        counted["detail"]
        == {
            "does not rise": "not_visible_in_time",
            "rises by two": "rose by 2",
        }[row[0]]
    )


@rows("different teams")
async def test_different_teams_listed_as_suspected_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    assert stage(result, DISPUTE)["alternatives"] == []


@rows("an allowed entry")
async def test_an_allowed_entry_that_does_not_name_the_served_text_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    await fails(kf, server, tmp_path / "result.json", row)


@rows("a revision changes with the allow")
async def test_a_revision_that_changes_with_the_allow_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    if row[0] == "no receipt":
        same = next(c for c in result["checks"] if c["name"] == "allow_changes_no_served_revision")
        assert same["detail"] == "not_recorded"
        assert result["runs"]["after_allow"]["revision"] == "not_recorded"


@rows("an allow after an edit")
async def test_an_allow_that_survives_an_edit_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    await fails(kf, server, tmp_path / "result.json", row)


@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_an_allow_with_no_usable_answer_is_settled_by_the_dispute_read_and_not_resent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, how: str
) -> None:
    # The first two are sent after the server recorded the allow; a 503 recorded nothing.
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "OVERLOADED")}
    server.script[(RESOLUTION, RESOLVE, 1)] = ends[how]
    code, result = await run_case(kf, tmp_path / "result.json")
    assert len(server.ops(RESOLVE, REVIEWER)) == 1
    resolution = stage(result, RESOLUTION)
    if how == "a 503":
        assert code == 1 and resolution["status"] == "failed"
        assert resolution["detail"] == f"{RESOLVE} got no usable answer: 503 OVERLOADED"
        assert not server.state["allows"]
        return
    assert code == 0 and resolution["state"] == "allowed"
    recorded = next(c for c in result["checks"] if c["name"] == "allow_recorded")
    assert recorded["passed"] and recorded["detail"].startswith(f"{RESOLVE} got no usable answer")


async def test_a_reviewers_read_that_never_shows_both_definitions_sends_no_allow(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The stage's first dispute reads are the reviewer's: none inside the wait is served.
    for number in range(1, kf.VISIBILITY_READS + 1):
        server.script[(RESOLUTION, DISPUTES, number)] = coded(503, "PROJECTION_BEHIND")
    code, result = await run_case(kf, tmp_path / "result.json")
    resolution = stage(result, RESOLUTION)
    assert code == 1 and resolution["status"] == "failed"
    assert resolution["detail"].startswith("not_visible_in_time")
    assert len(server.ops(DISPUTES, REVIEWER)) == kf.VISIBILITY_READS
    # An allow built from no read would name no id and no hash.
    assert not server.ops(RESOLVE, REVIEWER) and not server.state["allows"]


async def test_the_mcp_read_of_the_dispute_equals_the_http_read_in_each_state(
    kf: ModuleType, dispute: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        code, result = await run_case(kf, tmp_path / "result.json", *OVER_MCP)
    assert code == 0, [check for check in result["checks"] if not check["passed"]]
    passed = checks(result)
    assert all(passed[f"mcp_read_equals_http_{state}"] for _, state, _ in MCP_READS)
    entries = [stage(result, name) for name, _, _ in MCP_READS]
    assert all(entry["mcp_read_equals_http"] is True for entry in entries)
    # In each stage one session of the reader for the dispute read, with one read in
    # it, and then one for the search.
    sessions = [entry["mcp_session_id"] for entry in entries]
    assert len(set(sessions)) == 3 and [post["session"] for post in loom.posts[::4]] == sessions
    assert len({post["session"] for post in loom.posts}) == 6
    assert {post["subject"] for post in loom.posts} == {REPORTER}
    methods = [post["envelope"]["method"] for post in loom.posts]
    assert methods == ["initialize", "tools/call"] * 6
    over_mcp = [call for call in loom.calls if call.get("tool")]
    tools = [(DISPUTES, "loom_op"), (ACROSS, "loom_search")]
    assert [(call["op"], call["tool"]) for call in over_mcp] == tools * 3
    for call in over_mcp[::2]:
        assert call["body"] == {**call["body"], "org": ORG, "namespace": TEAM, "term": NAME}
    assert [call["subject"] for call in loom.ops(RESOLVE)] == [CURATOR, REVIEWER]
    assert not any(call.get("tool") for call in loom.ops(RESOLVE))

    # An answer over MCP that differs in one claim's hash fails the stage's check.
    for number, (name, state, first) in enumerate(MCP_READS):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[(name, first, 1)] = wrong("an MCP read lists another hash")
            code, result = await run_case(kf, tmp_path / f"differs-{number}.json", *OVER_MCP)
        assert code == 1 and stage(result, name)["status"] == "failed", name
        assert checks(result)[f"mcp_read_equals_http_{state}"] is False
        assert stage(result, name)["mcp_read_equals_http"] is False

    # What the transport leaves out or writes another way is no difference.
    at = "2026-01-02T03:04:05"
    http = {"version": 2**60, "aliases": [], "body": None, "allowed_at": at, "capped": False}
    mcp = {"version": str(2**60), "allowed_at": f"{at}.000000Z", "capped": False}
    assert dispute.reduced({"disputes": [http]}) == dispute.reduced({"disputes": [mcp]})
    assert dispute.reduced({"allowed_at": f"{at}+01:00"}) != dispute.reduced({"allowed_at": at})
    assert dispute.reduced({"compared": 4}) != dispute.reduced({"compared": 5})


async def test_an_mcp_read_answered_503_is_read_again_in_its_session(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_case(kf, tmp_path / "passing.json", *OVER_MCP)
        assert code == 0
    for number, (name, state, _) in enumerate(MCP_READS):
        # The stage's dispute reads in order: the one over MCP is the last.
        reads = [call for call in passing.calls if (call["stage"], call["op"]) == (name, DISPUTES)]
        over_mcp = next(at for at, call in enumerate(reads, 1) if call.get("tool"))
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            # The read reaches a replica that cannot serve it yet, as an HTTP read can.
            loom.script[(name, DISPUTES, over_mcp)] = coded(503, "PROJECTION_BEHIND")
            code, result = await run_case(kf, tmp_path / f"behind-{number}.json", *OVER_MCP)
        assert code == 0 and stage(result, name)["status"] == "passed", name
        assert checks(result)[f"mcp_read_equals_http_{state}"] is True
        sent = [call for call in loom.ops(DISPUTES) if call.get("tool") and call["stage"] == name]
        assert len(sent) == 2 and len({call["session"] for call in sent}) == 1


async def test_an_operation_the_connection_does_not_route_ends_the_stage_unavailable(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The connection answers `loom_op` for an operation it does not route.
    server.script[(DISPUTE, "/mcp", 2)] = httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "result": {
                "structuredContent": {"error": "no op", "code": "UNKNOWN_OP"},
                "isError": True,
            },
        },
    )
    code, result = await run_case(kf, tmp_path / "result.json", *OVER_MCP)
    assert code == 4 and stage(result, DISPUTE)["status"] == "unavailable"
    assert stage(result, DISPUTE)["detail"].endswith("UNKNOWN_OP")


async def test_without_the_flag_the_dispute_case_sends_nothing_to_the_mcp_endpoint(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and not server.posts
    assert not [call for call in server.calls if call.get("tool")]
    assert not [check for check in result["checks"] if check["name"].startswith("mcp_")]
    assert not [entry for entry in result["stages"] if "mcp_session_id" in entry]


# ---- the search hit of the published definition ----------------------------------------------


def hit(result: dict[str, Any], name: str, transport: str = "http") -> dict[str, Any]:
    """What the stage `name` printed of the definition's hit on `transport`."""
    return dict(stage(result, name)["hit"][transport])


def check(result: dict[str, Any], name: str) -> dict[str, Any]:
    return next(found for found in result["checks"] if found["name"] == name)


@rows("the hit before the allow")
async def test_the_hit_reads_disputed_with_the_other_claim_before_the_allow(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    # Only a hit with no dispute object reads `not_recorded`: the others hold one.
    absent = row[0] == "carries no dispute object"
    assert check(result, HIT_READS[DISPUTE])["detail"] == ("not_recorded" if absent else "")
    assert (hit(result, DISPUTE)["state"] == "not_recorded") == absent
    # The dispute read of the same state is as it was: nothing of the hit is filled from it.
    assert checks(result)["withheld_claim_absent_from_the_answer"] is True


async def test_the_hit_of_a_passing_run_carries_the_second_definition_as_the_dispute_read_lists_it(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0, [found for found in result["checks"] if not found["passed"]]
    read = hit(result, DISPUTE)
    assert (read["next_step"], read["dispute"], read["state"]) == HITS[0][1:]
    (claim,) = [c for c in stage(result, DISPUTE)["claims"] if c["key"] == SECOND]
    assert read["others"] == [
        {"memory_key": SECOND, "version": claim["version"], "sha256": claim["sha256"]}
        | {"applies_to": {}}
    ]
    # Each of the reader's searches names the question, and the second its three fields.
    sent = [call["body"] for call in server.ops(ACROSS)]
    assert len(sent) == 3 and {call["subject"] for call in server.ops(ACROSS)} == {REPORTER}
    for body in sent:
        asked = (body["query"], body["namespace_scope"], body["recipe"], body["bodies"])
        assert asked == ("What is an active customer?", "this", "fast", "unit")


@rows("the two HTTP reads")
async def test_guidance_that_differs_between_the_two_http_reads_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    # The `memory.search` hit reads as expected: only the other read's guidance differs.
    name = next(iter(row[3])).partition("_hit_")[0]
    assert checks(result)[HIT_READS[name]] is True


@pytest.mark.parametrize("at", range(3), ids=[name for name, *_ in HITS])
async def test_guidance_that_differs_between_http_and_mcp_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: int
) -> None:
    name, first = HITS[at][0], MCP_READS[at][2]
    server.script[(name, first, 1)] = wrong("an MCP search serves another guidance")
    code, result = await run_case(kf, tmp_path / "result.json", *OVER_MCP)
    assert code == 1 and stage(result, name)["status"] == "failed"
    passed = checks(result)
    assert passed[f"{name}_hit_agrees_over_mcp"] is False
    assert passed[HIT_READS[name]] and passed[f"{name}_hit_agrees_on_both_http_reads"]
    assert hit(result, name, "mcp")["next_step"] == "inspect_only"
    assert hit(result, name)["next_step"] == HITS[at][1]


@rows("a withheld claim on a hit")
async def test_a_withheld_claim_in_a_hit_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    # The dispute read withholds the row: only the search gives it away.
    assert checks(result)["withheld_claim_absent_from_the_answer"] is True


async def test_a_withheld_claim_in_the_mcp_text_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.wrong.add("the MCP text names a high row")
    code, result = await run_case(kf, tmp_path / "result.json", *OVER_MCP)
    assert code == 1 and stage(result, DISPUTE)["status"] == "failed"
    passed = checks(result)
    assert passed["withheld_claim_in_no_mcp_result"] is False
    # The structured content and both HTTP answers hold nothing of the row.
    assert passed["withheld_claim_in_no_hit_and_no_guidance"] is True
    assert passed["dispute_hit_agrees_over_mcp"] is True


@rows("the hit after the allow and after the edit")
async def test_the_hit_reads_no_dispute_after_the_allow_and_disputed_after_the_edit(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    assert checks(result)[HIT_READS[DISPUTE]] is True
    if row[0] == "allowed kept after the edit":
        read = hit(result, REOPEN)
        assert (read["dispute"], read["state"]) == ("none", "allowed")


async def test_the_three_hits_of_a_passing_run_read_disputed_then_allowed_then_disputed(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0
    for name, step, dispute, state in HITS:
        read = hit(result, name)
        assert (read["next_step"], read["dispute"], read["state"]) == (step, dispute, state)
        assert [other["memory_key"] for other in read["others"]] == [SECOND]
    # The allowed hit carries the text the allow named, and the reopened one another.
    named = stage(result, RESOLUTION)["exception"]["sha256"]
    assert hit(result, RESOLUTION)["others"][0]["sha256"] in named
    assert hit(result, REOPEN)["others"][0]["sha256"] not in named


@rows("an allowed hit")
async def test_an_allowed_hit_whose_other_claim_is_not_a_hash_of_the_allow_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    result = await fails(kf, server, tmp_path / "result.json", row)
    read = hit(result, RESOLUTION)
    # The hit reads allowed with no dispute: only its claim's hash is not the allow's.
    assert (read["dispute"], read["state"]) == ("none", "allowed")
    assert read["others"][0]["sha256"] not in stage(result, RESOLUTION)["exception"]["sha256"]


async def test_a_mark_that_reads_unknown_is_waited_for_and_then_fails_the_check(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        # The dispute of the first three searches is not derived in time.
        loom.marks_late = 3
        code, result = await run_case(kf, tmp_path / "late.json")
    assert code == 0 and loom.marks_late == 0
    assert hit(result, DISPUTE)["dispute"] == "unresolved"
    # Both searches were sent again: the first pair and half of the second read unknown.
    first = [call for call in loom.ops(ACROSS) if call["stage"] == DISPUTE]
    assert len(first) == 3

    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        loom.marks_late = 10**6
        code, result = await run_case(kf, tmp_path / "never.json")
    assert code == 1 and stage(result, DISPUTE)["status"] == "failed"
    read = check(result, HIT_READS[DISPUTE])
    # A dispute that stays unknown is never read as none.
    assert (read["passed"], read["detail"]) == (False, "unknown")
    assert hit(result, DISPUTE)["dispute"] == "unknown"
    searches = [call for call in loom.ops(ACROSS) if call["stage"] == DISPUTE]
    assert len(searches) == kf.VISIBILITY_READS


async def test_the_mcp_guidance_is_read_from_the_text_when_the_structured_hit_has_none_and_the_entry_says_so(
    kf: ModuleType, dispute: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        fresh(kf, patch)
        code, result = await run_case(kf, tmp_path / "structured.json", *OVER_MCP)
    assert code == 0, [found for found in result["checks"] if not found["passed"]]
    for name, step, dispute_read, state in HITS:
        read = {"next_step": step, "dispute": dispute_read, "state": state}
        assert hit(result, name, "mcp") == {**read, "read": "structured"}

    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        loom.wrong.add("an MCP hit carries no guidance")
        code, result = await run_case(kf, tmp_path / "text.json", *OVER_MCP)
    assert code == 0, [found for found in result["checks"] if not found["passed"]]
    for name, step, dispute_read, state in HITS:
        read = {"next_step": step, "dispute": dispute_read, "state": state}
        assert hit(result, name, "mcp") == {**read, "read": "text"}
        assert checks(result)[f"{name}_hit_agrees_over_mcp"] is True

    # The other claim as an item under the definition's line, which is how the text
    # prints a claim that is no hit, in the two layouts of the text.
    lead = f'DISPUTED with {FIRST} (name "active customer"): none is preferred.'
    plain = "\n".join(
        [
            "Memory hits:",
            f'  - [{FIRST}] (ns=-) {{"body": "30 days"}} [use: clarify_dispute]',
            f"      - [{SECOND} by=process:sa] {lead} 90 days",
            f'  - [{SALES}] (ns=-) {{"body": "no order"}} [use: validate_lead]',
        ]
    )
    block = "\n\n".join(
        [
            f"[2026-01-02 03:04] [{FIRST}] [use: validate_lead] (definition) 30 days\n"
            f'  - [{SECOND} by=process:sa] BOTH APPLY with {FIRST} (name "active customer"). 90',
            f"[2026-01-02 03:04] [{SALES}] [use: clarify_dispute] (definition) {lead} no order",
        ]
    )
    unresolved = {"next_step": "clarify_dispute", "dispute": "unresolved", "state": "suspected"}
    allowed = {"next_step": "validate_lead", "dispute": "none", "state": "allowed"}
    assert dispute.text_read(plain, FIRST) == unresolved
    assert dispute.text_read(block, FIRST) == allowed
    # A lead on the definition's own line: the other claim is a hit of its own.
    assert dispute.text_read(block, SALES) == unresolved
    # A line that prints no lead and no step, and a key the text does not hold.
    unread = dict.fromkeys(("next_step", "dispute", "state"), "not_recorded")
    assert dispute.text_read(plain, SALES) == {**unread, "next_step": "validate_lead"}
    assert dispute.text_read(plain, WITHHELD) == unread


async def test_without_the_flag_no_search_is_sent_to_the_mcp_endpoint(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and not server.posts
    # The reader searched three times over HTTP, and no search went through a tool.
    assert len(server.ops(ACROSS)) == 3 and not [c for c in server.ops(ACROSS) if c.get("tool")]
    assert not [found for found in result["checks"] if "mcp" in found["name"]]
    for name, *_ in HITS:
        assert sorted(stage(result, name)["hit"]) == ["http"]
    assert "mcp" not in result["reach"]


async def test_reach_lists_the_readers_operations_of_the_case_per_transport(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        code, result = await run_case(kf, tmp_path / "result.json", *OVER_MCP)
    assert code == 0
    reach = result["reach"]
    assert (reach["role"], reach["http"]["stage"], reach["mcp"]["stage"]) == (
        "reporter",
        DISPUTE,
        DISPUTE,
    )
    # Every operation the reader called in the three stages, each once, and answered.
    staged = [c for c in loom.calls if c["stage"] in (DISPUTE, RESOLUTION, REOPEN)]
    sent = {
        t: [c["op"] for c in staged if c["subject"] == REPORTER and bool(c.get("tool")) == t]
        for t in (False, True)
    }
    http = [found["op"] for found in reach["http"]["operations"]]
    assert http == list(dict.fromkeys(sent[False])) and len(http) == 7
    assert {DISPUTES, SEARCH, ACROSS, BEGIN, COMPLETE, RELIANCE} <= set(http)
    assert reach["mcp"]["operations"] == [
        {"op": DISPUTES, "tool": "loom_op", "answered": True},
        {"op": ACROSS, "tool": "loom_search", "answered": True},
    ]
    assert all(
        found == {"op": found["op"], "answered": True} for found in reach["http"]["operations"]
    )
    # No call of the reviewer or the curator is listed: the allow and the writes are theirs.
    others = {c["op"] for c in staged if c["subject"] != REPORTER}
    assert {RESOLVE, SET} <= others and not {RESOLVE, SET} & set(http)

    # A search Loom refuses for the role is listed with its code and fails the stage,
    # over HTTP and over MCP, where it is the stage's second `search.query`.
    for number, transport in ((1, "http"), (2, "mcp")):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[(REOPEN, ACROSS, number)] = coded(403, "AUTH_INSUFFICIENT")
            code, result = await run_case(kf, tmp_path / f"refused-{number}.json", *OVER_MCP)
        ended = stage(result, REOPEN)
        assert code == 1 and ended["status"] == "failed", transport
        assert ended["detail"].endswith("403 AUTH_INSUFFICIENT"), transport
        refused = [f for f in result["reach"][transport]["operations"] if not f["answered"]]
        assert [(found["op"], found["code"]) for found in refused] == [
            (ACROSS, "AUTH_INSUFFICIENT")
        ], transport

    # A dispute read answered 503 is read again: the stage passes, and the operation
    # keeps the code of the call that got no answer.
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        loom.script[(REOPEN, DISPUTES, 1)] = coded(503, "PROJECTION_BEHIND")
        code, result = await run_case(kf, tmp_path / "behind.json")
    assert code == 0 and stage(result, REOPEN)["status"] == "passed"
    behind = [call for call in loom.ops(DISPUTES) if call["stage"] == REOPEN][0]
    assert behind["subject"] == REPORTER
    held = [f for f in result["reach"]["http"]["operations"] if not f["answered"]]
    assert held == [{"op": DISPUTES, "answered": False, "code": "PROJECTION_BEHIND"}]


@pytest.mark.parametrize("op,field", [(SEARCH, "rerank"), (ACROSS, "recipe")])
async def test_a_search_whose_answer_names_a_sent_field_as_ignored_ends_the_stage_unavailable(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str, field: str
) -> None:
    # The stage's first search of each op is the hit read's: the server ran another search.
    body = {"results": [], "memory": {"results": []}, "ignored_args": [field]}
    server.script[(DISPUTE, op, 1)] = answered(**body)
    code, result = await run_case(kf, tmp_path / "result.json")
    ended = stage(result, DISPUTE)
    assert code == 4 and (result["status"], ended["status"]) == ("unavailable", "unavailable")
    assert ended["detail"] == f"{op}: the server ignored {field}"
    assert "hit" not in ended


# ---- what every module of the example keeps --------------------------------------------------


@rows("shared")
async def test_a_dispute_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, row: Row
) -> None:
    await fails(kf, server, tmp_path / "result.json", row)


def test_every_check_of_the_dispute_expected_result_has_a_fault(kf: ModuleType) -> None:
    expected = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())
    checked = {check["name"] for check in expected["result"]["checks"]}
    faulted = set().union(*(row[3] for group in FAULTS.values() for row in group))
    assert faulted == checked
    assert all(check["passed"] for check in expected["result"]["checks"])


async def test_every_op_dispute_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    await run_case(kf, path)
    # The cleanup reads the ledger, its one other op, when a request gets no answer.
    server.script[("erasure.request", 1)] = lost
    await clean(kf, server, path)
    module = kf.sibling(MODULE)
    needs = {**kf.SHARED_NEEDS, **module.NEEDS}
    called = {call["op"] for call in server.calls}
    assert called - {"ops.capabilities"} == set(needs)
    identity = set(server.ops("namespace.list_mine")[0]["body"])
    for op, fields in needs.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        # Every field a call sends beside the identity is one preflight asked for.
        for call in server.ops(op):
            assert set(call["body"]) - identity <= set(fields), op
    # What the entry's readers send for this case is what the entry asks for them.
    shared = [op for op in module.NEEDS if op in kf.NEEDS and op not in (SET, BEGIN, COMPLETE)]
    assert shared and all(set(module.NEEDS[op]) == set(kf.NEEDS[op]) for op in shared)
    assert server.ops("ops.capabilities")


async def test_every_call_of_dispute_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    await clean(kf, server, path)
    run_id = result["run"]["id"]
    sessions = {f"kf-{run_id}-dispute-{name}" for name in ("before-allow", "after-allow")}
    for call in server.calls:
        body, op = call["body"], call["op"]
        if op == "ops.capabilities":
            continue
        own = sessions if op in (BEGIN, COMPLETE) else {"-"}
        assert (body["org"], body["user_id"]) == (ORG, "-") and body["session_id"] in own, op
        assert body["namespace"] in (TEAM, OWN), op
        # An erasure names its scope apart from the identity.
        assert body.get("scope_value", TEAM) in (TEAM, OWN), op
    # Every definition, dispute read, allow and run is of the team namespace.
    for op in (SET, GET, PROMOTE, DISPUTES, RESOLVE, BEGIN, COMPLETE, RELIANCE, SEARCH, ACROSS):
        assert {call["body"]["namespace"] for call in server.ops(op)} == {TEAM}, op
    assert {call["body"]["agent"] for call in server.ops(SET)} == {"-"}
    assert {call["body"]["memory_type"] for call in server.ops(SET)} == {"definition"}


async def test_dispute_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    await run_case(kf, path)
    await clean(kf, server, path)
    needs = {**kf.SHARED_NEEDS, **kf.sibling(MODULE).NEEDS}
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(needs))
    # The copy's read, the two fresh runs and one search in each of the three states.
    searches = [call["body"] for call in server.ops(SEARCH)]
    assert len(searches) == 6
    for body in searches:
        scoped = (body["rerank"], body["namespace_scope"], body["retrieval_budget"])
        assert scoped == ("none", "this", "fast")
        assert body["query"] == "What is an active customer?"
    # The search across sources runs the recipe that calls no model.
    across = [call["body"] for call in server.ops(ACROSS)]
    assert len(across) == 3 and {body["recipe"] for body in across} == {"fast"}


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_dispute_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert stage(result, SETUP)["status"] == "not_run"


AFTER_THE_PROBE = [(SETUP, op, 1) for op in (SET, GET, PROMOTE, LISTED, SEARCH)]
AFTER_THE_PROBE += [(DISPUTE, op, 1) for op in (DISPUTES, LINEAGE, RESOLVE, ACROSS)]
AFTER_THE_PROBE += [(RESOLUTION, op, 1) for op in (BEGIN, SEARCH, COMPLETE, RELIANCE, RESOLVE)]
AFTER_THE_PROBE += [(REOPEN, SET, 1)]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at)) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_dispute_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    server.script[at] = not_routed()
    code, result = await run_case(kf, path)
    ended, op = stage(result, at[0]), at[1]
    assert code == 4 and (result["status"], ended["status"]) == ("unavailable", "unavailable")
    assert ended["detail"].startswith(f"{op} as ") and ended["detail"].endswith("404")
    assert await clean(kf, server, path) == 0
    assert not server.state["rows"] and not server.state["allows"]


async def test_the_default_run_passes_when_only_an_op_of_dispute_is_missing(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    module = kf.sibling(MODULE)
    only = set(module.NEEDS) - set(kf.NEEDS)
    assert only == {DISPUTES, RESOLVE, ACROSS}
    server.lacks_ops |= only
    # A field of the case alone, on an op the default loop calls too.
    assert "sensitivity" in module.NEEDS[SET] and "sensitivity" not in kf.NEEDS[SET]
    server.lacks_fields.add((SET, "sensitivity"))
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_dispute_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def write_lags(loom: ScriptedLoom) -> None:
        # The writer's own read and the reader's dispute read reach a replica that
        # holds the state before the write.
        loom.lag(loom.calls[-1]["subject"], GET, 1)
        loom.lag(REPORTER, DISPUTES, 1)

    for name, count in ((SETUP, 4), (DISPUTE, 3), (REOPEN, 1)):
        for number in range(1, count + 1):
            server.script[(name, SET, number)] = write_lags
    server.script[(SETUP, PROMOTE, 1)] = lambda loom: loom.lag(REVIEWER, LISTED, 1)
    server.script[(RESOLUTION, RESOLVE, 1)] = lambda loom: loom.lag(REPORTER, DISPUTES, 1)
    # A dispute read the server cannot serve yet is one that does not show the write.
    server.script[(RESOLUTION, DISPUTES, 1)] = coded(503, "PROJECTION_BEHIND")
    # A promotion's search document and a search's receipt are written after their call.
    server.search_documents_late = 1
    server.receipts_late = 1
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0, [check for check in result["checks"] if not check["passed"]]
    assert all(reads == 0 for _, reads in server.lagging.values())
    expected = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())
    assert comparable(result, CASE) == expected["result"]
    # No write was sent a second time for a read that lagged.
    assert len(server.ops(SET)) == 8 and len(server.ops(PROMOTE)) == 1
    assert len(server.ops(RESOLVE)) == 2


WRITES = [(SETUP, SET, 1), (SETUP, PROMOTE, 1), (DISPUTE, SET, 2), (RESOLUTION, BEGIN, 1)]
WRITES += [(RESOLUTION, COMPLETE, 1), (RESOLUTION, RESOLVE, 1), (REOPEN, SET, 1)]
# The writes a read settles: the others have no read that names them.
SETTLED = (SET, PROMOTE, RESOLVE)


@pytest.mark.parametrize("at", WRITES, ids=[" ".join(map(str, at)) for at in WRITES])
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_dispute_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: tuple[str, str, int], how: str
) -> None:
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[at] = ends[how]
    code, result = await run_case(kf, tmp_path / "result.json")
    # The server did what a lost or a garbled answer asked, and a read shows it.
    settled = at[1] in SETTLED and how != "a 503"
    assert code == (0 if settled else 1), stage(result, at[0])
    assert stage(result, at[0])["status"] == ("passed" if settled else "failed")
    sent = [
        (call["stage"], call["op"], call["subject"], json.dumps(call["body"], sort_keys=True))
        for call in server.calls
        if call["op"] not in READS
    ]
    assert len(sent) == len(set(sent))
    assert len([call for call in server.calls if (call["stage"], call["op"]) == at[:2]]) <= 4


async def test_a_failure_at_each_call_of_dispute_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_case(kf, tmp_path / "passing.json")
        assert code == 0
    # Each call of a passing run, as the script names it: its stage, its op and its number.
    each: list[tuple[str, str, int]] = []
    for call in passing.calls:
        key = (call["stage"], call["op"])
        each.append((*key, 1 + sum(1 for found in each if found[:2] == key)))
    assert len(each) == len(set(each)) > 40
    assert {(DISPUTE, RESOLVE, 1), (RESOLUTION, RESOLVE, 1), (REOPEN, DISPUTES, 1)} <= set(each)
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_case(kf, path)
            # A dispute read answered 503 is read again, and the retry writes the value
            # the row holds already, so the read after it shows it: the run goes on.
            passes = failing[1] == DISPUTES or failing == (DISPUTE, SET, 1)
            assert (code == 0) == passes and (result["status"] == "passed") == passes, failing
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert not loom.state["rows"] and not loom.state["allows"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_dispute(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_case(kf, path, *OVER_MCP)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err
