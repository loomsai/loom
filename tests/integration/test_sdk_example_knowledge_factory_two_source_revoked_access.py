"""`knowledge_factory.py run --case two-source --stage revoked-access` against a live
server, once per transport: the reader's grant on one collection is revoked between two
runs and its next answer equals that of a reader who never held the grant, the cleanup
after such a run leaves nothing, and the stage's wait ends only once a second server
process refuses the reader too."""

from __future__ import annotations

import json
import secrets
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted_async, eventually
from tests.integration._resources import past_rate_limit
from tests.integration._spawn import loom_server
from tests.integration.test_sdk_example_knowledge_factory import SUBJECTS, Setup
from tests.integration.test_sdk_example_knowledge_factory_two_source import CASE, documents
from tests.knowledge_factory_example import EXPECTED, OVERLAYS, comparable, load_example, overlaid

pytestmark = pytest.mark.slow

STAGE = "revoked-access"
RUNS = ("revoked_reader", "revoked_never_granted")
MCP_RUNS = ("revoked_reader_mcp", "revoked_never_granted_mcp")
REFUSED = (403, "AUTH_INSUFFICIENT")
# The result of the stage's expected file for each transport.
RESULTS = {"http": "result", "mcp": "result_over_mcp"}


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("knowledge-factory-revoked-access")


@pytest.fixture(scope="module")
def other_process(control_plane_url: str) -> Iterator[str]:
    """A second server process on the same stores, which reads a grant change at its
    own poll of the org's grants."""
    env = {"LOOM_BACKGROUND_WORKERS": "off", "LOOM_INSTANCE_LABEL": "it:kf-revoked-access-second"}
    with loom_server("kf-revoked-access-second", env) as base:
        yield base


@pytest.fixture(scope="module")
def floor_at_zero(control_plane_url: str) -> Iterator[str]:
    """A server process whose `loom_search` drops no document hit for its similarity,
    so the passage the stage's MCP half needs before the revoke is served whatever the
    embedder scores it. The example never sets the floor."""
    env = {
        "LOOM_BACKGROUND_WORKERS": "off",
        "LOOM_INSTANCE_LABEL": "it:kf-revoked-access-mcp",
        "LOOM_MCP_LOOM_SEARCH_KNOWLEDGE_MIN_SIMILARITY": "0",
    }
    with loom_server("kf-revoked-access-mcp", env) as base:
        yield base


@pytest.mark.parametrize("transport", ["http", "mcp"])
async def test_the_revoked_access_stage_passes_against_a_live_server(
    example: ModuleType,
    control_plane_url: str,
    results: Path,
    request: pytest.FixtureRequest,
    transport: str,
) -> None:
    over_mcp = transport == "mcp"
    base_url = request.getfixturevalue("floor_at_zero") if over_mcp else control_plane_url
    options = ("--stage", STAGE, "--transport", transport)
    made = Setup(base_url, results / f"revoked-{transport}.json", case=CASE, options=options)
    await made.run(example)
    result = made.result
    assert made.code == 0, [check for check in result["checks"] if not check["passed"]]
    base = json.loads((example.FIXTURE / EXPECTED[CASE]).read_text())["result"]
    over = json.loads((example.FIXTURE / OVERLAYS[CASE][f"--stage {STAGE}"]).read_text())
    assert comparable(result, CASE) == overlaid(base, over[RESULTS[transport]])
    entry = result["stages"][-1]
    # The MCP half was made only in the run over MCP, and the two transports word the
    # refusal differently.
    assert result["coverage"]["revoked_access"]["transports"] == ["http", *(["mcp"] * over_mcp)]
    assert ("mcp" in entry) is over_mcp and entry["not_made"] == []
    if over_mcp:
        assert entry["mcp"]["refused_read"]["code"] != entry["http"]["refused_read"]["code"]
    runs = (*RUNS, *MCP_RUNS) if over_mcp else RUNS
    assert {name for name in result["runs"] if name.startswith("revoked_")} == set(runs)

    module = example.sibling(example.CASES[CASE].module)
    case = module.load_case(module.CASE_FOLDER)
    kept, revoked, _ = result["stages"][1]["sources"]
    assert result["stages"][-1]["revoked"] == revoked["name"]
    uris = [collection["documents"][0]["source_uri"] for collection in case["collections"]]
    named = {"namespace": revoked["namespace"], "source_uri": uris[1]}
    # The reader is refused as the reader who never held the grant, and the reviewer,
    # whose grant stays, still reads the document.
    for role in ("reporter", "curator"):
        gone = await made.send(role, "knowledge.get", **named)
        assert (gone.status_code, gone.json()["detail"]["code"]) == REFUSED, role
        listed = (await made.call(role, "collection.list", limit=10_000))["collections"]
        assert revoked["namespace"] not in {entry["namespace"] for entry in listed}, role
    assert (await made.call("reviewer", "knowledge.get", **named))["found"] is True
    # The reader's run after the revoke holds the receipt of the collection it still
    # reads and nothing under the revoked one; the run before the revoke lists it.
    both = [kept["namespace"], revoked["namespace"]]
    for name in runs[::2]:
        after = result["runs"][name]["run_id"]
        got = await made.call("reviewer", "run.reliance", run_id=after, namespaces=both)
        assert documents(got) == {(kept["namespace"], uris[0]): [str(kept["revision"])]}, name
    before = result["stages"][2]["run_id"]
    got = await made.call("reviewer", "run.reliance", run_id=before, namespaces=both)
    assert documents(got) == {
        (kept["namespace"], uris[0]): [str(kept["revision"])],
        (revoked["namespace"], uris[1]): [str(revoked["revision"])],
    }

    # The cleanup after a run with the stage leaves nothing: the three collections,
    # the revoked one included, and the runs of the stage with the team namespace.
    code, record = await made.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    names = result["run"]["collections"]
    deleted = [entry for entry in record["erasures"] if entry.get("kind") == "collection"]
    assert [entry["namespace"] for entry in deleted] == names
    for role in ("reviewer", "reporter", "curator"):
        listed = (await made.call(role, "collection.list", limit=10_000))["collections"]
        assert not {entry["namespace"] for entry in listed} & set(names), role
    for name in runs:
        run_id = result["runs"][name]["run_id"]
        assert (await made.call("reviewer", "run.get", run_id=run_id))["found"] is False


async def admitted(send: Callable[[], Awaitable[httpx.Response]]) -> dict[str, Any]:
    """The answer of a call that a grant just written admits, sent again while a server
    process that has not read the grant yet refuses it for the caller's role."""

    async def once() -> list[httpx.Response]:
        got = await past_rate_limit(send)
        return [] if got.status_code == 403 else [got]

    (got,) = await eventually(once, max_wait=30.0, description="the grant to be read")
    assert got.status_code == 200, got.text
    return dict(got.json())


async def test_the_revoke_is_enforced_on_a_second_server_process_within_the_wait(
    example: ModuleType, control_plane_url: str, other_process: str, results: Path
) -> None:
    module = example.sibling(example.CASES[CASE].module)
    here = Setup(control_plane_url, results / "unused.json", case=CASE)
    there = replace(here, base=other_process)
    name = f"col-kf-{secrets.token_hex(4)}-revoked"
    at = {"namespace": name, "source_uri": "urn:loom:example:kf:revoked-access"}
    text = {"title": "Reporting rule", "content": "The report counts active accounts."}
    await here.call("reviewer", "collection.create", namespace=name, description="A revoke")
    sent: list[tuple[str, int]] = []

    async def read() -> SimpleNamespace:
        """The reader's read of the document, through the two processes in turn."""
        process = (here, there)[len(sent) % 2]
        got = await past_rate_limit(lambda: process.send("reporter", "knowledge.get", **at))
        sent.append((process.base, got.status_code))
        return SimpleNamespace(refused=400 <= got.status_code < 500)

    async def until(read: Any, done: Any) -> tuple[Any, int, bool]:
        polled: tuple[Any, int, bool] = await example.poll(
            read, done, example.VISIBILITY_READS, example.VISIBILITY_POLL_S
        )
        return polled

    try:
        await admitted(lambda: here.send("reviewer", "knowledge.upsert", **at, **text))
        grant = {"namespace": name, "subject": SUBJECTS["reporter"], "role": "viewer"}
        await admitted(lambda: here.send("reviewer", "grants.create", **grant))
        # Every process has read the grant: a refusal from here on is of the revoke.
        await acl_change_adopted_async()
        for process in (here, there):
            assert (await admitted(lambda p=process: p.send("reporter", "knowledge.get", **at)))[
                "found"
            ], process.base

        # The revoke is written through one process, and the wait reads through both.
        revoked = await here.call(
            "reviewer", "grants.revoke", namespace=name, subject=SUBJECTS["reporter"]
        )
        assert revoked["revoked"] is True
        last, _, enforced = await module.refusals_in_a_row(until, read)
        assert enforced and last.refused, sent
        ended = sent[-module.REFUSALS :]
        assert [status for _, status in ended] == [403] * module.REFUSALS, sent
        assert {base for base, _ in ended} == {here.base, there.base}
        # Once the wait ended no process serves the reader: five more reads through each.
        waited = len(sent)
        for _ in range(10):
            await read()
        assert [status for _, status in sent[waited:]] == [403] * 10, sent
    finally:
        await here.call("reviewer", "collection.delete", namespace=name)
