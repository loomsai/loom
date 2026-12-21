"""Capacity diagnostics report one authorized scope without inventing missing evidence."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from server import health
from server.auth import authz, tenancy
from server.auth.jwt import mint_token
from server.core import ch as ch_module
from server.core import pg, ratelimit, readiness
from server.core.schema import status as schema_status
from server.observability import audit
from server.settings import Settings, settings
from tests.unit.test_health_placement_capacity import _headers
from tests.unit.test_health_placement_capacity import router as router

_CLIENT = httpx.AsyncClient
# The real check, kept before the fixture replaces it.
_CHECK_AUTHORIZED = authz.check_authorized
_NOW = datetime(2026, 1, 1, 12, 10, 30, tzinfo=UTC)
_MARK = _NOW - timedelta(seconds=90)
_END = _MARK.replace(second=0)


class _CH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.quota_keys: set[str] = set()
        self.heads = 8
        self.vectors = 12
        self.mark: datetime | None = _MARK
        self.head_error: Exception | None = None
        self.entered: asyncio.Event | None = None
        self.release: asyncio.Event | None = None

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((sql, dict(params or {})))
        self.quota_keys.add(ch_module.quota_key_var.get())
        if "sli_minute" in sql:
            if self.entered is not None:
                self.entered.set()
                assert self.release is not None
                await self.release.wait()
            return {
                "ingested_hwm": self.mark,
                "observed_at": _NOW,
                "window_start": _END - timedelta(minutes=5),
                "window_end": _END,
                "single_requests": 300,
                "bulk_requests": 60,
            }
        if "FROM loom.memory FINAL" in sql:
            if self.head_error is not None:
                raise self.head_error
            return {"n": self.heads, "observed_at": _NOW}
        assert "FROM loom.memory_embeddings" in sql, sql
        return {"n": self.vectors, "observed_at": _NOW}


@pytest.fixture
def observed(monkeypatch: pytest.MonkeyPatch) -> _CH:
    ch = _CH()
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    monkeypatch.setattr(
        ratelimit,
        "get_limiter",
        lambda: SimpleNamespace(
            check=lambda *args, **kwargs: SimpleNamespace(allowed=True, retry_after_s=0),
        ),
    )
    monkeypatch.setattr(tenancy, "is_held", AsyncMock(return_value=True))
    monkeypatch.setattr(authz, "check_authorized", AsyncMock())
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    return ch


@pytest.fixture
def app(router: Any, observed: _CH, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr(health, "_ping_clickhouse", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(health, "_otel_unindexed_for_health", AsyncMock(return_value=None))
    monkeypatch.setattr(
        health,
        "_health_provider_fields",
        lambda *_a, **_kw: {"status": "ok", "fake_embedding": True},
    )
    monkeypatch.setattr(health, "_calibration_block", lambda *_a: {})
    monkeypatch.setattr(health, "_ratelimit_block", lambda: {})
    monkeypatch.setattr(health, "_deployment_config_block", lambda: {})
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(schema_status, "schema_status", AsyncMock(return_value={}))
    monkeypatch.setattr(
        readiness, "evaluate", AsyncMock(return_value=readiness.Readiness({}, frozenset()))
    )
    app = FastAPI()
    health.attach(app)
    return app


def _capacity(app: FastAPI, query: str = "", *, headers: dict[str, str] | None = None) -> Any:
    response = TestClient(app).get(
        "/v1/health?include=capacity" + query,
        headers=_headers() if headers is None else headers,
    )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()["capacity"]


def _selected(app: FastAPI, *, headers: dict[str, str] | None = None) -> Any:
    answer = _capacity(app, "&capacity_org=org&capacity_namespace=private", headers=headers)
    assert "scope" in answer, "capacity must report the explicitly selected namespace"
    return answer["scope"]


def test_model_and_complete_window_keep_request_units_and_historical_costs(
    app: FastAPI,
    observed: _CH,
) -> None:
    answer = _capacity(app)
    assert "model" in answer, "capacity needs labelled historical storage baselines"
    assert answer["model"]["clickhouse"] == 13_600
    assert answer["model"]["postgres"] == 6_800
    assert answer["model"]["unit"] == "bytes_per_key"
    assert "dimensions" in answer["model"]["caveat"] and "estimate" in answer["model"]["caveat"]
    rates = answer["write_requests"]
    assert rates["status"] == "known"
    assert rates["unit"] == "successful_requests_per_second"
    assert rates["single"] == 1 and rates["bulk"] == 0.2
    assert rates["single_requests"] == 300 and rates["bulk_requests"] == 60
    assert rates["committed_rows_per_second"] is None
    assert rates["window_start"] == (_END - timedelta(minutes=5)).isoformat()
    assert rates["window_end"] == _END.isoformat() and rates["ingested_hwm"] == _MARK.isoformat()
    assert rates["lag_s"] == 90
    assert answer["scope"] == {"status": "not_requested"}
    assert len(observed.calls) == 1


@pytest.mark.parametrize(
    "count,status,flag",
    [
        (0, "exact", False),
        (999_999, "exact", False),
        (1_000_000, "exact", True),
        (1_000_001, "at_least", True),
    ],
)
def test_one_scope_has_separate_bounded_live_and_physical_vector_counts(
    app: FastAPI,
    observed: _CH,
    count: int,
    status: str,
    flag: bool,
) -> None:
    observed.heads = count
    scope = _selected(app)
    assert scope["org"] == "org" and scope["namespace"] == "private"
    assert scope["live_heads"]["value"] == count and scope["live_heads"]["status"] == status
    assert scope["live_heads"]["at_or_above_threshold"] is flag
    assert scope["vector_physical_rows"]["value"] == 12
    assert scope["vector_physical_rows"]["source"] == "clickhouse.memory_embeddings"
    assert scope["live_heads"]["source"] == "clickhouse.memory FINAL"
    assert scope["live_heads"]["observed_at"] == _NOW.isoformat()
    assert scope["live_heads"]["read_s"] >= 0
    for sql, params in observed.calls[1:]:
        assert params["org"] == "org" and params["ns"] == "private" and params["cap"] == 1_000_001
        assert "max_rows_to_read" not in sql and "max_memory_usage = 67108864" in sql
        assert "max_execution_time = 2" in sql and "read_overflow_mode = 'throw'" in sql
        assert "LIMIT {cap:UInt32}" in sql
    assert "tombstoned_at IS NULL" in observed.calls[1][0]
    assert "status IN ('active', 'conflicted')" in observed.calls[1][0]
    assert " FINAL" not in observed.calls[2][0]


@pytest.mark.parametrize("mark", [None, _NOW - timedelta(minutes=6)])
def test_missing_or_stale_rollup_never_reports_zero(app: FastAPI, observed: _CH, mark: Any) -> None:
    observed.mark = mark
    answer = _capacity(app)
    assert "write_requests" in answer, "missing rollup evidence must be explicit"
    assert answer["write_requests"]["status"] == "unknown"
    assert answer["write_requests"]["value"] is None
    assert "single" not in answer["write_requests"] and "bulk" not in answer["write_requests"]


def test_scan_budget_failure_is_unknown_while_independent_vector_count_survives(
    app: FastAPI,
    observed: _CH,
) -> None:
    from clickhouse_connect.driver.exceptions import DatabaseError

    observed.head_error = DatabaseError("Code: 307. private-store-secret TOO_MANY_BYTES")
    scope = _selected(app)
    assert scope["live_heads"]["status"] == "unknown" and scope["live_heads"]["value"] is None
    assert scope["live_heads"]["reason"] == "scan_limit_hit"
    assert scope["live_heads"]["at_or_above_threshold"] is None
    assert scope["vector_physical_rows"]["value"] == 12
    assert "private-store-secret" not in json.dumps(scope)


@pytest.mark.parametrize(
    ("limit", "reason"),
    [
        ("Memory limit (for query) exceeded", "scan_limit_hit"),  # the diagnostic's own
        ("Memory limit (total) exceeded", "unavailable"),
        ("User memory limit exceeded", "unavailable"),
    ],
)
def test_only_the_diagnostics_own_memory_limit_is_its_scan_budget(
    app: FastAPI, observed: _CH, limit: str, reason: str
) -> None:
    from clickhouse_connect.driver.exceptions import DatabaseError

    observed.head_error = DatabaseError(
        f"Code: 241. DB::Exception: {limit}. (MEMORY_LIMIT_EXCEEDED)"
    )
    heads = _selected(app)["live_heads"]
    assert (heads["status"], heads["reason"]) == ("unknown", reason)


@pytest.mark.parametrize("refusal", ["unheld", "restricted"])
def test_unheld_or_unauthorized_scope_is_not_counted(
    app: FastAPI,
    observed: _CH,
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    if refusal == "unheld":
        monkeypatch.setattr(tenancy, "is_held", AsyncMock(return_value=False))
    else:
        monkeypatch.setattr(
            authz, "check_authorized", AsyncMock(side_effect=PermissionError("private"))
        )
    scope = _selected(app)
    assert scope["status"] == "unknown" and scope["value"] is None
    assert "org" not in scope and "namespace" not in scope
    assert len(observed.calls) == 1 and "sli_minute" in observed.calls[0][0]


def test_pinned_admin_token_retains_its_own_user_read_scope(app: FastAPI, observed: _CH) -> None:
    token = mint_token(
        subject="capacity-reader",
        org="org",
        namespaces=["*"],
        roles=["platform_admin"],
        read_user_id="one-user",
    )
    scope = _selected(app, headers={"Authorization": "Bearer " + token})
    assert scope["read_scope"] == "own_user"
    for sql, params in observed.calls[1:]:
        assert "user_id = {scope_uid:String}" in sql and params["scope_uid"] == "one-user"


def test_postgres_authority_counts_current_heads_with_bounded_read_only_session(
    app: FastAPI,
    observed: _CH,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements: list[tuple[str, tuple[Any, ...]]] = []

    class Connection:
        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

        async def execute(self, sql: str) -> None:
            assert sql in {"SET LOCAL transaction_read_only = on", "SET LOCAL work_mem = '4MB'"}
            statements.append((sql, ()))

        async def fetchrow(self, sql: str, *args: Any) -> Any:
            statements.append((sql, args))
            return {"n": 5, "observed_at": _NOW}

    @asynccontextmanager
    async def dedicated(**kwargs: Any) -> Any:
        assert kwargs == {"statement_timeout_ms": 2000}
        yield Connection()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(health, "_pg_ok", AsyncMock(return_value=True))
    token = mint_token(
        subject="capacity-reader",
        org="org",
        namespaces=["*"],
        roles=["platform_admin"],
        read_user_id="one-user",
    )
    scope = _selected(app, headers={"Authorization": "Bearer " + token})
    assert scope["live_heads"]["value"] == 5
    assert scope["live_heads"]["source"] == "postgres.memory_current"
    assert len(statements) == 3
    sql, args = statements[-1]
    assert "FROM loom.memory_current WHERE org = $1 AND namespace = $2" in sql
    assert (
        "row->>'tombstoned_at' IS NULL" in sql
        and "coalesce(row->>'status', 'active') = ANY($4::text[])" in sql
    )
    assert "user_id = $5" in sql and "LIMIT $3" in sql
    assert args == ("org", "private", 1_000_001, ["active", "conflicted"], "one-user")
    assert len(observed.calls) == 2
    assert all("FROM loom.memory FINAL" not in text for text, _ in observed.calls)


def test_an_org_bound_platform_admin_cannot_observe_another_orgs_namespace(
    app: FastAPI, observed: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(authz, "check_authorized", _CHECK_AUTHORIZED)
    token = mint_token(
        subject="capacity-reader", org="org", namespaces=["*"], roles=["platform_admin"]
    )
    answer = _capacity(
        app,
        "&capacity_org=other&capacity_namespace=private",
        headers={"Authorization": "Bearer " + token},
    )
    assert answer["scope"]["status"] == "unknown"
    assert all("loom.memory" not in sql for sql, _ in observed.calls)


def test_a_postgres_statement_deadline_reports_the_scan_limit(
    app: FastAPI, observed: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Canceled(Exception):
        sqlstate = "57014"

    class Transaction:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *exc: Any) -> None:
            return None

    class Connection:
        def transaction(self) -> Transaction:
            return Transaction()

        async def execute(self, sql: str) -> None:
            return None

        async def fetchrow(self, sql: str, *args: Any) -> Any:
            raise Canceled("canceling statement due to statement timeout")

    @asynccontextmanager
    async def dedicated(**kwargs: Any) -> Any:
        yield Connection()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(health, "_pg_ok", AsyncMock(return_value=True))
    heads = _selected(app)["live_heads"]
    assert (heads["status"], heads["reason"]) == ("unknown", "scan_limit_hit")


@pytest.mark.parametrize(
    "query",
    [
        "&capacity_org=org",
        "&capacity_org=*&capacity_namespace=private",
        "&capacity_org=org&capacity_namespace=*",
    ],
)
def test_partial_or_wildcard_selector_does_not_enumerate_scopes(
    app: FastAPI,
    observed: _CH,
    query: str,
) -> None:
    answer = _capacity(app, query)
    assert "scope" in answer, "invalid selection must be explicit rather than ignored"
    assert answer["scope"]["status"] == "unknown"
    assert len(observed.calls) == 1


@pytest.mark.parametrize("caller", ["anonymous", "invalid", "writer", "org_admin", "scoped"])
def test_existing_positive_admin_boundary_blocks_all_observation_io(
    app: FastAPI,
    observed: _CH,
    caller: str,
) -> None:
    headers = (
        {}
        if caller == "anonymous"
        else {"Authorization": "Bearer invalid"}
        if caller == "invalid"
        else _headers([caller] if caller != "scoped" else None, scoped=caller == "scoped")
    )
    answer = TestClient(app).get(
        "/v1/health?include=capacity&capacity_org=org&capacity_namespace=private", headers=headers
    )
    assert answer.status_code == 200 and "capacity" not in answer.json()
    assert observed.calls == []


def test_ordinary_health_does_not_read_scope_or_rates(app: FastAPI, observed: _CH) -> None:
    answer = TestClient(app).get("/v1/health", headers=_headers())
    assert answer.status_code == 200 and "capacity" not in answer.json()
    assert observed.calls == []


@pytest.mark.asyncio
async def test_the_observation_draws_one_slot_and_no_orgs_bucket(
    observed: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the observation shares a bucket with calls that name a namespace or an
    org, or draws the bucket of any org: it draws one slot of its own, which names no
    caller and no org and holds the `insights.query` class's twenty, and no org's
    bucket."""
    from server.memory.app import capacity

    monkeypatch.setattr(settings, "web_workers", 1)
    monkeypatch.setattr(settings, "ratelimit_shared", "off")
    limiter = ratelimit.Limiter(clock=lambda: 0.0)
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: limiter)
    for name in ("a", "b", "c"):
        assert all(limiter.check(name, "insights.query", org="*").allowed for _ in range(20))
    # The bucket of the org those calls named is empty.
    assert not limiter.check("d", "insights.query", org="*").allowed
    answers = [(await capacity.observe())["write_requests"] for _ in range(21)]
    assert [answer["status"] for answer in answers] == ["known"] * 20 + ["unknown"]
    assert answers[20]["reason"] == "observation refused"
    # The only org bucket is the one the named calls above filled, and the only slot is
    # the observation's: no org it is charged in, its kind, no org claim, no subject.
    assert set(limiter._org_buckets) == {("*", "insights.query")}
    assert list(limiter._slot_buckets) == [("", "capacity", "", "", "insights.query")]


@pytest.mark.asyncio
async def test_expensive_observation_is_immediate_busy_and_recovers_after_cancellation(
    app: FastAPI,
    observed: _CH,
) -> None:
    observed.entered, observed.release = asyncio.Event(), asyncio.Event()
    async with _CLIENT(
        transport=httpx.ASGITransport(app=app), base_url="http://cell.test"
    ) as client:
        first = asyncio.create_task(client.get("/v1/health?include=capacity", headers=_headers()))
        entered = asyncio.create_task(observed.entered.wait())
        try:
            done, _ = await asyncio.wait(
                {first, entered}, timeout=1, return_when=asyncio.FIRST_COMPLETED
            )
            assert entered in done, "capacity must reach the bounded telemetry read"
            second = await asyncio.wait_for(
                client.get("/v1/health?include=capacity", headers=_headers()), timeout=1
            )
            assert second.json()["capacity"]["write_requests"]["status"] == "unknown"
            assert len(observed.calls) == 1
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            observed.release.set()
            third = await client.get("/v1/health?include=capacity", headers=_headers())
            assert third.json()["capacity"]["write_requests"]["status"] == "known"
            assert len(observed.calls) == 2
        finally:
            observed.release.set()
            for task in (first, entered):
                if not task.done():
                    task.cancel()
            await asyncio.gather(first, entered, return_exceptions=True)


def test_doctor_consumes_same_request_units_and_one_scope(
    observed: _CH,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from server.cli import doctor, doctor_capacity

    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda *_a: [])
    monkeypatch.setattr(doctor, "_doctor_problems", lambda: [])
    # The names doctor_capacity bound at import, so the patch holds in any test order.
    monkeypatch.setattr(doctor_capacity, "connect_declared", AsyncMock())
    monkeypatch.setattr(doctor_capacity, "disconnect", AsyncMock())
    monkeypatch.setattr(doctor_capacity, "get_client", lambda: observed)
    args = argparse.Namespace(
        capacity=True, capacity_org="org", capacity_namespace="private", json=True
    )
    result = doctor._cmd_doctor(args)
    answer = json.loads(capsys.readouterr().out)
    checks = {check["name"]: check for check in answer["checks"]}
    assert "capacity_write_requests" in checks, "doctor must consume the capacity reader"
    assert result == 0 and checks["capacity_placement"]["grade"] == "WARN"
    assert json.loads(checks["capacity_write_requests"]["detail"])["bulk"] == 0.2
    selected = json.loads(checks["capacity_scope"]["detail"])
    assert selected["org"] == "org" and selected["namespace"] == "private"
    assert selected["live_heads"]["value"] == 8 and selected["vector_physical_rows"]["value"] == 12
    assert len(observed.calls) == 3


def test_doctor_rejects_partial_scope_without_reading_stores(
    observed: _CH,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from server.cli import doctor

    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda *_a: [])
    monkeypatch.setattr(doctor, "_doctor_problems", lambda: [])
    result = doctor._cmd_doctor(
        argparse.Namespace(
            capacity=True,
            capacity_org="org",
            capacity_namespace=None,
            json=True,
        )
    )
    answer = json.loads(capsys.readouterr().out)
    assert result == 1, "doctor must reject a partial explicit scope"
    assert answer["checks"][0]["name"] == "capacity_scope"
    assert observed.calls == []


def test_doctor_refuses_scope_flags_without_capacity(
    observed: _CH,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from server.cli import doctor

    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda *_a: [])
    monkeypatch.setattr(doctor, "_doctor_problems", lambda: [])
    result = doctor._cmd_doctor(
        argparse.Namespace(
            capacity=False, capacity_org="org", capacity_namespace="private", json=True
        )
    )
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert result == 1
    assert (checks[0]["name"], checks[0]["grade"]) == ("capacity_scope", "FAIL")
    assert "requires --capacity" in checks[0]["detail"]
    assert observed.calls == []


@pytest.mark.asyncio
async def test_operator_capacity_projection_reuses_existing_row_without_rotation_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.requests import Request

    from server.router import app as router_app
    from server.router import directory

    row = SimpleNamespace(closed=True, placements_max=None)
    found = SimpleNamespace(row=row, other=None)
    read = AsyncMock(return_value=found)
    monkeypatch.setattr(directory, "attach_read", read)
    monkeypatch.setattr(router_app.Router, "_operator", lambda *_a: None)
    monkeypatch.setattr(
        router_app, "_attach_answer", lambda _found: {"cell": "eu-1", "placed_orgs": 7}
    )
    # The rest of the row's projection is pinned in test_router_attach.
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/cells/v1/operator/cells/eu-1",
            "headers": [],
            "path_params": {"cell": "eu-1"},
        }
    )
    response = await router_app.Router().operator_cell(request)
    answer = json.loads(response.body)
    assert "placements_max" in answer, "doctor's existing operator read must expose its quota"
    assert (
        response.status_code == 200
        and answer["closed"] is True
        and answer["placements_max"] is None
    )
    assert answer["placed_orgs"] == 7
    read.assert_awaited_once_with("eu-1", audited=True)


@pytest.mark.parametrize(
    ("name", "valid", "invalid"),
    [
        (
            "capacity_rollup_max_lag_s",
            (180.0, 300.0),
            (0, -1, 179.9, float("nan"), float("inf"), float("-inf")),
        ),
        (
            "capacity_observation_timeout_s",
            (0.25, 3.0),
            (0, -1, float("nan"), float("inf"), float("-inf")),
        ),
        ("capacity_scope_max_rows", (1, 1_000_000), (0, -1, 1_000_001)),
        (
            "capacity_read_max_execution_s",
            (0.001, 2.0, 3600.0),
            (0, -1, 0.0009, 3600.001, float("nan"), float("inf"), float("-inf")),
        ),
        ("capacity_read_max_bytes", (1, 67_108_864), (0, -1)),
        ("capacity_pg_work_mem_mib", (1, 4), (0, -1)),
    ],
)
def test_capacity_settings_require_bounded_positive_budgets(
    name: str,
    valid: tuple[int | float, ...],
    invalid: tuple[int | float, ...],
) -> None:
    for value in valid:
        loaded = Settings(_env_file=None, **{name: value})
        assert getattr(loaded, name) == value
    for value in invalid:
        with pytest.raises(ValidationError, match=name):
            Settings(_env_file=None, **{name: value})


def test_the_native_deadline_never_outlives_the_outer_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.store import capacity as store

    monkeypatch.setattr(settings, "capacity_observation_timeout_s", 3.0)
    monkeypatch.setattr(settings, "capacity_read_max_execution_s", 600.0)
    assert store.native_deadline_s() == 3.0
    assert "max_execution_time = 3," in store._ch_bounds()
    monkeypatch.setattr(settings, "capacity_read_max_execution_s", 2.0)
    assert store.native_deadline_s() == 2.0


def test_an_outer_deadline_reports_a_timeout_not_the_scan_budget(
    app: FastAPI, observed: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    query_one = observed.query_one

    async def stalled(sql: str, params: dict[str, Any] | None = None) -> Any:
        if "FROM loom.memory FINAL" in sql:
            await asyncio.sleep(1)  # a stall the native budget never sees
        return await query_one(sql, params)

    monkeypatch.setattr(observed, "query_one", stalled)
    monkeypatch.setattr(settings, "capacity_observation_timeout_s", 0.05)
    heads = _selected(app)["live_heads"]
    assert (heads["status"], heads["reason"]) == ("unknown", "timeout")


def test_every_writer_memory_operation_is_a_counted_write() -> None:
    from server.memory.app import capacity
    from server.operations.registry import OPERATIONS_BY_NAME

    single, bulk = capacity.write_operations()
    # The rollup's write class: a viewer-role write counts, admin-class operations do not.
    assert {
        "memory.set",
        "memory.update",
        "memory.update_by_id",
        "memory.delete",
        "memory.cross_promote",
    } <= set(single)
    assert not {"memory.promote", "memory.definitions.list"} & set(single + bulk)
    assert set(bulk) == capacity.BULK_WRITES and not set(single) & set(bulk)
    # One request of each can write many rows (touch: up to 1000 keys).
    assert {"memory.touch", "memory.apply", "memory.consolidate"} <= set(bulk)
    assert "memory.consolidate_apply" in bulk  # one request retires each cluster's members
    # Every bulk name is a live write-class operation, so a renamed one cannot fall out.
    for name in capacity.BULK_WRITES:
        assert not OPERATIONS_BY_NAME[name].read_only, name
    assert "memory.search" not in single + bulk


@pytest.mark.parametrize(
    ("row", "grade", "detail"),
    [
        (None, "WARN", "unavailable: the router refused (403)"),
        ({"deployment_id": "other"}, "WARN", "unavailable: directory identity does not match"),
        ({"placements_max": "absent"}, "WARN", "missing quota"),
        ({"placements_max": None}, "PASS", "placements_max=unlimited"),
        ({"placements_max": 7}, "PASS", "placements_max=7"),
        ({"placed_orgs": -1}, "WARN", "unavailable: invalid directory limits"),
        ({"closed": "no"}, "WARN", "unavailable: invalid directory limits"),
        ({"placements_max": True}, "WARN", "unavailable: invalid directory quota"),
    ],
)
def test_doctor_placement_keeps_unavailable_missing_and_unlimited_apart(
    monkeypatch: pytest.MonkeyPatch, row: Any, grade: str, detail: str
) -> None:
    from server.cli import cell as cell_cli
    from server.cli import doctor_capacity
    from server.core import cell

    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(cell, "deployment_id", lambda: "dep-1")
    monkeypatch.setattr(cell_cli, "operator_router", lambda _args: object())
    answer: Any = (
        "the router refused (403)"
        if row is None
        else {
            "cell": "eu-1",
            "deployment_id": "dep-1",
            "placed_orgs": 3,
            "closed": False,
            "placements_max": 10,
            **row,
        }
    )
    if isinstance(answer, dict) and answer["placements_max"] == "absent":
        del answer["placements_max"]
    monkeypatch.setattr(cell_cli, "_read_row", lambda _router, _name: answer)
    name, got, text = doctor_capacity._placement()
    assert (name, got) == ("capacity_placement", grade) and detail in text


def test_doctor_placement_shows_the_operator_routers_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import cell as cell_cli
    from server.cli import doctor_capacity

    monkeypatch.setattr(settings, "cell", "eu-1")
    refusal = "the operator credential goes only to an https router"
    monkeypatch.setattr(cell_cli, "operator_router", lambda _args: refusal)
    assert doctor_capacity._placement() == ("capacity_placement", "WARN", f"unavailable: {refusal}")


@pytest.mark.parametrize("held", [True, False])
def test_a_selected_restricted_scope_leaves_one_audit_row_and_a_refused_one_none(
    app: FastAPI, observed: _CH, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    import server.identity.app.namespace_classification as nc

    monkeypatch.setattr(nc, "_cache", {"org": (1e12, frozenset({"private"}))})
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    monkeypatch.setattr(tenancy, "is_held", AsyncMock(return_value=held))
    rows: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        # The token_id column comes from the bound request auth, not from `subject`.
        rows.append((event_type, {**kw, "token_id": audit._current_token_id()}))
        return "hash"

    monkeypatch.setattr(audit, "emit", emit)
    headers = _headers()
    _capacity(app, "&capacity_org=org&capacity_namespace=private", headers=headers)
    audited = [kw for event, kw in rows if event == "namespace.restricted_access"]
    if not held:
        assert audited == []
        return
    token = headers["Authorization"].removeprefix("Bearer ")
    jti = jwt.decode(token, options={"verify_signature": False})["jti"]
    assert len(audited) == 1
    assert audited[0]["subject"]["op"] == "health.capacity"
    assert audited[0]["subject"]["transport"] == "http"
    assert audited[0]["token_id"] == audited[0]["subject"]["token_id"] == jti


def test_every_statement_of_a_selected_observation_draws_the_admins_quota_key(
    app: FastAPI, observed: _CH
) -> None:
    _selected(app)
    assert len(observed.calls) == 3  # the rate read and both scope counts
    assert observed.quota_keys == {"org:capacity-reader"}
