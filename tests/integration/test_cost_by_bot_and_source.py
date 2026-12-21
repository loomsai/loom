"""cost.summary by bot, by source and by identity-provider group, end to end.

The ledger rows are written as the ledger writes them, dated the day before so the
summary calls' own rows stay out of the window. By bot and by source each row books the
ledger's sums for its value and a source row carries the registry's name for it, a
removed source's included; an id the registry does not hold reads an empty name. By
group a call counts in each group its caller is in now, so the rows overlap, and the
totals count it once. A source's requested turn, run as its worker runs it, writes the
one row its statements' CPU joins.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from server.core.ch import CHClient
from server.observability.events import AgentEvent
from tests.integration._event_fixtures import insert_event_rows
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_source_requests import NS as SOURCE_NS
from tests.integration.test_knowledge_source_requests import _requested
from tests.integration.test_knowledge_source_requests import asked as asked  # the fixture
from tests.integration.test_knowledge_sources import _ch_connected as _ch_connected  # the fixture
from tests.integration.test_knowledge_sources import _query

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

NS = "team-a"
ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"


@pytest_asyncio.fixture
async def ch() -> AsyncIterator[CHClient]:
    client = CHClient()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


def _event(org: str, ts: datetime, **fields: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "ts": ts,
        "org": org,
        "namespace": NS,
        "agent": "agent-a",
        "user_id": "-",
        "session_id": "-",
        "operation": "memory.ask",
        "request_id": uuid4().hex,
        "latency_ms": 12,
        "success": True,
        "kind": "request",
        **fields,
    }
    return AgentEvent(**event).to_row()


class Ledger:
    """One org's ledger, groups and source registry, written straight to ClickHouse."""

    def __init__(self, org: str, day: datetime) -> None:
        self.org = org
        self.day = day
        self.source_id = str(uuid4())
        self.removed_id = str(uuid4())
        self.unknown_id = str(uuid4())

    async def write(self, ch: CHClient) -> None:
        ts = self.day
        rows = [
            _event(self.org, ts, subject=ALICE, bot="triage-bot", upstream_cost_usd=0.25),
            _event(self.org, ts, subject=BOB, bot="triage-bot", upstream_cost_usd=0.125),
            _event(self.org, ts, subject=CAROL, upstream_cost_usd=0.0625),
            _event(
                self.org,
                ts,
                operation="worker.knowledge_source_sync.turn",
                kind="worker",
                request_id="st_" + uuid4().hex,
                args={"source_id": self.source_id},
                upstream_cost_usd=0.5,
            ),
            _event(
                self.org,
                ts,
                operation="knowledge.source_worker.turn",
                args={"source_id": self.removed_id},
            ),
            _event(
                self.org,
                ts,
                operation="knowledge.source_worker.turn",
                args={"source_id": self.unknown_id},
            ),
        ]
        await insert_event_rows(ch, "loom.agent_events", rows)
        await ch.insert(
            "loom.principal_groups",
            [
                {"org": self.org, "group_id": "eng", "members": [ALICE, BOB], "version": 1},
                {"org": self.org, "group_id": "ops", "members": [ALICE], "version": 1},
            ],
        )
        await ch.insert(
            "loom.knowledge_sources",
            [
                {
                    "org": self.org,
                    "namespace": NS,
                    "name": "design-docs",
                    "source_id": self.source_id,
                    "kind": "notion",
                    "active": True,
                    "version": 1,
                },
                # Removed: its registry row stays, inactive.
                {
                    "org": self.org,
                    "namespace": NS,
                    "name": "old-wiki",
                    "source_id": self.removed_id,
                    "kind": "notion",
                    "active": False,
                    "version": 1,
                },
            ],
        )


@pytest_asyncio.fixture
async def ledger(ch: CHClient) -> Ledger:
    day = (datetime.now(UTC) - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    written = Ledger(unique_org("cost-dims"), day)
    await written.write(ch)
    return written


async def _summary(
    control_plane_url: str, mint_test_token: Any, ledger: Ledger, group_by: list[str]
) -> dict[str, Any]:
    from loom import Agent

    token = mint_test_token(org=ledger.org, namespaces=[NS])
    async with Agent(
        org=ledger.org, namespace=NS, agent="reader", base_url=control_plane_url, api_key=token
    ) as a:
        day = ledger.day.date()
        return dict(await a.cost.summary(from_date=day, to_date=day, group_by=group_by))


async def test_by_bot_each_bot_books_the_ledgers_sums(
    control_plane_url: str, mint_test_token: Any, ledger: Ledger
) -> None:
    out = await _summary(control_plane_url, mint_test_token, ledger, ["bot"])
    by_bot = {r["bot"]: (r["ops"], r["cost_usd"]) for r in out["rows"]}
    assert by_bot == {"triage-bot": (2, 0.375), "": (4, 0.5625)}
    assert (out["total_ops"], out["total_cost_usd"]) == (6, 0.9375)


async def test_by_source_a_row_carries_its_sources_name(
    control_plane_url: str, mint_test_token: Any, ledger: Ledger
) -> None:
    out = await _summary(control_plane_url, mint_test_token, ledger, ["source"])
    by_source = {r["source"]: (r["ops"], r["cost_usd"], r["source_name"]) for r in out["rows"]}
    assert by_source == {
        ledger.source_id: (1, 0.5, "design-docs"),
        ledger.removed_id: (1, 0.0, "old-wiki"),
        ledger.unknown_id: (1, 0.0, ""),
        "": (3, 0.4375, ""),
    }
    assert out["total_ops"] == 6


async def test_by_group_rows_overlap_and_the_totals_count_each_call_once(
    control_plane_url: str, mint_test_token: Any, ledger: Ledger
) -> None:
    out = await _summary(control_plane_url, mint_test_token, ledger, ["idp_group"])
    by_group = {r["idp_group"]: (r["ops"], r["cost_usd"]) for r in out["rows"]}
    assert by_group == {"group:eng": (2, 0.375), "group:ops": (1, 0.25), "": (4, 0.5625)}
    assert sum(r["ops"] for r in out["rows"]) == 7
    assert (out["total_ops"], out["total_cost_usd"]) == (6, 0.9375)


async def test_a_source_turn_writes_the_one_row_its_statements_cpu_joins(
    asked: Any, ch_client: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    """One turn of a source after `knowledge.source.sync_now`, run by a pass of the
    request worker (the server under test runs no workers): it writes one turn row in
    the source's namespace, with the source and an `st_` turn id, and the summary by
    source gives the source the CPU of the statements the turn tagged with that id."""
    from loom import Agent

    from server.knowledge.app import source_requests
    from server.observability import events

    org, name, _, _ = asked
    result = await source_requests.run_once()
    assert (result.synced, result.failed) == (1, 0), result.errors
    assert _requested(ch_client, org, name) == ""
    await events.get_emitter().flush_now()
    [source] = _query(
        ch_client,
        "SELECT toString(source_id) AS id FROM loom.knowledge_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}",
        org=org,
        ns=SOURCE_NS,
        name=name,
    )
    [turn] = _query(
        ch_client,
        "SELECT namespace, operation, request_id, args['source_id'] AS source, success, "
        "error_code FROM loom.agent_events WHERE org = {org:String} AND kind = 'worker' "
        "AND endsWith(operation, '.turn')",
        org=org,
    )
    assert (turn["namespace"], turn["operation"], turn["source"]) == (
        SOURCE_NS,
        "worker.knowledge_source_requests.turn",
        source["id"],
    )
    assert (turn["success"], turn["error_code"]) == (1, "")
    assert re.fullmatch(r"st_[0-9a-f]{32}", turn["request_id"])
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    token = mint_test_token(org=org, namespaces=[SOURCE_NS])
    async with Agent(
        org=org, namespace=SOURCE_NS, agent="reader", base_url=control_plane_url, api_key=token
    ) as a:
        today = datetime.now(UTC).date()
        out = dict(
            await a.cost.summary(
                from_date=today, to_date=today, group_by=["source"], measures=["compute"]
            )
        )
    by_source = {r["source"]: r for r in out["rows"]}
    assert by_source[source["id"]]["source_name"] == name
    assert by_source[source["id"]]["compute_cpu_s"] > 0
