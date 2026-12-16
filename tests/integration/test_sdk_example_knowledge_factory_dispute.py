"""`knowledge_factory.py run --case dispute` against a live server, with the three tokens
of the default case: the result document over each transport, what the reader's search
hit says in each state on both transports, the cleanup, twenty retries of both
definitions sent at once, and two readers that search while ten allows and edits land.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit
from tests.integration.test_sdk_example_knowledge_factory import OWN, TEAM, Setup, token
from tests.knowledge_factory_example import EXPECTED, comparable, load_example

pytestmark = pytest.mark.slow

CASE = "dispute"
DISPUTES, RESOLVE = "memory.definitions.disputes", "conflicts.resolve"
STATES = ("suspected", "allowed", "reopened")
STAGES = ("dispute", "resolution", "reopen")
RETRIES = 20
# How long a retry is sent again while the server answers that it is busy.
BUSY_S = 120.0
# The reader's search across sources, as the case sends it.
ACROSS = {"namespace_scope": "this", "recipe": "fast", "bodies": "unit"}
# The allows and edits of the stress test, and each reader's searches beside one edit.
ROUNDS, SEARCHES = 10, 3


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest.fixture(scope="module")
def case(example: ModuleType) -> dict[str, Any]:
    """The fixture's case, as the run loads it."""
    module = example.sibling(example.CASES[CASE].module)
    return dict(module.load_case(module.CASE_FOLDER))


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("knowledge-factory-dispute")


def without_mcp(result: dict[str, Any]) -> dict[str, Any]:
    """A result of a run over MCP without what the transport adds to it: its checks,
    the session, the comparison and the hit of each stage, and the reach over MCP."""
    out = {**result, "transport": "http"}
    out["checks"] = [c for c in result["checks"] if "mcp" not in c["name"]]
    added = ("mcp_session_id", "mcp_read_equals_http")
    stages = [{k: v for k, v in s.items() if k not in added} for s in result["stages"]]
    out["stages"] = [{**s, "hit": {"http": s["hit"]["http"]}} if "hit" in s else s for s in stages]
    out["reach"] = {k: v for k, v in result["reach"].items() if k != "mcp"}
    return out


@pytest.mark.parametrize("transport", ["http", "mcp"])
async def test_the_dispute_case_passes_against_a_live_server(
    example: ModuleType,
    case: dict[str, Any],
    control_plane_url: str,
    results: Path,
    capsys: pytest.CaptureFixture[str],
    transport: str,
) -> None:
    path = results / f"{transport}.json"
    made = Setup(control_plane_url, path, case=CASE, options=("--transport", transport))
    await made.run(example)
    result = made.result
    assert made.code == 0, [check for check in result["checks"] if not check["passed"]]
    expected = json.loads((example.FIXTURE / EXPECTED[CASE]).read_text())["result"]
    over_mcp = transport == "mcp"
    assert comparable(without_mcp(result) if over_mcp else result, CASE) == expected
    assert (result["case"], result["qualified"], result["links"]) == (CASE, None, [])
    assert result["coverage"]["disputes"] == {
        "kind": "extension",
        "exercised": True,
        "gates_qualified": False,
    }
    # The name reads suspected, then allowed, then suspected again, and the run says so.
    stages = {stage["stage"]: stage for stage in result["stages"]}
    name = case["name"]
    listed = [stages[stage]["suspected"] for stage in ("dispute", "resolution", "reopen")]
    assert listed == [[name], [], [name]]
    said = capsys.readouterr().err.splitlines()
    for state in ("suspected; churned customer: alternatives", "allowed", "suspected"):
        assert f"  {name}: {state}" in said
    assert said[-1] == "case dispute: passed; qualified is read from a default run"

    # The exception is the reviewer's, as the server set it from the token.
    reader = {"namespace": made.team, "term": name}
    served = (await made.call("reporter", DISPUTES, **reader))["disputes"]
    assert [dispute["state"] for dispute in served] == ["suspected"]
    (exception,) = served[0]["exceptions"]
    assert (exception["allowed_by"], exception["current"]) == ("human:kf-reviewer", False)
    assert exception["reason"] == case["allow_reason"]
    # Both runs were served one revision of the published definition, and the allow
    # wrote no version of either row.
    before, after = (result["runs"][run]["revision"] for run in ("before_allow", "after_allow"))
    assert before["version"] == after["version"] == stages["setup"]["copy"]["version"]
    first = await made.call(
        "reviewer", "memory.get", agent="-", memory_key=case["claims"]["published"]["key"]
    )
    assert first["version_text"] == stages["setup"]["revision"]["version"]
    assert first["content_sha256"] == stages["resolution"]["exception"]["sha256"][0]

    if over_mcp:
        passed = made.checks()
        assert all(passed[f"mcp_read_equals_http_{state}"] for state in STATES)
        sessions = [stages[s]["mcp_session_id"] for s in STAGES]
        assert len(set(sessions)) == 3
        assert all(stages[s]["mcp_read_equals_http"] for s in STAGES)
        assert result["reach"]["mcp"]["operations"] == [
            {"op": DISPUTES, "tool": "loom_op", "answered": True},
            {"op": "search.query", "tool": "loom_search", "answered": True},
        ]
    else:
        assert sorted(result["reach"]) == ["http", "role"]
    assert (await made.cleanup(example))[0] == 0


async def test_the_dispute_case_reads_the_same_on_both_transports_against_a_live_server(
    example: ModuleType, case: dict[str, Any], control_plane_url: str, results: Path
) -> None:
    path = results / "hits.json"
    made = Setup(control_plane_url, path, case=CASE, options=("--transport", "mcp"))
    await made.run(example)
    result = made.result
    assert made.code == 0, [check for check in result["checks"] if not check["passed"]]
    stages = {stage["stage"]: stage for stage in result["stages"]}
    hits = [stages[name]["hit"] for name in STAGES]
    # Disputed with the step that asks which applies, then no dispute, then disputed again.
    read = [
        (hit["http"]["next_step"], hit["http"]["dispute"], hit["http"]["state"]) for hit in hits
    ]
    assert [found[1:] for found in read] == [
        ("unresolved", "suspected"),
        ("none", "allowed"),
        ("unresolved", "suspected"),
    ]
    assert read[0][0] == read[2][0] == "clarify_dispute" != read[1][0]
    for hit, found in zip(hits, read, strict=True):
        over = hit["mcp"]
        assert (over["next_step"], over["dispute"], over["state"]) == found
        # The MCP result keeps the guidance on the structured hit.
        assert over["read"] == "structured"
    # The one other claim of each hit is the second definition, with the text of its state.
    second = case["claims"]["second"]["key"]
    others = [hit["http"]["others"] for hit in hits]
    assert [[other["memory_key"] for other in listed] for listed in others] == [[second]] * 3
    allowed = stages["resolution"]["exception"]["sha256"]
    assert others[0][0]["sha256"] == others[1][0]["sha256"] and others[1][0]["sha256"] in allowed
    assert others[2][0]["sha256"] not in allowed
    passed = made.checks()
    for name in STAGES:
        assert passed[f"{name}_hit_agrees_on_both_http_reads"], name
        assert passed[f"{name}_hit_agrees_over_mcp"], name
    assert passed["withheld_claim_in_no_hit_and_no_guidance"]
    assert passed["withheld_claim_in_no_mcp_result"]
    assert (await made.cleanup(example))[0] == 0


async def test_cleanup_after_dispute_leaves_nothing(
    example: ModuleType, case: dict[str, Any], control_plane_url: str, results: Path
) -> None:
    made = await Setup(control_plane_url, results / "cleaned.json", case=CASE).run(example)
    assert made.code == 0, [check for check in made.result["checks"] if not check["passed"]]
    code, record = await made.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    assert [entry["namespace"] for entry in record["erasures"]] == [TEAM, OWN]

    # A platform administrator reads each erasure: completed, with no residue.
    made.keys["platform"] = token(
        made.org, "kf-platform-admin", [TEAM, OWN], "platform_admin", human=True
    )
    for entry in record["erasures"]:
        status = await made.call("platform", "erasure.status", erasure_id=entry["erasure_id"])
        assert (status["found"], status["status"], status["residue_count"]) == (
            True,
            "completed",
            0,
        ), entry["namespace"]
    # Nothing of the run is in either namespace: no definition, no dispute, no allowed
    # pair, no run and no other row saved for the whole namespace.
    keys = [claim["key"] for claim in case["claims"].values()]
    keys += [claim["key"] for claim in case["alternatives"]["claims"]]
    for key in keys:
        got = await made.call("reviewer", "memory.get", agent="-", memory_key=key)
        assert got["found"] is False, key
    read = await made.call("reviewer", DISPUTES, namespace=TEAM)
    assert (read["disputes"], read["compared"], read["skipped"]) == ([], 0, 0)
    assert (await made.call("reviewer", "conflicts.allowlist_list"))["rows"] == []
    for run in made.result["runs"].values():
        assert (await made.call("reviewer", "run.get", run_id=run["run_id"]))["found"] is False
    for role, namespace in (("reviewer", TEAM), ("reporter", OWN)):
        listed = await made.call(role, "memory.list", namespace=namespace, agent="-")
        assert listed["entries"] == [], namespace


# ---- stress ------------------------------------------------------------------------------


async def test_twenty_parallel_retries_of_both_writes_leave_one_dispute_of_two_claims(
    example: ModuleType,
    case: dict[str, Any],
    control_plane_url: str,
    results: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The run is stopped before `dispute`: both definitions are written and the first
    # is published.
    stages = example.CASES[CASE].stages
    cut = type(example.CASES[CASE])(
        example.CASES[CASE].line, stages[:2], example.CASES[CASE].module
    )
    monkeypatch.setitem(example.CASES, CASE, cut)
    made = await Setup(control_plane_url, results / "retries.json", case=CASE).run(example)
    assert made.code == 0, [check for check in made.result["checks"] if not check["passed"]]
    claims = [case["claims"]["published"], case["claims"]["second"]]
    reader = {"namespace": made.team, "term": case["name"]}

    def hashes(got: dict[str, Any]) -> dict[str, str]:
        (dispute,) = got["disputes"]
        return {claim["memory_key"]: claim["content_sha256"] for claim in dispute["claims"]}

    before = hashes(await made.call("reporter", DISPUTES, **reader))
    assert sorted(before) == sorted(claim["key"] for claim in claims)

    async def retry(claim: dict[str, Any]) -> httpx.Response:
        """One write of `claim` again, with the curator's token and no precondition. A
        refusal for the pace of the calls is waited out, and a 503 is sent again after
        the delay it states."""
        body = {"agent": "-", "memory_key": claim["key"], "memory_type": "definition"}
        loop = asyncio.get_running_loop()
        end = loop.time() + BUSY_S
        while True:
            got = await past_rate_limit(
                lambda: made.send("curator", "memory.set", value=claim["value"], **body)
            )
            if got.status_code != 503 or loop.time() >= end:
                return got
            detail = got.json().get("detail")
            stated = detail.get("retry_after_s") if isinstance(detail, dict) else None
            await asyncio.sleep(float(stated or 1))

    answers = await asyncio.gather(*(retry(claim) for _ in range(RETRIES) for claim in claims))
    assert [got.status_code for got in answers] == [200] * (2 * RETRIES)
    # One dispute of the name, of the two claims, each with the text it held.
    after = await made.call("reporter", DISPUTES, **reader)
    assert [dispute["state"] for dispute in after["disputes"]] == ["suspected"]
    assert hashes(after) == before
    listed = (await made.call("reviewer", "memory.definitions.list"))["definitions"]
    verdicts = {entry["memory_key"]: entry["verdict"] for entry in listed}
    assert verdicts == {claims[0]["key"]: "governed"}
    assert (await made.cleanup(example))[0] == 0


async def over_mcp(made: Setup, session: str, number: int, method: str, params: Any) -> Any:
    """The result of one JSON-RPC request of the reporter in the MCP session `session`.
    A refusal for the pace of the calls is waited out for the time it names, twenty
    sends in all."""
    envelope = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
    headers = {"Authorization": f"Bearer {made.keys['reporter']}", "Mcp-Session-Id": session}
    async with httpx.AsyncClient(base_url=made.base, timeout=120, headers=headers) as client:
        for _ in range(20):
            got = await client.post("/mcp", json=envelope)
            body = got.json()
            result = body.get("result") or {}
            refused = body if got.status_code == 429 else result.get("structuredContent") or {}
            if got.status_code != 429 and refused.get("code") != "RATE_LIMITED":
                break
            await asyncio.sleep(float(refused.get("retry_after_s") or 1))
    assert got.status_code == 200 and "error" not in body, got.text
    return result


async def test_readers_never_see_the_allowed_state_with_the_edited_text(
    example: ModuleType,
    case: dict[str, Any],
    control_plane_url: str,
    results: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The run is stopped before `dispute`: both definitions are written and the first
    # is published.
    held = example.CASES[CASE]
    cut = type(held)(held.line, held.stages[:2], held.module)
    monkeypatch.setitem(example.CASES, CASE, cut)
    made = await Setup(control_plane_url, results / "readers.json", case=CASE).run(example)
    assert made.code == 0, [check for check in made.result["checks"] if not check["passed"]]
    first, second = case["claims"]["published"], case["claims"]["second"]
    question = {"query": case["question"], **ACROSS}
    session = f"kf-{made.result['run']['id']}-readers"
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}}
    hello["clientInfo"] = {"name": "loom-knowledge-factory-test", "version": "1"}
    await over_mcp(made, session, 1, "initialize", hello)
    # Each hash a recorded allow named, and each hit that read no dispute, or the
    # state `allowed`: the hash of the other claim it carried, and whether an allow
    # recorded by then named that hash.
    named: set[str] = set()
    sightings: list[tuple[str, str, str, bool]] = []
    sent = iter(range(2, 10_000))

    def sighted(transport: str, memory: dict[str, Any]) -> str:
        """Note what the published definition's hit of one search reads; its dispute. A
        hit that carries no guidance says nothing of the dispute: it reads `unknown`."""
        hit = next(h for h in memory["results"] if h["memory_key"] == first["key"])
        guidance = hit.get("use_guidance") or {}
        dispute = str(guidance.get("dispute") or "unknown")
        detail = guidance.get("definition_dispute") or {}
        for other in detail.get("others") or []:
            if dispute == "none" or detail.get("state") == "allowed":
                sha256 = other["content_sha256"]
                sightings.append((transport, dispute, sha256, sha256 in named))
        return dispute

    async def http() -> str:
        got = await past_rate_limit(lambda: made.send("reporter", "search.query", **question))
        assert got.status_code == 200, got.text
        return sighted("http", got.json()["memory"])

    async def mcp() -> str:
        identity = {"org": made.org, "namespace": made.team, "agent": "kf-reporter"}
        params = {"name": "loom_search", "arguments": {**identity, **question}}
        result = await over_mcp(made, session, next(sent), "tools/call", params)
        assert not result.get("isError"), result
        return sighted("mcp", result["structuredContent"]["memory"])

    async def reader(search: Any) -> list[str]:
        return [await search() for _ in range(SEARCHES)]

    async def pair_with(wording: str) -> list[dict[str, Any]]:
        """Both claims of the reviewer's dispute read, once it serves `wording` as the
        second definition's text: the read follows the curator's write."""
        for _ in range(40):
            got = await made.call("reviewer", DISPUTES, term=case["name"])
            (dispute,) = got["disputes"]
            claims = {claim["memory_key"]: claim for claim in dispute["claims"]}
            if claims[second["key"]]["body"] == wording:
                break
            await asyncio.sleep(0.25)
        return [claims[first["key"]], claims[second["key"]]]

    pair = await pair_with(second["value"]["body"])
    after_edit: list[str] = []
    for number in range(ROUNDS):
        # The pair is recorded before the allow is sent: a reader may see it at once.
        named.update(claim["content_sha256"] for claim in pair)
        allow = {"memory_id": pair[0]["memory_id"], "peer_id": pair[1]["memory_id"]}
        allow.update(decision="allow", reason=case["allow_reason"])
        allow["approved_sha256"] = pair[0]["content_sha256"]
        allow["peer_approved_sha256"] = pair[1]["content_sha256"]
        answer = await past_rate_limit(lambda allow=allow: made.send("reviewer", RESOLVE, **allow))
        assert answer.status_code == 200 and answer.json()["resolved"] is True, answer.text
        # Before the edit is sent each reader searches once: the pair reads allowed.
        await http()
        await mcp()
        # A wording of this round: no text is ever allowed twice.
        wording = f"A customer with a paid order in round {number}."
        value = {**second["value"], "body": wording}
        edit = {"agent": "-", "memory_key": second["key"], "memory_type": "definition"}

        async def edited(edit: dict[str, Any] = edit, value: dict[str, Any] = value) -> None:
            got = await past_rate_limit(
                lambda: made.send("curator", "memory.set", value=value, **edit)
            )
            assert got.status_code == 200, got.text

        # Both readers search while the edit lands, and once more when the dispute read
        # serves the edited text, which no allow names yet.
        await asyncio.gather(edited(), reader(http), reader(mcp))
        pair = await pair_with(wording)
        after_edit = [await http(), await mcp()]

    # A reader that saw the pair as allowed saw it beside a text an allow had named by
    # then. A hit whose dispute was not derived in time reads `unknown` and is no sighting.
    unnamed = [found for found in sightings if not found[3]]
    assert not unnamed, unnamed
    assert len(named) == ROUNDS + 1
    # A test with no sighting would pass without checking anything.
    assert {found[0] for found in sightings} == {"http", "mcp"}
    # After the last edit the name is disputed again on both transports.
    assert all(read in ("unresolved", "unknown") for read in after_edit), after_edit
    assert (await made.cleanup(example))[0] == 0
