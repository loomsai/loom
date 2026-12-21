"""cost.summary's storage, index memory and compute, end to end.

Storage is each namespace's share of every part's bytes on disk, by its rows' share of
the part, over the tables keyed by org and namespace: two namespaces written into one
part split it by their rows. Compute is the query-log CPU of the statements tagged with
a request id the namespace's ledger rows record. A unit price makes the answer an
estimate.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from server.auth import context
from server.auth.jwt import AuthInfo
from server.core import ch as ch_module
from server.core.ch import CHClient
from server.insights.api.models_cost import CostSummaryInput
from server.insights.app import cost as handlers
from server.insights.store.usage_measures import STORAGE_TABLES_SQL
from server.observability.events import AgentEvent
from server.operations.base import Role
from tests.integration._event_fixtures import insert_event_rows
from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import auth_on, unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

GIB = 2**30
PRICES = {
    "cost_unit_price_storage_gib_month": 0.25,
    "cost_unit_price_index_memory_gib_month": 2.0,
    "cost_unit_price_cpu_s": 0.01,
}


@pytest_asyncio.fixture
async def ch() -> AsyncIterator[CHClient]:
    client = CHClient()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


def _today() -> date:
    return datetime.now(UTC).date()


async def _summary(
    control_plane_url: str,
    token: str,
    org: str,
    namespace: str | None,
    measures: list[str],
    **kw: Any,
) -> dict[str, Any]:
    """The day's summary of `namespace`, or org-wide over the token's namespaces (None)."""
    from loom import Agent

    async with Agent(
        org=org, namespace="team-a", agent="reader", base_url=control_plane_url, api_key=token
    ) as a:
        today = _today()
        answer = await a.cost.summary(
            from_date=today, to_date=today, namespace=namespace, measures=measures, **kw
        )
        return dict(answer)


async def _expected_storage(ch: CHClient, org: str) -> dict[str, float] | None:
    """Each namespace's bytes, apportioned here row by row from `system.parts`; None
    when a merge or an insert moved a part between the reads."""
    tables = [r["name"] for r in await ch.query_all(STORAGE_TABLES_SQL, params={"db": "loom"})]
    held: dict[str, float] = {}
    for table in tables:
        counts = await ch.query_all(
            f"SELECT _part AS part, namespace, count() AS n FROM loom.{table} "
            "WHERE org = {org:String} GROUP BY part, namespace",
            params={"org": org},
        )
        if not counts:
            continue
        parts = {
            r["name"]: (int(r["rows"]), int(r["bytes_on_disk"]))
            for r in await ch.query_all(
                "SELECT name, rows, bytes_on_disk FROM system.parts "
                "WHERE database = 'loom' AND table = {t:String} AND active",
                params={"t": table},
            )
        }
        for r in counts:
            if r["part"] not in parts:
                return None
            rows, size = parts[r["part"]]
            held[r["namespace"]] = held.get(r["namespace"], 0.0) + int(r["n"]) * size / rows
    return held


async def test_two_namespaces_in_one_part_split_its_bytes_by_their_rows(
    control_plane_url: str, mint_test_token: Any, ch: CHClient
) -> None:
    org = unique_org("cost-storage")
    ts = datetime.now(UTC)
    measured = ("team-a", "team-b")

    def row(namespace: str) -> dict[str, Any]:
        return AgentEvent(
            ts=ts,
            org=org,
            namespace=namespace,
            agent="agent-a",
            user_id="-",
            session_id="-",
            operation="memory.ask",
            request_id=uuid4().hex,
            latency_ms=7,
            success=True,
            kind="request",
        ).to_row()

    await insert_event_rows(
        ch,
        "loom.agent_events",
        [row("team-a") for _ in range(300)] + [row("team-b") for _ in range(100)],
        {"async_insert": 0},
    )
    shared = await ch.query_all(
        "SELECT _part AS part, uniqExact(namespace) AS n FROM loom.agent_events "
        "WHERE org = {org:String} GROUP BY part",
        params={"org": org},
    )
    assert [r["n"] for r in shared] == [2], "both namespaces' rows are in one part"

    def sizes(held: dict[str, float] | None) -> dict[str, int] | None:
        return None if held is None else {ns: round(held.get(ns, 0.0)) for ns in measured}

    # Read org-wide by namespace: the summary's own row books to no namespace measured. A
    # merge between the reads moves the bytes, so read again until both sides saw one layout.
    token = mint_test_token(org=org, namespaces=list(measured))
    for _ in range(5):
        before = await _expected_storage(ch, org)
        out = await _summary(
            control_plane_url, token, org, None, ["storage"], group_by=["namespace"]
        )
        if sizes(before) is not None and sizes(before) == sizes(await _expected_storage(ch, org)):
            break
    assert before is not None
    got = {r["namespace"]: r["storage_bytes"] for r in out["rows"]}
    assert set(got) == set(measured)
    for namespace in measured:
        assert got[namespace] == pytest.approx(before[namespace], rel=0.01), namespace
    assert out["total_storage_bytes"] == sum(got.values())
    assert out["total_compute_cpu_s"] is None and out["estimated"] is False


async def test_an_org_wide_read_measures_only_the_callers_namespaces(
    ch: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer of team-a reading the org whole gets team-a's storage and compute alone:
    team-b's rows, written into the same part, are neither a row nor in a total."""
    org = unique_org("cost-scope")
    rows = [_ledger_row(org, "team-a") for _ in range(30)]
    rows += [_ledger_row(org, "team-b") for _ in range(30)]
    await insert_event_rows(ch, "loom.agent_events", rows, {"async_insert": 0})
    viewer = AuthInfo(
        subject="viewer@example.com",
        org=org,
        namespaces=("team-a",),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )

    async def members(_org: str) -> list[str]:
        return ["team-a"]

    monkeypatch.setattr(context, "current_auth", lambda: viewer)
    monkeypatch.setattr(context, "rollup_member_namespaces", members)
    monkeypatch.setattr(handlers, "get_client", lambda: ch)
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    out = await handlers.handle_cost_summary(
        CostSummaryInput(
            org=org,
            from_date=_today(),
            to_date=_today(),
            group_by=["namespace"],
            measures=["storage", "index_memory", "compute"],
        )
    )
    (only,) = out.rows
    assert only.namespace == "team-a" and only.ops == 30
    assert only.storage_bytes is not None and only.storage_bytes > 0
    assert out.total_storage_bytes == only.storage_bytes
    assert out.total_index_memory_bytes == only.index_memory_bytes == 0
    assert out.total_compute_cpu_s == only.compute_cpu_s


async def _post_summary(
    base: str, token: str, org: str, namespace: str | None = None
) -> httpx.Response:
    """The day's org-wide summary by namespace (or `namespace`'s) with every measure."""
    body: dict[str, Any] = {
        "org": org,
        "from_date": _today().isoformat(),
        "to_date": _today().isoformat(),
        "group_by": ["namespace"],
        "measures": ["storage", "index_memory", "compute"],
    }
    if namespace:
        body["namespace"] = namespace
    async with httpx.AsyncClient(base_url=base, timeout=60.0) as c:
        return await c.post(
            "/v1/cost.summary", json=body, headers={"Authorization": f"Bearer {token}"}
        )


async def test_a_token_of_another_namespace_or_org_reads_no_measure_of_team_a(
    control_plane_url: str, mint_test_token: Any, ch: CHClient
) -> None:
    """Over HTTP, as the server checks tokens. team-a's calls leave ledger rows and tagged
    statements, and team-a's and team-b's ledger rows share a part. A writer or viewer of
    team-b reading the org whole, or a token scoped to team-b whose subject holds a grant
    on team-a reading team-b, is answered team-b's row alone, with totals that are its
    row's, and naming team-a is refused; the scoped token is refused the org whole, and
    another org's token the org. A reader of team-a is answered team-a's storage and
    compute, so the reads above are no empty answer."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that checks bearers")
    from loom import Agent

    from server.auth.jwt import mint_token

    org = unique_org("cost-reach")
    rows = [_ledger_row(org, ns) for ns in ("team-a", "team-b") for _ in range(20)]
    await insert_event_rows(ch, "loom.agent_events", rows, {"async_insert": 0})
    writer = mint_test_token(
        org=org, namespaces=["team-a"], roles=["admin", "writer"], subject="alice"
    )
    async with Agent(
        org=org, namespace="team-a", agent="writer", base_url=control_plane_url, api_key=writer
    ) as a:
        for i in range(3):
            await a.memory.set(f"note-{i}", f"The cache warms in {i + 2} minutes.")
    # The scoped token's subject reads team-a on a flat token: its map names team-b alone.
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        r = await c.post(
            "/v1/grants.create",
            json={"org": org, "namespace": "team-a", "subject": "svc-scoped", "role": "viewer"},
            headers={"Authorization": f"Bearer {writer}"},
        )
    assert r.status_code == 200, r.text
    reader = mint_test_token(org=org, namespaces=["team-a"], roles=["viewer"], subject="ana")

    async def team_a_measured() -> dict[str, Any] | None:
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        r = await _post_summary(control_plane_url, reader, org)
        assert r.status_code == 200, r.text
        (row,) = [row for row in r.json()["rows"] if row["namespace"] == "team-a"]
        return row if row["storage_bytes"] > 0 and row["compute_cpu_s"] > 0 else None

    await eventually(team_a_measured, max_wait=30, interval=1.0, description="team-a's figures")
    scoped = mint_token(
        subject="svc-scoped",
        org=org,
        namespaces=["team-b"],
        roles=[],
        ns_roles={"team-b": "admin"},
        ttl_seconds=600,
    )
    # A scoped token's authority is per namespace, so the gate refuses it the org whole.
    whole = await _post_summary(control_plane_url, scoped, org)
    assert whole.status_code == 400, whole.text
    assert "storage_bytes" not in whole.text
    readers = (
        (
            "bob",
            mint_test_token(org=org, namespaces=["team-b"], roles=["writer"], subject="bob"),
            None,
        ),
        (
            "carol",
            mint_test_token(org=org, namespaces=["team-b"], roles=["viewer"], subject="carol"),
            None,
        ),
        ("svc-scoped", scoped, "team-b"),
    )
    for who, token, namespace in readers:
        r = await _post_summary(control_plane_url, token, org, namespace)
        assert r.status_code == 200, (who, r.text)
        out = r.json()
        (row,) = out["rows"]
        assert row["namespace"] == "team-b", who
        assert (
            out["total_storage_bytes"],
            out["total_index_memory_bytes"],
            out["total_compute_cpu_s"],
        ) == (row["storage_bytes"], row["index_memory_bytes"], row["compute_cpu_s"]), who
        named = await _post_summary(control_plane_url, token, org, "team-a")
        assert named.status_code == 403, (who, named.text)
        assert "storage_bytes" not in named.text
    other = mint_test_token(
        org=f"{org}-other", namespaces=["*"], roles=["admin", "writer"], subject="mallory"
    )
    for namespace in (None, "team-a"):
        r = await _post_summary(control_plane_url, other, org, namespace)
        assert r.status_code == 403, r.text
        assert "storage_bytes" not in r.text


def _ledger_row(org: str, namespace: str) -> dict[str, Any]:
    return AgentEvent(
        ts=datetime.now(UTC),
        org=org,
        namespace=namespace,
        agent="agent-a",
        user_id="-",
        session_id="-",
        operation="memory.ask",
        request_id=uuid4().hex,
        latency_ms=7,
        success=True,
        kind="request",
    ).to_row()


async def _ledger_cpu(ch: CHClient, org: str, namespace: str) -> float:
    """The query-log CPU seconds of the statements tagged with the operation and request
    id of one of the namespace's ledger rows, after a flush of the log."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    row = await ch.query_one(
        """
        SELECT sum(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds'])
               / 1e6 AS cpu_s
        FROM system.query_log
        WHERE event_date = {d:Date} AND type != 'QueryStart'
          AND (quota_key = '' OR startsWith(quota_key, {org_key:String}))
          AND (splitByChar(' ', log_comment)[1], splitByChar(' ', log_comment)[2]) IN (
              SELECT toString(operation), request_id FROM loom.agent_events
              WHERE org = {org:String} AND namespace = {ns:String} AND request_id != ''
          )
        """,
        params={"d": _today(), "org": org, "ns": namespace, "org_key": f"{org}:"},
    )
    return float((row or {}).get("cpu_s") or 0.0)


async def test_compute_is_the_query_log_cpu_of_the_namespaces_calls(
    control_plane_url: str, mint_test_token: Any, ch: CHClient
) -> None:
    from loom import Agent

    org = unique_org("cost-compute")
    token = mint_test_token(org=org, namespaces=["team-a"])
    async with Agent(
        org=org, namespace="team-a", agent="writer", base_url=control_plane_url, api_key=token
    ) as a:
        for i in range(3):
            await a.memory.set(f"note-{i}", f"The cache warms in {i + 2} minutes.")
        await a.memory.list()

    async def landed() -> int | None:
        row = await ch.query_one(
            "SELECT count() AS n FROM loom.agent_events WHERE org = {org:String}",
            params={"org": org},
        )
        n = int((row or {}).get("n") or 0)
        return n if n >= 4 else None

    await eventually(landed, max_wait=30, interval=0.5, description="the calls' ledger rows")
    before = await _ledger_cpu(ch, org, "team-a")
    out = await _summary(control_plane_url, token, org, "team-a", ["compute"])
    after = await _ledger_cpu(ch, org, "team-a")
    assert before > 0
    # Statements a call left running after its answer land between the two reads.
    assert before - 1e-6 <= out["total_compute_cpu_s"] <= after + 1e-6
    assert out["compute_from"] is not None and out["compute_from"] <= _today().isoformat()
    assert out["total_storage_bytes"] is None


@pytest_asyncio.fixture
async def priced(control_plane_url: str) -> AsyncIterator[None]:
    """The deployment's unit prices set for the test, cleared after it."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0, headers=headers) as c:
        for name, value in PRICES.items():
            r = await c.post("/v1/admin/settings.set", json={"name": name, "value": value})
            assert r.status_code == 200, r.text
        await overrides_adopted()
        try:
            yield
        finally:
            for name in PRICES:
                r = await c.post("/v1/admin/settings.set", json={"name": name, "clear": True})
                assert r.status_code == 200, r.text
            await overrides_adopted()


@pytest.mark.usefixtures("priced")
async def test_unit_prices_make_the_measures_an_estimate(
    control_plane_url: str, mint_test_token: Any, ch: CHClient
) -> None:
    org = unique_org("cost-priced")
    token = mint_test_token(org=org, namespaces=["team-a"])
    row = AgentEvent(
        ts=datetime.now(UTC),
        org=org,
        namespace="team-a",
        agent="agent-a",
        user_id="-",
        session_id="-",
        operation="memory.ask",
        request_id=uuid4().hex,
        latency_ms=7,
        success=True,
        kind="request",
    ).to_row()
    await insert_event_rows(ch, "loom.agent_events", [row], {"async_insert": 0})
    out = await _summary(
        control_plane_url, token, org, "team-a", ["storage", "index_memory", "compute"]
    )
    assert out["estimated"] is True
    storage, index, cpu = (
        out["total_storage_bytes"],
        out["total_index_memory_bytes"],
        out["total_compute_cpu_s"],
    )
    assert storage > 0 and index == 0
    # One day of the sizes, a thirtieth of a month, and the CPU seconds.
    expected = storage / GIB * 0.25 / 30 + cpu * 0.01
    assert out["total_estimated_cost_usd"] == pytest.approx(expected, abs=1e-6)
    (only,) = out["rows"]
    assert only["estimated_cost_usd"] == out["total_estimated_cost_usd"]
