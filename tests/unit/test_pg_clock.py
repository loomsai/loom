"""pg_clock drives the test's loop, refuses a test off the function loop, and fails a test
that leaves a task behind."""

from __future__ import annotations

import pytest

from tests.unit.conftest import _REPO

pytest_plugins = ["pytester"]

_INNER_INI = """
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = session
asyncio_default_test_loop_scope = session
"""
_INNER_TESTS = """
import asyncio

import pytest

# Held here: the loop keeps only weak references to tasks.
_LEFT = []


@pytest.mark.asyncio(loop_scope="function")
async def test_waiting_one_second_moves_the_clock_one_second(pg_clock):
    from server.cli import cell_control
    from server.core import pg
    from server.core.schema import pg_migrate
    from server.insights.app import provider_barrier

    start = pg_clock()
    await asyncio.sleep(1)
    now = start + 1
    assert start > 0 and asyncio.get_running_loop().time() == pg_clock() == now
    assert pg.time.monotonic() == pg_migrate.time.monotonic() == now
    assert cell_control.time.monotonic() == provider_barrier.monotonic() == now


async def test_on_the_session_loop(pg_clock):
    pass


@pytest.mark.asyncio(loop_scope="function")
async def test_leaves_a_task(pg_clock):
    _LEFT.append(asyncio.get_running_loop().create_task(asyncio.Event().wait()))
"""


def test_pg_clock_drives_the_loop_and_refuses_misuse(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeini(_INNER_INI)
    pytester.makeconftest("from tests.unit.conftest import pg_clock  # noqa: F401\n")
    pytester.makepyfile(test_inner=_INNER_TESTS)
    result = pytester.runpytest_subprocess("-p", "no:randomly", "-p", "no:cacheprovider")
    # The leaking test passes its call and errors at teardown.
    result.assert_outcomes(passed=2, errors=2)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at setup of test_on_the_session_loop*",
            "*pg_clock needs pytest.mark.asyncio(loop_scope='function')*",
            "*ERROR at teardown of test_leaves_a_task*",
            "*the test left tasks on its loop*",
        ]
    )
