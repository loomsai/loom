"""Unit tests of `run --transport mcp` of the knowledge factory example: the stage
`mcp_run`, which repeats the fresh run over MCP by operation name with the reader's
token, the `reach` the result records per transport, the revision the two runs were
served and the repeated report, on a scripted server. No ClickHouse and no server."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from loom.transport import Transport

from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid
from tests.knowledge_factory_scripted import (
    MCP_PATH,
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
    error_frame,
    follow_stages,
    garbled,
    lean,
    lost,
    misses,
    not_routed,
    patched_example,
    rate_limited,
    read,
    recorded_waits,
    run,
    scripted_server,
    session_run,
    stage,
    tokens,
    tool_refusal,
)

MODULE = "knowledge_factory_mcp.py"
STAGE, FRESH = "mcp_run", "run_2"
OVER_MCP = ("--transport", "mcp")
BEGIN, COMPLETE, RUN_GET, RELIANCE = "run.begin", "run.complete", "run.get", "run.reliance"
SEARCH, GET = "search.query", "memory.get"
SUBMIT, REPORT_GET, REPORT_LIST = (
    f"knowledge.reports.{name}" for name in ("submit", "get", "list")
)
# The calls of one passing stage over MCP, in order, and the two it sends over HTTP.
SESSION = [BEGIN, SEARCH, GET, GET, COMPLETE, RELIANCE, RUN_GET, SUBMIT, REPORT_GET]
OVER_HTTP = [RUN_GET, REPORT_LIST]
WRITES = (BEGIN, COMPLETE, SUBMIT)
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id"}
ONE_REVISION = "one_revision_on_both_transports"
ANSWERED = "mcp_every_operation_answered"
ONE_REPORT = "one_report_for_the_definition_after_the_mcp_stage"
Fault = Callable[[ScriptedLoom], Any]
# A scripted answer, made anew for each test that sends it.
Made = Callable[[], httpx.Response]


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def mcp() -> ModuleType:
    return load_example(MODULE)


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch) -> ScriptedLoom:
    loom = scripted_server(patch)
    follow_stages(kf, loom, patch)
    return loom


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ScriptedLoom:
    return fresh(kf, monkeypatch)


async def run_mcp(kf: ModuleType, path: Path) -> tuple[int, dict[str, Any]]:
    return await run(kf, path, flags=OVER_MCP)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path) -> int:
    loom.stage = "cleanup"
    return await cleanup(kf, path)


def over_mcp(loom: ScriptedLoom, op: str = "") -> list[dict[str, Any]]:
    """The calls a tool carried, all of them or those of `op`."""
    return [call for call in loom.calls if call.get("tool") and op in ("", call["op"])]


def staged(loom: ScriptedLoom, op: str) -> list[dict[str, Any]]:
    """The calls of `op` the stage sent, over either transport."""
    return [call for call in loom.ops(op) if call["stage"] == STAGE]


def wrong(what: str) -> Fault:
    """Scripted after a call: from here on the server gets `what` wrong."""
    return lambda loom: loom.wrong.add(what)


def answered(**body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def reached(result: dict[str, Any], transport: str) -> list[dict[str, Any]]:
    return list(result["reach"][transport]["operations"])


# ---- the passing run -------------------------------------------------------------------


async def test_the_mcp_result_equals_the_expected_document(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run_mcp(kf, tmp_path / "result.json")
    printed = capsys.readouterr()
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())["result"]
    name = OVERLAYS[kf.DEFAULT_CASE]["--transport mcp"]
    assert (name,) == load_example(MODULE).FIXTURE_FILES
    over = json.loads((kf.FIXTURE / name).read_text())["result"]
    assert code == 0 and result["status"] == "passed"
    assert comparable(result) == overlaid(expected, over)
    assert json.loads(printed.out) == result
    assert printed.err.splitlines()[-1] == "16 of 28 coverage entries exercised; qualified: true"
    assert result["qualified"] is True and expected["qualified"] is True
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, STAGE]
    # The overlay holds what the flag adds and nothing the default result holds as is.
    assert over["transport"] == "mcp" and expected["transport"] == "http"
    assert [entry["stage"] for entry in over["stages"]] == [STAGE]
    assert {check["stage"] for check in over["checks"]} == {STAGE}
    assert list(over["reach"]) == ["mcp"] and list(over["runs"]) == [STAGE]
    assert list(over["coverage"]) == ["mcp_path"]


async def test_the_mcp_stage_calls_each_operation_by_name_on_the_mcp_endpoint(
    kf: ModuleType, mcp: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 0 and entry["status"] == "passed"
    hello, *calls = server.posts
    # One session of the reader: every post carries its id, the first one included,
    # and the requests are numbered from 1.
    assert {(post["stage"], post["subject"]) for post in server.posts} == {(STAGE, REPORTER)}
    assert {post["session"] for post in server.posts} == {entry["mcp_session_id"]}
    envelopes = [post["envelope"] for post in server.posts]
    assert [sent["id"] for sent in envelopes] == list(range(1, len(SESSION) + 2))
    assert {sent["jsonrpc"] for sent in envelopes} == {"2.0"}
    assert (hello["envelope"]["method"], hello["envelope"]["params"]) == (
        "initialize",
        {"protocolVersion": mcp.PROTOCOL, "capabilities": {}, "clientInfo": mcp.CLIENT},
    )
    assert entry["protocol_version"] == mcp.PROTOCOL == "2025-06-18"
    assert {post["envelope"]["method"] for post in calls} == {"tools/call"}
    named = []
    for post in calls:
        params = post["envelope"]["params"]
        assert set(params) == {"name", "arguments"}
        if params["name"] == "loom_search":
            # The search tool takes the search's own arguments and names no operation.
            assert "op" not in params["arguments"]
            named.append(SEARCH)
        else:
            assert params["name"] == "loom_op" and set(params["arguments"]) == {"op", "arguments"}
            named.append(params["arguments"]["op"])
    assert named == SESSION == [call["op"] for call in over_mcp(server)]
    # Beside the session the stage sends two calls over HTTP: the reader's read of the
    # fresh run's record and the reviewer's list of the reports.
    plain = [call for call in server.calls if call["stage"] == STAGE and not call.get("tool")]
    assert [(call["op"], call["subject"]) for call in plain] == [
        (RUN_GET, REPORTER),
        (REPORT_LIST, REVIEWER),
    ]
    assert plain[0]["body"]["run_id"] == result["runs"][FRESH]["run_id"]


async def test_the_mcp_run_reads_the_procedure_and_the_preference(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_mcp(kf, tmp_path / "result.json")
    agent = kf.Factory.AGENTS["reporter"]
    procedure, preference = (call["body"] for call in over_mcp(server, GET))
    shared = {"org": ORG, "namespace": TEAM, "agent": "-"}
    assert procedure == {**shared, "memory_key": kf.Factory.PROCEDURE_KEY}
    own = {"org": ORG, "namespace": OWN, "agent": agent}
    assert preference == {**own, "memory_key": kf.Factory.PERSONAL_KEY}
    # The run is opened and closed under one session name, and reports what it used.
    name = f"kf-{result['run']['id']}-mcp-run"
    began, closed = over_mcp(server, BEGIN)[0]["body"], over_mcp(server, COMPLETE)[0]["body"]
    team = {"org": ORG, "namespace": TEAM, "agent": agent, "session_id": name}
    assert began == {**team, "goal": kf.Factory.GOAL}
    used = [kf.Factory.DEFINITION_KEY, kf.Factory.PROCEDURE_KEY]
    held = result["runs"][STAGE]
    assert closed == {
        **team,
        "run_id": held["run_id"],
        "status": "completed",
        "outcome": "none",
        "memories_used": used,
    }
    # The report is the fresh run's, written from what the session served.
    assert code == 0 and held["report"] == result["runs"][FRESH]["report"]
    assert held["numbers"] == result["runs"][FRESH]["numbers"] == "week-2"
    assert held["run_id"] != result["runs"][FRESH]["run_id"]
    assert server.state["runs"][held["run_id"]]["status"] == "completed"
    assert checks(result)["mcp_report_equals_the_fresh_runs"] is True


async def test_the_search_is_scoped_to_the_team_namespace_and_the_fast_recipe(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_mcp(kf, tmp_path / "result.json")
    (search,) = over_mcp(server, SEARCH)
    assert search["tool"] == "loom_search" and search["body"] == {
        "org": ORG,
        "namespace": TEAM,
        "agent": kf.Factory.AGENTS["reporter"],
        "query": kf.Factory.QUESTION,
        "namespace_scope": "this",
        "recipe": "fast",
        "bodies": "unit",
    }
    served = stage(result, STAGE)["served"]
    assert code == 0 and (served["governed"], served["text_equals_approved"]) == (True, True)
    assert checks(result)["mcp_run_first_result_governed"] is True
    assert checks(result)["mcp_run_served_text_equals_approved"] is True


async def test_reach_lists_the_fresh_runs_operations_per_transport_and_nothing_of_the_reviewer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_mcp(kf, tmp_path / "result.json")
    reach = result["reach"]
    assert code == 0 and list(reach) == ["role", "http", "mcp"] and reach["role"] == "reporter"
    assert (reach["http"]["stage"], reach["mcp"]["stage"]) == (FRESH, STAGE)
    # Each operation once, in the order of its first call, with the tool that carried it.
    tools = {SEARCH: "loom_search"}
    assert reached(result, "mcp") == [
        {"op": op, "tool": tools.get(op, "loom_op"), "answered": True}
        for op in dict.fromkeys(SESSION)
    ]
    sent = [c["op"] for c in server.calls if (c["stage"], c["subject"]) == (FRESH, REPORTER)]
    assert reached(result, "http") == [{"op": op, "answered": True} for op in dict.fromkeys(sent)]
    assert {"run.begin", "memory.search", "run.complete", "run.reliance"} <= set(sent)
    # Nothing of another role or of another stage: the reviewer's list of the reports
    # and its grade of the fresh run, and the reader's HTTP read inside the MCP stage.
    listed = {found["op"] for name in ("http", "mcp") for found in reached(result, name)}
    assert REPORT_LIST not in listed and "run.grade" not in listed
    assert RUN_GET not in {found["op"] for found in reached(result, "http")}
    # The reader lists reports in the report stage only, which no reach entry covers.
    assert server.ops(REPORT_LIST, REVIEWER)
    assert {call["stage"] for call in server.ops(REPORT_LIST, REPORTER)} == {"report"}


async def test_each_mcp_run_opens_its_own_session(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = []
    for number in (1, 2):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            code, result = await run_mcp(kf, tmp_path / f"result-{number}.json")
            assert code == 0
            (session,) = {post["session"] for post in loom.posts}
            assert session == f"kf-{result['run']['id']}-{STAGE}-1"
            assert session == stage(result, STAGE)["mcp_session_id"]
            sessions.append(session)
    assert len(set(sessions)) == 2


async def test_a_run_without_the_flag_sends_nothing_to_the_mcp_endpoint(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and not server.posts and not over_mcp(server)
    assert result["transport"] == "http" and list(result["reach"]) == ["role", "http"]
    assert STAGE not in [entry["stage"] for entry in result["stages"]]
    assert STAGE not in result["runs"] and not server.ops(SEARCH)
    assert result["coverage"]["mcp_path"] == {
        "kind": "criterion",
        "exercised": False,
        "gates_qualified": False,
        "needs": "--transport mcp",
    }


async def test_a_transport_that_is_not_accepted_is_refused_with_the_valid_names(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    typed = tokens()["curator"]
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", *arguments(path), *names, "--transport", typed])
    printed = capsys.readouterr()
    assert stopped.value.code == 2 and not server.calls and not server.posts
    assert not path.exists()
    assert printed.err.splitlines()[-1].endswith(
        "argument --transport: not a transport; valid: http, mcp"
    )
    # The word typed may be a token: no stream holds it.
    assert typed not in printed.err + printed.out
    assert kf.TRANSPORTS == ("http", "mcp")


# ---- how an MCP answer is read ---------------------------------------------------------


@pytest.mark.parametrize(
    "refused,text",
    [
        (lambda: coded(403, "AUTH_INSUFFICIENT"), "403 AUTH_INSUFFICIENT"),
        (lambda: tool_refusal("OP_NOT_ON_MCP"), "400 OP_NOT_ON_MCP"),
    ],
    ids=["the role", "an operation MCP does not serve"],
)
async def test_an_operation_the_role_cannot_reach_is_listed_and_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, refused: Made, text: str
) -> None:
    server.script[(STAGE, COMPLETE, 1)] = refused()
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert entry["detail"] == f"{COMPLETE} over MCP as reporter: {text}"
    # The operations before it were answered, it is listed with its code, and nothing
    # after it was sent.
    *before, last = reached(result, "mcp")
    assert [found["op"] for found in before] == [BEGIN, SEARCH, GET]
    assert all(found["answered"] is True and "code" not in found for found in before)
    code_named = text.split()[1]
    assert last == {"op": COMPLETE, "tool": "loom_op", "answered": False, "code": code_named}
    missed = next(check for check in result["checks"] if check["name"] == ANSWERED)
    assert (missed["passed"], missed["detail"]) == (False, f"{COMPLETE}: {code_named}")
    assert len(staged(server, COMPLETE)) == 1 and not staged(server, RELIANCE)


# The stage's first `run.get` and its list of the reports go over HTTP.
NOT_ROUTED = [
    *(((STAGE, op, 1), "refused") for op in dict.fromkeys(SESSION) if op != RUN_GET),
    ((STAGE, GET, 2), "refused"),
    ((STAGE, RUN_GET, 2), "refused"),
    ((STAGE, RUN_GET, 1), "over http"),
    ((STAGE, REPORT_LIST, 1), "over http"),
    ((STAGE, MCP_PATH, 1), "no endpoint"),
]


@pytest.mark.parametrize("at,how", NOT_ROUTED, ids=[" ".join(map(str, at)) for at, _ in NOT_ROUTED])
async def test_an_operation_the_connection_does_not_route_ends_the_stage_unavailable(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: tuple[str, str, int], how: str
) -> None:
    path = tmp_path / "result.json"
    # `loom_op` names an operation it does not route in a result with the error flag;
    # an endpoint or an HTTP operation the build lacks is a 404 without a code.
    server.script[at] = tool_refusal("UNKNOWN_OP") if how == "refused" else not_routed()
    code, result = await run_mcp(kf, path)
    entry, op = stage(result, STAGE), at[1]
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    if how == "no endpoint":
        assert entry["detail"] == "initialize over MCP as reporter: 404"
        assert len(server.posts) == 1 and "mcp" not in result["reach"]
    elif how == "over http":
        assert entry["detail"].startswith(f"{op} as ") and entry["detail"].endswith("404")
    else:
        assert entry["detail"] == f"{op} over MCP as reporter: 400 UNKNOWN_OP"
        last = reached(result, "mcp")[-1]
        assert last == {"op": op, "tool": last["tool"], "answered": False, "code": "UNKNOWN_OP"}
    # The loop before the stage passed, and `cleanup` finishes what the run created.
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    assert await clean(kf, server, path) == 0 and read(path)["cleanup"] == "completed"


@pytest.mark.parametrize(
    "refused,text",
    [
        (lambda: coded(409, "PRECONDITION_FAILED"), "409 PRECONDITION_FAILED"),
        (lambda: coded(422, "VALIDATION_FAILED"), "422 VALIDATION_FAILED"),
        (lambda: tool_refusal("INVALID_ARGUMENTS"), "400 INVALID_ARGUMENTS"),
    ],
    ids=["409", "422", "no status"],
)
async def test_a_tool_result_with_the_error_flag_is_read_as_a_refusal_with_its_code(
    kf: ModuleType,
    mcp: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    refused: Made,
    text: str,
) -> None:
    server.script[(STAGE, SUBMIT, 1)] = refused()
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"] == f"{SUBMIT} over MCP as reporter: {text}"
    assert reached(result, "mcp")[-1] == {
        "op": SUBMIT,
        "tool": "loom_op",
        "answered": False,
        "code": text.split()[1],
    }
    assert len(staged(server, SUBMIT)) == 1 and len(server.state["reports"]) == 1
    # The reading itself: the structured content is the answer, and with the error flag
    # the refusal, whose status is the content's when it is a 4xx and 400 otherwise.
    body = {"code": "RATE_LIMITED", "status": 429, "retry_after_s": 2}
    read_as = mcp.tool_answer(kf, kf.Answer({"structuredContent": body, "isError": True}, 200))
    assert (read_as.status, read_as.code, read_as.detail, read_as.data) == (
        429,
        "RATE_LIMITED",
        body,
        {},
    )
    assert read_as.refused and not read_as.denied
    for status in (None, 200, 503, True, "403"):
        other = {"structuredContent": {"code": "X", "status": status}, "isError": True}
        assert mcp.tool_answer(kf, kf.Answer(other, 200)).status == 400
    plain = mcp.tool_answer(kf, kf.Answer({"structuredContent": {"found": True}}, 200))
    assert (plain.status, plain.data) == (200, {"found": True})
    assert mcp.tool_answer(kf, kf.Answer({"content": []}, 200)).data == {}


@pytest.mark.parametrize(
    "frame,text",
    [
        (lambda: error_frame(), "JSONRPC_-32603"),
        (
            lambda: error_frame(-32000, code="BACKEND_UNAVAILABLE", status=503),
            "503 BACKEND_UNAVAILABLE",
        ),
        (lambda: coded(503, "BACKEND_UNAVAILABLE"), "503 BACKEND_UNAVAILABLE"),
        (lambda: coded(401, "AUTH_INVALID"), "AUTH_INVALID"),
        (lambda: error_frame(-32000, code="RATE_LIMITED", status=429), "RATE_LIMITED"),
    ],
    ids=[
        "no data",
        "a 503 in the data",
        "a 503 of the operation",
        "a 401 of the operation",
        "the limiter's code in the data",
    ],
)
@pytest.mark.parametrize("op", WRITES)
async def test_a_json_rpc_error_frame_is_no_usable_answer_and_its_write_is_not_resent(
    kf: ModuleType,
    mcp: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    op: str,
    frame: Made,
    text: str,
) -> None:
    path = tmp_path / "result.json"
    server.script[(STAGE, op, 1)] = frame()
    code, result = await run_mcp(kf, path)
    entry = stage(result, STAGE)
    # The server may have acted: the stage fails and the write is sent once.
    assert code == 1 and entry["status"] == "failed" and len(staged(server, op)) == 1
    assert entry["detail"] == f"{op} over MCP as reporter: {text}"
    last = reached(result, "mcp")[-1]
    assert last == {"op": op, "tool": "loom_op", "answered": False, "code": text.split()[-1]}
    assert checks(result)[ANSWERED] is False
    assert await clean(kf, server, path) == 0
    # The reading itself: a frame's status is the one its data names from 500 up.
    read_as = mcp.framed(kf, {"error": {"code": -32000, "data": {"code": "X", "status": 404}}})
    assert (read_as.status, read_as.code, read_as.refused) == (0, "X", False)
    assert mcp.framed(kf, {"result": []}).code == "INVALID_RESPONSE"
    assert mcp.framed(kf, {"result": {"a": 1}}).data == {"a": 1}


# ---- a call the rate limiter refused ------------------------------------------------------


def expected_over_mcp(kf: ModuleType) -> dict[str, Any]:
    """The comparable result of a passing run with `--transport mcp`."""
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())["result"]
    name = OVERLAYS[kf.DEFAULT_CASE]["--transport mcp"]
    return dict(overlaid(expected, json.loads((kf.FIXTURE / name).read_text())["result"]))


@pytest.mark.parametrize(
    "refused,wait",
    [
        (lambda: rate_limited(2), 2.0),
        (lambda: tool_refusal("RATE_LIMITED", retry_after_s=2), 2.0),
        (lambda: tool_refusal("RATE_LIMITED"), 1.0),
    ],
    ids=["with its status", "without a status", "without a wait"],
)
@pytest.mark.parametrize("op", [SUBMIT, GET], ids=["a write", "a read"])
async def test_a_tool_call_a_rate_limit_refused_is_sent_again_after_the_wait_it_names(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    refused: Made,
    wait: float,
) -> None:
    # Fails for a session that takes the refusal as the call's answer: the stage ends
    # with `RATE_LIMITED` and `reach` reads the operation as not answered.
    server.script[(STAGE, op, 1)] = refused()
    waits = recorded_waits(monkeypatch)
    code, result = await run_mcp(kf, tmp_path / "result.json")
    # The wait changed no stage, check or count the result holds, `reach` included.
    assert code == 0 and comparable(result) == expected_over_mcp(kf)
    assert waits == [wait]
    # The refused call ran nothing and the same call followed it, as a new request.
    first, again = staged(server, op)[:2]
    assert (again["body"], again["tool"]) == (first["body"], first["tool"])
    assert len(server.state["reports"]) == 1


async def test_a_post_to_the_mcp_endpoint_a_rate_limit_refused_is_sent_again(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails for a client that reports the 429 at once: the stage ends `429 RATE_LIMITED`
    # at its first tool call, which follows `initialize`.
    server.script[(STAGE, MCP_PATH, 2)] = rate_limited(2)
    waits = recorded_waits(monkeypatch)
    code, result = await run_mcp(kf, tmp_path / "result.json")
    assert code == 0 and comparable(result) == expected_over_mcp(kf)
    assert waits == [2.0]
    refused, again = [post for post in server.posts if post["stage"] == STAGE][1:3]
    assert again["envelope"] == refused["envelope"] and len(staged(server, BEGIN)) == 1


async def test_a_429_of_the_post_that_outlasts_the_sdks_waits_is_the_tool_calls_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails for a session that waits out a 429 the SDK already waited out: the waits of
    # the one call run past the bound, and a second request carries the tool call.
    for post in range(2, 80):
        server.script[(STAGE, MCP_PATH, post)] = rate_limited()
    waits = recorded_waits(monkeypatch)
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"] == f"{BEGIN} over MCP as reporter: 429 RATE_LIMITED"
    assert waits == [1.0] * int(Transport.DEFAULT_RATELIMIT_MAX_WAIT_S)
    posts = [post for post in server.posts if post["stage"] == STAGE][1:]
    assert len(posts) == len(waits) + 1
    assert all(post["envelope"] == posts[0]["envelope"] for post in posts)


async def test_a_rate_limit_that_outlasts_the_waits_fails_the_mcp_stage_with_the_refusal(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails for a session that waits without a bound: the report is sent until the
    # script ends, and the stage passes.
    for call in range(1, 60):
        server.script[(STAGE, SUBMIT, call)] = rate_limited()
    waits = recorded_waits(monkeypatch)
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"] == f"{SUBMIT} over MCP as reporter: 429 RATE_LIMITED"
    # One second a wait, as each refusal names, up to the bound the SDK keeps for one
    # call over HTTP: the refusal is then the call's answer, as it came.
    assert waits == [1.0] * int(Transport.DEFAULT_RATELIMIT_MAX_WAIT_S)
    assert len(staged(server, SUBMIT)) == len(waits) + 1
    last = reached(result, "mcp")[-1]
    assert last == {"op": SUBMIT, "tool": "loom_op", "answered": False, "code": "RATE_LIMITED"}
    assert len(server.state["reports"]) == 1


async def test_an_answer_without_its_empty_fields_is_read_as_the_http_answer_is(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served: dict[str, dict[str, Any]] = {}
    framed = server.framed

    def kept(envelope: dict[str, Any], answer: httpx.Response) -> httpx.Response:
        frame = framed(envelope, answer)
        served[server.calls[-1]["op"]] = frame.json()["result"]["structuredContent"]
        return frame

    monkeypatch.setattr(server, "framed", kept)
    code, result = await run_mcp(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    # What the session was served lacks the empty values the HTTP answer holds: the
    # sections of the search that found nothing, the unset fields of a run and of a
    # report, and the grade of a run nobody graded.
    assert set(served[SEARCH]) == {"memory"} and "profile" not in served[SEARCH]
    record = served[RUN_GET]["run"]
    assert "grade" not in record and "searched" not in record and record["metadata"]
    # A list at the top level of an answer stays, empty or not.
    assert served[RUN_GET]["recalled_keys"] == [] and served[RUN_GET]["recalled"] == -1
    assert "grade_source" not in record and served[REPORT_GET]["found"] is True
    # A version no double holds comes as decimal text.
    version = served[GET]["version"]
    assert isinstance(version, str) and int(version) > 2**53
    # The reader's result is the fresh run's all the same.
    assert result["runs"][STAGE]["report"] == result["runs"][FRESH]["report"]
    assert all(check["passed"] for check in result["checks"])
    assert lean({"a": "", "b": None, "c": [], "d": {}, "e": 0, "f": False}) == {
        "c": [],
        "e": 0,
        "f": False,
    }
    assert lean({"a": {"b": [], "c": {"d": ""}}, "n": [{"e": None, "f": 2**53}]}) == {
        "n": [{"f": str(2**53)}]
    }


# ---- the repeated report ---------------------------------------------------------------


async def test_the_repeated_submit_answers_the_first_report_and_the_reader_reads_it_by_id(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_mcp(kf, tmp_path / "result.json")
    first, again = server.ops(SUBMIT)[0], over_mcp(server, SUBMIT)[0]
    assert code == 0 and first["stage"] == "report" and not first.get("tool")
    # The request is the one the report stage sent, field for field.
    sent = {name: value for name, value in first["body"].items() if name in again["body"]}
    assert again["body"] == sent and set(first["body"]) - set(again["body"]) <= IDENTITY
    assert {"problem", "evidence", "target_version", "target_sha256"} <= set(again["body"])
    report_id = result["ids"]["report_id"]
    assert stage(result, STAGE)["report_id"] == report_id
    assert list(server.state["reports"]) == [report_id]
    assert over_mcp(server, REPORT_GET)[0]["body"]["report_id"] == report_id
    # The report stage lists reports too, with no filter: this is the MCP stage's read.
    (listed,) = [call for call in server.ops(REPORT_LIST) if call["stage"] == STAGE]
    assert listed["subject"] == REVIEWER and not listed.get("tool")
    assert (listed["body"]["target_kind"], listed["body"]["target_key"]) == (
        "memory",
        kf.Factory.DEFINITION_KEY,
    )
    passed = checks(result)
    for name in ("mcp_repeated_submit_answers_the_first_report", ONE_REPORT):
        assert passed[name] is True
    assert passed["mcp_reader_reads_its_report_by_id"] is True


async def test_a_server_that_files_a_second_report_fails_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[(STAGE, BEGIN, 1)] = wrong("a second submit files a second report")
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert len(server.state["reports"]) == 2
    failed = {check["name"]: check["detail"] for check in result["checks"] if not check["passed"]}
    assert failed == {
        "mcp_repeated_submit_answers_the_first_report": "",
        ONE_REPORT: "2 report(s)",
    }
    assert entry["detail"] == "failed checks: " + ", ".join(failed)


# ---- one revision on both transports ---------------------------------------------------


async def test_both_transports_are_served_one_revision(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    held = entry["revisions"]
    assert code == 0 and list(held) == ["http", "mcp"] and entry["not_made"] == []
    assert (held["http"]["run"], held["mcp"]["run"]) == (FRESH, STAGE)
    # The fresh run's is the one its own stage recorded, and both name the copy the
    # last promotion wrote.
    assert held["http"]["revision"] == stage(result, FRESH)["revision"]
    assert held["mcp"]["revision"] == held["http"]["revision"]
    assert held["mcp"]["revision"]["version"] == str(server.copies[-1])
    assert held["mcp"]["revision"]["key"] == kf.Factory.DEFINITION_KEY
    assert checks(result)[ONE_REVISION] is True
    # The reliance read is the MCP run's, over MCP.
    (asked,) = over_mcp(server, RELIANCE)
    assert asked["body"]["run_id"] == result["runs"][STAGE]["run_id"]
    assert set(asked["body"]) == {"org", "namespace", "agent", "run_id"}


async def test_a_different_revision_over_mcp_fails_the_check(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[(STAGE, BEGIN, 1)] = wrong("an MCP search is served the copy before")
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"] == f"failed checks: {ONE_REVISION}"
    failed = next(check for check in result["checks"] if check["name"] == ONE_REVISION)
    assert (failed["passed"], failed["detail"]) == (False, "another version")
    held = entry["revisions"]
    assert held["mcp"]["revision"]["version"] == str(server.copies[-2])
    assert held["http"]["revision"]["version"] == str(server.copies[-1])
    # The read was repeated for the whole wait before the check was made.
    assert len(over_mcp(server, RELIANCE)) == kf.VISIBILITY_READS and entry["not_made"] == []


@pytest.mark.parametrize(
    "fault",
    [
        "an MCP search writes no receipt",
        "reliance reads the run's own id alone",
        "a run names no session run",
    ],
)
async def test_a_run_without_a_receipt_prints_not_recorded_and_the_check_is_not_made(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fault: str,
) -> None:
    server.wrong.add(fault)
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    # Nothing is filled in from the hit or from the fresh run: the MCP run's revision
    # reads `not_recorded`, the check is absent and its name is in `not_made`.
    assert entry["revisions"]["mcp"]["revision"] == "not_recorded"
    assert isinstance(entry["revisions"]["http"]["revision"], dict)
    assert entry["not_made"] == [ONE_REVISION] and ONE_REVISION not in checks(result)
    assert code == 0 and entry["status"] == "passed"
    said = f"  {ONE_REVISION}: not made, a run holds no revision of the definition"
    assert said in capsys.readouterr().err.splitlines()
    assert len(over_mcp(server, RELIANCE)) == kf.VISIBILITY_READS


async def test_the_reliance_read_over_mcp_waits_for_a_receipt_written_after_the_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def late(loom: ScriptedLoom) -> None:
        loom.receipts_late = 2

    server.script[(STAGE, COMPLETE, 1)] = late
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 0 and entry["not_made"] == [] and checks(result)[ONE_REVISION] is True
    # Two reads that listed no receipt, and the one that did.
    assert len(over_mcp(server, RELIANCE)) == 3 and server.receipts_late == 0
    assert entry["revisions"]["mcp"]["revision"]["version"] == str(server.copies[-1])


async def test_the_result_names_the_run_each_read_was_filed_under(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        server = fresh(kf, patch)
        code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    fresh_run, mcp_run = (result["runs"][name]["run_id"] for name in (FRESH, STAGE))
    under = session_run(REPORTER, entry["mcp_session_id"])
    # Over HTTP a read is labelled with the run itself; over MCP the server files it
    # under the run it opened for the session, which the run's own record names.
    assert code == 0 and entry["revisions"]["http"]["filed_under"] == fresh_run
    assert entry["revisions"]["mcp"]["filed_under"] == under != mcp_run
    assert under.startswith("mcp-") and len(under) == 44
    assert kf.Factory.DEFINITION_KEY in server.served[under]
    assert mcp_run not in server.served and fresh_run in server.served
    # The two records: the fresh run's over HTTP, the MCP run's over MCP.
    http_read = [call for call in staged(server, RUN_GET) if not call.get("tool")]
    assert [call["body"]["run_id"] for call in http_read] == [fresh_run]
    assert [call["body"]["run_id"] for call in over_mcp(server, RUN_GET)] == [mcp_run]

    # A record that names no session run reads as filed under the run itself.
    with monkeypatch.context() as patch:
        server = fresh(kf, patch)
        server.wrong.add("a run names no session run")
        _, result = await run_mcp(kf, tmp_path / "other.json")
    held = stage(result, STAGE)["revisions"]["mcp"]
    assert held["filed_under"] == result["runs"][STAGE]["run_id"]

    # A run the server does not find fails the stage.
    with monkeypatch.context() as patch:
        server = fresh(kf, patch)
        server.script[(STAGE, RUN_GET, 2)] = answered(found=False)
        code, result = await run_mcp(kf, tmp_path / "absent.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["detail"] == f"run.get: the run of {STAGE} was not found"


async def test_a_check_that_was_not_made_is_named_when_a_later_read_stops_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.wrong.add("an MCP search writes no receipt")
    server.script[(STAGE, RUN_GET, 2)] = answered(found=False)
    code, result = await run_mcp(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["detail"] == f"run.get: the run of {STAGE} was not found"
    # The check was decided before the read that stopped the stage: the entry names it.
    assert entry["not_made"] == [ONE_REVISION] and ONE_REVISION not in checks(result)


# ---- every check has a fault -----------------------------------------------------------


def no_governed_hit(loom: ScriptedLoom) -> None:
    """Every search of the reader from here on reads a namespace without a shared copy."""
    loom.lagging[(REPORTER, SEARCH)] = [{**loom.state, "shared": {}}, 10**6]


def another_text(loom: ScriptedLoom) -> None:
    """Every search of the stage serves a governed hit whose definition names a column
    the numbers lack."""
    shared = next(iter(loom.state["shared"].values()))
    hit = {"memory_key": shared["memory_key"], "governed": True, "agent": "_shared"}
    hit["content_excerpt"] = json.dumps({**shared["value"], "source_column": "no_such_column"})
    for number in range(1, 40):
        loom.script[(STAGE, SEARCH, number)] = answered(memory={"results": [hit]})


FAULTS: list[tuple[str, tuple[str, str, int], Any, set[str]]] = [
    (
        "no governed hit",
        (STAGE, BEGIN, 1),
        no_governed_hit,
        {
            "mcp_run_first_result_governed",
            "mcp_run_served_text_equals_approved",
            "mcp_report_equals_the_fresh_runs",
            # The search served the source row, so the receipt names its version.
            ONE_REVISION,
        },
    ),
    (
        "a governed hit with another text",
        (STAGE, BEGIN, 1),
        another_text,
        {"mcp_run_served_text_equals_approved", "mcp_report_equals_the_fresh_runs"},
    ),
    (
        "another personal request",
        (STAGE, GET, 2),
        answered(found=True, value={"percent_decimals": 3}),
        {"mcp_report_equals_the_fresh_runs"},
    ),
    (
        "another procedure name",
        (STAGE, GET, 1),
        answered(found=True, value={"name": "another report"}),
        {"mcp_report_equals_the_fresh_runs"},
    ),
    (
        "the copy before",
        (STAGE, BEGIN, 1),
        wrong("an MCP search is served the copy before"),
        {ONE_REVISION},
    ),
    (
        "a second report",
        (STAGE, BEGIN, 1),
        wrong("a second submit files a second report"),
        {"mcp_repeated_submit_answers_the_first_report", ONE_REPORT},
    ),
    (
        "a report the reader does not find",
        (STAGE, REPORT_GET, 1),
        answered(found=False),
        {"mcp_reader_reads_its_report_by_id"},
    ),
    (
        "a report that is not resolved",
        (STAGE, REPORT_GET, 1),
        lambda loom: answered(
            found=True, report={"report_id": next(iter(loom.state["reports"])), "state": "open"}
        ),
        {"mcp_reader_reads_its_report_by_id"},
    ),
    (
        "an operation that is refused",
        (STAGE, REPORT_GET, 1),
        coded(403, "AUTH_INSUFFICIENT"),
        {ANSWERED},
    ),
]


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_an_mcp_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Any,
    failing: set[str],
) -> None:
    server.script[after] = change
    code, result = await run_mcp(kf, tmp_path / "result.json")
    failed = {name for name, passed in checks(result).items() if not passed}
    assert failed == failing, fault
    assert code == 1 and stage(result, STAGE)["status"] == "failed"
    assert all(found["status"] == "passed" for found in result["stages"][:-1])


def test_every_check_of_the_mcp_expected_result_has_a_fault(kf: ModuleType) -> None:
    name = OVERLAYS[kf.DEFAULT_CASE]["--transport mcp"]
    over = json.loads((kf.FIXTURE / name).read_text())["result"]
    checked = {check["name"] for check in over["checks"]}
    assert set().union(*(failing for *_, failing in FAULTS)) == checked
    assert all(check["passed"] for check in over["checks"])
    assert len(checked) == len(over["checks"]) == 8


# ---- what every module of the example keeps --------------------------------------------


async def test_every_op_mcp_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, mcp: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, _ = await run_mcp(kf, tmp_path / "result.json")
    sent = [call for call in server.calls if call["stage"] == STAGE]
    assert code == 0 and {call["op"] for call in sent} == set(mcp.NEEDS)
    assert set(mcp.NEEDS) == set(SESSION) | set(OVER_HTTP)
    # What the SDK puts under the fields of a call over HTTP.
    identity = set(server.ops("namespace.list_mine")[0]["body"])
    assert IDENTITY <= identity
    for op, fields in mcp.NEEDS.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        # Every field a call sends beside the identity is one preflight asked for.
        for call in sent:
            if call["op"] == op:
                own = IDENTITY if call.get("tool") else identity
                assert set(call["body"]) - own <= set(fields), op
    # The probe asked for the stage's operations beside the loop's.
    assert kf.merged(kf.NEEDS, mcp.NEEDS).keys() == {*kf.NEEDS, *mcp.NEEDS}
    assert set(kf.merged({"a.b": ["x"]}, {"a.b": ["y", "x"], "c.d": []})["a.b"]) == {"x", "y"}
    assert server.ops("ops.capabilities")


async def test_every_call_of_mcp_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_mcp(kf, path)
    assert await clean(kf, server, path) == 0
    name = f"kf-{result['run']['id']}-mcp-run"
    agents = {kf.Factory.AGENTS["reporter"], "-"}
    for call in over_mcp(server):
        body, op = call["body"], call["op"]
        # Every call names its org, namespace and agent: none relies on a default.
        assert (body["org"], call["subject"]) == (ORG, REPORTER), op
        assert body["namespace"] in (TEAM, OWN) and body["agent"] in agents, op
        assert body.get("session_id", name) == name and "user_id" not in body, op
        assert ("session_id" in body) == (op in (BEGIN, COMPLETE)), op
    # Only the reader's personal request is read in its own namespace.
    own = [call["op"] for call in over_mcp(server) if call["body"]["namespace"] == OWN]
    assert own == [GET]
    for call in server.calls:
        if call["stage"] == STAGE and not call.get("tool"):
            assert (call["body"]["org"], call["body"]["namespace"]) == (ORG, TEAM)


async def test_mcp_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, mcp: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    await run_mcp(kf, tmp_path / "result.json")
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(mcp.NEEDS))
    # One search over MCP: the recipe that calls no model, in this namespace only.
    searches = [call["body"] for call in server.ops(SEARCH)]
    assert len(searches) == 1
    for body in searches:
        assert (body["recipe"], body["namespace_scope"], body["bodies"]) == ("fast", "this", "unit")
        assert not {"rerank", "explain", "top_k", "live"} & set(body)


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_mcp_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_mcp(kf, tmp_path / "result.json")
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert not server.posts and stage(result, STAGE)["status"] == "not_run"


AFTER_THE_PROBE = [
    *((STAGE, op, 1) for op in dict.fromkeys([*SESSION, *OVER_HTTP])),
    (STAGE, RUN_GET, 2),
]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at)) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_mcp_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    # A build that does not serve the op: a 404 without a code over HTTP, which the
    # MCP endpoint answers as an operation it does not route.
    server.script[at] = not_routed()
    code, result = await run_mcp(kf, path)
    entry, op = stage(result, STAGE), at[1]
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"].startswith(f"{op} ")
    assert entry["detail"].endswith(("404", "400 UNKNOWN_OP"))
    assert await clean(kf, server, path) == 0 and read(path)["cleanup"] == "completed"
    assert not server.state["rows"] and not server.state["runs"]


async def test_the_default_run_passes_when_only_an_op_of_mcp_is_missing(
    kf: ModuleType, mcp: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    only = set(mcp.NEEDS) - set(kf.NEEDS)
    assert only == {SEARCH}
    server.lacks_ops |= only
    server.lacks_mcp = True
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_mcp_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def reads_lag(loom: ScriptedLoom) -> None:
        # The reader's first search reaches a replica without the published copy, and
        # its first read by key one without the row.
        loom.lagging[(REPORTER, SEARCH)] = [{**loom.state, "shared": {}}, 1]
        loom.lagging[(REPORTER, GET)] = [{**loom.state, "rows": {}}, 1]

    def receipt_lags(loom: ScriptedLoom) -> None:
        loom.receipts_late = 1

    server.script[(STAGE, BEGIN, 1)] = reads_lag
    server.script[(STAGE, COMPLETE, 1)] = receipt_lags
    code, result = await run_mcp(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(reads == 0 for _, reads in server.lagging.values()) and not server.receipts_late
    # One more call for each lag, and each write once.
    assert len(over_mcp(server, SEARCH)) == 2 and len(over_mcp(server, GET)) == 3
    assert len(over_mcp(server, RELIANCE)) == 2
    assert [len(over_mcp(server, op)) for op in WRITES] == [1, 1, 1]
    assert all(check["passed"] for check in result["checks"])


@pytest.mark.parametrize("op", WRITES)
@pytest.mark.parametrize("how", ["lost", "a page", "a 503", "an error frame"])
async def test_mcp_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str, how: str
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[(STAGE, op, 1)] = ends.get(how) or error_frame()
    code, result = await run_mcp(kf, path)
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed" and len(staged(server, op)) == 1
    assert entry["detail"].startswith(f"{op} over MCP as reporter")
    assert reached(result, "mcp")[-1]["answered"] is False
    assert await clean(kf, server, path) == 0
    assert not server.state["rows"] and not server.state["reports"]


async def test_a_failure_at_each_call_of_mcp_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_mcp(kf, tmp_path / "passing.json")
        assert code == 0
    # Each call of the stage in a passing run, as the script names it, and each post.
    each: list[tuple[str, str, int]] = []
    for call in passing.calls:
        if call["stage"] == STAGE:
            key = (STAGE, call["op"])
            each.append((*key, 1 + sum(1 for found in each if found[:2] == key)))
    each += [(STAGE, MCP_PATH, number) for number in range(1, len(passing.posts) + 1)]
    assert len(each) == len(set(each)) == len(SESSION) + len(OVER_HTTP) + len(SESSION) + 1
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_mcp(kf, path)
            assert code == 1 and result["status"] == "failed", failing
            assert stage(result, STAGE)["status"] == "failed", failing
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert not loom.state["rows"] and not loom.state["runs"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_mcp(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_mcp(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err
