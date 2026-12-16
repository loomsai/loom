"""Worker status registry + GET /v1/admin/workers.status.

Two layers verified:
  - In-process: run_pass() populates the registry with success / failure / outcome.
  - HTTP: /v1/admin/workers.status returns config-aware payload even when
    workers have never run.

Tests that invoke workers run them in the test process, so the registry
update happens in the test process (not the server's). The HTTP shape
test hits the server endpoint directly and only asserts structure.
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.workers.status import get_registry  # noqa: E402


@pytest.fixture
def status_registry():
    reg = get_registry()
    reg.reset()
    yield reg
    reg.reset()


@pytest.fixture(scope="module", autouse=True)
async def _ch_async_client_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


# ============================================================
# Registry: each worker writes a snapshot
# ============================================================


def test_registry_records_failure(status_registry) -> None:
    """Failure path bumps consecutive_failures and stores error string."""
    status_registry.record_failure("widget", duration_ms=42, exc=RuntimeError("boom"))
    snap = status_registry.snapshot()
    s = snap["widget"]
    assert s["last_error"] == "RuntimeError: boom" and s["last_error_kind"] == "RuntimeError"
    assert s["consecutive_failures"] == 1
    assert s["last_duration_ms"] == 42


def test_registry_success_resets_consecutive_failures(status_registry) -> None:
    status_registry.record_failure("widget", duration_ms=1, exc=RuntimeError("x"))
    status_registry.record_failure("widget", duration_ms=1, exc=RuntimeError("y"))
    s = status_registry.snapshot()["widget"]
    assert s["consecutive_failures"] == 2

    status_registry.record_success("widget", duration_ms=2, outcome={"ok": True})
    s = status_registry.snapshot()["widget"]
    assert s["consecutive_failures"] == 0
    assert s["last_error"] is None and s["last_error_kind"] is None
    assert s["last_outcome"] == {"ok": True}
    assert s["total_runs"] == 3


# ============================================================
# HTTP: GET /v1/admin/workers.status
# ============================================================


@pytest.mark.asyncio
async def test_workers_status_endpoint_shape(control_plane_url: str) -> None:
    """Endpoint lists every registered worker with config metadata,
    whether or not they've run in the server process."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=5.0) as c:
        r = await c.get("/v1/admin/workers.status")
    assert r.status_code == 200
    body = r.json()
    assert "workers" in body
    workers = body["workers"]
    for name in ("audit_verifier", "embedding_worker"):
        assert name in workers, f"missing worker {name}"
        w = workers[name]
        assert "enabled" in w
        assert "interval_seconds" in w
        assert isinstance(w["enabled"], bool)
        assert isinstance(w["interval_seconds"], int)


# ============================================================
# Store: a pass row gives the status read its pass bound
# ============================================================


async def test_a_pass_rows_deadline_is_the_status_rows_pass_bound() -> None:
    """Fails when the status read does not serve the deadline a pass row recorded: the
    health page then judges a worker inside one long pass by its interval alone."""
    from server.insights.app import admin_routes
    from server.workers import status_store

    worker = f"pass_bound_{uuid.uuid4().hex[:12]}"
    finished = datetime.now(UTC)
    await status_store.record_manual_pass(
        worker,
        namespace="",
        status="ok",
        started=finished - timedelta(seconds=3),
        finished=finished,
        deadline_s=432.0,
        interval_s=60.0,
    )
    row = (await admin_routes.admin_workers_status()).workers[worker]
    assert row["source"] == "store" and row["last_pass_status"] == "ok"
    assert (row["interval_seconds"], row["max_pass_seconds"]) == (60.0, 432.0)
    assert row["last_duration_ms"] == 3000


# ============================================================
# State, description and the counts of a stored pass
# ============================================================

_STATES = ("healthy", "degraded", "stalled", "disabled", "waiting")


async def test_every_worker_row_answers_a_state(control_plane_url: str) -> None:
    """Fails when a row of the served answer lacks its state, or a registered worker its
    description: the command and the health page would have to work out what the server
    knows."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10.0) as c:
        r = await c.get("/v1/admin/workers.status")
    assert r.status_code == 200
    workers = r.json()["workers"]
    assert workers and all(row.get("state") in _STATES for row in workers.values())
    for name in ("audit_verifier", "embedding_worker"):
        described = workers[name]["description"]
        assert isinstance(described, str) and described.strip(), name


async def test_a_stored_pass_answers_its_counts_and_a_state() -> None:
    """Fails when the status read drops a count the pass row stores, describes a worker
    this build does not register, or judges a pass that lost a leg, or one that ended long
    ago, as healthy."""
    from server.insights.app import admin_routes
    from server.workers import status_store

    partial = f"pass_counts_{uuid.uuid4().hex[:12]}"
    late = f"pass_late_{uuid.uuid4().hex[:12]}"
    finished = datetime.now(UTC)
    await status_store.record_manual_pass(
        partial,
        namespace="",
        status="partial",
        started=finished - timedelta(seconds=3),
        finished=finished,
        interval_s=60.0,
        items_planned=7,
        items_done=5,
        llm_calls=2,
        spent_usd=0.5,
        partial_failures=1,
    )
    await status_store.record_manual_pass(
        late,
        namespace="",
        status="ok",
        started=finished - timedelta(hours=2, seconds=3),
        finished=finished - timedelta(hours=2),
        interval_s=60.0,
    )
    workers = (await admin_routes.admin_workers_status()).workers
    row = workers[partial]
    assert row["source"] == "store" and row["last_pass_status"] == "partial"
    counts = ("items_planned", "items_done", "llm_calls", "spent_usd", "partial_failures")
    assert [row[k] for k in counts] == [7, 5, 2, 0.5, 1]
    assert row["rows_written"] == 0
    assert row["state"] == "degraded" and row["description"] is None
    # An `ok` pass that ended two hours ago, for a worker that runs every 60 s.
    assert workers[late]["last_pass_status"] == "ok" and workers[late]["interval_seconds"] == 60.0
    assert workers[late]["state"] == "stalled"
