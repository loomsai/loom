"""Unit tests of the stage `revoked-access` of the two-source case of the knowledge
factory example: the revoke, the wait for five refusals in a row, the two replies after
it and what the stage compares, over HTTP and with `--transport mcp` over MCP, on a
scripted server. No ClickHouse and no server."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from tests.knowledge_factory_example import EXPECTED, OVERLAYS, comparable, overlaid
from tests.knowledge_factory_scripted import (
    CURATOR,
    MODEL_WRITTEN,
    ORG,
    OWN,
    REPORTER,
    REVIEWER,
    TEAM,
    arguments,
    checks,
    coded,
    lost,
    not_routed,
    patched_example,
    refusal,
    stage,
    tokens,
    tool_refusal,
)
from tests.unit.test_sdk_example_knowledge_factory_two_source import (
    ACROSS,
    BEGIN,
    CASE,
    COMPLETE,
    GET,
    GLOSSARY,
    GRANT,
    LIST,
    MODULE,
    PROCEDURES,
    RELIANCE,
    REPORT,
    REVOKE,
    REVOKED,
    RUN_GET,
    SEARCH,
    SETUP,
    UNAVAILABLE,
    Fault,
    TwoSourceLoom,
    cited,
    clean,
    col,
    filed,
    fresh,
    named,
    run_case,
    run_ids,
    stored,
    uri,
    wrong,
)

FLAG = f"--stage {REVOKED}"
# The two runs the stage opens, by the name each is recorded under, and the two it
# opens over MCP.
RUNS = ("revoked_reader", "revoked_never_granted")
MCP_RUNS = ("revoked_reader_mcp", "revoked_never_granted_mcp")
OVER_MCP = ("--transport", "mcp")
WITHOUT_EVIDENCE = {"part": "threshold", "state": "no_evidence"}
# What the scripted transport answers a `loom_op` call that names a collection the
# caller cannot read, as the stage records it.
SCREENED = {"status": 400, "code": "NAMESPACE_NOT_ACCESSIBLE", "as": "never_granted"}


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> TwoSourceLoom:
    return fresh(kf, monkeypatch)


async def run_stage(kf: ModuleType, path: Path, *flags: str) -> tuple[int, dict[str, Any]]:
    return await run_case(kf, path, "--stage", REVOKED, *flags)


def overlay(kf: ModuleType, transport: str = "http") -> dict[str, Any]:
    """What the flag adds to the case's expected result in a run over `transport`."""
    name = OVERLAYS[CASE][FLAG]
    assert name == kf.sibling(MODULE).FIXTURE_FILES[-1]
    held = json.loads((kf.FIXTURE / name).read_text())
    assert set(held) == {"result", "result_over_mcp"}
    return dict(held["result" if transport == "http" else "result_over_mcp"])


def expected(kf: ModuleType, transport: str = "http") -> dict[str, Any]:
    base = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())["result"]
    return dict(overlaid(base, overlay(kf, transport)))


def tools(loom: TwoSourceLoom, op: str = "") -> list[dict[str, Any]]:
    """The calls the stage sent over MCP, in order: those of `op`, or all of them."""
    return [call for call in loom.calls if call.get("tool") and op in ("", call["op"])]


def staged(loom: TwoSourceLoom, op: str) -> list[dict[str, Any]]:
    """The calls of `op` the stage sent, in order."""
    return [call for call in loom.ops(op) if call["stage"] == REVOKED]


def failed(result: dict[str, Any]) -> set[str]:
    return {name for name, passed in checks(result).items() if not passed}


def served(loom: TwoSourceLoom) -> httpx.Response:
    """Scripted after a read of the revoked collection's document: a process that has
    not read the revoke yet serves it."""
    return httpx.Response(200, json={"found": True, **stored(loom, PROCEDURES)})


def kept(loom: TwoSourceLoom) -> None:
    """Scripted after the revoke: the grant is still enforced as held."""
    loom.state["grants"][col(loom, PROCEDURES)][REPORTER] = "viewer"


# ---- the passing run -------------------------------------------------------------------------


async def test_the_reader_answers_after_the_revoke_as_a_reader_who_never_held_the_grant(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json")
    said = capsys.readouterr().err.splitlines()
    assert code == 0 and comparable(result, CASE) == expected(kf)
    entry = stage(result, REVOKED)
    assert entry["revoked"] == PROCEDURES and isinstance(entry["wait_ms"], int)
    # The report names the part that needs the revoked collection without evidence.
    assert entry["http"]["report"] == [cited("definition", GLOSSARY), WITHOUT_EVIDENCE]
    reports = [json.loads(call["body"]["final_response"]) for call in staged(server, COMPLETE)]
    assert reports[0] == reports[1] and reports[0]["parts"][1] == WITHOUT_EVIDENCE
    for text in (col(server, PROCEDURES), uri(PROCEDURES), "reporting-procedures"):
        assert text not in json.dumps(reports)
    # Each reader's run is recorded under its own name, and nothing is filed under the
    # revoked collection for either.
    ids = [call["body"]["run_id"] for call in staged(server, COMPLETE)]
    assert [result["runs"][name]["run_id"] for name in RUNS] == ids
    assert [call["subject"] for call in staged(server, BEGIN)] == [REPORTER, CURATOR]
    for run_id in ids:
        assert server.read[run_id] == {filed(server, GLOSSARY): {1}}
    assert result["coverage"]["revoked_access"] == {
        "kind": "criterion",
        "exercised": True,
        "gates_qualified": False,
        "transports": ["http"],
    }
    at = said.index("wider_reply: passed")
    assert said[at + 1 : at + 5] == [
        "  http: hits_from_revoked: 0",
        "  http: get: 403 AUTH_INSUFFICIENT, as never granted",
        "  http: receipts_in_revoked: 0",
        "revoked-access: passed",
    ]
    assert said[-2:] == [
        "3 of 28 coverage entries exercised",
        "case two-source: passed; qualified is read from a default run",
    ]


async def test_the_calls_after_the_revoke_name_only_what_each_reader_still_lists(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    _, result = await run_stage(kf, tmp_path / "result.json")
    first, second, _ = named(result)
    ids = [result["runs"][name]["run_id"] for name in RUNS]
    # The reviewer revokes the reader's grant on the second collection of the audience, once.
    revokes = [
        (c["subject"], c["body"]["namespace"], c["body"]["subject"]) for c in staged(server, REVOKE)
    ]
    assert revokes == [(REVIEWER, second, REPORTER)]
    assert REPORTER not in server.state["grants"][second]
    # The wait is the reader's read of that collection's document, five times refused.
    gets = staged(server, GET)
    assert [call["subject"] for call in gets] == [REPORTER] * 6 + [CURATOR]
    assert {(c["body"]["namespace"], c["body"]["source_uri"]) for c in gets} == {
        (second, uri(PROCEDURES))
    }
    # Each reader searches the audience collection its list still shows, under its new
    # run, and then names the revoked collection in a search that carries no label.
    searches = staged(server, SEARCH)
    sent = [(c["subject"], c["body"]["namespace"], c["body"]["namespaces"]) for c in searches]
    assert sent == [
        (REPORTER, first, []),
        (REPORTER, first, [second]),
        (CURATOR, first, []),
        (CURATOR, first, [second]),
    ]
    assert [call["run"] for call in searches] == [ids[0], "", ids[1], ""]
    case = kf.sibling(MODULE).load_case(kf.sibling(MODULE).CASE_FOLDER)
    for call in searches:
        body = call["body"]
        # With one collection `namespaces` is empty, and the scope keeps the search to it.
        assert (body["namespace_scope"], body["rerank"], body["top_k"]) == ("this", "none", 5)
        assert body["query"] == case["questions"][0]["text"]
    # The reviewer reads the receipts: the reader's new run over the collection it
    # searched and the revoked one, and the run before the revoke over the revoked one.
    reads = [
        (c["subject"], c["body"]["run_id"], c["body"]["namespaces"])
        for c in staged(server, RELIANCE)
    ]
    assert reads == [
        (REVIEWER, ids[0], [first, second]),
        (REVIEWER, stage(result, REPORT)["run_id"], [second]),
    ]
    sessions = [f"kf-{result['run']['id']}-two-source-{name.replace('_', '-')}" for name in RUNS]
    assert [call["body"]["session_id"] for call in staged(server, BEGIN)] == sessions
    assert [call["body"]["session_id"] for call in staged(server, COMPLETE)] == sessions


async def test_setup_grants_the_curator_every_collection_but_the_one_revoked(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    _, result = await run_stage(kf, tmp_path / "result.json")
    first, second, third = named(result)
    grants = [(c["body"]["namespace"], c["body"]["subject"]) for c in server.ops(GRANT)]
    # After the reader's three grants, which a run without the stage sends alone.
    assert grants == [
        *((name, REPORTER) for name in named(result)),
        (first, CURATOR),
        (third, CURATOR),
    ]
    assert {(c["subject"], c["stage"], c["body"]["role"]) for c in server.ops(GRANT)} == {
        (REVIEWER, SETUP, "viewer")
    }
    assert server.state["grants"][second] == {REVIEWER: "admin"}
    listed = [call for call in staged(server, LIST) if call["subject"] == CURATOR]
    assert listed and stage(result, SETUP)["status"] == "passed"


async def test_without_the_flag_the_stage_sends_nothing_to_the_mcp_endpoint(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json", "--transport", "http")
    assert code == 0 and comparable(result, CASE) == expected(kf)
    assert not server.posts and not tools(server)
    assert result["coverage"]["revoked_access"]["transports"] == ["http"]
    entry = stage(result, REVOKED)
    assert (
        "mcp" not in entry and entry["not_made"] == [] and not set(MCP_RUNS) & set(result["runs"])
    )
    assert result["reach"] == {"role": "reporter"}


# ---- over MCP --------------------------------------------------------------------------------


async def test_over_mcp_each_reader_answers_from_one_search_of_the_collections_it_is_granted(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json", *OVER_MCP)
    said = capsys.readouterr().err.splitlines()
    assert code == 0 and comparable(result, CASE) == expected(kf, "mcp")
    first, second, third = named(result)
    entry = stage(result, REVOKED)
    assert entry["not_made"] == [] and entry["mcp"]["refused_read"] == SCREENED
    assert entry["mcp"]["report"] == [cited("definition", GLOSSARY), WITHOUT_EVIDENCE]
    # One search before the revoke and one in each reader's run. Each names no namespace
    # and no scope, so the server picks the collections by the caller's grants, and it
    # is the recipe that calls no model.
    searches = tools(server, ACROSS)
    assert [call["subject"] for call in searches] == [REPORTER, REPORTER, CURATOR]
    case = kf.sibling(MODULE).load_case(kf.sibling(MODULE).CASE_FOLDER)
    for call in searches:
        assert call["tool"] == "loom_search" and call["body"] == {
            "org": ORG,
            "agent": call["body"]["agent"],
            "query": case["questions"][0]["text"],
            "recipe": "fast",
            "bodies": "unit",
        }
    # Each reader opens and closes a run of its own through `loom_op`, with one report.
    began = tools(server, BEGIN)
    assert [call["subject"] for call in began] == [REPORTER, CURATOR]
    ids = [call["body"]["run_id"] for call in tools(server, COMPLETE)]
    assert [result["runs"][name]["run_id"] for name in MCP_RUNS] == ids
    reports = [json.loads(call["body"]["final_response"]) for call in tools(server, COMPLETE)]
    assert reports[0] == reports[1] and reports[0]["parts"][1] == WITHOUT_EVIDENCE
    labels = [f"kf-{result['run']['id']}-two-source-{n.replace('_', '-')}" for n in MCP_RUNS]
    assert [call["body"]["session_id"] for call in began] == labels
    assert [call["body"]["session_id"] for call in tools(server, COMPLETE)] == labels
    # Each then reads the revoked collection's document through `loom_op`.
    gets = tools(server, GET)
    assert [(c["subject"], c["tool"], c["body"]["namespace"]) for c in gets] == [
        (REPORTER, "loom_op", second),
        (CURATOR, "loom_op", second),
    ]
    # Every call over MCP stays in the run's org, and names the team namespace or the
    # revoked collection when it names one.
    for call in tools(server):
        assert call["body"]["org"] == ORG and call["stage"] == REVOKED, call["op"]
        assert call["body"].get("namespace", TEAM) in (TEAM, second), call["op"]
    assert {call["op"] for call in tools(server)} == {ACROSS, BEGIN, RUN_GET, COMPLETE, GET}
    # The reviewer reads the receipts of the reader's MCP run over HTTP, naming the
    # collection of the audience the reader still reads and the revoked one.
    reads = [
        (c["subject"], c["body"]["run_id"], c["body"]["namespaces"])
        for c in staged(server, RELIANCE)
    ]
    assert reads[1] == (REVIEWER, ids[0], [first, second]) and len(reads) == 3
    assert result["coverage"]["revoked_access"]["transports"] == ["http", "mcp"]
    # `reach` lists the calls of the reporter's token alone, the refused read with its code.
    reached = result["reach"]["mcp"]
    assert reached["stage"] == REVOKED
    assert [found["op"] for found in reached["operations"]] == [
        *(ACROSS, BEGIN, RUN_GET, COMPLETE, GET)
    ]
    assert reached["operations"][-1] == {
        "op": GET,
        "tool": "loom_op",
        "answered": False,
        "code": "NAMESPACE_NOT_ACCESSIBLE",
    }
    at = said.index("  http: receipts_in_revoked: 0")
    assert said[at + 1 : at + 5] == [
        "  mcp: hits_from_revoked: 0",
        "  mcp: get: 400 NAMESPACE_NOT_ACCESSIBLE, as never granted",
        "  mcp: receipts_in_revoked: 0",
        "revoked-access: passed",
    ]


async def test_each_mcp_run_opens_its_own_session(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json", *OVER_MCP)
    assert code == 0
    # The search before the revoke, the reader's run and the curator's run: three
    # sessions, each named by the run's id, the stage and a number of its own.
    sessions = [f"kf-{result['run']['id']}-{REVOKED}-{number}" for number in (1, 2, 3)]
    opened = [post for post in server.posts if post["envelope"]["method"] == "initialize"]
    assert [post["session"] for post in opened] == sessions
    assert [post["subject"] for post in opened] == [REPORTER, REPORTER, CURATOR]
    held = {name: [c["op"] for c in tools(server) if c["session"] == name] for name in sessions}
    assert held[sessions[0]] == [ACROSS]
    for name in sessions[1:]:
        assert held[name] == [BEGIN, RUN_GET, ACROSS, COMPLETE, RUN_GET, GET]
    # A reader's search is labelled with the run of its own session and no other's.
    assert len({call["run"] for call in tools(server, ACROSS)}) == 3
    # Every post carries the session it belongs to, and a session has one subject.
    for name, subject in zip(sessions, (REPORTER, REPORTER, CURATOR), strict=True):
        assert {post["subject"] for post in server.posts if post["session"] == name} == {subject}
    assert {post["session"] for post in server.posts} == set(sessions)


async def test_reach_holds_no_call_of_the_curators_session(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    # The curator's `run.begin` over MCP is the fourth of the stage, and the only call
    # of that op over MCP the connection does not route.
    server.script[(REVOKED, BEGIN, 4)] = not_routed()
    code, result = await run_stage(kf, tmp_path / "result.json", *OVER_MCP)
    assert code == 4
    assert stage(result, REVOKED)["detail"].startswith("run.begin over MCP as curator: ")
    # `reach` reads the op as the reporter's call ended.
    began = next(found for found in result["reach"]["mcp"]["operations"] if found["op"] == BEGIN)
    assert began == {"op": BEGIN, "tool": "loom_op", "answered": True}


async def test_a_control_passage_not_served_over_mcp_lists_the_mcp_checks_as_not_made(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.wrong.add("an MCP search serves no document")
    code, result = await run_stage(kf, tmp_path / "result.json", *OVER_MCP)
    said = capsys.readouterr().err.splitlines()
    entry = stage(result, REVOKED)
    # The stage passes on what it checked over HTTP, and says what it did not check.
    assert code == 0 and entry["status"] == "passed"
    assert comparable(result, CASE) == {
        **expected(kf),
        "transport": "mcp",
        "stages": [*expected(kf)["stages"][:-1], comparable(entry, CASE)],
        "reach": comparable(result["reach"], CASE),
    }
    made = {check["name"] for check in overlay(kf, "mcp")["checks"]}
    made -= {check["name"] for check in overlay(kf)["checks"]}
    assert len(made) == 9 and {found["check"] for found in entry["not_made"]} == made
    assert {found["reason"] for found in entry["not_made"]} == {"not_served_over_mcp"}
    assert "mcp" not in entry and not set(MCP_RUNS) & set(result["runs"])
    # After the one search the half sends nothing more: its session and that call.
    methods = [post["envelope"]["method"] for post in server.posts]
    assert methods == ["initialize", "tools/call"] and [c["op"] for c in tools(server)] == [ACROSS]
    assert result["coverage"]["revoked_access"] == {
        "kind": "criterion",
        "exercised": True,
        "gates_qualified": False,
        "transports": ["http"],
    }
    assert "  mcp: not made: the search did not serve the passage before the revoke" in said


async def test_equality_is_never_asserted_between_transports(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    # The scripted server refuses the read with another status, another code and
    # another sentence on each transport, and serves another count of hits: over MCP a
    # reader is also served the third collection, which its grants reach.
    code, result = await run_stage(kf, tmp_path / "result.json", *OVER_MCP)
    entry = stage(result, REVOKED)
    assert code == 0 and entry["status"] == "passed"
    assert entry["http"]["refused_read"] == {
        "status": 403,
        "code": "AUTH_INSUFFICIENT",
        "as": "never_granted",
    }
    assert entry["mcp"]["refused_read"] == SCREENED
    assert len(staged(server, SEARCH)) == 4 and len(tools(server, ACROSS)) == 3
    passed = checks(result)
    assert passed["reader_answer_equals_the_never_granted_readers"] is True
    assert passed["mcp_reader_answer_equals_the_never_granted_readers"] is True


async def test_an_mcp_run_that_holds_no_receipt_reads_not_recorded_and_its_check_is_not_made(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.wrong.add("an MCP search writes no receipt")
    code, result = await run_stage(kf, tmp_path / "result.json", *OVER_MCP)
    said = capsys.readouterr().err.splitlines()
    entry = stage(result, REVOKED)
    name = "mcp_no_receipt_in_the_revoked_collection"
    # No receipt at all is not "no receipt under the revoked collection".
    assert code == 0 and entry["status"] == "passed" and name not in checks(result)
    assert entry["not_made"] == [{"check": name, "reason": "not_recorded"}]
    assert entry["mcp"]["receipts_in_revoked"] == "not_recorded"
    assert "  mcp: receipts_in_revoked: not_recorded" in said
    # Every other check of the half was made, and the entry still names the transport.
    assert result["coverage"]["revoked_access"]["transports"] == ["http", "mcp"]
    assert checks(result)["no_receipt_in_the_revoked_collection"] is True


def mcp_faults() -> list[tuple[str, tuple[str, str, int], Fault, set[str]]]:
    """What the server gets wrong in the MCP half, as the call it is scripted after, and
    the checks that must fail on it. The calls over HTTP come first: the reader's run
    over MCP is the third `run.begin` of the stage and its read the eighth."""

    def moved(loom: TwoSourceLoom) -> None:
        loom.state["runs"][run_ids(loom)[-1]]["namespace"] = OWN

    def rewritten(loom: TwoSourceLoom) -> None:
        loom.state["runs"][run_ids(loom)[-1]]["final_response"] = "another text"

    def misfiled(loom: TwoSourceLoom) -> None:
        loom.read[loom.calls[-1]["run"]][filed(loom, PROCEDURES)] = {1}

    out: list[tuple[str, tuple[str, str, int], Fault, set[str]]] = [
        (
            "the search still reads the collection whose grant was revoked",
            (REVOKED, BEGIN, 3),
            wrong("an MCP search reads every collection"),
            {
                "mcp_nothing_of_the_revoked_collection_is_served",
                "mcp_revoked_reader_report_names_the_part_without_evidence",
            },
        ),
        (
            "the reader's read of the revoked collection is served",
            (REVOKED, GET, 8),
            served,
            {"mcp_revoked_reader_refused_on_the_revoked_collection"},
        ),
        (
            "the other reader's read of the revoked collection ends with another code",
            (REVOKED, GET, 9),
            lambda loom: tool_refusal("NAMESPACE_NOT_FOUND"),
            {"mcp_reader_answer_equals_the_never_granted_readers"},
        ),
        (
            # The status and the code equal the reader's: the sentence alone differs.
            "the other reader's read of the revoked collection ends with another sentence",
            (REVOKED, GET, 9),
            lambda loom: tool_refusal(
                "NAMESPACE_NOT_ACCESSIBLE", error="the collection is archived"
            ),
            {"mcp_reader_answer_equals_the_never_granted_readers"},
        ),
        (
            "a receipt of the reader's run is filed under the revoked collection",
            (REVOKED, ACROSS, 2),
            misfiled,
            {"mcp_no_receipt_in_the_revoked_collection"},
        ),
    ]
    for number, name in enumerate(MCP_RUNS, start=3):
        out += [
            (
                f"{name}: the run is opened in another namespace",
                (REVOKED, BEGIN, number),
                moved,
                {f"{name}_run_opened_in_the_team_namespace"},
            ),
            (
                f"{name}: the run keeps another final response",
                (REVOKED, COMPLETE, number),
                rewritten,
                {f"{name}_run_completed_with_the_report"},
            ),
        ]
    return out


MCP_FAULTS = mcp_faults()


@pytest.mark.parametrize(
    "fault,after,change,failing", MCP_FAULTS, ids=[row[0] for row in MCP_FAULTS]
)
async def test_a_check_of_the_mcp_half_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Fault,
    failing: set[str],
) -> None:
    server.script[after] = change
    code, result = await run_stage(kf, tmp_path / "result.json", *OVER_MCP)
    assert failing <= failed(result), fault
    assert (code, stage(result, REVOKED)["status"]) == (1, "failed")
    # No check of the HTTP half fails on it: each half is judged on its own transport.
    assert not failed(result) & {check["name"] for check in overlay(kf)["checks"]}


def test_every_check_of_the_mcp_half_has_a_fault(kf: ModuleType) -> None:
    over, plain = overlay(kf, "mcp"), overlay(kf)
    checked = {check["name"] for check in over["checks"]}
    own = checked - {check["name"] for check in plain["checks"]}
    assert set().union(*(failing for *_, failing in MCP_FAULTS)) == own
    assert all(check["passed"] and check["stage"] == REVOKED for check in over["checks"])
    # A run over MCP makes every check of the run over HTTP, in the same order.
    names = [check["name"] for check in over["checks"]]
    assert [name for name in names if name not in own] == [c["name"] for c in plain["checks"]]
    assert set(over["runs"]) == {*RUNS, *MCP_RUNS}


MCP_AFTER_THE_PROBE = [(REVOKED, ACROSS, 1), (REVOKED, BEGIN, 3), (REVOKED, GET, 8)]


@pytest.mark.parametrize(
    "at", MCP_AFTER_THE_PROBE, ids=[" ".join(map(str, at[1:])) for at in MCP_AFTER_THE_PROBE]
)
async def test_an_op_the_connection_does_not_route_ends_the_stage_unavailable(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    server.script[at] = not_routed()
    code, result = await run_stage(kf, path, *OVER_MCP)
    entry = stage(result, REVOKED)
    # A read of the revoked collection that the connection does not route is no refusal
    # of the reader: it is not compared with the curator's.
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"].startswith(f"{at[1]} over MCP as reporter: ")
    assert entry["detail"].endswith("UNKNOWN_OP") and "mcp" not in entry
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]


# ---- the flag --------------------------------------------------------------------------------


async def test_the_stage_is_refused_with_source_unavailable_and_with_another_case(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    refusals = {
        ("--case", CASE, UNAVAILABLE, GLOSSARY): (
            "argument --stage revoked-access: not taken with --source-unavailable"
        ),
        (): (
            "argument --stage: not a stage of the case correction; valid: recurrence, "
            "use-guidance, stewardship, skill, required-suite, review-policy"
        ),
        ("--case", "dispute"): "argument --stage: the case dispute has no opt-in stage",
    }
    for chosen, line in refusals.items():
        with pytest.raises(SystemExit) as stopped:
            await kf.main(["run", *arguments(path), *names, *chosen, "--stage", REVOKED])
        said = capsys.readouterr().err.splitlines()[-1]
        # Before a client is built, a file is written or a call is sent.
        assert stopped.value.code == 2 and not server.calls and not path.exists()
        assert said.endswith(line)
    # A word that is no stage of the case is refused with the valid name; it may be a token.
    typed = tokens()["curator"]
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", *arguments(path), *names, "--case", CASE, "--stage", typed])
    printed = capsys.readouterr()
    assert stopped.value.code == 2 and typed not in printed.err + printed.out
    assert printed.err.splitlines()[-1].endswith(
        "argument --stage: not a stage of the case two-source; valid: revoked-access"
    )


async def test_help_lists_the_stage_under_the_two_source_case(
    kf: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", "--help"])
    printed = capsys.readouterr().out
    assert stopped.value.code == 0
    stages = [(name, text) for name, text, _ in kf.CASES[CASE].opt_in]
    assert [name for name, _ in stages] == [REVOKED]
    assert f"    --stage {REVOKED}: {stages[0][1]}\n" in printed.partition(f"  {CASE}: ")[2]


async def test_a_run_without_the_stage_reads_its_entry_not_exercised(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and not server.ops(REVOKE)
    assert result["coverage"]["revoked_access"] == {
        "kind": "criterion",
        "exercised": False,
        "gates_qualified": False,
        "needs": f"--case {CASE} {FLAG}",
    }
    # The curator holds no grant on a collection of such a run.
    assert not [call for call in server.ops(GRANT) if call["body"]["subject"] == CURATOR]
    # A run of the default loop names the case with the stage as well.
    assert kf.coverage(kf.DEFAULT_CASE, [])["revoked_access"]["needs"] == f"--case {CASE} {FLAG}"


# ---- the revoke and the wait -----------------------------------------------------------------


@pytest.mark.parametrize("how", ["served", "a 503"])
async def test_one_refusal_does_not_end_the_wait(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, how: str
) -> None:
    # The second read reaches a process that has not read the revoke yet, or gets no
    # usable answer: the count of refusals starts again.
    server.script[(REVOKED, GET, 2)] = (
        served if how == "served" else coded(503, "BACKEND_UNAVAILABLE")
    )
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and checks(result)["reader_read_refused_five_times_in_a_row"] is True
    # One refusal, the read that was not refused, five refusals in a row, and then the
    # read of each reader's reply.
    assert [call["subject"] for call in staged(server, GET)] == [REPORTER] * 8 + [CURATOR]


async def test_a_read_still_served_at_the_end_of_the_wait_fails_the_stage(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    # The answer says the grant went, and the reader's reads are served all the same.
    server.script[(REVOKED, REVOKE, 1)] = kept
    code, result = await run_stage(kf, path)
    entry = stage(result, REVOKED)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"] == "the revoke was not enforced within the wait: 200"
    assert checks(result)["reader_grant_revoked"] is True
    assert failed(result) == {"reader_read_refused_five_times_in_a_row"}
    # The wait is the run's bounded poll, and no reply is made after it.
    assert len(staged(server, GET)) == kf.VISIBILITY_READS and not staged(server, BEGIN)
    assert entry["wait_ms"] is not None and "http" not in entry
    assert await clean(kf, server, path) == 0 and not server.state["collections"]


async def test_a_read_served_after_five_refusals_fails_the_stage(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    # The sixth read is the one of the reader's reply.
    server.script[(REVOKED, GET, 6)] = served
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, REVOKED)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {
        "revoked_reader_refused_on_the_revoked_collection",
        "reader_answer_equals_the_never_granted_readers",
    }
    assert entry["http"]["refused_read"] == {"status": 200, "code": "", "as": "another_answer"}


@pytest.mark.parametrize("revoked", [True, False], ids=["the revoke ran", "the revoke did not run"])
async def test_a_revoke_that_got_no_usable_answer_is_settled_by_the_list_and_never_resent(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, revoked: bool
) -> None:
    # After the server acted, or before it did: no answer arrives either way.
    error = httpx.ReadError("the connection closed before the response")
    server.script[(REVOKED, REVOKE, 1)] = lost if revoked else error
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, REVOKED)
    settled = next(check for check in result["checks"] if check["name"] == "reader_grant_revoked")
    assert len(server.ops(REVOKE)) == 1 and settled["passed"] is revoked
    assert (code, entry["status"]) == ((0, "passed") if revoked else (1, "failed"))
    if not revoked:
        assert entry["detail"] == "grants.revoke: the reader's grant was not revoked"
        # The reader's list was read to the end of the wait, and no read of the document.
        lists = [call for call in staged(server, LIST) if call["subject"] == REPORTER]
        assert len(lists) == kf.VISIBILITY_READS and not staged(server, GET)


@pytest.mark.parametrize("how", ["refused", "not routed"])
async def test_a_revoke_the_server_does_not_take_ends_the_stage_and_is_sent_once(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, how: str
) -> None:
    path = tmp_path / "result.json"
    refused = how == "refused"
    server.script[(REVOKED, REVOKE, 1)] = (
        coded(422, "VALIDATION_FAILED") if refused else not_routed()
    )
    code, result = await run_stage(kf, path)
    entry = stage(result, REVOKED)
    # An op that is missing after a passing probe ends the run `unavailable` at the stage.
    assert (code, entry["status"]) == ((1, "failed") if refused else (4, "unavailable"))
    assert entry["detail"].startswith("grants.revoke as reviewer")
    assert entry["detail"].endswith("422 VALIDATION_FAILED" if refused else "404")
    assert len(server.ops(REVOKE)) == 1 and not staged(server, GET)
    assert "reader_grant_revoked" not in checks(result)
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]


# ---- what is compared ------------------------------------------------------------------------


def differing() -> dict[str, tuple[tuple[str, str, int], Any, str]]:
    """What makes the curator's reply differ from the reader's: the call it is scripted
    at, the answer or the change, and the part of the comparison that then differs."""

    def revised(loom: TwoSourceLoom) -> None:
        stored(loom, GLOSSARY).update(revision=2)

    another = refusal("AUTH_INSUFFICIENT", message="the collection is archived")
    return {
        "the report": ((REVOKED, BEGIN, 2), revised, "report"),
        "the status": ((REVOKED, GET, 7), coded(404, "AUTH_INSUFFICIENT"), "refusals"),
        "the code": ((REVOKED, GET, 7), coded(403, "NAMESPACE_NOT_FOUND"), "refusals"),
        "the message": ((REVOKED, GET, 7), httpx.Response(403, json=another), "refusals"),
        "the search": ((REVOKED, SEARCH, 4), coded(404, "NAMESPACE_NOT_FOUND"), "refusals"),
    }


@pytest.mark.parametrize("what", sorted(differing()))
async def test_an_answer_that_differs_from_the_never_granted_readers_fails_the_stage(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, what: str
) -> None:
    at, change, part = differing()[what]
    server.script[at] = change
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, REVOKED)
    assert code == 1 and entry["status"] == "failed"
    same = next(c for c in result["checks"] if c["name"].startswith("reader_answer_equals"))
    assert (same["passed"], same["detail"]) == (False, part)
    assert failed(result) == {"reader_answer_equals_the_never_granted_readers"}
    # The reader's own read was refused as before: what differs is the other reader's.
    assert entry["http"]["refused_read"] == {
        "status": 403,
        "code": "AUTH_INSUFFICIENT",
        "as": "another_answer",
    }


@pytest.mark.parametrize("word", ["grant", "role"])
async def test_a_refusal_that_names_the_caller_its_run_and_the_collection_compares_equal(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, word: str
) -> None:
    def spelled(noun: str) -> Fault:
        def answer(loom: TwoSourceLoom) -> httpx.Response:
            # The sentence names who asked, for which collection and under which run:
            # each differs between the two readers.
            call = loom.calls[-1]
            said = f"{call['subject']} holds no {noun} on {call['body']['namespace']}"
            said += f" (run {run_ids(loom)[-1]}, org {ORG})"
            return httpx.Response(403, json=refusal("AUTH_INSUFFICIENT", message=said))

        return answer

    server.script[(REVOKED, GET, 6)] = spelled("grant")
    server.script[(REVOKED, GET, 7)] = spelled(word)
    code, result = await run_stage(kf, tmp_path / "result.json")
    # A word of the sentence that is none of those names is compared as it is.
    same = word == "grant"
    assert checks(result)["reader_answer_equals_the_never_granted_readers"] is same
    assert code == (0 if same else 1)


async def test_a_reliance_answer_that_ignored_the_named_namespaces_ends_the_stage_unavailable(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    server.script[(REVOKED, REVOKE, 1)] = wrong("reliance ignores namespaces")
    code, result = await run_stage(kf, path)
    entry = stage(result, REVOKED)
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"] == (
        "run.reliance ignored namespaces: the server read the run's namespace alone"
    )
    # No absence is read from that answer: the receipt check is not made, and none passes.
    assert "no_receipt_in_the_revoked_collection" not in checks(result) and "http" not in entry
    assert len(staged(server, RELIANCE)) == 1
    assert await clean(kf, server, path) == 0 and not server.state["collections"]


def faults() -> list[tuple[str, tuple[str, str, int], Fault, set[str]]]:
    """What the server gets wrong in the stage, as the call it is scripted after, and the
    checks that must fail on it."""

    def also_granted(loom: TwoSourceLoom) -> None:
        loom.state["grants"][col(loom, PROCEDURES)][CURATOR] = "viewer"

    def moved(loom: TwoSourceLoom) -> None:
        loom.state["runs"][run_ids(loom)[-1]]["namespace"] = OWN

    def rewritten(loom: TwoSourceLoom) -> None:
        loom.state["runs"][run_ids(loom)[-1]]["final_response"] = "another text"

    def copied(loom: TwoSourceLoom) -> None:
        # The revoked collection's document, served from a collection the reader reads.
        at = f"{col(loom, GLOSSARY)}|{uri(PROCEDURES)}"
        loom.state["documents"][at] = dict(stored(loom, PROCEDURES))

    def misfiled(loom: TwoSourceLoom) -> None:
        loom.read[run_ids(loom)[-1]][filed(loom, PROCEDURES)] = {1}

    def unfiled(loom: TwoSourceLoom) -> None:
        del loom.read[run_ids(loom)[0]][filed(loom, PROCEDURES)]

    empty = httpx.Response(200, json={"results": [], "embedding_model": "scripted"})
    out: list[tuple[str, tuple[str, str, int], Fault, set[str]]] = [
        (
            "the curator holds a grant on the collection to revoke",
            (SETUP, GET, 3),
            also_granted,
            {"never_granted_reader_lists_every_collection_but_the_one_revoked"},
        ),
        (
            "the revoke answers that no grant was revoked",
            (REVOKED, REVOKE, 1),
            lambda loom: httpx.Response(200, json={"revoked": False, "revoked_at": None}),
            {"reader_grant_revoked"},
        ),
        (
            "the revoke is not enforced on the reader's reads",
            (REVOKED, REVOKE, 1),
            kept,
            {"reader_read_refused_five_times_in_a_row"},
        ),
        (
            "the revoked collection's document is served from another collection",
            (REVOKED, REVOKE, 1),
            copied,
            {"nothing_of_the_revoked_collection_is_served"},
        ),
        (
            "the reader's search that names the revoked collection is served",
            (REVOKED, SEARCH, 2),
            lambda loom: empty,
            {"revoked_reader_refused_on_the_revoked_collection"},
        ),
        (
            "the other reader's read of the revoked collection ends with another code",
            (REVOKED, GET, 7),
            lambda loom: coded(403, "NAMESPACE_NOT_FOUND"),
            {"reader_answer_equals_the_never_granted_readers"},
        ),
        (
            "a receipt of the reader's new run is filed under the revoked collection",
            (REVOKED, SEARCH, 1),
            misfiled,
            {"no_receipt_in_the_revoked_collection"},
        ),
        (
            "the reliance answer of the reader's new run is cut",
            (REVOKED, REVOKE, 1),
            wrong("reliance is truncated"),
            {"no_receipt_in_the_revoked_collection"},
        ),
        (
            "the run before the revoke lists no document of the revoked collection",
            (REVOKED, REVOKE, 1),
            unfiled,
            {"run_before_the_revoke_lists_the_revoked_collections_document"},
        ),
    ]
    for number, name in enumerate(RUNS, start=1):
        out += [
            (
                f"{name}: the run is opened in another namespace",
                (REVOKED, BEGIN, number),
                moved,
                {f"{name}_run_opened_in_the_team_namespace"},
            ),
            (
                f"{name}: the run keeps another final response",
                (REVOKED, COMPLETE, number),
                rewritten,
                {f"{name}_run_completed_with_the_report"},
            ),
        ]
    out.append(
        (
            "the reader's search serves no passage that holds the definition's quote",
            (REVOKED, BEGIN, 1),
            lambda loom: stored(loom, GLOSSARY).update(content="# Metrics glossary"),
            {"revoked_reader_report_names_the_part_without_evidence"},
        )
    )
    return out


FAULTS = faults()


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_check_of_the_stage_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Fault,
    failing: set[str],
) -> None:
    server.script[after] = change
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert failing <= failed(result), fault
    assert (code, stage(result, REVOKED)["status"]) == (1, "failed")
    # The two replies before the stage are as in a run without it.
    assert [stage(result, name)["status"] for name in (SETUP, REPORT)] == ["passed", "passed"]


def test_every_check_of_the_stages_expected_result_has_a_fault(kf: ModuleType) -> None:
    over = overlay(kf)
    assert stage(over, REVOKED)["not_made"] == []
    checked = {check["name"] for check in over["checks"]}
    assert set().union(*(failing for *_, failing in FAULTS)) == checked
    assert all(check["passed"] and check["stage"] == REVOKED for check in over["checks"])
    assert [entry["stage"] for entry in over["stages"]] == [REVOKED] and set(over["runs"]) == set(
        RUNS
    )


# ---- what every module of the example keeps --------------------------------------------------


async def test_every_call_of_the_stage_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_stage(kf, path)
    sent = [call for call in server.calls if call["stage"] == REVOKED]
    assert await clean(kf, server, path) == 0
    first, second, third = named(result)
    sessions = {f"kf-{result['run']['id']}-two-source-{name.replace('_', '-')}" for name in RUNS}
    for call in sent:
        body, op = call["body"], call["op"]
        own = sessions if op in (BEGIN, COMPLETE) else {"-"}
        assert (body["org"], body["user_id"]) == (ORG, "-") and body["session_id"] in own, op
        assert body["namespace"] in {TEAM, first, second, third}, op
        assert set(body.get("namespaces", [])) <= {first, second}, op
    assert {call["op"] for call in sent} == {
        *(LIST, REVOKE, GET, BEGIN, RUN_GET, SEARCH, COMPLETE, RELIANCE)
    }
    # The stage calls no op that a model writes for, and the third collection is named
    # by no call of it beside the lists.
    assert not MODEL_WRITTEN & {call["op"] for call in sent}
    assert third not in [call["body"]["namespace"] for call in sent]
    # The revoked collection is named by the reviewer and by each reader's refused calls.
    subjects = {call["subject"] for call in sent if call["body"]["namespace"] == second}
    assert subjects == {REVIEWER, REPORTER, CURATOR}
    # The cleanup then leaves nothing: the collections, their documents and the runs.
    assert not server.state["collections"] and not server.state["documents"]
    assert not server.state["runs"]


# The first call of each op in the stage, and the two calls of the reader that name the
# revoked collection after the wait: its second search and its sixth read.
AFTER_THE_PROBE = [
    (REVOKED, op, 1) for op in (LIST, GET, BEGIN, RUN_GET, SEARCH, COMPLETE, RELIANCE)
] + [(REVOKED, SEARCH, 2), (REVOKED, GET, 6)]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at[1:])) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_the_stage_missing_after_a_passing_probe_ends_unavailable_at_the_stage(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    server.script[at] = not_routed()
    code, result = await run_stage(kf, path)
    entry = stage(result, REVOKED)
    # A read of the revoked collection that the build does not route is no refusal of
    # the reader: it is not counted in the wait and not compared with the curator's.
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"].startswith(f"{at[1]} as ") and entry["detail"].endswith("404")
    assert "http" not in entry
    # The file lists every collection the run created, for `cleanup`.
    assert set(server.state["collections"]) <= set(result["run"]["collections"])
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]


async def test_the_stage_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    def revoke_lags(loom: TwoSourceLoom) -> None:
        # The reader's list still shows the revoked collection once, and the first
        # reliance read that is admitted lists no receipt yet.
        loom.lag(REPORTER, LIST, 1)
        loom.receipts_late = 1

    def run_lags(loom: TwoSourceLoom) -> None:
        # A reader's first read of a run it opened or closed holds the run as it was.
        loom.lag(loom.calls[-1]["subject"], RUN_GET, 1)

    server.script[(REVOKED, REVOKE, 1)] = revoke_lags
    for number in (1, 2):
        server.script[(REVOKED, BEGIN, number)] = run_lags
        server.script[(REVOKED, COMPLETE, number)] = run_lags
    # Each reader's labelled search and the reviewer's first reliance read reach a
    # process that does not hold the caller's grants yet. The curator's labelled search
    # is the fourth: the reader's was sent twice before its search that is refused.
    for number in (1, 4):
        server.script[(REVOKED, SEARCH, number)] = coded(403, "AUTH_INSUFFICIENT")
    server.script[(REVOKED, RELIANCE, 1)] = coded(403, "AUTH_INSUFFICIENT")
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and stage(result, REVOKED)["status"] == "passed"
    assert all(reads == 0 for _, reads in server.lagging.values())
    # One more call for each lag: two reads of each run after each of its writes, each
    # reader's search sent twice beside its refused one, the reader's list read twice,
    # and the refused and the empty reliance reads beside the two that list.
    assert len(staged(server, RUN_GET)) == 8 and len(staged(server, SEARCH)) == 6
    assert len([call for call in staged(server, LIST) if call["subject"] == REPORTER]) == 2
    assert len(staged(server, RELIANCE)) == 4
    # No write is sent a second time for a read that lagged.
    assert (len(staged(server, BEGIN)), len(staged(server, COMPLETE))) == (2, 2)
    assert len(staged(server, REVOKE)) == 1


def without_the_grants_of_setup(loom: TwoSourceLoom, subject: str, reads: int = 1) -> None:
    """The next `reads` lists of `subject` reach a process that does not hold the grants
    of `setup` yet: each shows no collection of the run, the revoked one included."""
    creators = {name: {REVIEWER: "admin"} for name in loom.state["collections"]}
    loom.lagging[(subject, LIST)] = [{**loom.state, "grants": creators}, reads]


def without_the_revoke(loom: TwoSourceLoom, subject: str, reads: int = 1) -> None:
    """The next `reads` lists of `subject` reach a process that has not read the revoke:
    each still shows the revoked collection."""
    revoked = col(loom, PROCEDURES)
    held = {**loom.state["grants"], revoked: {**loom.state["grants"][revoked], subject: "viewer"}}
    loom.lagging[(subject, LIST)] = [{**loom.state, "grants": held}, reads]


# Each reader's lists in a stage without a lag: the reader's before its reply, and the
# curator's at the start of the stage and before its reply.
LISTS = [(1, REPORTER, 1), (2, CURATOR, 2)]


@pytest.mark.parametrize("number,subject,lists", LISTS, ids=RUNS)
async def test_a_reply_waits_for_a_list_that_shows_what_its_reader_still_reads(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    number: int,
    subject: str,
    lists: int,
) -> None:
    # The list after the reader's `run.begin` is the one its reply searches from.
    server.script[(REVOKED, BEGIN, number)] = lambda loom: without_the_grants_of_setup(
        loom, subject
    )
    code, result = await run_stage(kf, tmp_path / "result.json")
    # A list without the revoked collection that lacks the others shows no revoke: the
    # reply is made from the next one, and is the reply of a run without the lag.
    assert code == 0 and comparable(result, CASE) == expected(kf)
    assert all(reads == 0 for _, reads in server.lagging.values())
    listed = [call for call in staged(server, LIST) if call["subject"] == subject]
    assert len(listed) == lists + 1
    first = named(result)[0]
    labelled = [call for call in staged(server, SEARCH) if call["run"]]
    assert [(c["subject"], c["body"]["namespace"]) for c in labelled] == [
        (REPORTER, first),
        (CURATOR, first),
    ]


# A list that shows something else to the end of the wait: the reader it is scripted for,
# by the number of its run, and what the list shows.
SPENT = {
    "the reader still lists the revoked collection": (1, without_the_revoke),
    "the reader lists no collection": (1, without_the_grants_of_setup),
    "the curator lists no collection": (2, without_the_grants_of_setup),
}


@pytest.mark.parametrize("how", sorted(SPENT))
async def test_a_reply_whose_list_wait_is_spent_fails_the_stage_before_its_search(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, how: str
) -> None:
    path = tmp_path / "result.json"
    number, lagging = SPENT[how]
    subject, role = ((REPORTER, "reporter"), (CURATOR, "curator"))[number - 1]
    server.script[(REVOKED, BEGIN, number)] = lambda loom: lagging(
        loom, subject, kf.VISIBILITY_READS
    )
    code, result = await run_stage(kf, path)
    entry = stage(result, REVOKED)
    assert (code, entry["status"]) == (1, "failed")
    assert entry["detail"] == (
        f"not_visible_in_time: the collections as the {role} lists them after the revoke"
    )
    # The list was read to the end of the wait, beside the curator's at the start of
    # the stage, and that reader sent no search: none names the revoked collection
    # under a run.
    lists = [call for call in staged(server, LIST) if call["subject"] == subject]
    assert len(lists) == kf.VISIBILITY_READS + number - 1
    assert not [call for call in staged(server, SEARCH) if call["subject"] == subject]
    assert not [call for call in staged(server, COMPLETE) if call["subject"] == subject]
    assert not failed(result) and "http" not in entry
    assert await clean(kf, server, path) == 0 and not server.state["collections"]


async def test_a_list_that_lags_does_not_settle_a_revoke_that_got_no_usable_answer(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    # The revoke did not run, and the reader's first list after it lacks every collection.
    server.script[(REVOKED, LIST, 1)] = lambda loom: without_the_grants_of_setup(loom, REPORTER)
    server.script[(REVOKED, REVOKE, 1)] = httpx.ReadError("the connection closed")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, REVOKED)
    assert (code, entry["status"]) == (1, "failed")
    assert entry["detail"] == "grants.revoke: the reader's grant was not revoked"
    assert failed(result) == {"reader_grant_revoked"}
    # The list was read to the end of the wait, and no read of the document followed.
    lists = [call for call in staged(server, LIST) if call["subject"] == REPORTER]
    assert len(lists) == kf.VISIBILITY_READS and not staged(server, GET)
    assert len(staged(server, REVOKE)) == 1


@pytest.mark.parametrize("number", [1, 2], ids=RUNS)
async def test_a_run_begin_of_the_stage_that_got_no_usable_answer_fails_it_and_is_never_resent(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, number: int
) -> None:
    path = tmp_path / "result.json"
    server.script[(REVOKED, BEGIN, number)] = lost
    code, result = await run_stage(kf, path)
    entry = stage(result, REVOKED)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"].startswith(f"run.begin as {('reporter', 'curator')[number - 1]}")
    # No run id was read: no second `run.begin` of that reader, and no run recorded for it.
    assert len(staged(server, BEGIN)) == number and RUNS[number - 1] not in result["runs"]
    assert await clean(kf, server, path) == 0 and not server.state["runs"]


@pytest.mark.parametrize("number", [1, 2], ids=RUNS)
@pytest.mark.parametrize("closed", [True, False], ids=["the run closed", "the run did not close"])
async def test_a_run_complete_of_the_stage_that_got_no_usable_answer_is_settled_by_run_get(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, number: int, closed: bool
) -> None:
    # After the server acted, or before it did: no answer arrives either way.
    error = httpx.ReadError("the connection closed before the response")
    server.script[(REVOKED, COMPLETE, number)] = lost if closed else error
    code, result = await run_stage(kf, tmp_path / "result.json")
    name = f"{RUNS[number - 1]}_run_completed_with_the_report"
    settled = next(check for check in result["checks"] if check["name"] == name)
    # Each reader's `run.complete` is sent once, whatever became of its answer.
    assert len(staged(server, COMPLETE)) == 2 and settled["passed"] is closed
    assert settled["detail"].startswith("run.complete got no usable answer")
    assert (code, stage(result, REVOKED)["status"]) == ((0, "passed") if closed else (1, "failed"))
    assert failed(result) == (set() if closed else {name})


@pytest.mark.parametrize("transport", ["http", "mcp"])
async def test_no_token_reaches_the_result_or_a_stream_with_the_stage(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    transport: str,
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path, "--transport", transport)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err


async def test_a_failure_at_each_call_of_the_stage_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_stage(kf, tmp_path / "passing.json")
        assert code == 0
    # Each call of the stage in a passing run, as the script names it: its op and its number.
    each: list[tuple[str, str, int]] = []
    for call in passing.calls:
        if call["stage"] == REVOKED:
            each.append(
                (REVOKED, call["op"], 1 + sum(1 for found in each if found[1] == call["op"]))
            )
    assert len(each) == len(set(each)) >= 25
    assert {(REVOKED, REVOKE, 1), (REVOKED, GET, 7), (REVOKED, RELIANCE, 2)} <= set(each)
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_stage(kf, path)
            # A read of the wait that got no usable answer starts the count again, and
            # the wait still ends inside the poll: every other call fails the run.
            waited = failing[1] == GET and failing[2] <= 5
            assert (code == 0) is waited, failing
            assert set(loom.state["collections"]) <= set(result["run"].get("collections", []))
            assert await clean(kf, loom, path) == 0, failing
            assert not loom.state["collections"] and not loom.state["documents"], failing
