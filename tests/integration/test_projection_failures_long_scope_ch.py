"""A resolve of projection failures under a scope that leaves out ten thousand namespaces
of the longest name, against ClickHouse.

`mark_projection_failures_resolved` reads the active failures inside the scope, a read
whose parameters travel in the request body, and marks those by id: the mutation, whose
parameters travel in the request line, names the org and the ids. The failure of a
namespace the scope keeps is resolved, and the failures of the first and the last
namespace it leaves out stay active.

Needs the ClickHouse the tests reach (LOOM_CH_*); skips without it. Under the Postgres
authority a failure is a job row, resolved by another statement.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.auth.context import OrgScopeFilter
from server.core import pg
from server.core.ch_params import none_of
from server.core.naming import NAMESPACE_MAX_LEN
from server.memory.app import projection_failures as pf
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.mark.skipif(pg.enabled(), reason="the ClickHouse authority's mutation")
async def test_a_resolve_under_ten_thousand_long_hidden_names_resolves_the_readable_failure(
    ch: Any, ch_client: Any
) -> None:
    org = unique_org("pfail-scope")
    hidden = [f"{i:05d}".ljust(NAMESPACE_MAX_LEN, "r") for i in range(10_000)]
    failures = {ns: str(uuid.uuid4()) for ns in ("team", hidden[0], hidden[-1])}
    ch_client.insert(
        "loom.memory_projection_failures",
        [[fid, org, ns, "memory_chunks"] for ns, fid in failures.items()],
        column_names=["failure_id", "org", "namespace", "projection"],
    )
    # As `every_namespace_scope` leaves out the names hidden from an org-wide read.
    term, bound = none_of("namespace", hidden, "ns_hidden")
    assert len(bound) > 1, "the names need more than one parameter"
    scope = OrgScopeFilter(accessible=True, where=f" AND {term}", params=bound)

    asked = await pf.mark_projection_failures_resolved(
        org=org, failure_ids=list(failures.values()), scope=scope, ch=ch
    )
    assert asked == len(failures)

    async def statuses() -> dict[str, str]:
        rows = await ch.query_all(
            "SELECT namespace, status FROM loom.memory_projection_failures"
            " WHERE org = {org:String}",
            params={"org": org},
        )
        return {str(r["namespace"]): str(r["status"]) for r in rows}

    async def team_resolved() -> bool:
        return (await statuses())["team"] == "resolved"

    # The three rows share a part, so the mutation that resolved one has rewritten all.
    await eventually(team_resolved, description="the readable failure is resolved")
    assert await statuses() == {
        "team": "resolved",
        hidden[0]: "active",
        hidden[-1]: "active",
    }
