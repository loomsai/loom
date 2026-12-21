"""The knowledge, code, tracker, password-link, namespace.get and cost-cap reads of the
namespace registry under the Postgres authority, on a database of the test's own
(LOOM_PG_DSN) and no ClickHouse: each answers from the registry's Postgres head as its
ClickHouse statement answers from the mirror. What they read from ClickHouse beside the head
(the cost caps' spend) is a stub; the org's default retention days are read in the head's
statement."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import repos
from server.code.app.index import ingest_pass
from server.code.domain.index import repos as configured
from server.core import pg, pg_mirrors, pg_org_retention, pg_registry
from server.identity.app import namespace, password_link
from server.knowledge.store import conversations, legal_holds, sources
from server.knowledge.store.sources import DirectoryRow
from server.observability import budget
from server.settings import settings
from server.tracker.app import sources as tracker_sources
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG = "registry-plane"
OTHER = "registry-plane-other"

ROWS: list[dict[str, Any]] = [
    {
        "org": ORG,
        "namespace": "home",
        "owner_email": "agent-1",
        "tags": ["agent:one", "trust:claim"],
        "conversation_logging_enabled": True,
        "retention_days": 30,
        "visibility": "public",
        "join_policy": "approval",
        "requires_approval": True,
        "classification": "restricted",
        "kind": "tracker",
        "daily_cost_cap_usd": 5.0,
        "daily_user_cost_cap_usd": 2.0,
        "budget_alert_inbox": "ops",
    },
    {"org": ORG, "namespace": "signup", "owner_email": "signup"},
    {
        "org": ORG,
        "namespace": "retired",
        "owner_email": "agent-2",
        "tags": ["agent:two", "trust:abc"],
        "active": False,
    },
    {"org": ORG, "namespace": "sso", "contact_email": "pat@example.com"},
    {
        "org": ORG,
        "namespace": "password",
        "contact_email": "pat@example.com",
        "password_hash": "stored-hash",
    },
    {"org": OTHER, "namespace": "sso", "contact_email": "pat@example.com"},
    # Named as an active row of ORG: a read of keys pairs org and name by position.
    {"org": OTHER, "namespace": "home", "active": False},
]


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        # The database has no sender: a write owes its delivery and does not wait for it.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        try:
            await pg_registry.write(ROWS)
            yield target
        finally:
            await pg.close_pool()


async def test_the_knowledge_reads_answer_from_the_head(dsn: str) -> None:
    assert await conversations.namespace_logging_enabled(ORG, "home") is True
    assert await conversations.namespace_logging_enabled(ORG, "signup") is False
    assert await conversations.namespace_logging_enabled(ORG, "nobody") is False
    assert await legal_holds.namespace_retention_days(ORG, "home") == 30
    assert await legal_holds.namespace_retention_days(ORG, "nobody") == 0

    assert await sources.directory_row(ORG, "signup") == DirectoryRow(False, True)
    assert await sources.directory_row(ORG, "home") == DirectoryRow(False, False)
    assert await sources.directory_row(ORG, "retired") == DirectoryRow(True, False)
    assert await sources.directory_row(ORG, "nobody") == DirectoryRow(False, False)
    keys = [(ORG, "retired"), (ORG, "home"), (ORG, "nobody"), (OTHER, "retired")]
    assert await sources.inactive_namespaces(keys) == {(ORG, "retired")}

    # Active, carrying the tag and owned by the agent.
    assert await sources.is_agent_home(ORG, "home", tag="agent:one", agent="agent-1")
    assert not await sources.is_agent_home(ORG, "home", tag="agent:one", agent="agent-2")
    assert not await sources.is_agent_home(ORG, "home", tag="agent:two", agent="agent-1")
    assert not await sources.is_agent_home(ORG, "retired", tag="agent:two", agent="agent-2")
    # A trust's mark, active or released; the claim's own mark names no trust.
    claim = {"prefix": "trust:", "claim_tag": "trust:claim"}
    assert await sources.trust_made(ORG, "retired", **claim)
    assert not await sources.trust_made(ORG, "home", **claim)
    assert not await sources.trust_made(ORG, "nobody", **claim)


async def test_the_code_and_tracker_reads_answer_from_the_head(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = [SimpleNamespace(org=ORG, namespace=ns) for ns in ("home", "retired", "nobody")]
    entries.append(SimpleNamespace(org=OTHER, namespace="retired"))
    monkeypatch.setattr(configured, "configured_repos", lambda: entries)
    assert await ingest_pass._inactive_namespaces() == {(ORG, "retired")}

    keys = [(ORG, "home"), (ORG, "retired"), (ORG, "nobody"), (OTHER, "sso")]
    rows = await repos._policy_rows(None, keys)
    assert sorted(rows, key=lambda r: r["org"]) == [
        {
            "org": ORG,
            "namespace": "home",
            "visibility": "public",
            "requires_approval": True,
            "kind": "tracker",
            "join_policy": "approval",
            "classification": "restricted",
        },
        {
            "org": OTHER,
            "namespace": "sso",
            "visibility": "private",
            "requires_approval": False,
            "kind": "memory",
            "join_policy": "inherit",
            "classification": "standard",
        },
    ]

    rows = await tracker_sources._directory_rows(ORG, ["home", "retired", "nobody"])
    assert sorted(rows) == ["home", "retired"]
    assert rows["home"] == {
        "namespace": "home",
        "visibility": "public",
        "join_policy": "approval",
        "requires_approval": True,
        "classification": "restricted",
        "kind": "tracker",
        "active": True,
    }
    assert rows["retired"]["active"] is False


async def test_the_sso_accounts_are_the_passwordless_active_ones(dsn: str) -> None:
    async def accounts(email: str, org: str = "") -> list[tuple[str, str]]:
        return [(a["org"], a["namespace"]) for a in await password_link.sso_accounts(email, org)]

    assert await accounts("Pat@example.com") == [(ORG, "sso"), (OTHER, "sso")]
    assert await accounts("pat@example.com", ORG) == [(ORG, "sso")]
    assert await accounts("nobody@example.com") == []


async def test_the_reads_beside_org_retention_take_the_rows_from_the_head(dsn: str) -> None:
    rows = await conversations.session_reach_rows(ORG, ["home", "retired", "nobody"])
    assert [r["org_retention_days"] for r in rows] == [0, 0]  # no default set
    at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    await pg_org_retention.write(
        {
            "org": ORG,
            "retention_days": 90,
            "retention_changed_at": at,
            "retention_lowered_at": at,
            "retention_lengthened_at": at,
            "updated_by": "admin",
            "updated_at": at,
        }
    )
    rows = await conversations.session_reach_rows(ORG, ["home", "retired", "nobody"])
    assert sorted(rows, key=lambda r: r["namespace"]) == [
        {
            "namespace": "home",
            "owner_email": "agent-1",
            "conversation_logging_enabled": True,
            "retention_days": 30,
            "org_retention_days": 90,
        },
        {
            "namespace": "retired",
            "owner_email": "agent-2",
            "conversation_logging_enabled": False,
            "retention_days": 0,
            "org_retention_days": 90,
        },
    ]

    row = await namespace._registry_row(ORG, "home")
    assert row is not None
    assert sorted(row) == sorted([*namespace._GET_COLUMNS, "org_retention_days"])
    assert {c: row[c] for c in ("tags", "visibility", "join_policy", "classification")} == {
        "tags": ["agent:one", "trust:claim"],
        "visibility": "public",
        "join_policy": "approval",
        "classification": "restricted",
    }
    assert (row["retention_days"], row["org_retention_days"], row["kind"]) == (30, 90, "tracker")
    assert row["created_at"].tzinfo is None
    assert await namespace._registry_row(ORG, "nobody") is None
    # Another org's default is not this org's.
    other = await namespace._registry_row(OTHER, "sso")
    assert other is not None and other["org_retention_days"] == 0


class _Spend:
    """The cost caps' ClickHouse statement: one operation's spend and one user's."""

    def __init__(self) -> None:
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.params.append(params)
        spend = {"org": ORG, "namespace": "home", "operation": "op", "spent": 1.5}
        return [
            {**spend, "scope": "n", "user_id": ""},
            {**spend, "scope": "u", "user_id": "bob", "spent": 0.5},
        ]


async def test_the_cost_caps_are_the_heads(dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "default_daily_user_cost_cap_usd", 0.0)
    spend = _Spend()
    read = await budget._read([(ORG, "home"), (ORG, "signup")], users="capped", ch=spend)
    # Only the namespace with a user cap of its own has its users read.
    assert spend.params == [{"pairs": [(ORG, "home"), (ORG, "signup")], "read": [(ORG, "home")]}]
    assert read[ORG, "home"].policy == {
        "daily_cost_cap_usd": 5.0,
        "daily_user_cost_cap_usd": 2.0,
        "budget_alert_inbox": "ops",
    }
    assert read[ORG, "home"].ops == {"op": 1.5} and read[ORG, "home"].users == {"bob": 0.5}
    assert read[ORG, "signup"].policy == {
        "daily_cost_cap_usd": 0.0,
        "daily_user_cost_cap_usd": 0.0,
        "budget_alert_inbox": "",
    }
    assert read[ORG, "signup"].users is None
