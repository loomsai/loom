"""`agent.facts.traverse` sends `max_hops` and `closure` only when set, so a closure walks
the server's closure default of 4 hops and a plain call sends the body the server takes.
Each body is checked against the server's input model."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from loom.facts import FactsClient

from server.memory.api.models_facts import FactsTraverseInput
from server.memory.app.facts import walk_hops


class _Recorder:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def post(self, path: str, payload: dict[str, Any], *a: Any, **k: Any) -> Any:
        assert path == "/v1/facts.traverse"
        self.bodies.append(dict(payload))
        return {"seed": payload["seed_entity"], "nodes": []}


async def test_max_hops_and_closure_are_sent_only_when_set() -> None:
    transport = _Recorder()
    agent: Any = SimpleNamespace(org="o", namespace="ns", agent="bot", transport=transport)
    facts = FactsClient(agent)
    await facts.traverse("checkout")
    await facts.traverse("checkout", relations=["depends_on"], closure="in")
    await facts.traverse("checkout", relations=["depends_on"], closure="out", max_hops=2)
    plain, closure, capped = transport.bodies
    assert "max_hops" not in plain and "closure" not in plain
    assert closure["closure"] == "in" and "max_hops" not in closure
    assert (capped["closure"], capped["max_hops"]) == ("out", 2)
    # The server walks 2 hops for the plain call, 4 for the closure that sent none.
    hops = [walk_hops(FactsTraverseInput.model_validate(b)) for b in transport.bodies]
    assert hops == [2, 4, 2]
