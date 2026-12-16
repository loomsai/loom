"""The Python SDK's copy of the rule that picks the namespaces a person's view reads
(`loom.fleet`): every case of `tests/fixtures/fleet_namespaces.json`, which every copy of
the rule is tested against, the note a cut fleet prints, and where `read_fleet` takes the
fleet from."""

from __future__ import annotations

import json
from typing import Any

import pytest
from loom.errors import LoomError
from loom.fleet import FLEET_MAX, Fleet, fleet_namespaces, read_fleet

from server.core.paths import REPO_ROOT

FIXTURE = json.loads(
    (REPO_ROOT / "tests" / "fixtures" / "fleet_namespaces.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["name"])
def test_every_shared_case(case: dict[str, Any]) -> None:
    fleet = fleet_namespaces(case["rows"], case["selected"], limit=FIXTURE["limit"])
    assert {"namespaces": list(fleet.namespaces), "total": fleet.total} == case["want"]


def test_the_limit_is_the_fixtures() -> None:
    assert FLEET_MAX == FIXTURE["limit"]


def test_names_sort_by_code_point_not_by_locale() -> None:
    rows = [{"namespace": name} for name in ("b-2", "b10", "a", "b1")]
    assert fleet_namespaces(rows, "").namespaces == ("a", "b-2", "b1", "b10")


def test_the_note_names_the_cut_only() -> None:
    assert Fleet(("a", "b"), 34).note() == "Showing 2 of 34 namespaces"
    assert Fleet(("a", "b"), 2).note() == ""


class _Agent:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((op, body))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def test_read_fleet_reads_the_memberships() -> None:
    agent = _Agent({"rows": [{"namespace": "zeta"}, {"namespace": "team"}, {"namespace": "a"}]})
    assert await read_fleet(agent, "team") == Fleet(("team", "a", "zeta"), 3)  # type: ignore[arg-type]
    assert agent.calls == [("namespace.list_mine", {})]


async def test_named_namespaces_replace_the_rule_and_read_nothing() -> None:
    agent = _Agent({"rows": []})
    fleet = await read_fleet(agent, "team", only=["b", "a", "b"])  # type: ignore[arg-type]
    assert fleet == Fleet(("b", "a"), 2)
    assert agent.calls == []


async def test_a_failed_membership_read_reads_the_configured_namespace_alone() -> None:
    agent = _Agent(LoomError("unavailable"))
    assert await read_fleet(agent, "team") == Fleet(("team",), 1)  # type: ignore[arg-type]
    # Only a name the rule keeps: never the wildcard, a collection or an invalid name.
    for configured in ("", "*", "col-docs", "Team"):
        assert await read_fleet(agent, configured) == Fleet((), 0)  # type: ignore[arg-type]


async def test_a_failure_the_caller_calls_transient_is_raised() -> None:
    down, refused = LoomError("unavailable"), LoomError("refused")

    def transient(e: LoomError) -> bool:
        return e is down

    with pytest.raises(LoomError) as raised:
        await read_fleet(_Agent(down), "team", transient=transient)  # type: ignore[arg-type]
    assert raised.value is down
    # Any other failure still reads the configured namespace alone.
    fleet = await read_fleet(_Agent(refused), "team", transient=transient)  # type: ignore[arg-type]
    assert fleet == Fleet(("team",), 1)
