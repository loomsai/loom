"""A test that leaves this process's Postgres pool, or the ClickHouse client, on an event
loop of its own fails at its own teardown, and the tests after it run as if it had not:
`pg.close_pool()` on the shared loop would otherwise refuse for the rest of the process
(`tests/_loop_state.py`)."""

from __future__ import annotations

import asyncio
import weakref

import pytest

from tests.unit.conftest import _REPO

pytest_plugins = ["pytester"]

_INNER_INI = """
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = session
asyncio_default_test_loop_scope = session
"""
# A pool and a ClickHouse driver that reach no server.
_STORES = """
import asyncio

import asyncpg
import pytest

from server.core import ch, pg
from server.settings import settings


class Pool:
    def __init__(self):
        # As asyncpg's pool and the driver's session do: the loop stays alive with them.
        self.loop = asyncio.get_running_loop()
        self.closed = False

    async def close(self):
        self.closed = True

    def terminate(self):
        pass


class Driver:
    def __init__(self):
        self.loop = asyncio.get_running_loop()

    async def close(self):
        pass


@pytest.fixture
def postgres(monkeypatch):
    async def create_pool(*args, **kwargs):
        return Pool()

    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(settings, "pg_dsn", "postgres://x/y")


@pytest.fixture
def clickhouse(monkeypatch):
    async def make_driver(configuration, **kwargs):
        return Driver()

    async def nothing(*args):
        pass

    monkeypatch.setattr(ch, "_make_driver", make_driver)
    monkeypatch.setattr(ch, "_turn_off_unsafe_condition_cache", nothing)
    monkeypatch.setattr(ch, "_probe_vector_state", nothing)


async def test_leaves_a_pool_and_the_client_on_the_shared_loop(postgres, clickhouse):
    global shared_pool
    shared_pool = await pg._pool_for_loop()
    await ch.get_client().connect()


async def test_shared_loop_state_after_teardown():
    assert shared_pool.loop is asyncio.get_running_loop()
    assert shared_pool.closed is CLOSE_SHARED_POOL
    if CLOSE_SHARED_POOL:
        assert not pg._pools and not pg._closing
    else:
        assert pg._pools[shared_pool.loop] is shared_pool
    assert ch.get_client().connected
    await ch.get_client().disconnect()
    await pg.close_pool()


def test_leaves_a_pool_on_its_own_loop(postgres):
    asyncio.run(pg._pool_for_loop())


async def test_closes_the_pool_of_the_shared_loop(postgres):
    await pg._pool_for_loop()
    await pg.close_pool()
    assert not pg._pools
"""
_LEFT_POOL = [
    "*ERROR at teardown of test_leaves_a_pool_on_its_own_loop*",
    "*test left store state on an event loop other than the one the tests share: "
    "a Postgres pool on a closed event loop. *",
]


def _run(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, guard: str, tests: str):
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeini(_INNER_INI)
    pytester.makeconftest(f"from tests.conftest import _shared_loop  # noqa: F401\n{guard}\n")
    pytester.makepyfile(test_inner=_STORES + tests)
    return pytester.runpytest_subprocess("-p", "no:randomly", "-p", "no:cacheprovider")


def test_the_integration_guard_fails_the_test_that_leaves_a_pool_or_the_client(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = (
        "from tests.integration.conftest import (  # noqa: F401\n"
        "    _ch_connected_on,\n"
        "    _store_state_on_the_shared_loop,\n"
        ")"
    )
    tests = """
CLOSE_SHARED_POOL = True

def test_leaves_the_clickhouse_client_on_its_own_loop(clickhouse):
    asyncio.run(ch.get_client().connect())


def test_leaves_the_client_of_a_failed_connect_on_its_own_loop(clickhouse, monkeypatch):
    async def refused(*args):
        raise RuntimeError("the probe failed")

    monkeypatch.setattr(ch, "_probe_vector_state", refused)
    with pytest.raises(RuntimeError):
        asyncio.run(ch.get_client().connect())


async def test_connects_the_clickhouse_client_on_the_shared_loop(clickhouse):
    assert not ch.get_client().connected
    await ch.get_client().connect()
    await ch.get_client().disconnect()


_OPEN = []


def test_leaves_a_pool_on_a_private_loop_it_keeps_open(postgres):
    loop = asyncio.new_event_loop()
    _OPEN.append(loop)
    loop.run_until_complete(pg._pool_for_loop())


def test_leaves_a_kept_pool_close_on_its_own_loop():
    async def close():
        loop = asyncio.get_running_loop()
        pg._closing[loop] = loop.create_task(asyncio.sleep(0))
        await pg._closing[loop]

    asyncio.run(close())


def test_fails_and_leaves_a_pool_on_its_own_loop(postgres):
    asyncio.run(pg._pool_for_loop())
    raise AssertionError("the test's own failure")


async def test_closes_the_pool_of_the_shared_loop_after_them(postgres):
    _OPEN.pop().close()
    await pg._pool_for_loop()
    await pg.close_pool()
    assert not pg._pools and not pg._closing
"""
    result = _run(pytester, monkeypatch, guard, tests)
    # Integration teardown closes the shared pool and keeps the ClickHouse client.
    # State on another loop still causes a teardown error beside any test failure.
    result.assert_outcomes(passed=10, failed=1, errors=6)
    result.stdout.fnmatch_lines(
        [
            *_LEFT_POOL,
            "*ERROR at teardown of test_leaves_the_clickhouse_client_on_its_own_loop*",
            "*: the ClickHouse client connected on a closed event loop. *",
            "*ERROR at teardown of test_leaves_the_client_of_a_failed_connect_on_its_own_loop*",
            "*: the ClickHouse client connected on a closed event loop. *",
            "*ERROR at teardown of test_leaves_a_pool_on_a_private_loop_it_keeps_open*",
            "*: a Postgres pool on an event loop the tests do not share. *",
            "*ERROR at teardown of test_leaves_a_kept_pool_close_on_its_own_loop*",
            "*: a Postgres pool close, running or kept, on a closed event loop. *",
            "*ERROR at teardown of test_fails_and_leaves_a_pool_on_its_own_loop*",
            "*: a Postgres pool on a closed event loop. *",
            "*AssertionError: the test's own failure*",
        ]
    )


def test_the_unit_guard_fails_the_test_that_leaves_a_pool_on_any_other_loop(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = "from tests.unit.conftest import _pg_state_on_the_shared_loop  # noqa: F401"
    tests = """
CLOSE_SHARED_POOL = False

@pytest.mark.asyncio(loop_scope="function")
async def test_leaves_a_pool_on_its_function_loop(postgres):
    await pg._pool_for_loop()


async def test_closes_the_pool_of_the_shared_loop_again(postgres):
    await pg._pool_for_loop()
    await pg.close_pool()
    assert not pg._pools
"""
    result = _run(pytester, monkeypatch, guard, tests)
    result.assert_outcomes(passed=6, errors=2)
    result.stdout.fnmatch_lines(
        [
            *_LEFT_POOL,
            "*ERROR at teardown of test_leaves_a_pool_on_its_function_loop*",
            "*: a Postgres pool on a closed event loop. *",
        ]
    )


def test_a_test_on_a_loop_of_its_own_keeps_the_registry_it_patched_in(
    monkeypatch: pytest.MonkeyPatch, settings_override
) -> None:
    """The way the guard's message gives a test that needs a loop of its own: its
    pool, left in registries it patched in, is gone with them before the guard reads."""
    import asyncpg

    from server.core import pg

    for name in ("_pools", "_opening", "_closing"):
        monkeypatch.setattr(pg, name, weakref.WeakKeyDictionary())

    class Pool:
        def __init__(self) -> None:
            self.loop = asyncio.get_running_loop()

    async def create_pool(*args: object, **kwargs: object) -> Pool:
        return Pool()

    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    settings_override(pg_dsn="postgres://x/y")
    asyncio.run(pg._pool_for_loop())
    assert len(pg._pools) == 1
