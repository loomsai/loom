"""The walk the embedding worker's orphan scan and the entity extractor's backlog read take
over `loom.memory`, one org and one slice of its keys a step, under the worker's own cursor
(docs/architecture/memory-architecture.md, "Repair walks").
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import server.memory.store as memory_repo
from server.core import org_registry
from server.memory.domain.repair_walk import (
    Key,
    KeySlice,
    Position,
    cursor_text,
    parse_cursor,
)
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

_now = time.time  # the seam the tests replace


def _carried(resumed: str) -> str:
    """The cursor the next pass resumes from: the one this pass left, else the one it
    resumed from (the supervisor keeps that when a pass leaves none)."""
    ctx = pass_context.current()
    return ctx.cursor if ctx is not None and ctx.cursor else resumed


async def _admits(org: str, passed_over: frozenset[str]) -> bool:
    return org not in passed_over and (await org_registry.lookup(org)).admits


@dataclass(frozen=True)
class Step:
    """The slice one step reads, in the walk that began at `started`; `passed` counts the
    keys of the agent of the slice's `after` up to it."""

    key_slice: KeySlice
    started: int
    passed: int = 0


class Walk:
    """One worker's walk. Module state of that worker, like its other clocks."""

    def __init__(self, worker: str) -> None:
        self.worker = worker
        self._exact: Position | None = None  # the exact key this process reached
        self._left: str | None = None  # the cursor text the next pass resumes from

    async def _position(self, resumed: str) -> Position | None:
        text = _carried(resumed)
        if self._left is not None and text == self._left:
            return self._exact
        try:
            position = parse_cursor(text)
        except ValueError:
            log.warning(
                "%s: repair walk cursor %r not readable; a new walk starts",
                self.worker,
                text[:80],
            )
            return None
        if position is None or position.key is None or position.passed == 0:
            return position
        # A resumed walk finds its key again by its place in the agent. When the agent
        # has fewer keys now, it reads the agent from its first key.
        org, (namespace, agent, *_) = str(position.org), position.key
        key = await memory_repo.agent_key_at(org, namespace, agent, position.passed)
        if key is None:
            return Position(position.started, org, position.key)
        return Position(position.started, org, key, position.passed)

    def _hold(self, position: Position | None, resumed: str, *, store: bool) -> None:
        """Keep `position` as this process's own, and leave it as the cursor when `store`
        and its text fits the status row."""
        text = cursor_text(position)
        if store and len(text) <= pass_context.MAX_CURSOR:
            pass_context.set_cursor(text)
        self._left = _carried(resumed)
        self._exact = position

    async def next_slice(
        self,
        *,
        passed_over: frozenset[str] = frozenset(),
        org_filter: str | None = None,
        namespace_filter: str | None = None,
    ) -> Step | None:
        """The slice this step reads; None when the walk ended at this step or the next
        walk waits out `repair_walk_interval_seconds`. An org in `passed_over` is passed as
        one the registry does not admit."""
        resumed = pass_context.resume_cursor()
        position = await self._position(resumed)
        now = int(_now())
        if position is not None and position.org is None:
            # The walk ended: the next starts once the interval since its start has run.
            if now - position.started < settings.repair_walk_interval_seconds:
                metrics_gauges.set_repair_walk_started(self.worker, position.started)
                self._hold(position, resumed, store=False)
                return None
            position = None
        started = position.started if position is not None else now
        metrics_gauges.set_repair_walk_started(self.worker, started)
        self._hold(position, resumed, store=False)
        if position is not None and position.org is not None and position.key is not None:
            if await _admits(position.org, passed_over):
                return await self._slice(
                    position.org, position.key, position.passed, namespace_filter, started
                )
            # Suspended (or switched off) since the walk entered it: passed like the rest.
            position = Position(started, position.org)
            self._hold(position, resumed, store=True)
        last = position.org if position is not None and position.org is not None else ""
        while True:
            org = await memory_repo.next_memory_org(
                last, org_filter=org_filter, namespace_filter=namespace_filter
            )
            if org is None:
                self._hold(Position(started, None), resumed, store=True)
                return None
            if await _admits(org, passed_over):
                break
            last = org
            self._hold(Position(started, last), resumed, store=True)
        self._hold(Position(started, last), resumed, store=False)
        return await self._slice(org, None, 0, namespace_filter, started)

    async def _slice(
        self, org: str, after: Key | None, passed: int, namespace_filter: str | None, started: int
    ) -> Step:
        upto = await memory_repo.slice_end(
            org, after, rows=settings.repair_slice_rows, namespace_filter=namespace_filter
        )
        return Step(KeySlice(org, after, upto), started, passed)

    async def finish(self, step: Step, *, stopped_at: Key | None = None) -> None:
        """Move past the step's slice once its repair is done, or only past `stopped_at`
        when the repair read stopped there. Nothing moves when another process moved the
        walk since the step was taken: its cursor wins."""
        resumed = pass_context.resume_cursor()
        if _carried(resumed) != self._left:
            return
        org, after = step.key_slice.org, step.key_slice.after
        end = stopped_at or step.key_slice.upto
        if end is None:
            position = Position(step.started, org)  # the org's last slice
        else:
            passed = await memory_repo.agent_keys_through(org, after, end)
            if after is not None and after[:2] == end[:2]:
                passed += step.passed
            position = Position(step.started, org, end, passed)
        self._hold(position, resumed, store=True)
