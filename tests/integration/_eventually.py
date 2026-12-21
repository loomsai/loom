"""Eventual-consistency helper for the integration suite.

Under the Postgres authority a write commits there and the publication lanes send its
rows and search documents to ClickHouse after it, and memory.set answers at its commit
(`set_commit._answers_at_commit`): a test that reads ClickHouse straight after a write
races the lanes. A worker's pass, a cache refill and a runtime override's refresh are
timed the same way. The helper polls instead of sleeping for a guessed time.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any


def _overrides_bound_s() -> float:
    """An admin override binds the worker that took it at once and every other
    process within one refresh of loom.runtime_overrides."""
    refresh = float(os.environ.get("LOOM_RUNTIME_OVERRIDES_REFRESH_SECONDS", "10"))
    return max(1.0, refresh) + 1.0


async def overrides_adopted() -> None:
    """Wait out the bound on an admin override (`_overrides_bound_s`)."""
    await asyncio.sleep(_overrides_bound_s())


def overrides_adopted_sync() -> None:
    """`overrides_adopted`, for a sync test or fixture."""
    time.sleep(_overrides_bound_s())


def policy_change_adopted(changed_at: float) -> None:
    """An extraction policy (or model-call switch) change binds the server
    process that took it at once and every other one within one refresh of
    LOOM_MODEL_CALLS_POLICY_REFRESH_SECONDS; wait until that bound has passed
    since `changed_at` (a `time.monotonic()` taken right after the change)."""
    refresh = float(os.environ.get("LOOM_MODEL_CALLS_POLICY_REFRESH_SECONDS", "10"))
    time.sleep(max(0.0, changed_at + refresh + 1.0 - time.monotonic()))


def budget_read_bound_s() -> float:
    """A namespace's caps and spend, as a process last read them, answer its budget
    checks for LOOM_BUDGET_SPEND_CACHE_SECONDS; a cap change drops the entry only in the
    process that took it, and spend written by another process waits for the next read.
    The bound adds the time of a read."""
    return float(os.environ.get("LOOM_BUDGET_SPEND_CACHE_SECONDS", "60")) + 5.0


def registry_change_adopted(changed_at: float) -> None:
    """A row written to loom.code_repos reaches every server process at its next read of
    the registry, one LOOM_CODE_REPOS_REFRESH_SECONDS apart; wait until that bound has
    passed since `changed_at` (a `time.monotonic()` taken right after the write)."""
    refresh = float(os.environ.get("LOOM_CODE_REPOS_REFRESH_SECONDS", "30"))
    time.sleep(max(0.0, changed_at + max(1.0, refresh) + 2.0 - time.monotonic()))


# The ops that change who may read what: a grant, a SCIM group or the collection tree.
ACL_OPS = frozenset(
    {
        "collection.create",
        "collection.move",
        "collection.delete",
        "grants.create",
        "grants.revoke",
        "grants.approve",
    }
)


def _acl_bound_s() -> float:
    """A grant, group or collection-tree change binds the server process that
    made it at once and every other one at its next watermark poll."""
    return float(os.environ.get("LOOM_ACL_WATERMARK_POLL_SECONDS", "1")) + 0.5


def acl_change_adopted() -> None:
    """Wait out the bound on a grant, group or tree change (`_acl_bound_s`)."""
    time.sleep(_acl_bound_s())


async def acl_change_adopted_async() -> None:
    """`acl_change_adopted`, for an async test."""
    await asyncio.sleep(_acl_bound_s())


# `max_wait` rather than `timeout` so ruff's ASYNC109 doesn't fire —
# the rule asks async functions to not accept a `timeout` parameter
# because callers should use `asyncio.timeout(...)` outside. That
# doesn't fit here: the timeout governs an internal polling loop's
# deadline, not a hard cancellation budget, so we just use a
# different name.
async def eventually[T](
    predicate: Callable[[], Awaitable[T]],
    *,
    max_wait: float = 15.0,
    interval: float = 0.1,
    description: str = "predicate to hold",
) -> T:
    """Poll an async `predicate` until it returns truthy or `max_wait`.

    Returns the last (truthy) value observed. Raises AssertionError
    on timeout with the last observed value attached for debugging.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    last_value: Any = None
    while loop.time() < deadline:
        last_value = await predicate()
        if last_value:
            return last_value
        await asyncio.sleep(interval)
    raise AssertionError(
        f"eventually({description!r}) timed out after {max_wait}s; "
        f"last observed value = {last_value!r}"
    )


def wait_until[T](
    predicate: Callable[[], T],
    *,
    max_wait: float = 15.0,
    interval: float = 0.1,
    description: str = "predicate to hold",
) -> T:
    """The synchronous `eventually`, for sync tests and fixtures.

    A predicate that raises counts as not yet true; the last exception is
    reported on timeout.
    """
    deadline = time.monotonic() + max_wait
    last_value: Any = None
    while True:
        try:
            last_value = predicate()
        except Exception as e:  # noqa: BLE001 — a not-yet-ready resource may raise anything
            last_value = e
        else:
            if last_value:
                return last_value
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"wait_until({description!r}) timed out after {max_wait}s; "
                f"last observed value = {last_value!r}"
            )
        time.sleep(interval)


async def within_cache_life(check: Callable[[], bool]) -> bool:
    """Whether `check` comes to hold while a process of the server may still answer from
    a source's stamp it read before the stored one moved: the life of its stamp cache
    (`copy_freshness.STAMP_CACHE_SECONDS`) and the time of a few calls. The stamp moves
    when a test back-dates it and when a worker's commit verifies the source; each
    request may reach another process, and only the one that took the commit drops its
    stamp at once. No wait when no process holds a stamp of the namespace."""
    from server.knowledge.app.copy_freshness import STAMP_CACHE_SECONDS

    deadline = time.monotonic() + STAMP_CACHE_SECONDS + 30
    while not check():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(1)
    return True


async def stamps_adopted() -> None:
    """Wait out the life of a source's stamp in each process's cache
    (`copy_freshness.STAMP_CACHE_SECONDS`) from a test's move of the stamp: past it, no
    process answers from a stamp it read before the move, whichever one a request reaches."""
    from server.knowledge.app.copy_freshness import STAMP_CACHE_SECONDS

    await asyncio.sleep(STAMP_CACHE_SECONDS + 1)


# The note in `degraded` of a search that answered without its term leg: the leg was
# past its wait, or past its work bound, which the server notes alike.
TERM_LEG_NOT_JOINED = "memory.search: term_definitions_withheld (TimeoutError)"


async def term_leg_joined[T](read: Callable[[], Awaitable[T]], *, max_wait: float = 15.0) -> T:
    """The first answer of `read` whose search waited for its term leg.

    A search waits `memory_term_leg_wait_ms` for the leg and answers without the
    definitions past it. How long the leg's reads take is the machine's, so a case
    that asserts what the leg served reads an answer that joined it.
    """

    async def joined() -> tuple[T] | None:
        answer = await read()
        notes = getattr(answer, "degraded", None)
        if notes is None and isinstance(answer, dict):
            notes = answer.get("degraded")  # an answer nothing degraded carries no key
        # Wrapped: an SDK search result with no hit is an empty list.
        return None if TERM_LEG_NOT_JOINED in (notes or ()) else (answer,)

    (answer,) = await eventually(
        joined,
        max_wait=max_wait,
        description=(
            f"an answer without the note {TERM_LEG_NOT_JOINED!r}: no search waited for its"
            " term leg. On a machine that cannot finish the leg in its wait, start the"
            " server under test with LOOM_MEMORY_TERM_LEG_WAIT_MS raised"
        ),
    )
    return answer
