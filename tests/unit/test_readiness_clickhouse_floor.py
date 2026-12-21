"""The `clickhouse_floor` readiness check (`server.boot.register_readiness_checks`).

A defect these fail on: a replica below Loom's floor that leaves the process ready; a
version read that fails or hangs and takes the process out of rotation, or puts an
unready one back; and a check that gates startup or is only reported.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from server import boot
from server.core import readiness
from server.core.schema import preflight
from server.settings import settings

REFUSAL = (
    "ClickHouse 26.4.3.1 is older than 26.8.66.20, the oldest release Loom runs on: "
    "upgrade ClickHouse"
)


@pytest.fixture(autouse=True)
def _clean_registry():
    readiness._reset_for_tests()
    yield
    readiness._reset_for_tests()


@pytest.fixture
def check(monkeypatch: pytest.MonkeyPatch) -> Callable[[str | BaseException], Any]:
    """Registers boot's checks and returns a function that answers the next version read
    with a version or an error, then runs the floor check once, uncached."""
    answer: list[str | BaseException] = []

    async def oldest(ch: Any) -> str:
        value = answer[-1]
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(settings, "ready_requires_mirrors", False)
    monkeypatch.setattr(preflight, "oldest_replica_version", oldest)
    boot.register_readiness_checks(object())
    entry = readiness._CHECKS["clickhouse_floor"]

    async def run(value: str | BaseException) -> readiness.CheckResult:
        answer.append(value)
        return await readiness._run(entry)

    return run


async def test_a_replica_below_the_floor_makes_the_process_unready(check: Any) -> None:
    assert await check("26.4.3.1") == readiness.CheckResult(False, REFUSAL)
    assert await check("26.8.66.20") == readiness.CheckResult(True)


async def test_a_failed_read_after_a_ready_verdict_stays_ready(check: Any) -> None:
    assert (await check("26.9.1.1")).ok
    assert await check(ConnectionError("refused")) == readiness.CheckResult(True)


async def test_a_failed_read_after_an_unready_verdict_stays_unready(check: Any) -> None:
    assert not (await check("26.8.12.3")).ok
    kept = await check(ConnectionError("refused"))
    assert not kept.ok and "26.8.12.3 is older than 26.8.66.20" in kept.reason


async def test_a_read_slower_than_the_probe_keeps_the_last_verdict(
    check: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check stops waiting before the probe's own deadline would fail it."""
    monkeypatch.setattr(settings, "readiness_check_timeout_s", 0.2)
    assert not (await check("26.4.3.1")).ok

    async def hangs(ch: Any) -> str:
        await asyncio.sleep(1)
        return "26.9.1.1"

    monkeypatch.setattr(preflight, "oldest_replica_version", hangs)
    assert await readiness._run(readiness._CHECKS["clickhouse_floor"]) == readiness.CheckResult(
        False, REFUSAL
    )


def test_the_check_is_required_and_no_startup_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ready_requires_mirrors", False)
    boot.register_readiness_checks(object())
    entry = readiness._CHECKS["clickhouse_floor"]
    assert entry.required and not entry.startup and entry.ttl_s > 0
