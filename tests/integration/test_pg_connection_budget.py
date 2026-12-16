"""A Postgres-authority server under load stays within its connections: no process opens
more backends than its pool, its two session caps, one proof session and, in a web process,
its listen session; a request that finds them all in use answers 503 OVERLOADED with a
Retry-After and succeeds on a retry, and an erasure a busy process cannot run records
nothing before it is refused.

CI's Postgres job runs the server at the smallest pool boot accepts (2, what a search's
validation holds at once), so every request path of the suite also checks that no
request holds both pooled connections while it waits for a third: such a nested hold
waits out the job's 5 s and fails. Reads that only queue side by side pass that wait,
so the other files' requests never refuse; these tests set the default 250 ms wait for
their own run (`request_wait`).
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Any

import httpx
import pytest

from server.core import pg
from tests.integration._eventually import overrides_adopted
from tests.integration._resources import unique_org
from tests.integration.test_pg_authority import _published_or_delivered

pytestmark = pytest.mark.asyncio

WAIT = "pg_acquire_wait_ms"


@pytest.fixture
async def pg_conn(control_plane_url: str) -> Any:
    import asyncpg

    dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        health = (await c.get("/v1/health")).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    conn = await asyncpg.connect(dsn)
    try:
        yield conn
    finally:
        await conn.close()


async def _admin(control_plane_url: str, op: str, body: dict[str, Any]) -> Any:
    tok = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {tok}"} if tok else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10, headers=headers) as c:
        r = await c.post(f"/v1/admin/{op}", json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def _set_wait(control_plane_url: str, body: dict[str, Any]) -> None:
    await _admin(control_plane_url, "settings.set", {"name": WAIT, **body})
    await overrides_adopted()


@pytest.fixture
async def server_pg_settings(control_plane_url: str, pg_conn: Any) -> dict[str, Any]:
    """The Postgres settings and the web process count (`web_workers`) of the server
    under test (`admin/settings.list`), not of this runner: the two run with their own
    environments."""
    found: dict[str, Any] = {}
    for prefix in ("pg_", "workers_child_pg_", "web_workers"):
        listed = await _admin(control_plane_url, "settings.list", {"prefix": prefix})
        found.update({row["name"]: row["value"] for row in listed["settings"]})
    return found


@pytest.fixture
async def request_wait(control_plane_url: str, pg_conn: Any) -> Any:
    """Every server process waits 250 ms, the default, for a connection while it answers."""
    await _set_wait(control_plane_url, {"value": "250"})
    try:
        yield
    finally:
        await _set_wait(control_plane_url, {"clear": True})


@pytest.fixture
def org() -> str:
    return unique_org("pgbudget")


def _caller(control_plane_url: str, mint_test_token: Any, org: str) -> Any:
    """Send an op in `org`, as its writer and administrator."""
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin", "org_admin"])

    async def _call(op: str, body: dict[str, Any]) -> httpx.Response:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=600) as c:
            return await c.post(
                f"/v1/{op}",
                json={"org": org, **body},
                headers={"Authorization": f"Bearer {token}"},
            )

    return _call


@pytest.fixture
def call(control_plane_url: str, mint_test_token: Any, org: str) -> Any:
    return _caller(control_plane_url, mint_test_token, org)


def _retry_after(response: httpx.Response) -> tuple[int, str]:
    """The wait a retryable 503 asks for and its code; (0, "") for any other answer."""
    if response.status_code != 503:
        return 0, ""
    body = response.json()
    detail = body.get("detail", body)
    assert detail.get("retryable"), response.text
    wait = int(response.headers.get("Retry-After") or detail.get("retry_after_s") or 0)
    assert wait >= 1, response.text
    return wait, detail["code"]


async def _until_answered(call: Any, op: str, body: dict[str, Any]) -> tuple[httpx.Response, int]:
    """The call retried on its Retry-After while it answers a retryable 503, for at most
    30 s; the answer and how many OVERLOADED refusals came first (writes to one
    namespace also answer ADMISSION_CONTENDED, which is not this file's concern)."""
    refused = 0
    end = time.monotonic() + 30
    while True:
        response = await call(op, body)
        wait, code = _retry_after(response)
        if not wait:
            return response, refused
        refused += code == "OVERLOADED"
        assert time.monotonic() < end, f"{op} still refused after 30 s: {response.text}"
        await asyncio.sleep(wait)


# The server's backends by process (participant_tag), the test's own session aside, and
# how many of them wait for a lock that session holds. Read after `pg_stat_clear_snapshot`
# inside a transaction, which reads pg_stat_activity once.
_BACKENDS = (
    "SELECT application_name, count(*) AS n, "
    "count(*) FILTER (WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))) AS waiting "
    "FROM pg_stat_activity "
    "WHERE datname = current_database() AND pid <> pg_backend_pid() "
    "AND application_name LIKE 'loom-participant/%' GROUP BY application_name"
)


def _most_per_process(sizes: dict[str, Any]) -> int:
    """pool + short sessions + long sessions + 1 proof, the larger of a web process's, which
    adds its listen session (`server/core/pg_listen.py`), and its workers child's
    (`server/core/pg.py`)."""
    names = ("pg_pool_max_size", "pg_dedicated_max_sessions", "pg_dedicated_long_max_sessions")
    own = [int(sizes[name]) for name in names]
    child = [int(sizes[f"workers_child_{name}"]) or n for name, n in zip(names, own, strict=True)]
    return max(sum(own) + 1, sum(child)) + 1


async def test_a_burst_of_writes_is_answered_or_refused_and_none_waits_forever(
    call, org, pg_conn, request_wait, server_pg_settings
) -> None:
    def body(i: int) -> dict[str, Any]:
        # A namespace each, so no write waits on another's admission.
        return {
            "namespace": f"burst-{i}",
            "agent": "a",
            "memory_key": "k",
            "value": f"fact number {i} {uuid.uuid4().hex}",
            "classify": False,
        }

    peak: dict[str, int] = {}
    blocked: dict[str, int] = {}
    # The org's policy lock, which every write of the org takes shared before its commit:
    # while the test holds it, each process's first writes keep their pooled connections
    # waiting for it, and the rest of the burst finds the pool full. 50 writes over a few
    # processes of a pool of 2 (CI's) leave many past it.
    async with pg_conn.transaction():
        await pg_conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('loom.policy/' || $1 || '/*', 0))",
            org,
        )
        burst = asyncio.gather(*(_until_answered(call, "memory.set", body(i)) for i in range(50)))
        # Held until a process's pool fills with writes waiting for it, at the runner's
        # pace (a second or more after the burst starts), then past the request wait for
        # 1 s or half the writes' own lock timeout. A write that waited past that timeout
        # answers a retryable 503 and is sent again.
        pool = int(server_pg_settings["pg_pool_max_size"])
        lock_timeout_ms = int(server_pg_settings["pg_commit_lock_timeout_ms"])
        end, full = time.monotonic() + 30, False
        while time.monotonic() < end:
            await pg_conn.execute("SELECT pg_stat_clear_snapshot()")
            for row in await pg_conn.fetch(_BACKENDS):
                name = row["application_name"]
                peak[name] = max(peak.get(name, 0), row["n"])
                blocked[name] = max(blocked.get(name, 0), row["waiting"])
                if row["waiting"] >= pool and not full:
                    end, full = time.monotonic() + min(1.0, lock_timeout_ms / 2000), True
            await asyncio.sleep(0.05)
    answers = await burst
    assert all(r.status_code == 200 for r, _ in answers), [r.text for r, _ in answers]
    # The burst filled a pool while the lock was held: as many of one process's backends
    # waited for it as its pool has connections.
    assert full, f"the most backends of each process that waited for the lock: {blocked}"
    refusals = [refused for _, refused in answers]
    # Writes past the pool were refused, and the ones holding it went through once the
    # lock was free: a full pool refuses the excess, never every request.
    assert sum(refusals) >= 1 and refusals.count(0) >= 1, refusals
    # Every process stayed within its caps.
    assert peak and max(peak.values()) <= _most_per_process(server_pg_settings), peak


async def test_an_erasure_refused_for_a_busy_process_records_nothing(
    control_plane_url, mint_test_token, pg_conn, request_wait, server_pg_settings
) -> None:
    # More erasures at once than the server's processes have long sessions: one process
    # gets more than it has, and the one past them is refused while the others run. The
    # test relies on a saga lasting longer than the 250 ms wait; a faster one would free
    # its session in time and refuse none. Each erasure is of an org of its own: two in
    # one org meet at its org-wide steps, where one fails for the recovery worker to rerun.
    places = int(server_pg_settings["web_workers"]) * int(
        server_pg_settings["pg_dedicated_long_max_sessions"]
    )
    calls = {
        org: _caller(control_plane_url, mint_test_token, org)
        for org in (unique_org("pgbudget") for _ in range(places + 1))
    }
    delivered = 0
    for org, call in calls.items():
        response = await call(
            "memory.set",
            {
                "namespace": "people",
                "agent": "a",
                "user_id": "user",
                "memory_key": "fact",
                "value": f"a fact about the user of {org}",
                "classify": False,
            },
        )
        assert response.status_code == 200, response.text
        delivered += await _published_or_delivered(pg_conn, org)
    # A delivery this process made stays settled, and an erasure that removes it waits out
    # the insert bound on its long session (`pg.wait_out`); that wait passes here instead,
    # at this process's bound, which CI gives the server too.
    if delivered:
        await asyncio.sleep(pg.insert_bound_s())

    async def erase(org: str) -> tuple[httpx.Response, int]:
        body = {"scope_type": "user_id", "scope_value": "user", "requester": "operator"}
        return await _until_answered(calls[org], "erasure.request", body)

    answers = await asyncio.gather(*(erase(org) for org in calls))
    for response, _ in answers:
        assert response.status_code == 200 and response.json()["status"] == "completed", (
            response.text
        )
    refusals = [refused for _, refused in answers]
    assert sum(refusals) >= 1, refusals
    # A refusal came before anything was recorded: one ledger row per erasure, each
    # completed.
    rows = await pg_conn.fetch(
        "SELECT org, completed_at IS NOT NULL AS completed FROM loom.erasure_ledger "
        "WHERE org = ANY($1::text[])",
        list(calls),
    )
    recorded = sorted((r["org"], r["completed"]) for r in rows)
    assert recorded == [(org, True) for org in sorted(calls)], rows
