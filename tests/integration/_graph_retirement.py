"""Two Loom processes on one ClickHouse, for the graph retirement suites: this process,
which serves an op through its handler, and the suite's server, which serves it over
HTTP. An op takes the same body on both. The reads are this process's, which the suites
tell that the relink pass has gone past every namespace."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from tests.integration._resources import past_rate_limit

# One op's answer for a body, as either process serves it.
Send = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

# The tables that hold a namespace's pairs and relations, and the links to their rows.
GRAPH_TABLES = ("entity_edges", "entity_triples", "entity_edge_rows", "entity_triple_rows")
# How long a suite waits for a condition another process brings about, seconds.
WAIT_S = 30.0


class Refused(AssertionError):
    """The suite's server answered an op with another status than 200."""

    def __init__(self, op: str, answer: httpx.Response) -> None:
        super().__init__(f"{op}: {answer.status_code} {answer.text}")
        self.status = answer.status_code


async def here(op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The op's answer, served by this process."""
    from server.operations.registry import OPERATIONS_BY_NAME

    declared = OPERATIONS_BY_NAME[op]
    out = await declared.handler(declared.input_model(**body))
    return dict(out.model_dump(mode="json"))


def there(http: httpx.AsyncClient) -> Send:
    """The op's answer, served by the suite's server; `Refused` for any status but 200."""

    async def send(op: str, body: dict[str, Any]) -> dict[str, Any]:
        answer = await past_rate_limit(lambda: http.post(f"/v1/{op}", json=body))
        if answer.status_code != 200:
            raise Refused(op, answer)
        return dict(answer.json())

    return send


async def listed(org: str, namespace: str, **args: Any) -> set[tuple[str, str, str]]:
    """The relations `facts.list` serves, read by this process."""
    out = await here("facts.list", {"org": org, "namespace": namespace, "limit": 100, **args})
    return {(r["subject"], r["relation"], r["object"]) for r in out["rows"]}


async def walked(org: str, namespace: str, seed: str, **args: Any) -> dict[str, int]:
    """Each entity a `facts.traverse` from `seed` reaches, with its hop, read by this
    process from the store: a walk this process remembers is bounded by the write marks,
    which `test_graph_walk_support.py` holds."""
    from server.memory.app import facts

    facts.reset_traverse_cache()
    walk = await here(
        "facts.traverse", {"org": org, "namespace": namespace, "seed_entity": seed, **args}
    )
    return {str(n["entity"]): int(n["hop"]) for n in walk["nodes"]}


async def stored_graph_rows(ch: Any, org: str, namespace: str) -> dict[str, int]:
    """The rows each graph table stores for the namespace."""
    counts = {}
    for table in GRAPH_TABLES:
        (row,) = await ch.query_all(
            f"SELECT count() AS n FROM loom.{table}"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " SETTINGS select_sequential_consistency = 1",
            params={"org": org, "ns": namespace},
        )
        counts[table] = int(row["n"])
    return counts
