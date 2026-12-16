"""The Python `FactsClient` sends the arguments `facts.list` and `facts.related` take:
`as_of`, `include_source_status` and `provenance` reach the wire, and a call that names
none of them sends none."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from loom.facts import FactsClient

from server.memory.api.models_facts import FactsListInput, FactsRelatedInput


class _Transport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def post(self, op_path: str, payload: dict[str, Any], *a: Any, **k: Any) -> dict:
        self.calls.append((op_path, payload))
        return {"rows": []}


class _Agent:
    org = "acme"
    namespace = "shop"
    agent = "bot"

    def __init__(self) -> None:
        self.transport = _Transport()


async def test_a_list_sends_its_time_its_source_status_and_its_tiers() -> None:
    # Fails when the client drops an argument the op takes: a caller who asked for a
    # past time or for the source status would read the current list without it.
    agent = _Agent()
    at = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    await FactsClient(agent).list(  # type: ignore[arg-type]
        entity="alice",
        as_of=at,
        include_source_status=True,
        provenance=["extracted", "facet"],
    )
    ((path, sent),) = agent.transport.calls
    assert path == "/v1/facts.list"
    assert sent == {
        "org": "acme",
        "namespace": "shop",
        "limit": 50,
        "sort_by": "co_occur",
        "include_sources": False,
        "min_co_occur": 1,
        "entity": "alice",
        "as_of": "2026-03-01T12:00:00+00:00",
        "include_source_status": True,
        "provenance": ["extracted", "facet"],
    }
    # The server takes the body as the client sends it.
    parsed = FactsListInput(**sent)
    assert (parsed.as_of, parsed.include_source_status) == (at, True)
    assert parsed.provenance == ["extracted", "facet"]


async def test_a_list_that_names_none_of_them_sends_none() -> None:
    # Fails when a default of the client reaches the wire and overrides the server's.
    agent = _Agent()
    await FactsClient(agent).list(subject="alice")  # type: ignore[arg-type]
    ((_, sent),) = agent.transport.calls
    assert not {"as_of", "include_source_status", "provenance"} & set(sent)


async def test_the_neighbours_of_an_entity_are_read_at_a_past_time() -> None:
    # Fails when `related` cannot send the `as_of` its op takes.
    agent = _Agent()
    at = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    await FactsClient(agent).related("alice", as_of=at)  # type: ignore[arg-type]
    await FactsClient(agent).related("alice")  # type: ignore[arg-type]
    (_, dated), (path, plain) = agent.transport.calls
    assert path == "/v1/facts.related"
    assert dated["as_of"] == "2026-03-01T12:00:00+00:00" and "as_of" not in plain
    assert FactsRelatedInput(**dated).as_of == at
