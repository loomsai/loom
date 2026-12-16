"""The worked example and the scenarios U01 to U25, run end to end through the ops a
caller uses, on the fake embedder and the fake model.

One fixture writes every scenario in every arrival order, each in its own namespace and
under its own user of one organization, waits once for the settle window, and every
check reads after it: each assertion is about a settled answer.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration._resources import unique_org
from tests.integration.past_time_scenarios import (
    MODULES,
    SCENARIOS,
    _harness,
    not_applicable,
    oracle,
)
from tests.integration.past_time_scenarios._harness import (
    PATHS,
    SURFACES,
    Place,
    Scenario,
    Store,
    World,
    covered,
    said,
)

pytestmark = [pytest.mark.slow, pytest.mark.usefixtures("ch_target_required")]

ORACLE_PLACE = Place("oracle", "oracle")
# Scenarios written at once: more would queue behind one server's write admission.
WRITERS = 4
CASES = [
    (scenario.id, path, order)
    for scenario in SCENARIOS.values()
    for path in scenario.checks
    for order in range(len(scenario.orders))
]


def _place(scenario: Scenario, order: int) -> Place:
    return Place(f"{scenario.id.lower()}-order{order}", scenario.id.lower())


@dataclass
class Written:
    """The store, and what each scenario's write answered in each arrival order."""

    store: Store
    facts: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    oracle: dict[str, Any] = field(default_factory=dict)
    # A scenario's world-time answers in its first arrival order, by path.
    first: dict[tuple[str, str], World] = field(default_factory=dict)


def _selected(request: pytest.FixtureRequest) -> set[str]:
    """The scenarios the run's selected tests read; only those are written."""
    ids = set()
    for item in request.session.items:
        params = getattr(getattr(item, "callspec", None), "params", {})
        if item.module is request.module and "scenario_id" in params:
            ids.add(params["scenario_id"])
    return ids


@pytest_asyncio.fixture(scope="module")
async def written(control_plane_url: str, request: pytest.FixtureRequest) -> AsyncIterator[Written]:
    store = Store(control_plane_url, unique_org("past-scenarios"))
    out = Written(store)

    turn = asyncio.Semaphore(WRITERS)

    async def one(scenario: Scenario, order: int) -> None:
        async with turn:
            out.facts[scenario.id, order] = await scenario.write(
                store, _place(scenario, order), scenario.orders[order]
            )

    async def worked_example() -> None:
        out.oracle = await oracle.write(store, ORACLE_PLACE)

    wanted = _selected(request)
    chosen = [s for s in SCENARIOS.values() if s.id in wanted]
    writes = [
        one(scenario, order)
        for scenario in chosen
        if not scenario.erases_a_user
        for order in range(len(scenario.orders))
    ]
    await asyncio.gather(worked_example(), *writes)
    # A user erasure holds back the organization's intake until it answers: no other
    # write runs beside it.
    for scenario in chosen:
        if scenario.erases_a_user:
            for order in range(len(scenario.orders)):
                await one(scenario, order)
    await store.settle(ORACLE_PLACE)
    yield out


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("row", oracle.ROWS, ids=[row[0] for row in oracle.ROWS])
async def test_oracle(written: Written, row: tuple[Any, ...], surface: str) -> None:
    """Each row of the worked example answers the same on every surface, with a
    coverage block. A build that answers a world-time question from today's head, or
    resumes a value after a plain bounded write, fails a row."""
    _, key, as_of, record, expected = row
    place = oracle.place_of(ORACLE_PLACE, key)
    answer = await written.store.read(surface, place, key, as_of, written.oracle[record])
    assert said(answer) == expected, answer
    assert covered(answer)["clock"] == "both"


@pytest.mark.parametrize(("scenario_id", "path", "order"), CASES)
async def test_scenario(written: Written, scenario_id: str, path: str, order: int) -> None:
    """Every line the scenario says must hold on this path holds, and its world-time
    answers are those of its first arrival order."""
    scenario = SCENARIOS[scenario_id]
    check = scenario.checks[path]

    async def answers(arrival: int) -> World:
        return await check(
            written.store, _place(scenario, arrival), written.facts[scenario.id, arrival]
        )

    world = await answers(order)
    if order == 0:
        written.first[scenario.id, path] = world
        return
    if (scenario.id, path) not in written.first:
        written.first[scenario.id, path] = await answers(0)
    assert world == written.first[scenario.id, path], "two arrival orders disagree"


def test_scenarios_not_applicable_are_listed() -> None:
    """Each of U01 to U25 has a fixture or a reason, and each path of a scenario with
    a fixture is run or has a reason."""
    ids = [f"U{n:02d}" for n in range(1, 26)]
    for scenario_id in ids:
        reason = not_applicable.SCENARIOS.get(scenario_id, "")
        assert (scenario_id in SCENARIOS) != bool(reason.strip()), scenario_id
    assert set(SCENARIOS) | set(not_applicable.SCENARIOS) == set(ids)
    for scenario in SCENARIOS.values():
        assert set(scenario.checks) <= set(PATHS), scenario.id
        for path in PATHS:
            reason = not_applicable.path_reason(scenario.id, path)
            assert (path in scenario.checks) != bool(reason.strip()), (scenario.id, path)
    assert not_applicable.__doc__ and all(
        reason in not_applicable.__doc__ for reason in not_applicable.SCENARIOS.values()
    )


def test_every_history_command_is_used() -> None:
    """Each `loom history` command is run by the worked example or a scenario: the
    module that declares a command calls it."""
    from loom import cli_history

    parser = argparse.ArgumentParser()
    cli_history.add_parser(parser.add_subparsers(dest="cmd"))
    actions = parser._subparsers._group_actions[0].choices["history"]._subparsers  # type: ignore[union-attr]
    commands = set(actions._group_actions[0].choices)
    declared = {command: module for module in MODULES for command in module.SCENARIO.commands}
    declared.update(dict.fromkeys(oracle.COMMANDS, oracle))
    # The worked example reads each row on the CLI surface through the harness.
    declared["get"] = _harness
    assert set(declared) == commands, commands ^ set(declared)
    for command, module in declared.items():
        source = inspect.getsource(module)
        assert re.search(rf'cli\(\s*"{command}"', source), (command, module)


async def test_an_empty_user_is_the_absent_user(control_plane_url: str) -> None:
    """A write that sends `user_id` and `session_id` as empty strings is stored under
    `-`, the absent user and session, and `memory.get` and `memory.history` read it
    back under either spelling. A build that stored the empty string answered no row
    to `memory.history` for a key `memory.get` found."""
    store = Store(control_plane_url, unique_org("past-empty-user"))
    text = "the tender leaves from the north steps"
    empty = {"namespace": "empty-user", "agent": _harness.AGENT, "memory_key": "tender"}
    empty |= {"user_id": "", "session_id": ""}
    wrote = await store.ok("memory.set", **empty, value=text)
    for spelling in ("", "-"):
        key = {**empty, "user_id": spelling, "session_id": spelling}
        got = await store.ok("memory.get", **key)
        assert (got["found"], got["value"], got["version"]) == (True, text, wrote["version"]), got
        assert (got["user_id"], got["session_id"]) == ("-", "-"), got
        rows = (await store.ok("memory.history", **key))["rows"]
        assert [(row["version"], row["value"]) for row in rows] == [(wrote["version"], text)], rows


async def test_keyless_local_install(written: Written) -> None:
    """A server started with no provider key and the fake providers boots on the
    stores and answers the worked example and one search at a record time, each with
    a coverage block."""
    import os

    from tests.integration._spawn import loom_server

    keys = [name for name in os.environ if name.endswith(("_API_KEY", "_API_TOKEN"))]
    env = {
        **dict.fromkeys(keys, ""),
        "LOOM_API_KEY": "",
        "LOOM_LLM_PROVIDER": "fake",
        "LOOM_BACKGROUND_WORKERS": "off",
        "LOOM_INSTANCE_LABEL": "it:past-time-keyless",
    }
    with loom_server("past-time-keyless", env) as url:
        keyless = Store(url, written.store.org)
        async with httpx.AsyncClient(base_url=url, timeout=30) as client:
            health = (await client.get("/v1/health")).json()
        assert health["fake_llm"] and health["fake_embedding"], health
        for _, key, as_of, record, expected in oracle.ROWS:
            place = oracle.place_of(ORACLE_PLACE, key)
            answer = await keyless.get(place, key, as_of, written.oracle[record])
            assert said(answer) == expected, answer
        found = await keyless.search(ORACLE_PLACE, oracle.A, None, written.oracle["amend"])
        assert [hit["memory_key"] for hit in found["hits"]] == [oracle.KEY], found
