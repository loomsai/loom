"""cost.summary — the agent_cost_rollup_daily roll-up plus the live tail.

Each Loom operation emits one row in `loom.agent_events`; a refreshable view
folds them once a minute into `loom.agent_cost_rollup_daily`, and cost.summary
adds the events newer than the roll-up's mark, finalizing with *Merge. Tests
prime events by exercising the SDK (events flush every ~100ms), wait for them
to land, then query.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


def _utc_today() -> date:
    """Today's date in UTC.

    agent_events.ts and agent_cost_rollup_daily.day are UTC-derived
    (toDate(ts) on a UTC DateTime). If the test runs from a host in
    a timezone ahead of UTC (e.g. IST = UTC+5:30), Python's
    date.today() returns tomorrow-UTC at the local-day rollover —
    the rollup query for "today" then excludes every row written
    in the last few hours, and total_ops comes back as 0.
    """
    return datetime.now(UTC).date()


# ch_client fixture comes from tests/conftest.py (env-aware so Cloud runs work)


async def _wait_for_events(
    ch_client: Any, namespace: str, expected_min: int, timeout_s: float = 5.0
) -> int:
    """Poll until agent_events has >= expected_min rows for this ns. The
    cost.summary handler reads the refreshed roll-up plus the agent_events
    rows newer than its mark, so a visible event is a counted one."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    last = 0
    while asyncio.get_event_loop().time() < deadline:
        rows = ch_client.query(
            "SELECT count() FROM loom.agent_events WHERE namespace = {ns:String}",
            parameters={"ns": namespace},
        ).result_rows
        last = int(rows[0][0])
        if last >= expected_min:
            return last
        await asyncio.sleep(0.1)
    return last


@pytest.mark.asyncio
async def test_empty_namespace_returns_zero_totals(control_plane_url: str) -> None:
    """A namespace with no events → empty rows, all totals zero."""
    from loom import Agent

    ns = f"cost-empty-{uuid.uuid4().hex[:6]}"
    async with Agent(org="cost-test", namespace=ns, agent="w", base_url=control_plane_url) as a:
        today = _utc_today()
        result = await a.cost.summary(
            from_date=today - timedelta(days=7),
            to_date=today,
        )
    assert result["rows"] == []
    assert result["total_ops"] == 0
    assert result["total_errors"] == 0
    assert result["total_cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_summary_surfaces_emitted_events(control_plane_url: str, ch_client) -> None:
    """After firing N ops, cost.summary reports ops>=N for that namespace."""
    from loom import Agent

    ns = f"cost-fill-{uuid.uuid4().hex[:6]}"
    async with Agent(org="cost-test", namespace=ns, agent="w", base_url=control_plane_url) as a:
        for i in range(5):
            await a.memory.set(f"k{i}", {"v": i}, memory_type="semantic")
        # Wait for the emitter to flush
        landed = await _wait_for_events(ch_client, ns, expected_min=5)
        assert landed >= 5

        today = _utc_today()
        result = await a.cost.summary(
            from_date=today,
            to_date=today,
            group_by=["operation"],
        )

    assert result["total_ops"] >= 5
    # One row per distinct operation (memory.set + cost.summary itself
    # would have emitted, but cost.summary fires AFTER the query, so the
    # rollup window mostly contains memory.set).
    ops_by_name = {r["operation"]: r for r in result["rows"]}
    assert "memory.set" in ops_by_name
    assert ops_by_name["memory.set"]["ops"] >= 5
    assert ops_by_name["memory.set"]["errors"] == 0
    # Latency quantiles must be set (positive)
    assert ops_by_name["memory.set"]["latency_p50_ms"] >= 0
    assert (
        ops_by_name["memory.set"]["latency_p99_ms"] >= ops_by_name["memory.set"]["latency_p50_ms"]
    )


@pytest.mark.asyncio
async def test_summary_filters_by_operation(control_plane_url: str, ch_client) -> None:
    """The optional `operation` filter pins the rollup to a single op."""
    from loom import Agent

    ns = f"cost-flt-{uuid.uuid4().hex[:6]}"
    async with Agent(org="cost-test", namespace=ns, agent="w", base_url=control_plane_url) as a:
        for i in range(3):
            await a.memory.set(f"k{i}", {"v": i}, memory_type="semantic")
        await _wait_for_events(ch_client, ns, expected_min=3)

        today = _utc_today()
        result = await a.cost.summary(
            from_date=today,
            to_date=today,
            group_by=["operation"],
            operation="memory.set",
        )
    # Every row must be memory.set
    assert result["rows"]
    assert all(r["operation"] == "memory.set" for r in result["rows"])


@pytest.mark.asyncio
async def test_summary_groups_by_multiple_dimensions(control_plane_url: str, ch_client) -> None:
    """group_by=[operation, agent] gives one row per (op, agent) combo."""
    from loom import Agent

    ns = f"cost-mg-{uuid.uuid4().hex[:6]}"
    org = "cost-test"
    base = control_plane_url

    async with Agent(org=org, namespace=ns, agent="alpha", base_url=base) as a:
        for i in range(2):
            await a.memory.set(f"a{i}", {"v": i}, memory_type="semantic")
    async with Agent(org=org, namespace=ns, agent="beta", base_url=base) as a:
        for i in range(2):
            await a.memory.set(f"b{i}", {"v": i}, memory_type="semantic")
    await _wait_for_events(ch_client, ns, expected_min=4)

    async with Agent(org=org, namespace=ns, agent="reader", base_url=base) as r:
        today = _utc_today()
        result = await r.cost.summary(
            from_date=today,
            to_date=today,
            group_by=["operation", "agent"],
        )
    # Should see distinct (operation, agent) rows for alpha + beta on memory.set
    seen = {(r["operation"], r["agent"]) for r in result["rows"]}
    assert ("memory.set", "alpha") in seen
    assert ("memory.set", "beta") in seen


@pytest.mark.asyncio
async def test_org_wide_summary_aggregates_namespaces(
    control_plane_url: str,
    ch_client,
) -> None:
    """namespace=None aggregates across all the org's namespaces."""
    from loom import Agent

    org = f"cost-org-{uuid.uuid4().hex[:6]}"
    ns_a = f"a-{uuid.uuid4().hex[:6]}"
    ns_b = f"b-{uuid.uuid4().hex[:6]}"

    async with Agent(org=org, namespace=ns_a, agent="w", base_url=control_plane_url) as a:
        for i in range(2):
            await a.memory.set(f"k{i}", {"v": i}, memory_type="semantic")
    async with Agent(org=org, namespace=ns_b, agent="w", base_url=control_plane_url) as a:
        for i in range(2):
            await a.memory.set(f"k{i}", {"v": i}, memory_type="semantic")
    await _wait_for_events(ch_client, ns_a, expected_min=2)
    await _wait_for_events(ch_client, ns_b, expected_min=2)

    # Reader needs PLATFORM_ADMIN to see the org-wide rollup —
    # cost.summary is scope-aware, so a
    # plain writer only sees its own namespace. Mint an admin token
    # for the reader specifically.
    from server.auth.jwt import mint_token

    admin_tok = mint_token(
        subject="cost-test-admin",
        org=org,
        namespaces=["*"],
        roles=["platform_admin"],
        ttl_seconds=600,
        is_service_account=True,
    )
    async with Agent(
        org=org,
        namespace="reader-only",
        agent="r",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as r:
        today = _utc_today()
        # group_by namespace so we see both namespaces in the result
        result = await r.cost.summary(
            from_date=today,
            to_date=today,
            namespace=None,
            group_by=["namespace", "operation"],
        )

    seen = {(row["namespace"], row["operation"]) for row in result["rows"]}
    assert (ns_a, "memory.set") in seen
    assert (ns_b, "memory.set") in seen
    assert result["total_ops"] >= 4  # at least the 4 memory.sets


@pytest.mark.asyncio
async def test_summary_date_window_excludes_past(control_plane_url: str, ch_client) -> None:
    """A from_date/to_date window in the past returns no current-day rows."""
    from loom import Agent

    ns = f"cost-pst-{uuid.uuid4().hex[:6]}"
    async with Agent(org="cost-test", namespace=ns, agent="w", base_url=control_plane_url) as a:
        for i in range(3):
            await a.memory.set(f"k{i}", {"v": i}, memory_type="semantic")
        await _wait_for_events(ch_client, ns, expected_min=3)

        # Window: 30 days ago — should return no current-day data
        old = date.today() - timedelta(days=30)
        result = await a.cost.summary(from_date=old, to_date=old)
    assert result["total_ops"] == 0
    assert result["rows"] == []


@pytest.mark.asyncio
async def test_scan_rows_sum_the_estimated_response_tokens(
    control_plane_url: str, ch_client
) -> None:
    """A scan row's `response_tokens` is the sum of its ledger rows' estimates and names
    its basis; a roll-up row carries none."""
    from loom import Agent

    ns = f"cost-rt-{uuid.uuid4().hex[:6]}"
    async with Agent(org="cost-test", namespace=ns, agent="w", base_url=control_plane_url) as a:
        for i in range(3):
            await a.memory.set(
                f"k{i}", {"v": "a value long enough to fill a row " * i}, memory_type="semantic"
            )
        await _wait_for_events(ch_client, ns, expected_min=3)
        today = _utc_today()
        scanned = await a.cost.summary(
            from_date=today, to_date=today, group_by=["operation", "build_commit"]
        )
        rolled = await a.cost.summary(from_date=today, to_date=today, group_by=["operation"])
    stored = ch_client.query(
        "SELECT sum(toUInt64(response_tokens)), min(response_tokens) FROM loom.agent_events "
        "WHERE org = 'cost-test' AND namespace = {ns:String} AND operation = 'memory.set'",
        parameters={"ns": ns},
    ).result_rows[0]
    sets = [r for r in scanned["rows"] if r["operation"] == "memory.set"]
    assert sets and stored[1] > 0
    assert sum(r["response_tokens"] for r in sets) == stored[0]
    assert {r["response_tokens_basis"] for r in scanned["rows"]} == {"estimated_bytes_by_class"}
    assert rolled["rows"] and all(r["response_tokens"] is None for r in rolled["rows"])
    assert {r["response_tokens_basis"] for r in rolled["rows"]} == {"estimated_bytes_by_class"}


# One op's ledger row as the server writes it after an op that called two LLM models and
# an embedder: `{prefix}-large` carried it, so the row's `model` names it. With `unpriced`,
# each LLM model's call had no price.
_THREE_MODELS = (
    "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id, "
    "operation, request_id, latency_ms, success, kind, model, llm_calls, input_tokens, "
    "output_tokens, embedding_tokens, upstream_cost_usd, unpriced_calls, cost_by_model) VALUES "
    "(now64(3), {org:String}, {ns:String}, 'w', '-', '-', 'memory.ask', {request:String}, "
    "10, true, 'request', concat({prefix:String}, '-large'), 2, 1300, 120, 2000, 0.03, "
    "2 * {unpriced:UInt16}, "
    "[(concat({prefix:String}, '-large'), 'llm', 1, 900, 0, 0, 80, 0.024, {unpriced:UInt16}), "
    "(concat({prefix:String}, '-embed'), 'embedding', 1, 2000, 0, 0, 0, 0.004, 0), "
    "(concat({prefix:String}, '-small'), 'llm', 1, 400, 0, 0, 40, 0.002, {unpriced:UInt16})])"
)


def _three_model_op(
    ch_client: Any, org: str, ns: str, prefix: str, *, unpriced: bool = False
) -> None:
    ch_client.command(
        _THREE_MODELS,
        parameters={
            "org": org,
            "ns": ns,
            "request": uuid.uuid4().hex,
            "prefix": prefix,
            "unpriced": int(unpriced),
        },
    )


async def _by_model(url: str, token: str | None, **body: Any) -> Any:
    import httpx

    today = _utc_today()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=url, timeout=30.0) as c:
        return await c.post(
            "/v1/cost.summary",
            json={
                "from_date": today.isoformat(),
                "to_date": today.isoformat(),
                "group_by": ["model"],
                **body,
            },
            headers=headers,
        )


@pytest.mark.asyncio
async def test_by_model_each_model_keeps_its_own_cost(
    control_plane_url: str, ch_client, mint_test_token
) -> None:
    """Grouped by `model`, each model an op called gets its own cost and tokens, the op
    counts once in `total_ops`, and another org's or namespace's ops are not read."""
    from tests.integration._resources import unique_org

    org, rival = unique_org("cost-model"), unique_org("cost-model")
    _three_model_op(ch_client, org, "team-a", "a")
    _three_model_op(ch_client, org, "team-b", "b")
    _three_model_op(ch_client, rival, "team-a", "r")
    token = mint_test_token(org=org, namespaces=["*"], roles=["viewer"])
    r = await _by_model(control_plane_url, token, org=org, namespace="team-a")
    assert r.status_code == 200, r.text
    out = r.json()
    rows = {row["model"]: row for row in out["rows"]}
    assert {m: round(row["cost_usd"], 6) for m, row in rows.items()} == {
        "a-large": 0.024,
        "a-embed": 0.004,
        "a-small": 0.002,
    }
    assert (rows["a-large"]["tokens"], rows["a-embed"]["embed_tokens"]) == (980, 2000)
    assert [row["ops"] for row in out["rows"]] == [1, 1, 1]
    assert out["total_ops"] == 1
    assert round(out["total_cost_usd"], 6) == 0.03


@pytest.mark.asyncio
async def test_by_model_org_wide_reads_only_the_tokens_namespaces(
    control_plane_url: str, ch_client, mint_test_token
) -> None:
    """A viewer of one namespace, grouped by `model` org-wide, reads that namespace's
    models alone, and a read of the other namespace is refused."""
    from tests.integration._resources import auth_on, unique_org

    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that checks bearers")
    org = unique_org("cost-model")
    _three_model_op(ch_client, org, "team-a", "a")
    _three_model_op(ch_client, org, "team-b", "b")
    token = mint_test_token(org=org, namespaces=["team-a"], roles=["viewer"])
    r = await _by_model(control_plane_url, token, org=org)
    assert r.status_code == 200, r.text
    assert {row["model"] for row in r.json()["rows"]} == {"a-large", "a-embed", "a-small"}
    other = await _by_model(control_plane_url, token, org=org, namespace="team-b")
    assert other.status_code == 403, other.text
    assert "b-large" not in other.text


@pytest.mark.asyncio
async def test_an_op_with_unpriced_calls_is_counted_on_every_summary_path(
    control_plane_url: str, ch_client, mint_test_token
) -> None:
    """The roll-up path, the events scan and the model breakdown each count the op whose
    calls had no price; by model only under its unpriced models, and once in the totals.
    Another org's unpriced op is not read. Each read filters on the inserted operation,
    since the test's own reads are ledger rows of the namespace too."""
    from tests.integration._resources import unique_org

    org, rival = unique_org("cost-unpriced"), unique_org("cost-unpriced")
    _three_model_op(ch_client, org, "team-a", "a", unpriced=True)
    _three_model_op(ch_client, org, "team-a", "a")
    _three_model_op(ch_client, rival, "team-a", "r", unpriced=True)
    token = mint_test_token(org=org, namespaces=["*"], roles=["viewer"])

    scope = {"org": org, "namespace": "team-a", "operation": "memory.ask"}
    by_model = await _by_model(control_plane_url, token, **scope)
    assert by_model.status_code == 200, by_model.text
    out = by_model.json()
    assert {row["model"]: row["unpriced_ops"] for row in out["rows"]} == {
        "a-large": 1,
        "a-embed": 0,
        "a-small": 1,
    }
    assert (out["total_ops"], out["total_unpriced_ops"]) == (2, 1)
    for group_by in (["operation"], ["day", "agent", "operation"], ["user_id"]):
        r = await _by_model(control_plane_url, token, **scope, group_by=group_by)
        assert r.status_code == 200, r.text
        (row,) = r.json()["rows"]
        assert (row["ops"], row["unpriced_ops"]) == (2, 1), group_by
        assert r.json()["total_unpriced_ops"] == 1, group_by


@pytest.mark.asyncio
async def test_budget_status_reports_partial_spend(
    control_plane_url: str, ch_client, mint_test_token
) -> None:
    """An op in the window that called a model with no price makes a namespace's and the
    org's spend partial; a namespace without one is not."""
    import httpx

    from tests.integration._resources import unique_org

    org = unique_org("cost-partial")
    _three_model_op(ch_client, org, "team-a", "a", unpriced=True)
    _three_model_op(ch_client, org, "team-b", "b")
    # Named namespaces: these are not registered, so a `*` claim resolves to none of
    # them and the org-wide form would read nothing.
    token = mint_test_token(org=org, namespaces=["team-a", "team-b"], roles=["viewer"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as c:

        async def status(**scope: str) -> dict[str, Any]:
            r = await c.post(
                "/v1/cost.budget_status",
                json={"org": org, **scope},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            return r.json()

        team_a, team_b, whole = (
            await status(namespace="team-a"),
            await status(namespace="team-b"),
            await status(),
        )
    assert (team_a["partial"], team_a["unpriced_ops"], team_a["spent_24h_usd"]) == (True, 1, 0.03)
    assert (team_b["partial"], team_b["unpriced_ops"]) == (False, 0)
    assert (whole["partial"], whole["unpriced_ops"], whole["namespaces_with_spend"]) == (
        True,
        1,
        2,
    )
