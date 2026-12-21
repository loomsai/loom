"""Sign-in state under the Postgres authority, on a real Postgres (LOOM_PG_DSN) and a
ClickHouse with a Keeper (LOOM_CH_HOST), each test in a Postgres database of its own: of
concurrent changes of one key one lands; a session, a code and a device grant are spent once
and a session ends once; the upgrade's copy of the KeeperMap moves its unexpired keys and
leaves Keeper empty, cut short or with processes booting together, one of which reads the
KeeperMap by one stream, and a session signed in before it keeps refreshing; device starts
are bounded across processes and keys are not; `loom secrets reseal` reads the keys in
flight a page at a time; and the retention sweep deletes expired keys on the expiry index
(`server/auth/claims.py`, `server/auth/pg_claims.py`).

The ClickHouse-only cases are in test_oauth_signin_state.py. Here the server sends no
statement to the KeeperMap but the copy's: the tests seed and read it on the suite's own
client, so the run's moved-table check (`tests/integration/_moved_tables.py`) holds."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from server.auth import attempts, claims, device, oauth, pg_claims, pg_retention_sweep
from server.auth.oauth_store import (
    ClickHouseStore,
    CodeReplayed,
    FamilyEnd,
    Grant,
    SessionEnded,
)
from server.cli import secrets as secrets_cli
from server.core import mode_steps, pg
from server.settings import settings
from server.workers import pass_context
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


@contextlib.asynccontextmanager
async def _own_postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server's pool on a migrated database of the test's own, and a connection to it."""
    import asyncpg

    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        monkeypatch.setattr(attempts, "_blocks", {})
        monkeypatch.setattr(attempts, "_refused_at", {})
        monkeypatch.setattr(claims, "_copied", False)
        conn = await asyncpg.connect(dsn)
        try:
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()


async def _mark_copied(admin: Any) -> None:
    """The step that copies the KeeperMap passed, as the boot of this build leaves it."""
    await admin.execute(
        "INSERT INTO loom.mode_step_passes (step, passed_at) VALUES ($1, now())", claims.STEP
    )


@pytest.fixture
async def admin(monkeypatch: pytest.MonkeyPatch, ch: Any) -> AsyncIterator[Any]:
    async with _own_postgres(monkeypatch) as conn:
        yield conn


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch, ch: Any) -> AsyncIterator[ClickHouseStore]:
    """The sign-in store under the Postgres authority, in a database of the test's own, the
    step that copies the KeeperMap passed."""
    async with _own_postgres(monkeypatch) as conn:
        await _mark_copied(conn)
        yield ClickHouseStore()


def _grant(client_id: str) -> Grant:
    return {
        "client_id": client_id,
        "redirect_uri": "",
        "code_challenge": "",
        "subject": "alice@example.com",
        "org": unique_org("claims-pg"),
        "namespaces": ["alice"],
        "roles": ["writer"],
        "exp": int(time.time()) + 600,
        "since": int(time.time()),
        "family": uuid.uuid4().hex,
        "upstream_refresh": "",
    }


async def _all(*calls: Any) -> list[Any]:
    return await asyncio.gather(*calls, return_exceptions=True)


# -- one winner --------------------------------------------------------------------------


async def test_of_concurrent_changes_of_one_key_one_lands(store: Any, ch: Any) -> None:
    key, exp = f"test:{uuid.uuid4().hex}", int(time.time()) + 60
    created = await _all(*(claims.swap(ch, key, None, f"new{i}", exp) for i in range(5)))
    first = [c for c in created if isinstance(c, str)]
    assert len(set(first)) == 1, created  # every caller that got an answer saw the one key
    swapped = await _all(*(claims.swap(ch, key, first[0], f"v{i}", exp) for i in range(10)))
    answers = {s for s in swapped if isinstance(s, str)}
    assert len(answers) == 1, swapped
    assert all(isinstance(s, str | claims.Busy) for s in swapped), swapped
    assert await claims.get(ch, key) == answers.pop()


async def test_a_session_code_and_end_are_each_taken_once(store: Any) -> None:
    token = secrets.token_urlsafe(32)
    grant = _grant("loom-cli")
    await store.save_refresh(token, grant)
    results = await _all(*(store.take_refresh(token, "loom-cli") for _ in range(5)))
    won = [r for r in results if isinstance(r, dict)]
    assert len(won) == 1, results
    assert all(isinstance(r, claims.Busy | CodeReplayed) for r in results if r not in won)
    new = secrets.token_urlsafe(32)
    await store.save_refresh(new, {**won[0], "generation": won[0]["generation"] + 1})
    with pytest.raises(CodeReplayed):
        await store.take_refresh(token, "loom-cli")

    code = secrets.token_urlsafe(32)
    await store.save_code(code, _grant("loom-mcp"))
    spent = await _all(*(store.take_code(code, "loom-mcp", lambda _g: True) for _ in range(5)))
    assert len([r for r in spent if isinstance(r, dict)]) == 1, spent

    ends = await _all(
        *(store.end_family(grant["family"], grant["exp"], grant["exp"] + 60) for _ in range(5))
    )
    assert all(isinstance(e, FamilyEnd) for e in ends), ends
    assert sorted(e.by_this_call for e in ends) == [False] * 4 + [True], ends
    with pytest.raises(SessionEnded):
        await store.take_refresh(new, "loom-cli")


async def test_a_thousand_changes_send_no_clickhouse_statement(admin: Any) -> None:
    await _mark_copied(admin)

    class NoClickHouse:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"ClickHouse reached: {name}")

    ch, key, exp = NoClickHouse(), f"family:{uuid.uuid4().hex}", int(time.time()) + 60
    value = await claims.swap(ch, key, None, "0", exp)
    for i in range(1, 1000):
        value = await claims.swap(ch, key, value, str(i), exp)
    assert value == "999" and await claims.get(ch, key) == "999"


# -- the upgrade's copy of the KeeperMap -------------------------------------------------


def _seed_keeper(ch_client: Any, prefix: str, n: int) -> dict[str, str]:
    """The KeeperMap emptied, as the copy leaves it, then `n` keys under `prefix`, every
    fourth past its expiry: the live ones and their values."""
    ch_client.command("ALTER TABLE loom.oauth_signin_state DELETE WHERE true")
    now = int(time.time())
    ch_client.command(
        "INSERT INTO loom.oauth_signin_state SELECT "
        "concat({p:String}, leftPad(toString(number), 6, '0')), concat('v', toString(number)), "
        "if(number % 4 = 0, {past:UInt32}, {future:UInt32}) FROM numbers({n:UInt32}) "
        "SETTINGS keeper_map_strict_mode = 1",
        parameters={"p": prefix, "n": n, "past": now - 10, "future": now + 600},
    )
    return {f"{prefix}{i:06d}": f"v{i}" for i in range(n) if i % 4}


def _keeper_count(ch_client: Any, prefix: str = "") -> int:
    result = ch_client.query(
        "SELECT count() FROM loom.oauth_signin_state WHERE startsWith(claim_key, {p:String})",
        parameters={"p": prefix},
    )
    return int(result.result_rows[0][0])


async def _postgres_keys(admin: Any, prefix: str) -> dict[str, str]:
    rows = await admin.fetch(
        "SELECT claim_key, value FROM loom.oauth_signin_state WHERE starts_with(claim_key, $1)",
        prefix,
    )
    return {r["claim_key"]: r["value"] for r in rows}


@pytest.fixture
def carried(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The keys each run of the step that finished inserted (`claims.copy_keeper`)."""
    counts: list[int] = []
    copy_keeper = claims.copy_keeper

    async def counted(ch: Any) -> int:
        n = await copy_keeper(ch)
        counts.append(n)
        return n

    monkeypatch.setattr(claims, "copy_keeper", counted)
    return counts


async def _boot(ch: Any) -> int:
    """The step as a boot runs it (`boot.carry_moved_queues`): its statements carry the tag
    the run's moved-table check exempts."""
    from server import boot
    from server.core.ch import query_tag
    from server.erasure.domain.scopes import Unfinished

    with query_tag(f"boot.{claims.STEP}"):
        step = boot.MODE_STEPS[claims.STEP](ch, Unfinished())
        return await mode_steps.run_once(claims.STEP, step)


async def _passed(admin: Any) -> bool:
    return bool(
        await admin.fetchval(
            "SELECT passed_at IS NOT NULL FROM loom.mode_step_passes WHERE step = $1", claims.STEP
        )
    )


def _stop_on_drop(monkeypatch: pytest.MonkeyPatch, page: int) -> list[int]:
    """`claims._forget` failing once, on its `page`th page, as a boot stopped between a
    page's insert and its drop from Keeper: the size of each page it was handed."""
    pages: list[int] = []
    forget = claims._forget

    async def stopping(ch: Any, rows: Sequence[dict[str, Any]]) -> None:
        pages.append(len(rows))
        if len(pages) == page:
            raise ConnectionError("the boot stopped")
        await forget(ch, rows)

    monkeypatch.setattr(claims, "_forget", stopping)
    return pages


async def test_the_step_moves_the_live_keys_and_empties_keeper(
    admin: Any, ch: Any, ch_client: Any, carried: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_COPY_PAGE", 7)
    prefix = f"test:{uuid.uuid4().hex}:"
    live = _seed_keeper(ch_client, prefix, 40)
    await _boot(ch)
    # The live keys alone are inserted; the expired ones only leave Keeper.
    assert carried == [len(live)] == [30]
    assert await _postgres_keys(admin, prefix) == live
    expiries = await admin.fetch(
        "SELECT extract(epoch FROM expires_at)::bigint - extract(epoch FROM now())::bigint AS s "
        "FROM loom.oauth_signin_state WHERE starts_with(claim_key, $1)",
        prefix,
    )
    assert all(550 < r["s"] <= 600 for r in expiries)
    assert _keeper_count(ch_client) == 0
    assert await _passed(admin)
    # Passed: the next boot reads nothing.
    await _boot(ch)
    assert carried == [30]


async def test_a_step_stopped_mid_walk_goes_on_with_the_keys_left(
    admin: Any, ch: Any, ch_client: Any, carried: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_COPY_PAGE", 10)
    prefix = f"test:{uuid.uuid4().hex}:"
    live = _seed_keeper(ch_client, prefix, 45)
    pages = _stop_on_drop(monkeypatch, 2)
    with pytest.raises(ConnectionError):
        await _boot(ch)
    # The first page left Keeper; the second is in Postgres and still in Keeper.
    assert pages == [10, 10] and _keeper_count(ch_client, prefix) == 35
    assert not await _passed(admin)
    first = len(await _postgres_keys(admin, prefix))
    await _boot(ch)
    assert carried == [len(live) - first]
    assert await _postgres_keys(admin, prefix) == live
    assert _keeper_count(ch_client) == 0 and await _passed(admin)


async def test_a_step_stopped_after_its_last_insert_drops_the_keys_left(
    admin: Any, ch: Any, ch_client: Any, carried: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_COPY_PAGE", 10)
    prefix = f"test:{uuid.uuid4().hex}:"
    live = _seed_keeper(ch_client, prefix, 25)
    pages = _stop_on_drop(monkeypatch, 3)
    with pytest.raises(ConnectionError):
        await _boot(ch)
    assert pages == [10, 10, 5] and _keeper_count(ch_client, prefix) == 5
    assert not await _passed(admin)
    # The next boot reads the keys the last page left, which Postgres holds, and drops them.
    await _boot(ch)
    assert carried == [0]
    assert _keeper_count(ch_client) == 0 and await _passed(admin)
    assert await _postgres_keys(admin, prefix) == live


async def test_processes_booting_together_read_the_keeper_map_by_one_stream(
    admin: Any, ch: Any, ch_client: Any, carried: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three boots at once: one runs the step and reads the KeeperMap by one stream, and the
    others wait on the step's lock and find it passed."""
    monkeypatch.setattr(claims, "_COPY_PAGE", 10)
    # Three boots in this process, each with the session a process's boot holds.
    monkeypatch.setattr(settings, "pg_dedicated_long_max_sessions", 3)
    prefix = f"test:{uuid.uuid4().hex}:"
    live = _seed_keeper(ch_client, prefix, 200)
    streams: list[Any] = []
    keeper_keys = claims._keeper_keys

    def stream(source: Any) -> Any:
        streams.append(source)
        return keeper_keys(source)

    monkeypatch.setattr(claims, "_keeper_keys", stream)
    await asyncio.gather(*(_boot(ch) for _ in range(3)))
    assert len(streams) == 1 and carried == [len(live)]
    assert await _postgres_keys(admin, prefix) == live
    assert _keeper_count(ch_client) == 0


async def _a_boot_waits_on_a_lock(admin: Any) -> bool:
    """Whether a session of the test's database waits on an advisory lock, polled for up to
    ten seconds."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if await admin.fetchval(
            "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
            "WHERE l.locktype = 'advisory' AND NOT l.granted AND d.datname = current_database()"
        ):
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_boot_waiting_on_a_walk_that_stops_walks_it_on(
    admin: Any, ch: Any, ch_client: Any, carried: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first boot stops after its second page only once the second boot waits on the
    step's lock; its session ends, and the second walks on from the keys Keeper holds."""
    monkeypatch.setattr(claims, "_COPY_PAGE", 10)
    monkeypatch.setattr(settings, "pg_dedicated_long_max_sessions", 2)
    prefix = f"test:{uuid.uuid4().hex}:"
    live = _seed_keeper(ch_client, prefix, 45)
    walking = asyncio.Event()
    waited: list[bool] = []
    copied_first: list[int] = []
    forget = claims._forget

    async def stopping(source: Any, rows: Sequence[dict[str, Any]]) -> None:
        if walking.is_set() and not waited:  # the first boot's second page
            copied_first.append(len(await _postgres_keys(admin, prefix)))
            waited.append(await _a_boot_waits_on_a_lock(admin))
            raise ConnectionError("the boot stopped")
        walking.set()
        await forget(source, rows)

    monkeypatch.setattr(claims, "_forget", stopping)
    first = asyncio.ensure_future(_boot(ch))
    await walking.wait()  # the first boot holds the step
    # Bounded, so a wait that never walks on fails rather than hangs.
    await asyncio.wait_for(_boot(ch), 60)
    with pytest.raises(ConnectionError):
        await first
    assert waited == [True]
    assert carried == [len(live) - copied_first[0]]
    assert await _postgres_keys(admin, prefix) == live
    assert _keeper_count(ch_client) == 0


async def test_a_session_signed_in_before_the_upgrade_keeps_refreshing(
    admin: Any, ch: Any, ch_client: Any, carried: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    token, grant = secrets.token_urlsafe(32), _grant("loom-cli")

    async def keeper_put(key: str, old: str | None, new: str, expires_at: int) -> str:
        assert old is None  # a new session's key
        ch_client.command(
            "INSERT INTO loom.oauth_signin_state (claim_key, value, expires_at) "
            "SETTINGS keeper_map_strict_mode = 1 VALUES ({k:String}, {v:String}, {e:UInt32})",
            parameters={"k": key, "v": new, "e": expires_at},
        )
        return new

    # Signed in under ClickHouse-only: the grant row, and the session's key written to the
    # KeeperMap on the suite's client.
    before = ClickHouseStore()
    monkeypatch.setattr(before, "_swap", keeper_put)
    await before.save_refresh(token, grant)
    await _boot(ch)
    assert carried[0] >= 1 and _keeper_count(ch_client) == 0
    store = ClickHouseStore()
    taken = await store.take_refresh(token, "loom-cli")
    assert taken is not None and taken["family"] == grant["family"]
    new = secrets.token_urlsafe(32)
    await store.save_refresh(new, {**taken, "generation": taken["generation"] + 1})
    assert await store.take_refresh(new, "loom-cli") is not None
    with pytest.raises(CodeReplayed):
        await store.take_refresh(token, "loom-cli")


async def test_a_read_and_in_flight_refuse_before_the_step_passed(admin: Any, ch: Any) -> None:
    with pytest.raises(mode_steps.StepOpen, match="loom migrate"):
        await claims.get(ch, "family:x")
    with pytest.raises(mode_steps.StepOpen):
        await secrets_cli.in_flight(ch)


# -- the device starts' bound --------------------------------------------------------------


def _device_app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(oauth.OAuthError, oauth.oauth_error_response)
    app.include_router(device.router)
    return app


async def test_device_starts_are_bounded_across_processes(
    admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twenty processes, each with its own blocks, start device sign-ins at once."""
    await _mark_copied(admin)
    monkeypatch.setattr(settings, "oauth_device_starts_per_window", 50)

    async def process() -> int:
        admitted = 0
        blocks: dict[str, attempts._Block] = {}
        for _ in range(10):
            attempts._blocks = blocks  # this process's state
            admitted += await device._start_admitted()
            await asyncio.sleep(0)
        return admitted

    assert sum(await asyncio.gather(*(process() for _ in range(20)))) == 50
    assert claims.full()
    # Past the bound a start answers 429 and writes no key.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_device_app()), base_url="http://test"
    ) as c:
        r = await c.post("/oauth/device_authorization", data={"client_id": device.DEVICE_CLIENT_ID})
    assert (r.status_code, r.json()["error"], r.headers["Retry-After"]) == (429, "slow_down", "900")
    assert await admin.fetchval("SELECT count(*) FROM loom.oauth_signin_state") == 0


async def test_held_keys_refuse_no_device_start(admin: Any) -> None:
    await _mark_copied(admin)
    await admin.execute(
        "INSERT INTO loom.oauth_signin_state SELECT 'family:' || g, '0:x', now() + interval '30 days' "
        "FROM generate_series(1, 100000) g"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_device_app()), base_url="http://test"
    ) as c:
        r = await c.post("/oauth/device_authorization", data={"client_id": device.DEVICE_CLIENT_ID})
    assert r.status_code == 200, r.text
    held = await admin.fetchval(
        "SELECT count(*) FROM loom.oauth_signin_state WHERE claim_key NOT LIKE 'family:%'"
    )
    assert held == 2  # the device grant and its user code
    assert not claims.full()


# -- `loom secrets reseal` and the sweep -------------------------------------------------


async def test_reseal_reads_the_keys_in_flight_a_page_at_a_time(
    admin: Any, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _mark_copied(admin)
    monkeypatch.setattr(secrets_cli, "_PG_BATCH", 3)
    await admin.execute(
        "INSERT INTO loom.oauth_signin_state SELECT k || g, 'sealed:' || k || g, "
        "now() + make_interval(secs => g * 10) FROM unnest($1::text[]) k, generate_series(1, 7) g",
        ["code:", "device:", "pending:", "family:", "callback:", "codf"],
    )
    await admin.execute(
        "INSERT INTO loom.oauth_signin_state VALUES ('code:old', 'sealed:old', now() - interval '1 s')"
    )
    reads: list[str] = []
    real = pg_claims.live_under

    async def live_under(prefix: str, after: str, limit: int) -> list[Any]:
        reads.append(prefix)
        return await real(prefix, after, limit)

    monkeypatch.setattr(pg_claims, "live_under", live_under)
    monkeypatch.setattr(secrets_cli, "_sealed_under_previous", lambda v: v.startswith("sealed:"))
    n, last = await secrets_cli.in_flight(ch)
    now = await admin.fetchval("SELECT extract(epoch FROM now())::bigint")
    assert n == 21 and 65 <= last - now <= 70
    # Three keys a page: three pages a kind, the third short and the last.
    assert reads == ["code:"] * 3 + ["device:"] * 3 + ["pending:"] * 3


async def test_the_sweep_deletes_expired_keys_on_the_expiry_index(admin: Any) -> None:
    await admin.execute(
        "INSERT INTO loom.oauth_signin_state SELECT 'code:' || g, 'v', CASE WHEN g <= 15000 "
        "THEN now() - make_interval(secs => g) ELSE now() + interval '1 hour' END "
        "FROM generate_series(1, 20000) g"
    )
    await admin.execute("ANALYZE loom.oauth_signin_state")
    plan = "\n".join(r[0] for r in await admin.fetch("EXPLAIN " + pg_claims.EXPIRE_SQL, 100, None))
    assert "oauth_signin_state_expires" in plan, plan
    pass_context.begin(pg_retention_sweep.WORKER, resume_cursor="")
    try:
        result = await pg_retention_sweep.run_pass()
    finally:
        pass_context.clear()
    assert result.deleted["expired_signin_state"] == 15000
    left = await admin.fetch("SELECT claim_key FROM loom.oauth_signin_state")
    assert sorted(r["claim_key"] for r in left) == sorted(f"code:{g}" for g in range(15001, 20001))
