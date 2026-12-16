"""The analytics export's statements on a live ClickHouse: one UTC day of the
ledger summed per operation, the namespace snapshot, the exact columns that
leave Loom, hashed names, and Parquet output.

Skips cleanly when LOOM_CH_HOST is unset.
"""

from __future__ import annotations

import hashlib
import itertools
import os
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

import pytest

from server import __version__
from server.auth.revocation import SCIM_PREFIX
from server.core.ch import CHClient, get_client
from server.core.paths import REPO_ROOT
from server.insights.app.analytics_export import name_hash_key
from server.insights.store.adoption_telemetry import domain_snapshot, window_report
from server.insights.store.analytics_export import (
    ENTITIES,
    NAME_COLUMNS,
    NAMESPACES_SQL,
    ROW_ORDER,
    STATEMENT_SETTINGS,
    USAGE_SQL,
    _hashed,
    name_hash_sql,
    parquet,
)
from tests.integration._resources import unique_org
from tests.siphash_reference import siphash_2_4_128

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)

DAY = date(2026, 1, 2)
KEY = name_hash_key("test-key")

# Every column that leaves Loom. A column added to a statement fails here until
# it is added to this list, on purpose: the list is the export's allowlist.
COLUMNS = {
    "usage": [
        "org", "namespace", "agent", "operation", "kind", "transport", "traffic_class", "day",
        "ops", "errors", "server_errors", "slow", "input_tokens", "output_tokens",
        "embedding_tokens", "llm_calls", "cost_usd", "bytes_written", "latency_p50_ms",
        "latency_p95_ms", "latency_p99_ms", "users", "sessions", "snapshot_at",
    ],
    "namespaces": [
        "org", "namespace", "registered", "kind", "visibility", "active", "created_on",
        "live_memories", "last_memory_on", "day", "snapshot_at",
    ],
}  # fmt: skip


@pytest.fixture
async def ch() -> AsyncIterator[CHClient]:
    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


async def _file_rows(ch: CHClient, entity: str) -> list[dict[str, Any]]:
    """The rows of the Parquet file the export ships for `entity`, in file
    order, decoded by ClickHouse: what the warehouse loads, not raw bytes."""
    body = await parquet(entity, DAY, name_key=KEY, ch=ch)
    table = f"default.it_analytics_{uuid.uuid4().hex}"
    params = {"day": DAY, "k0": KEY[0], "k1": KEY[1]}
    await ch.execute(
        f"CREATE TABLE {table} ENGINE = Memory AS SELECT * FROM ({_hashed(entity)}) LIMIT 0",
        params,
    )
    try:
        await ch.client.raw_insert(table, insert_block=body, fmt="Parquet")
        return await ch.query_all(f"SELECT * FROM {table} SETTINGS max_threads = 1")
    finally:
        await ch.execute(f"DROP TABLE {table}")


def _event(org: str, ts: str, **kw: Any) -> dict[str, Any]:
    row = {
        "ts": datetime.fromisoformat(ts),
        "org": org,
        "namespace": "ns",
        "agent": "a",
        "user_id": "u1",
        "session_id": "s1",
        "operation": "memory.set",
        "kind": "request",
        "request_id": ts,
        "latency_ms": 10,
        "success": True,
        "transport": "http",
        "status_class": "ok",
        "slo_class": "write",
        "traffic_class": "",
        "budget_ms": 100,
        "input_tokens": 0,
        "output_tokens": 0,
        "embedding_tokens": 0,
        "llm_calls": 0,
        "upstream_cost_usd": Decimal(0),
    }
    return {**row, **kw}


async def test_usage_sums_one_utc_day_per_operation(ch: CHClient) -> None:
    org = unique_org("analytics")
    await ch.insert(
        "loom.agent_events",
        [
            _event(org, "2026-01-02 00:00:00", upstream_cost_usd=Decimal("0.25"), input_tokens=7),
            _event(
                org,
                "2026-01-02 12:00:00",
                user_id="u2",
                latency_ms=300,
                success=False,
                status_class="server",
            ),
            _event(org, "2026-01-02 23:59:59.999", user_id="-", session_id="-"),
            # Slow as the SLI counts it: an `ok` request past its budget. The
            # server error above at 300 ms is an error, not a slow request.
            _event(org, "2026-01-02 13:00:00", latency_ms=250),
            _event(org, "2026-01-01 23:59:59.999"),
            _event(org, "2026-01-03 00:00:00"),
            _event(org, "2026-01-02 08:00:00", operation="memory.get", transport="mcp"),
            # Every `me.*` operation leaves as `me`, whatever follows the prefix.
            # Ledgered as the transport writes them: no SLO class, no budget.
            _event(
                org,
                "2026-01-02 09:00:00",
                operation="me.alice@example.com",
                slo_class="",
                budget_ms=0,
                latency_ms=40,
            ),
            _event(
                org,
                "2026-01-02 09:30:00",
                operation="me.sharing-summary",
                slo_class="",
                budget_ms=0,
                latency_ms=40,
            ),
            # A deferred conflict judgement: an LLM call, not a request.
            _event(
                org,
                "2026-01-02 10:00:00",
                kind="settle",
                slo_class="",
                budget_ms=0,
                latency_ms=900,
            ),
        ],
    )
    # A profile that resolves names to columns before aliases gives the same rows.
    for prefer_column in (0, 1):
        rows = await ch.query_all(
            f"SELECT * FROM ({USAGE_SQL}) WHERE org = {{org:String}} "
            f"SETTINGS prefer_column_name_to_alias = {prefer_column}",
            {"day": DAY, "org": org},
        )
        by_op = {(r["operation"], r["kind"]): r for r in rows}
        assert sorted(by_op) == [
            ("me", "request"),
            ("memory.get", "request"),
            ("memory.set", "request"),
            ("memory.set", "settle"),
        ]
        # Outside the SLI rollup (no SLO class, no budget): neither slow nor timed.
        for outside in (by_op[("me", "request")], by_op[("memory.set", "settle")]):
            assert (outside["slow"], outside["latency_p50_ms"], outside["latency_p99_ms"]) == (
                0,
                0,
                0,
            )
        assert by_op[("me", "request")]["ops"] == 2
        s = by_op[("memory.set", "request")]
        assert (s["ops"], s["errors"], s["server_errors"], s["slow"]) == (4, 1, 1, 1)
        # Over the three `ok` requests (10, 10, 250 ms), not the 300 ms error.
        assert (s["latency_p50_ms"], s["latency_p99_ms"]) == (10, 250)
        assert (s["users"], s["sessions"]) == (2, 1)
        assert (s["input_tokens"], s["cost_usd"]) == (7, Decimal("0.25"))
        assert (s["namespace"], s["agent"], s["transport"], s["day"]) == ("ns", "a", "http", DAY)
        assert s["kind"] == "request"
        assert by_op[("memory.get", "request")]["ops"] == 1
    shipped = {r["operation"] for r in await _file_rows(ch, "usage")}
    assert "me" in shipped and not [op for op in shipped if op.startswith("me.")]


async def test_adoption_report_contains_deployment_totals_and_contact_domains(ch: CHClient) -> None:
    start = datetime(2001, 10, 9, tzinfo=UTC)
    end = start + timedelta(hours=12)
    day = start.date()
    org = unique_org("adoption")
    stamp = f"{day} 06:00:00"
    event = partial(_event, org, namespace="duplicate-one")
    await ch.insert(
        "loom.agent_events",
        [
            event(stamp, llm_calls=1, input_tokens=7, output_tokens=3, embedding_tokens=5),
            event(stamp, operation="code.ask", transport="mcp", agent="b"),
            event(stamp, success=False, status_class="server"),
            _event(org, stamp, namespace="password-account"),
            _event(org, stamp, namespace="idn"),
            event(stamp, traffic_class="bench"),
            event(stamp, traffic_class="background"),
            _event(org, stamp, kind="worker"),
            _event(org, stamp, slo_class=""),
            event(f"{day} 00:00:00", traffic_class="production", operation="knowledge.get"),
            _event(org, "2001-10-08 23:59:59.999"),
            _event(org, f"{day} 12:00:00"),
        ],
    )
    await ch.insert(
        "loom.agent_events_private",
        [_event(org, stamp, namespace="acl-" + "a" * 24, mirror_marked=1, input_tokens=100)],
    )
    installation_id = uuid.uuid4()
    domain = f"{org}.example.test"
    idn = f"{org}.xn--p1ai"
    namespace = {
        "org": org,
        "owner_email": f"account@{domain}",
        "contact_email": f"account@{domain}",
        "tags": ["oidc-jit"],
        "classification": "standard",
        "password_hash": "",
    }
    await ch.insert(
        "loom.namespaces",
        [
            {**namespace, "namespace": "duplicate-one"},
            {**namespace, "namespace": "duplicate-two"},
            {**namespace, "namespace": "second", "contact_email": f"second@{domain}"},
            {**namespace, "namespace": "idn", "contact_email": f"second@{idn}"},
            {
                **namespace,
                "namespace": "configured-restricted",
                "contact_email": f"excluded@{domain}",
            },
            {
                **namespace,
                "namespace": "password-account",
                "contact_email": f"other@{domain}",
                "password_hash": "password",
                "tags": [],
            },
            {
                **namespace,
                "namespace": "restricted",
                "contact_email": f"hidden@{domain}",
                "classification": "restricted",
            },
        ],
    )
    report = await window_report(
        start,
        end,
        installation_id,
        restricted={(org, "configured-restricted")},
        scim_prefix=SCIM_PREFIX,
        ch=ch,
    )
    domains = report.pop("user_domains")
    assert {"domain": domain, "user_count": 3, "successful_requests": 4} in domains
    assert {"domain": idn, "user_count": 1, "successful_requests": 1} in domains
    assert report.pop("total_namespaces") >= 5
    version = await ch.query_one(
        "SELECT version() AS version, getSettingOrDefault('cloud_mode', false) AS cloud"
    )
    assert version is not None
    assert report == {
        "schema_version": 2,
        "installation_id": str(installation_id),
        "day": day.isoformat(),
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "loom_version": __version__,
        "clickhouse_version": version["version"],
        "clickhouse_hosting": "cloud" if version["cloud"] else "oss",
        "requests": 6,
        "successful_requests": 5,
        "server_errors": 1,
        "active_orgs": 1,
        "active_namespaces": 3,
        "active_agents": 2,
        "active_sessions": 3,
        "memory_requests": 3,
        "code_requests": 1,
        "knowledge_requests": 1,
        "conversation_requests": 0,
        "tracker_requests": 0,
        "task_requests": 0,
        "mcp_requests": 1,
        "http_requests": 4,
        "llm_calls": 1,
        "input_tokens": 7,
        "output_tokens": 3,
        "embedding_tokens": 5,
    }
    idle = await window_report(
        end + timedelta(days=2),
        end + timedelta(days=2, hours=12),
        installation_id,
        restricted=set(),
        scim_prefix=SCIM_PREFIX,
        ch=ch,
    )
    assert idle["requests"] == 0
    assert idle["daily_successful_requests"] == 0
    assert idle["active_accounts"] == 0
    assert idle["serving_processes"] == 0
    assert idle["user_domains"] == []


async def test_adoption_report_deduplicates_daily_activity(ch: CHClient) -> None:
    start = datetime(2001, 10, 12, tzinfo=UTC)
    noon = start + timedelta(hours=12)
    midnight = start + timedelta(days=1)
    org = unique_org("adoption")
    other_org = unique_org("adoption")
    company = f"{org}.example.test"
    restricted = {(org, "configured-restricted")}

    def request(
        when: datetime, namespace: str, subject: str, *, tenant: str = org, **fields: Any
    ) -> dict[str, Any]:
        return _event(
            tenant,
            when.isoformat(),
            namespace=namespace,
            subject=subject,
            instance=fields.pop("instance", "host-one:11"),
            **fields,
        )

    await ch.insert(
        "loom.agent_events",
        [
            request(start, "first", "alice"),
            request(noon, "second", "alice", user_id="claimed-elsewhere"),
            request(noon, "first", "sa:integration", instance="host-two:12"),
            request(noon, "first", "alice", tenant=other_org),
            request(noon, "first", "", user_id="unverified", instance="unknown:13"),
            request(noon, "classified", "restricted-account"),
            request(
                noon,
                "configured-restricted",
                "operator-restricted-account",
                instance="host-three:14",
            ),
            request(noon, "first", "benchmark", traffic_class="bench", instance="host-four:15"),
            request(noon, "first", "background", traffic_class="background"),
            request(noon, "first", "server-error", success=False, status_class="server"),
            request(midnight, "first", "next-day", instance=""),
        ],
    )
    await ch.insert(
        "loom.agent_events_private",
        [request(noon, "acl-" + "e" * 24, "mirror", mirror_marked=1)],
    )
    await ch.insert(
        "loom.namespaces",
        [
            {
                "org": tenant,
                "namespace": name,
                "contact_email": f"shared-contact@{company}",
                "classification": classification,
            }
            for tenant, name, classification in [
                (org, "first", "standard"),
                (org, "second", "standard"),
                (other_org, "first", "standard"),
                (org, "classified", "restricted"),
                (org, "configured-restricted", "standard"),
            ]
        ],
    )
    installation_id = uuid.uuid4()
    first = await window_report(
        start, noon, installation_id, restricted=restricted, scim_prefix=SCIM_PREFIX, ch=ch
    )
    assert first["schema_version"] == 2
    assert "daily_successful_requests" not in first
    assert "active_accounts" not in first
    assert "serving_processes" not in first
    assert "domain_activity" not in first

    daily = await window_report(
        noon, midnight, installation_id, restricted=restricted, scim_prefix=SCIM_PREFIX, ch=ch
    )
    assert daily["schema_version"] == 3
    assert daily["daily_successful_requests"] == 7
    assert daily["active_accounts"] == 5
    assert daily["serving_processes"] == 3
    assert {"domain": company, "user_count": 1, "successful_requests": 5} in daily["user_domains"]
    assert {
        "domain": company,
        "active_accounts": 3,
        "successful_requests": 5,
        "serving_processes": 2,
    } in daily["domain_activity"]

    observed_at = noon + timedelta(minutes=5)
    snapshot = await domain_snapshot(observed_at, installation_id, restricted=restricted, ch=ch)
    assert snapshot is not None
    assert snapshot["schema_version"] == 4
    assert snapshot["observed_at"] == observed_at.isoformat()
    assert snapshot["day"] == start.date().isoformat()
    assert snapshot["installation_id"] == str(installation_id)
    assert snapshot["clickhouse_version"]
    assert snapshot["clickhouse_hosting"] == first["clickhouse_hosting"]
    assert snapshot["domain_activity"] == [
        {
            "domain": company,
            "active_accounts": 3,
            "successful_requests": 5,
            "serving_processes": 2,
        }
    ]

    unstamped = await window_report(
        noon + timedelta(days=1),
        midnight + timedelta(days=1),
        installation_id,
        restricted=restricted,
        scim_prefix=SCIM_PREFIX,
        ch=ch,
    )
    assert unstamped["active_accounts"] == 1
    assert unstamped["serving_processes"] is None
    assert {
        "domain": company,
        "active_accounts": 1,
        "successful_requests": 1,
        "serving_processes": None,
    } in unstamped["domain_activity"]


async def test_adoption_report_includes_all_domains_active_before_noon(ch: CHClient) -> None:
    start = datetime(2001, 10, 15, tzinfo=UTC)
    noon = start + timedelta(hours=12)
    midnight = start + timedelta(days=1)
    org = unique_org("adoption")
    domain_names = {"gmail.com", *(f"contact-{index:02}.{org}.example.test" for index in range(34))}
    await ch.insert(
        "loom.namespaces",
        [
            {"org": org, "namespace": f"contact-{index}", "contact_email": f"user@{domain}"}
            for index, domain in enumerate(sorted(domain_names))
        ],
    )
    await ch.insert(
        "loom.agent_events",
        [
            _event(org, start.isoformat(), namespace=f"contact-{index}", subject="user")
            for index in range(len(domain_names))
        ],
    )
    installation_id = uuid.uuid4()
    first = await window_report(
        start, noon, installation_id, restricted=set(), scim_prefix=SCIM_PREFIX, ch=ch
    )
    assert len(first["user_domains"]) == 30
    assert "gmail.com" not in {row["domain"] for row in first["user_domains"]}

    last = await window_report(
        noon, midnight, installation_id, restricted=set(), scim_prefix=SCIM_PREFIX, ch=ch
    )
    assert last["successful_requests"] == 0
    assert last["daily_successful_requests"] == len(domain_names)
    assert {row["domain"] for row in last["user_domains"]} == domain_names
    assert {row["domain"] for row in last["domain_activity"]} == domain_names
    assert all(row["successful_requests"] == 1 for row in last["domain_activity"])


async def test_hashed_names_are_the_keyed_hash_of_the_stored_names(ch: CHClient) -> None:
    org = unique_org("analytics")
    await ch.insert("loom.agent_events", [_event(org, "2026-01-02 06:00:00")])
    params = {"day": DAY, "k0": KEY[0], "k1": KEY[1]}
    want = await ch.query_one(
        f"SELECT {name_hash_sql('{org:String}')} AS h, "
        f"{name_hash_sql("'ns'")} AS ns, {name_hash_sql("'a'")} AS a",
        {**params, "org": org},
    )
    rows = await ch.query_all(
        f"SELECT * FROM ({_hashed('usage')}) WHERE org = {{h:String}}", {**params, "h": want["h"]}
    )
    assert [(r["namespace"], r["agent"], r["ops"]) for r in rows] == [(want["ns"], want["a"], 1)]
    shipped = {r["org"] for r in await _file_rows(ch, "usage")}
    assert want["h"] in shipped and org not in shipped


@pytest.mark.parametrize("entity", sorted(ENTITIES))
async def test_the_file_is_in_hash_order_never_name_order(ch: CHClient, entity: str) -> None:
    org = unique_org("analytics")
    # Two names whose hash order is the reverse of their own: a file sorted by
    # the names puts their rows out of hash order.
    hashed = await ch.query_all(
        f"SELECT n, {name_hash_sql('n')} AS h FROM (SELECT concat('n', toString(number)) AS n "
        "FROM numbers(50))",
        {"k0": KEY[0], "k1": KEY[1]},
    )
    first = min(hashed, key=lambda r: r["n"])
    second = next(r for r in sorted(hashed, key=lambda r: r["n"]) if r["h"] < first["h"])
    names = [first["n"], second["n"]]
    await ch.insert(
        "loom.agent_events", [_event(org, "2026-01-02 07:00:00", namespace=n) for n in names]
    )
    await ch.insert(
        "loom.namespaces",
        [
            {"org": org, "namespace": n, "owner_email": "x@example.com", "kind": "memory"}
            for n in names
        ],
    )
    columns = ROW_ORDER[entity].split(", ")
    order = [tuple(str(r[c]) for c in columns) for r in await _file_rows(ch, entity)]
    assert order == sorted(order)
    # A profile that resolves names to columns before aliases sorts the same.
    for prefer_column in (0, 1):
        rows = await ch.query_all(
            f"{_hashed(entity)} SETTINGS prefer_column_name_to_alias = {prefer_column}",
            {"day": DAY, "k0": KEY[0], "k1": KEY[1]},
        )
        order = [tuple(str(r[c]) for c in columns) for r in rows]
        assert order == sorted(order), prefer_column


async def test_the_operator_guides_join_sql_computes_the_exported_hash(ch: CHClient) -> None:
    # The ```sql block of the operator guide, run as a warehouse would run it.
    guide = (REPO_ROOT / "docs/operations/analytics-export.md").read_text()
    (sql,) = re.findall(r"```sql\n(.*?)```", guide, re.S)
    secret = "s" * 32
    sql = sql.replace("FROM tenants", "FROM (SELECT 'tenant-1' AS tenant_id)")
    row = await ch.query_one(sql, {"key": secret})
    k0, k1 = name_hash_key(secret)
    want = await ch.query_one(f"SELECT {name_hash_sql("'tenant-1'")} AS h", {"k0": k0, "k1": k1})
    assert row["hashed_tenant_id"] == want["h"]


@pytest.mark.parametrize("name", ["", "ns", "agent-alice-laptop", "x" * 8, "tenant-" * 9])
async def test_a_hashed_name_is_reference_siphash_under_the_documented_key(
    ch: CHClient, name: str
) -> None:
    # Any system with the key reproduces the hash: SipHash-2-4-128 under the
    # first 16 bytes of SHA-256(key), as the operator guide documents.
    secret = "s" * 32
    k0, k1 = name_hash_key(secret)
    row = await ch.query_one(
        f"SELECT {name_hash_sql('{name:String}')} AS h", {"k0": k0, "k1": k1, "name": name}
    )
    key = hashlib.sha256(secret.encode()).digest()[:16]
    assert row["h"] == siphash_2_4_128(key, name.encode()).hex()


@pytest.mark.parametrize("entity", sorted(ENTITIES))
async def test_the_columns_that_leave_loom_are_exactly_the_allowlist(
    ch: CHClient, entity: str
) -> None:
    params = {"day": DAY, "k0": KEY[0], "k1": KEY[1]}
    for sql in (ENTITIES[entity], _hashed(entity)):
        rows = await ch.query_all(f"DESCRIBE TABLE ({sql})", params)
        assert [r["name"] for r in rows] == COLUMNS[entity]


# Profile settings that change a statement's column types or join and alias
# resolution, each tried on and off around the statement as shipped.
PROFILE_SETTINGS = (
    "join_use_nulls",
    "prefer_column_name_to_alias",
    "cast_keep_nullable",
    "aggregate_functions_null_for_empty",
)


# Profile settings that cut a result short with no error when left to the server.
TRUNCATING_PROFILES = (
    {"limit": 1},
    {"offset": 1},
    {"max_result_rows": 1, "result_overflow_mode": "break"},
    {"max_rows_to_group_by": 1, "group_by_overflow_mode": "any"},
    {"max_rows_to_read_leaf": 1, "read_overflow_mode_leaf": "break"},
)


@pytest.mark.parametrize("entity", sorted(ENTITIES))
@pytest.mark.parametrize("profile", TRUNCATING_PROFILES, ids=lambda p: ",".join(p))
async def test_a_profile_never_cuts_the_file_short(
    ch: CHClient, entity: str, profile: dict[str, object]
) -> None:
    org = unique_org("analytics")
    names = [f"n{i}" for i in range(3)]
    await ch.insert(
        "loom.agent_events", [_event(org, "2026-01-02 05:00:00", namespace=n) for n in names]
    )
    await ch.insert(
        "loom.namespaces",
        [
            {"org": org, "namespace": n, "owner_email": "x@example.com", "kind": "memory"}
            for n in names
        ],
    )
    params = {"day": DAY, "k0": KEY[0], "k1": KEY[1]}
    shipped = f"{_hashed(entity)} {STATEMENT_SETTINGS}"
    whole = await ch.client.query(shipped, parameters=params)
    # A whole file or an error: never a partial file, which an upload would keep.
    try:
        under_profile = await ch.client.query(shipped, parameters=params, settings=profile)
    except Exception as e:  # noqa: BLE001 — refusing is the other acceptable outcome
        assert "TOO_MANY_ROWS" in str(e) or "exceeded" in str(e), e
        return
    assert len(under_profile.result_rows) == len(whole.result_rows) >= 3


@pytest.mark.parametrize("entity", sorted(ENTITIES))
async def test_the_file_schema_does_not_depend_on_the_profile(ch: CHClient, entity: str) -> None:
    params = {"day": DAY, "k0": KEY[0], "k1": KEY[1]}
    shipped = f"{_hashed(entity)} {STATEMENT_SETTINGS}"
    default = await ch.query_all(f"DESCRIBE TABLE ({shipped})", params)
    types = {r["name"]: r["type"] for r in default}
    # The hashes are plain strings: not LowCardinality (its dictionary encoding
    # is the release's choice), not Nullable.
    assert all(types[c] == "String" for c in NAME_COLUMNS[entity]), types
    for values in itertools.product((0, 1), repeat=len(PROFILE_SETTINGS)):
        profile = ", ".join(f"{s} = {v}" for s, v in zip(PROFILE_SETTINGS, values, strict=True))
        rows = await ch.query_all(f"DESCRIBE TABLE ({shipped}) SETTINGS {profile}", params)
        assert {r["name"]: r["type"] for r in rows} == types, profile


async def test_namespaces_lists_registered_and_unregistered_with_live_counts(
    ch: CHClient,
) -> None:
    org = unique_org("analytics")
    old, new = datetime(2026, 1, 1), datetime(2026, 1, 2)
    reg = {"org": org, "owner_email": "x@example.com", "created_at": new}
    await ch.insert(
        "loom.namespaces",
        [
            # Two registry versions: the newer one (by updated_at) is the one exported.
            {**reg, "namespace": "kb", "kind": "memory", "updated_at": old},
            {**reg, "namespace": "kb", "kind": "knowledge", "updated_at": new},
            {**reg, "namespace": "mem", "kind": "memory", "updated_at": new},
        ],
    )
    base = {"agent": "a", "user_id": "-", "session_id": "-", "memory_type": "fact", "version": 1}
    live = {**base, "tombstoned_at": None}
    await ch.insert(
        "loom.memory",
        [
            {**live, "org": org, "namespace": "mem", "memory_key": "k1", "value": "v"},
            {**live, "org": org, "namespace": "mem", "memory_key": "k2", "value": "v"},
            # Deleted the way memory.delete deletes: a live version 1, then a
            # tombstoned version 2 over it. FINAL must pick version 2 before the
            # live filter, or version 1 would still count.
            {**live, "org": org, "namespace": "mem", "memory_key": "k3", "value": "v"},
            {
                **base,
                "version": 2,
                "tombstoned_at": new,
                "org": org,
                "namespace": "mem",
                "memory_key": "k3",
                "value": "v",
            },
            {**live, "org": org, "namespace": "loose", "memory_key": "k1", "value": "v"},
        ],
    )
    # As shipped (STATEMENT_SETTINGS last), under profiles that change joins,
    # aliases or how FINAL meets the tombstone filter.
    shipped = f"SELECT * FROM ({NAMESPACES_SQL}) WHERE org = {{org:String}} {STATEMENT_SETTINGS}"
    for values in itertools.product((0, 1), repeat=4):
        profile = dict(
            zip(
                (
                    "join_use_nulls",
                    "prefer_column_name_to_alias",
                    "optimize_move_to_prewhere_if_final",
                    "do_not_merge_across_partitions_select_final",
                ),
                values,
                strict=True,
            )
        )
        result = await ch.client.query(
            shipped, parameters={"day": DAY, "org": org}, settings=profile
        )
        rows = [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]
        _assert_namespaces({r["namespace"]: r for r in rows})


def _assert_namespaces(got: dict[str, dict[str, Any]]) -> None:
    assert sorted(got) == ["kb", "loose", "mem"]
    assert (got["kb"]["registered"], got["kb"]["kind"], got["kb"]["live_memories"]) == (
        True,
        "knowledge",
        0,
    )
    assert got["kb"]["last_memory_on"] is None
    assert got["kb"]["created_on"] == date(2026, 1, 2)
    assert (got["mem"]["live_memories"], got["mem"]["kind"]) == (2, "memory")
    loose = got["loose"]
    assert (loose["registered"], loose["kind"], loose["created_on"]) == (False, None, None)
    assert loose["live_memories"] == 1


@pytest.mark.parametrize("entity", sorted(ENTITIES))
async def test_each_entity_is_a_parquet_file(ch: CHClient, entity: str) -> None:
    body = await parquet(entity, DAY, name_key=KEY, ch=ch)
    assert body[:4] == b"PAR1" and body[-4:] == b"PAR1"
