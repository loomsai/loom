"""`knowledge_factory.py run --agent-cmd` against a live server, with the stand-in
command that calls no model: the result document, the read receipts the command's
labelled reads left under each turn's run, and the cleanup.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import json
import shlex
import sys
from functools import partial
from types import ModuleType
from typing import Any

import pytest
import pytest_asyncio

from tests.integration._resources import past_rate_limit
from tests.integration.test_sdk_example_knowledge_factory import OWN, TEAM, Setup, read
from tests.knowledge_factory_example import EXAMPLE, comparable, load_example

pytestmark = pytest.mark.slow

MODULE = "knowledge_factory_agent.py"
# The stand-in as an operator names it: this interpreter, the module and its one flag.
STAND_IN = shlex.join([sys.executable, str(EXAMPLE.parent / MODULE), "--scripted"])
SDK = EXAMPLE.parents[1]
DEFINITION = "definition/active-account"
SOURCE = "urn:loom:example:kf:data-dictionary"
# Each turn's role, by turn name.
TURNS = {"run_1": "reporter", "investigation": "curator", "run_2": "reporter"}


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest_asyncio.fixture(scope="module")
async def agent_run(
    example: ModuleType, control_plane_url: str, tmp_path_factory: pytest.TempPathFactory
) -> Setup:
    """A whole run with the stand-in command. With an agent command the three tokens
    come from the environment, and the command imports the SDK of this checkout."""
    setup = Setup(control_plane_url, tmp_path_factory.mktemp("knowledge-factory-agent") / "a.json")
    names = ["--org", setup.org, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    flags = ["--result", str(setup.path), "--base-url", setup.base, "--agent-cmd", STAND_IN]
    with pytest.MonkeyPatch.context() as patch:
        for role, key in setup.keys.items():
            patch.setenv(f"LOOM_{role.upper()}_API_KEY", key)
        patch.setenv("PYTHONPATH", str(SDK))
        setup.code = await example.main(["run", *flags, *names])
    setup.result = read(setup.path)
    # Each turn's receipts, read before any test: the cleanup test erases the run's
    # namespaces, and the tests run in random order.
    if setup.code == 0:
        for name, role in TURNS.items():
            run_id = stage(setup.result, name)["agent_turn"]["run_id"]
            setup.receipts[name] = await past_rate_limit(
                partial(setup.send, role, "run.reliance", run_id=run_id)
            )
    return setup


def stage(result: dict[str, Any], name: str) -> dict[str, Any]:
    return next(entry for entry in result["stages"] if entry["stage"] == name)


def not_passed(result: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [
        (entry["stage"], entry["status"], entry.get("detail", ""))
        for entry in result["stages"]
        if entry["status"] != "passed"
    ]


async def test_the_agent_mode_passes_against_a_live_server_with_the_scripted_command(
    example: ModuleType, agent_run: Setup
) -> None:
    result = agent_run.result
    assert agent_run.code == 0, not_passed(result)
    module = load_example(MODULE)
    expected = json.loads((example.FIXTURE / module.FIXTURE_FILES[1]).read_text())["result"]
    assert comparable(result) == expected
    assert (result["mode"], result["qualified"]) == ("agent", None)
    assert result["coverage"]["real_agent_run"]["exercised"] is True
    # The three turns were answered, and the audit log showed that no command wrote.
    turns = [stage(result, name)["agent_turn"] for name in ("run_1", "investigation", "run_2")]
    assert [turn["outcome"] for turn in turns] == ["answered"] * 3
    passed = agent_run.checks()
    wrote_nothing = [f"{name}_agent_wrote_nothing" for name in ("run_1", "investigation", "run_2")]
    assert all(passed[name] for name in wrote_nothing)
    # The reviewer held the proposal to its rule before each accept that named it.
    rule = [c for c in result["checks"] if c["name"] == "proposal_meets_the_reviewers_rule"]
    assert [(c["stage"], c["passed"]) for c in rule] == [("review", True), ("publication", True)]
    # Every observation of the stand-in reads as the scripted roles' checks do.
    observed = [o for entry in result["stages"] for o in entry.get("agent_observations", [])]
    assert {o["name"] for o in observed} == set(example.AGENT_OBSERVED)
    assert {o["outcome"] for o in observed} == {"passed"}


async def test_the_scripted_commands_reads_are_in_the_runs_receipts(agent_run: Setup) -> None:
    result = agent_run.result
    assert agent_run.code == 0, not_passed(result)

    def items(name: str) -> dict[tuple[str, str], list[str]]:
        """The versions the run of the turn `name` was served, by kind and key."""
        answer = agent_run.receipts[name]
        assert answer.status_code == 200, answer.text
        got = answer.json()
        assert got["found"] is True
        return {
            (item["kind"], item["key"]): [
                version for found in item["revisions"] for version in found["versions"]
            ]
            for item in got["items"]
        }

    # Each reporter turn's run holds the definition at the version of the published
    # copy: the example's own reads carried no label, so the receipt is the command's.
    for name, published in (("run_1", "setup"), ("run_2", "publication")):
        served = items(name)
        assert stage(result, published)["copy"]["version"] in served[("memory", DEFINITION)]
        assert stage(result, name)["revision"]["version"] in served[("memory", DEFINITION)]
    # The curator's run holds the definition and the source document it read.
    read_by_the_curator = items("investigation")
    assert read_by_the_curator[("memory", DEFINITION)]
    assert read_by_the_curator[("document", SOURCE)]


async def test_cleanup_after_an_agent_run_leaves_nothing(
    example: ModuleType, agent_run: Setup
) -> None:
    result = agent_run.result
    assert agent_run.code == 0, not_passed(result)
    code, record = await agent_run.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    assert [e["namespace"] for e in record["erasures"]] == [TEAM, OWN]
    assert all((e["status"], e["residue_count"]) == ("completed", 0) for e in record["erasures"])
    # The cleanup keeps the run's own record, with what each turn's command answered.
    assert record["mode"] == "agent" and record["stages"] == result["stages"]
    definition = {"agent": "-", "memory_key": example.DEFINITION_KEY}
    assert (await agent_run.call("reviewer", "memory.get", **definition))["found"] is False
    personal = {"namespace": OWN, "memory_key": example.PERSONAL_KEY}
    assert (await agent_run.call("reporter", "memory.get", **personal))["found"] is False
    # The curator's run and the corrections, the rejected one included, went with the
    # namespace.
    curation = stage(result, "investigation")["agent_turn"]["run_id"]
    assert (await agent_run.call("curator", "run.get", run_id=curation))["found"] is False
    for correction_id in result["ids"]["correction_ids"]:
        named = {"correction_id": correction_id}
        assert (await agent_run.call("reviewer", "knowledge.corrections.get", **named))[
            "found"
        ] is False
