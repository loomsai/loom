"""Whether this process should be sent traffic: `GET /v1/health/ready`.

A registry of named checks. A module that owns a piece of warm-up state
defines its check (a `readiness_check` function beside that state), and the
lifespan registers them (`server.boot.register_readiness_checks`), so the
health route imports no subsystem. A check returns a `CheckResult`, sync or async; it should
read in-memory state, and one that does I/O sets `ttl_s` so its answer is
cached and a probe every second costs nothing. A check that raises or takes
longer than `readiness_check_timeout_s` fails.

`required=False` checks are reported but never make the process unready.

A startup gate (`startup=True`) is evaluated on probes, under its TTL, until it
first passes; from then on this process answers it as passed and never runs it
again. Only the ClickHouse ping and the migrations check are startup gates:
ClickHouse is one store every replica shares, so a check that read it on every
probe would take every replica out of rotation at once during an outage, when
each request can instead answer its own retryable 503. Gate state is per
process, and the lifespan runs the gates once before the first probe
(`run_startup_gates`).

Draining is part of readiness: on SIGTERM the process answers 503 here while
it keeps serving for `LOOM_SHUTDOWN_READY_DELAY_S`, so the load balancer
takes it out of rotation before its port closes.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from server.core.errors import shown_unauthenticated
from server.settings import settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    reason: str = ""


def result(ok: bool, why_not: str) -> CheckResult:
    """A check's answer, carrying `why_not` only when it failed."""
    return CheckResult(ok, "" if ok else why_not)


Check = Callable[[], CheckResult | Awaitable[CheckResult]]


@dataclass
class _Entry:
    name: str
    check: Check
    required: bool
    ttl_s: float
    startup: bool = False
    passed: bool = False
    at: float = 0.0
    last: CheckResult | None = None
    lock: asyncio.Lock | None = None


_CHECKS: dict[str, _Entry] = {}
_draining = False


def register(
    name: str, check: Check, *, required: bool = True, ttl_s: float = 0.0, startup: bool = False
) -> None:
    """Add (or replace) the check `name`; `startup` makes it a startup gate."""
    _CHECKS[name] = _Entry(name=name, check=check, required=required, ttl_s=ttl_s, startup=startup)


def names() -> list[str]:
    return sorted(_CHECKS)


def begin_drain() -> None:
    """From now on this process answers not-ready (it is shutting down)."""
    global _draining
    _draining = True


def draining() -> bool:
    return _draining


async def _run(entry: _Entry) -> CheckResult:
    try:
        out = entry.check()
        if inspect.isawaitable(out):
            out = await asyncio.wait_for(out, timeout=settings.readiness_check_timeout_s)
        return out
    except TimeoutError:
        return CheckResult(False, f"no answer within {settings.readiness_check_timeout_s:g} s")
    except Exception as e:  # noqa: BLE001 — a failing check is an unready answer, not a 500
        # `/v1/health/ready` answers without a token: the reason is the error's kind.
        return CheckResult(False, shown_unauthenticated(log, f"readiness check {entry.name}", e))


async def _cached(entry: _Entry) -> CheckResult:
    if entry.passed:
        return CheckResult(True)
    if entry.ttl_s <= 0:
        out = await _run(entry)
    else:
        if entry.lock is None:
            entry.lock = asyncio.Lock()
        async with entry.lock:  # concurrent probes share one evaluation
            if entry.last is None or time.monotonic() - entry.at >= entry.ttl_s:
                entry.last = await _run(entry)
                entry.at = time.monotonic()
            out = entry.last
    if entry.startup and out.ok and not entry.passed:
        entry.passed = True
        log.info("readiness: startup gate %s passed", entry.name)
    return out


@dataclass(frozen=True)
class Readiness:
    checks: dict[str, CheckResult]
    required: frozenset[str]
    startup: frozenset[str] = frozenset()

    @property
    def failing(self) -> list[str]:
        return [n for n, r in self.checks.items() if not r.ok and n in self.required]

    @property
    def ready(self) -> bool:
        return not self.failing

    def as_dict(self) -> dict[str, object]:
        checks: dict[str, dict[str, object]] = {}
        for name, r in self.checks.items():
            checks[name] = {"ok": r.ok}
            if r.reason:
                checks[name]["reason"] = r.reason
            if name not in self.required:
                checks[name]["required"] = False
            # How the check is evaluated, passed or not: once passed, it says nothing
            # about the store now.
            if name in self.startup:
                checks[name]["startup_gate"] = True
        return {"ready": self.ready, "failing": self.failing, "checks": checks}


async def evaluate() -> Readiness:
    """Every registered check, concurrently, plus `draining`."""
    entries = dict(_CHECKS)
    results = await asyncio.gather(*(_cached(e) for e in entries.values()))
    checks = {"draining": result(not _draining, "shutting down")}
    checks.update(zip(entries, results, strict=True))
    required = frozenset({"draining", *(n for n, e in entries.items() if e.required)})
    startup = frozenset(n for n, e in entries.items() if e.startup)
    return Readiness(checks=dict(sorted(checks.items())), required=required, startup=startup)


async def run_startup_gates() -> None:
    """Evaluate every startup gate not yet passed, concurrently. One that fails here is
    evaluated again on later probes."""
    await asyncio.gather(*(_cached(e) for e in _CHECKS.values() if e.startup))


def _reset_for_tests() -> None:
    global _draining
    _CHECKS.clear()
    _draining = False
