"""The fleet gauge statements on a real ClickHouse, over 5,000 entries: the code state read
returns one row per entry and key, the tier-record read one row per record with only the
failing ones' values, and the trust census one row; none reads a code-row table or the
memory links, and none binds a list of entries. Each prints its read_rows and read_bytes
from system.query_log."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

ENTRIES = 5000
ORGS = 10
FAILING = 3


def _health(state: str, kind: str = "") -> str:
    return json.dumps(
        {
            "error": "clang: exit 1" if state == "failing" else "",
            "failed_passes": 4 if state == "failing" else 0,
            "failing_since": "",
            "fix": "",
            "kind": kind,
            "last_failed_at": "",
            "last_ok_at": "",
            "state": state,
        }
    )


def _read(ch_client: Any, where: str, marker: str) -> dict[str, Any]:
    """The last finished query whose `where` column carries `marker`: its rows, bytes and
    tables."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT read_rows, read_bytes, tables FROM system.query_log "
        f"WHERE type = 'QueryFinish' AND position({where}, {{m:String}}) > 0 "
        "AND NOT has(databases, 'system') "
        "AND event_time > now() - INTERVAL 10 MINUTE ORDER BY event_time DESC LIMIT 1",
        parameters={"m": marker},
    ).result_rows
    assert rows, marker
    read_rows, read_bytes, tables = rows[0]
    return {"read_rows": read_rows, "read_bytes": read_bytes, "tables": list(tables)}


def _no_code_rows(tables: list[str]) -> None:
    assert "loom.memory_code_links" not in tables, tables
    assert all(t == "loom.code_index_state" or not t.startswith("loom.code_") for t in tables)


@pytest.fixture
def fleet(ch_client: Any) -> dict[str, Any]:
    """5,000 entries in ten orgs, each with the watermark, fetch, lag, reconcile and clang
    tier-health rows; three clang records failing."""
    orgs = [unique_org(f"fleet{i}") for i in range(ORGS)]
    entries = [(orgs[i % ORGS], f"code-{i}") for i in range(ENTRIES)]
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    tip = "c" * 40
    rows: list[list[Any]] = []
    for i, (org, ns) in enumerate(entries):
        lags = json.dumps({"tip": tip, "lags": {"git_head": ["a" * 40, i % 9]}})
        state = "failing" if i < FAILING else "ok"
        for key, value in (
            ("git_head", "a" * 40),
            ("clone_head", tip),
            ("tier_lags", lags),
            ("reconcile", str(i % 300)),
            ("tier_health:clang", _health(state, "disk" if state == "failing" else "")),
        ):
            rows.append([org, ns, key, value, "", now, 1])
    ch_client.insert(
        "loom.code_index_state",
        rows,
        column_names=[
            "org",
            "namespace",
            "state_key",
            "state_value",
            "detail",
            "updated_at",
            "version",
        ],
    )
    return {"orgs": orgs, "entries": entries}


def test_the_state_read_returns_a_row_per_entry_and_key(ch_client: Any, fleet: dict) -> None:
    from server.code.domain.index import tier_lags
    from server.observability.otel_probes import _CODE_STATE_SQL

    keys = [*tier_lags.WATERMARK_KEYS, tier_lags.KEY, tier_lags.CLONE_HEAD_KEY, "reconcile"]
    marker = f"fleet-state-{uuid.uuid4().hex[:8]}"
    result = ch_client.query(
        _CODE_STATE_SQL, parameters={"keys": sorted(set(keys))}, settings={"log_comment": marker}
    ).result_rows
    ours = {(o, n) for o, n in fleet["entries"]}
    mine = [r for r in result if (r[0], r[1]) in ours]
    # git_head, clone_head, tier_lags, reconcile and the tier-health record
    assert len(mine) == 5 * ENTRIES
    records = [json.loads(r[3]) for r in mine if r[2] == "tier_health:clang"]
    assert all(set(rec) == {"state", "kind"} for rec in records)
    assert sum(rec["state"] == "failing" for rec in records) == FAILING
    read = _read(ch_client, "log_comment", marker)
    _no_code_rows(read["tables"])
    print(f"_CODE_STATE_SQL: {read}")


def test_the_tier_record_read_returns_each_record_and_only_the_failing_values(
    ch_client: Any, fleet: dict
) -> None:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    async def read() -> list[dict[str, Any]]:
        client = get_client()
        await client.connect()
        try:
            return await CodeRepo().tier_records("tier_health:")
        finally:
            await client.disconnect()

    started = time.monotonic()
    rows = asyncio.run(read())
    elapsed_ms = (time.monotonic() - started) * 1000
    ours = set(fleet["entries"])
    mine = [r for r in rows if (r["org"], r["namespace"]) in ours]
    assert len(mine) == ENTRIES and {r["tier"] for r in mine} == {"clang"}
    failing = {(r["org"], r["namespace"]) for r in mine if r["failing"]}
    assert failing == set(fleet["entries"][:FAILING])
    read = _read(ch_client, "query", "JSONExtractString(state_value, 'state') = 'failing'")
    _no_code_rows(read["tables"])
    print(f"tier_records: {read}, {elapsed_ms:.0f} ms")


def test_the_trust_census_returns_one_row_with_the_per_trust_sums(ch_client: Any) -> None:
    from server.observability.otel_probes import _AGENT_TRUSTS_SQL

    org = unique_org("trusts")
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    trusts = [("full", 3), ("open", 100)]
    ch_client.insert(
        "loom.machine_identities",
        [
            [name, org, [], "", "https://issuer", "loom", {}, 1, "it", now, 1, "sub", cap]
            for name, cap in trusts
        ],
        column_names=[
            "name",
            "org",
            "ns_roles",
            "public_keys",
            "issuer",
            "audience",
            "claims",
            "active",
            "updated_by",
            "updated_at",
            "version",
            "agent_claim",
            "max_agents",
        ],
    )
    agents = [("full", i, now - timedelta(days=1)) for i in range(3)]
    agents += [("open", i, now) for i in range(60)]
    ch_client.insert(
        "loom.namespaces",
        [[org, f"agent-{name}-{i}", "", [f"machine:{name}"], made] for name, i, made in agents],
        column_names=["org", "namespace", "owner_email", "tags", "created_at"],
    )
    marker = f"fleet-trusts-{uuid.uuid4().hex[:8]}"
    params = {"surge": 50, "window": 600}
    result = ch_client.query(
        _AGENT_TRUSTS_SQL, parameters=params, settings={"log_comment": marker}
    ).result_rows
    assert len(result) == 1
    agents_total, at_cap, trusts_total, surging = result[0]
    # every trust on the store counts; this org's two add 63 agents, one cap, one surge
    assert agents_total >= 63 and at_cap >= 1 and trusts_total >= 2 and surging >= 1
    scoped = _AGENT_TRUSTS_SQL.replace(
        "WHERE active = 1 AND agent_claim != ''",
        "WHERE active = 1 AND agent_claim != '' AND org = {org:String}",
    )
    assert scoped != _AGENT_TRUSTS_SQL
    mine = ch_client.query(scoped, parameters={**params, "org": org}).result_rows
    assert mine == [(63, 1, 2, 1)]
    read = _read(ch_client, "log_comment", marker)
    assert set(read["tables"]) == {"loom.machine_identities", "loom.namespaces"}
    print(f"_AGENT_TRUSTS_SQL: {read}")
