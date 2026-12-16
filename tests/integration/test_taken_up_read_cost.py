"""What the reads of `namespace_scope: taken_up` cost beside the home search, against a
live ClickHouse and server: a read that is cut stops on ClickHouse, and a taken-up
namespace past the scope ceiling is named and not read."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest

from server.core.ch import get_client, stops_when_cut
from tests.integration._eventually import eventually, overrides_adopted_sync, wait_until
from tests.integration._taken_up import DEPLOY, Shared, shared_namespace

# The second after a cut within which ClickHouse no longer runs the statement.
_GONE_WITHIN_S = 1.0
_QUERY_WAS_CANCELLED = 394


async def test_a_cut_read_is_gone_from_system_processes_within_a_second(ch_client: Any) -> None:
    """Fails when ClickHouse still runs a read of a `stops_when_cut()` block a second
    after its task was cancelled. The dense read of a taken-up namespace is such a read:
    cut at the deadline and left running, it would scan to the read deadline after the
    search answered."""
    tag = f"cut-{uuid.uuid4().hex}"
    # A scan with no answer inside the test: only a cancel or its own bound ends it.
    sql = f"SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1 /* {tag} */"

    def running() -> int:
        [[n]] = ch_client.query(
            "SELECT count() FROM system.processes WHERE query LIKE {tag:String}"
            " AND query NOT LIKE '%system.processes%'",
            parameters={"tag": f"%{tag}%"},
        ).result_rows
        return int(n)

    async def started() -> bool:
        return running() == 1

    async def gone() -> bool:
        return running() == 0

    client = get_client()
    await client.connect()
    try:

        async def read() -> None:
            with stops_when_cut():
                await client.query_all(sql, settings={"max_execution_time": 20, "max_threads": 1})

        task = asyncio.ensure_future(read())
        await eventually(started, max_wait=10.0, interval=0.01, description="the read to run")
        task.cancel()
        await asyncio.wait([task])
        assert task.cancelled()
        await eventually(
            gone, max_wait=_GONE_WITHIN_S, interval=0.01, description="the cut read to be gone"
        )
    finally:
        await client.disconnect()
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    [[code, ran_ms]] = ch_client.query(
        "SELECT exception_code, query_duration_ms FROM system.query_log"
        " WHERE query LIKE {tag:String} AND query NOT LIKE '%system.%' AND type != 'QueryStart'",
        parameters={"tag": f"%{tag}%"},
    ).result_rows
    assert code == _QUERY_WAS_CANCELLED, (code, ran_ms)


@pytest.fixture
def shared(control_plane_url: str, mint_test_token: Any) -> Shared:
    return shared_namespace(control_plane_url, mint_test_token)


def test_a_taken_up_namespace_past_a_lowered_ceiling_is_named_and_not_read(
    shared: Shared, mint_test_token: Any
) -> None:
    """Fails when a taken-up namespace that holds more vector rows than
    `search_scope_ceiling_rows` is read by the member's search of every agent, or is
    left out without its name in `namespaces_skipped`; and when the member's search
    narrowed to one agent, which reads a slice of the namespace, leaves it unread."""
    shared.write("decisions/deploy-day", DEPLOY)
    shared.write("decisions/freeze", "The release freeze starts on Thursday at noon.")
    shared.write("decisions/owner", "The release review is chaired by the platform lead.")
    shared.write("notes/own", "My own deploy checklist runs the smoke tests.", home=True)
    shared.take_up()
    read = shared.taken_up_hit("decisions/deploy-day")
    assert read["namespaces_searched"] == [shared.home, shared.team]
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="taken-up-operator")

    def setting(name: str, **body: Any) -> None:
        r = httpx.post(
            f"{shared.base}/v1/admin/settings.set",
            json={"name": name, **body},
            headers={"Authorization": f"Bearer {operator}"},
            timeout=30.0,
        )
        assert r.status_code == 200, r.text

    # Two rows: the home namespace's one row stays under it, the team's three do not. A
    # count is kept a second, so the one taken while the team's rows were written ages out.
    setting("namespace_scan_size_ttl_s", value=1)
    setting("search_scope_ceiling_rows", value=2)
    try:

        def skipped() -> dict[str, Any] | None:
            out = shared.search(agent="*")
            return out if out["namespaces_skipped"] == [shared.team] else None

        out = wait_until(skipped, max_wait=30.0, description="the team namespace to be skipped")
        this = shared.search("this", agent="*")
        assert out["taken_up_results"] == []
        assert out["namespaces_searched"] == [shared.home]
        assert out["retrieval_work"]["taken_up_namespaces"] == 0
        # No dense read beyond the home search's own.
        assert out["retrieval_work"]["vector_queries"] == this["retrieval_work"]["vector_queries"]
        assert [n for n in out.get("degraded") or [] if "taken_up" in n] == []
        assert [h["memory_key"] for h in out["results"]] == [
            h["memory_key"] for h in this["results"]
        ]
        # Narrowed to an agent the search reads the namespace, as it is served when it
        # addresses the namespace by name.
        narrowed = shared.taken_up_hit("decisions/deploy-day")
        assert narrowed["namespaces_searched"] == [shared.home, shared.team]
        assert narrowed["namespaces_skipped"] == []
    finally:
        setting("search_scope_ceiling_rows", clear=True)
        setting("namespace_scan_size_ttl_s", clear=True)
        overrides_adopted_sync()  # every process serves the shipped ceiling again
    # Under the shipped ceiling the search of every agent reads the namespace again.
    shared.taken_up_hit("decisions/deploy-day", agent="*")
