"""`knowledge_factory.py run --transport mcp` against a live server, with the three
tokens of the default case: the result document, the one report the fixture holds after
the stage, the revision both transports were served, four sessions that file one new
report at once, and a run during which another definition is promoted.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit
from tests.integration.test_sdk_example_knowledge_factory import Setup
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid

pytestmark = pytest.mark.slow

OVER_MCP = ("--transport", "mcp")
STAGE, FRESH = "mcp_run", "run_2"
DEFINITION = "definition/active-account"
ANOTHER = "definition/trial-account"
ONE_REVISION = "one_revision_on_both_transports"
PROTOCOL = "2025-06-18"
SESSIONS = 4
# How long a submit is sent again while the server answers that it is busy.
BUSY_S = 60.0


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("knowledge-factory-mcp")


@pytest_asyncio.fixture(scope="module")
async def over_mcp(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run with the MCP stage, whose rows stay for the reads."""
    return await Setup(control_plane_url, results / "mcp.json", options=OVER_MCP).run(example)


async def reports_about(setup: Setup, key: str) -> list[str]:
    """The ids of the reports about the memory `key`, as the reviewer lists them."""
    about = {"target_kind": "memory", "target_key": key}
    listed = await setup.call("reviewer", "knowledge.reports.list", **about)
    return [str(found["report_id"]) for found in listed["reports"]]


@pytest_asyncio.fixture(scope="module")
async def after_the_stage(over_mcp: Setup) -> list[str]:
    """The reports about the definition right after the run, before any test files one."""
    return await reports_about(over_mcp, DEFINITION)


def served_version(got: dict[str, Any], key: str) -> str:
    """The highest version of the memory `key` one `run.reliance` answer lists."""
    item = next(i for i in got["items"] if (i["kind"], i["key"]) == ("memory", key))
    return max((v for found in item["revisions"] for v in found["versions"]), key=int)


async def test_the_mcp_repeat_passes_against_a_live_server(
    over_mcp: Setup, example: ModuleType
) -> None:
    result = over_mcp.result
    assert over_mcp.code == 0, [check for check in result["checks"] if not check["passed"]]
    expected = json.loads((example.FIXTURE / "expected.json").read_text())["result"]
    name = OVERLAYS[example.DEFAULT_CASE]["--transport mcp"]
    over = json.loads((example.FIXTURE / name).read_text())["result"]
    assert comparable(result) == overlaid(expected, over)
    entry = result["stages"][-1]
    assert (entry["stage"], entry["status"]) == (STAGE, "passed")
    assert entry["protocol_version"] == PROTOCOL
    assert entry["mcp_session_id"] == f"kf-{result['run']['id']}-{STAGE}-1"
    # Every operation of the reader was answered on both transports, the search by its
    # own tool and each other operation by name.
    reach = result["reach"]
    assert all(found["answered"] for name in ("http", "mcp") for found in reach[name]["operations"])
    tools = {found["op"]: found["tool"] for found in reach["mcp"]["operations"]}
    assert tools.pop("search.query") == "loom_search" and set(tools.values()) == {"loom_op"}
    assert result["coverage"]["mcp_path"]["exercised"] is True and result["qualified"] is True
    # The MCP run is a run of its own, closed, with the report of the fresh run.
    fresh, repeated = (result["runs"][name] for name in (FRESH, STAGE))
    assert repeated["report"] == fresh["report"] and repeated["run_id"] != fresh["run_id"]
    record = await over_mcp.call("reporter", "run.get", run_id=repeated["run_id"])
    assert record["found"] is True and record["run"]["status"] == "completed"
    assert record["run"]["memories_used"] == [DEFINITION, "procedure_weekly_account_report"]


async def test_the_fixture_holds_one_report_after_the_mcp_stage(
    over_mcp: Setup, after_the_stage: list[str]
) -> None:
    first = over_mcp.result["ids"]["report_id"]
    assert after_the_stage == [first] and over_mcp.result["stages"][-1]["report_id"] == first
    passed = over_mcp.checks()
    assert passed["mcp_repeated_submit_answers_the_first_report"]
    assert passed["one_report_for_the_definition_after_the_mcp_stage"]
    # The repeat changed nothing of the report: it is resolved at the version the
    # reviewer's update wrote.
    got = await over_mcp.call("reporter", "knowledge.reports.get", report_id=first)
    assert got["found"] is True and got["report"]["state"] == "resolved"


async def test_the_http_run_and_the_mcp_run_hold_one_revision_against_a_live_server(
    over_mcp: Setup,
) -> None:
    result = over_mcp.result
    entry = result["stages"][-1]
    held = entry["revisions"]
    assert entry["not_made"] == [] and over_mcp.checks()[ONE_REVISION] is True
    fresh_stage = next(found for found in result["stages"] if found["stage"] == FRESH)
    assert held["http"]["revision"] == fresh_stage["revision"]
    assert held["mcp"]["revision"]["version"] == held["http"]["revision"]["version"]
    # The same from two reads over HTTP the script did not make: each run's reliance
    # lists the copy the accept's promotion wrote.
    fresh_run, mcp_run = (result["runs"][name]["run_id"] for name in (FRESH, STAGE))
    for run_id in (fresh_run, mcp_run):
        got = await over_mcp.call("reviewer", "run.reliance", run_id=run_id)
        assert served_version(got, DEFINITION) == held["mcp"]["revision"]["version"]
    # The fresh run's reads are filed under the run itself; the MCP run's under the run
    # of its session, which its own record names.
    assert held["http"]["filed_under"] == fresh_run
    under = held["mcp"]["filed_under"]
    assert re.fullmatch(r"mcp-[0-9a-f]{40}", under) and under != mcp_run
    record = await over_mcp.call("reporter", "run.get", run_id=mcp_run)
    assert record["run"]["metadata"]["session_run"] == under
    record = await over_mcp.call("reporter", "run.get", run_id=fresh_run)
    assert "session_run" not in (record["run"].get("metadata") or {})


async def post(setup: Setup, session: str, number: int, method: str, params: Any) -> dict[str, Any]:
    """One JSON-RPC request of the reader's on the MCP endpoint, in `session`."""
    headers = {"Authorization": f"Bearer {setup.keys['reporter']}", "Mcp-Session-Id": session}
    envelope = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
    async with httpx.AsyncClient(base_url=setup.base, timeout=120, headers=headers) as client:
        got = await past_rate_limit(lambda: client.post("/mcp", json=envelope))
    assert got.status_code == 200, got.text
    return dict(got.json())


async def submit(setup: Setup, session: str, filing: dict[str, Any]) -> str:
    """One session of the reader that files `filing` through `loom_op` and returns the
    report's id. While another submit of the same report holds its claim the server
    answers a JSON-RPC error whose data names a 503 and a wait: the submit is sent
    again after that wait, as a client does."""
    hello = {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "test"}}
    assert "result" in await post(setup, session, 1, "initialize", hello)
    identity = {"org": setup.org, "namespace": setup.team, "agent": "kf-reporter"}
    named = {"op": "knowledge.reports.submit", "arguments": {**identity, **filing}}
    deadline = time.monotonic() + BUSY_S
    number = 1
    while True:
        number += 1
        frame = await post(
            setup, session, number, "tools/call", {"name": "loom_op", "arguments": named}
        )
        if "error" not in frame:
            result = frame["result"]
            assert not result.get("isError"), result
            return str(result["structuredContent"]["report_id"])
        data = frame["error"].get("data") or {}
        assert data.get("status") == 503 and time.monotonic() < deadline, frame
        await asyncio.sleep(float(data.get("retry_after_s") or 1))


async def test_four_mcp_repeats_at_once_file_one_report(
    over_mcp: Setup, after_the_stage: list[str]
) -> None:
    result = over_mcp.result
    row = await over_mcp.call("reporter", "memory.get", agent="-", memory_key=DEFINITION)
    run_id = result["runs"][STAGE]["run_id"]
    filing = {
        "agent": "-",
        "run_id": run_id,
        "kind": "outdated",
        "target_kind": "memory",
        "target_key": DEFINITION,
        "target_version": row["version_text"],
        "target_sha256": row["content_sha256"],
        "problem": "The definition does not say which time zone the reporting week ends in.",
        "evidence": [f"run:{run_id}"],
    }
    sessions = [f"kf-it-{uuid.uuid4().hex[:8]}-{number}" for number in range(SESSIONS)]
    ids = await asyncio.gather(*(submit(over_mcp, session, filing) for session in sessions))
    # Four sessions, one report: its id is the same in every answer, and the list holds
    # it once beside the report the run filed.
    assert len(ids) == SESSIONS and len(set(ids)) == 1, ids
    assert ids[0] not in after_the_stage
    listed = await reports_about(over_mcp, DEFINITION)
    assert sorted(listed) == sorted([*after_the_stage, ids[0]])
    got = await over_mcp.call("reporter", "knowledge.reports.get", report_id=ids[0])
    assert got["found"] is True and (got["report"]["state"], got["report"]["version"]) == (
        "open",
        1,
    )


def passed_stages(path: Path) -> set[str]:
    """The stages the result file at `path` says passed; none while there is no file."""
    if not path.exists():
        return set()
    stages = json.loads(path.read_text())["stages"]
    return {entry["stage"] for entry in stages if entry["status"] == "passed"}


async def promote_another(setup: Setup, number: int) -> str:
    """The reviewer writes revision `number` of another definition and promotes it once
    its own read shows the row. Returns the promotion's event."""
    value = {
        "term": "trial account",
        "aliases": ["trial accounts"],
        "body": f"An account in its first {13 + number} days.",
    }
    row = {"agent": "-", "memory_key": ANOTHER}
    await setup.call("reviewer", "memory.set", value=value, memory_type="definition", **row)

    async def written() -> dict[str, Any] | None:
        got = await setup.call("reviewer", "memory.get", **row)
        return got if got.get("value") == value else None

    read = await eventually(written, description="the other definition as the reviewer reads it")
    promoted = await setup.call(
        "reviewer",
        "memory.promote",
        approved_sha256=read["content_sha256"],
        rationale=f"Another definition, revision {number}.",
        **row,
    )
    return str(promoted["promotion_event"])


async def test_the_revision_is_one_while_another_definition_is_promoted(
    example: ModuleType, control_plane_url: str, results: Path
) -> None:
    setup = Setup(control_plane_url, results / "promoted.json", options=OVER_MCP)
    run = asyncio.create_task(setup.run(example))
    # One promotion of another definition of the namespace inside each stage that
    # follows the publication: the fresh run, the evidence and the MCP stage.
    during = {"publication": FRESH, FRESH: "evidence", "evidence": STAGE}
    events: dict[str, str] = {}
    try:
        while not run.done():
            for ended, inside in during.items():
                if inside not in events and ended in passed_stages(setup.path):
                    events[inside] = await promote_another(setup, len(events) + 1)
            await asyncio.sleep(0.05)
    finally:
        await run
    result = setup.result
    assert setup.code == 0, [check for check in result["checks"] if not check["passed"]]
    # At least the first one was sent while the run ran; a stage that ended before the
    # promotion ahead of it answered holds none.
    assert FRESH in events and len(set(events.values())) == len(events)
    # Each promotion wrote a copy of the other definition at a version of its own, and
    # neither run was served another version of this one.
    entry = result["stages"][-1]
    held = entry["revisions"]
    assert entry["not_made"] == [] and setup.checks()[ONE_REVISION] is True
    assert held["mcp"]["revision"]["version"] == held["http"]["revision"]["version"]
    published = next(found for found in result["stages"] if found["stage"] == "publication")
    assert held["mcp"]["revision"]["version"] == published["copy"]["version"]

    async def both_governed() -> bool:
        listed = await setup.call("reviewer", "memory.definitions.list")
        verdicts = {found["memory_key"]: found["verdict"] for found in listed["definitions"]}
        return verdicts == {DEFINITION: "governed", ANOTHER: "governed"}

    await eventually(both_governed, description="both definitions governed")
