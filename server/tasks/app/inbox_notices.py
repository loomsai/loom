"""Notices written as an event into a namespace-owned task inbox: a budget warning, a live
source its checklist refused.

One event per notice and UTC day: its id is a uuid5 of its kind, its namespace, its inbox
and what makes it one (`InboxNotice.key`), so every process that sends it writes the same
row. A notice goes only to an inbox its namespace owns, and only once every live replica
runs the build that erases task events. Its write holds the org's inbox writer fence,
which the task erasure steps wait on, and is refused, or removed again, while an erasure
reaching the namespace is unfinished; under Postgres one claim row per event admits one
sender, given back when the send fails or an erasure withdraws it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from server.auth import machines
from server.core import governance_journal, lease_writes, pg
from server.core.background import TaskSet
from server.core.ch import get_client
from server.core.ttl_cache import TtlCache
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover
from server.observability.budget_notifications import writer_lease_name
from server.tasks.app import wakeups
from server.tasks.store import inbox_notices as store
from server.tasks.store import repo

log = logging.getLogger(__name__)
# The migration that lets every live build erase task events: no notice is written before.
_FLEET_MIGRATION = 107
_pending: dict[str, str] = {}
_serial: dict[str, asyncio.Lock] = {}
_tasks = TaskSet()
# The event ids whose notice is stored (written here, or found stored) or, under
# Postgres, claimed by another process, so a check that finds it owed again starts no
# delivery. A claimer whose send fails gives the claim back, and a process that has not
# settled the id sends it. The id names its UTC day.
# not a setting: a memory bound
_settled: TtlCache[str, bool] = TtlCache(86_400.0, name="inbox_notice.done", maxsize=100_000)


@dataclass(frozen=True)
class InboxNotice:
    org: str
    namespace: str
    inbox: str
    # The event type the row carries: "budget.warning", "live.source.refused".
    event: str
    # What makes one notice of its event; the UTC day is added.
    key: tuple[Any, ...]
    observed_at: float
    # The row's `patch`, as JSON.
    payload: Mapping[str, Any]
    # The row's fixed note.
    note: str
    # The process that writes it, as the row's actor.
    actor: str
    # The user the notice concerns; "" for the namespace.
    user_id: str = ""
    # Fence every user erasure of the namespace, not only those covering it: a figure
    # summed over the namespace's users.
    user_scoped: bool = False


def _day(notice: InboxNotice) -> date:
    """The observation's UTC day; an event id and its claim name one day."""
    return datetime.fromtimestamp(notice.observed_at, UTC).date()


def event_id(notice: InboxNotice) -> str:
    key = json.dumps(
        [notice.org, notice.namespace, notice.inbox, *notice.key, _day(notice).isoformat()]
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"loom:{notice.event}:{key}"))


def schedule(notice: InboxNotice) -> None:
    """Deliver `notice` in the background, one at a time per org; a notice settled or
    already on its way here starts nothing."""
    key = event_id(notice)
    # This only bounds local work; the durable event and distributed claim deduplicate.
    if key in _settled or key in _pending or len(_pending) >= 32:
        return
    _pending[key] = notice.org
    serial = _serial.setdefault(notice.org, asyncio.Lock())

    def cleanup() -> None:
        _pending.pop(key, None)
        if notice.org not in _pending.values():
            _serial.pop(notice.org, None)

    async def run() -> None:
        try:
            from server.core.ch import set_query_tag

            set_query_tag(notice.event)
            async with serial:
                await deliver(notice)
        except Exception as e:  # noqa: BLE001 — a notice must not fail the check that raised it
            log.warning("%s delivery failed: %s", notice.event, e)

    coroutine = run()
    try:
        task = _tasks.spawn(coroutine, name=notice.event)
        # A task cancelled before its first turn never enters the coroutine's finally.
        task.add_done_callback(lambda _: cleanup())
    except RuntimeError:
        coroutine.close()
        cleanup()
        raise


async def invalidated(notice: InboxNotice) -> bool:
    """Whether an erasure that may cover the notice is unfinished, or its ledger cannot be
    read."""
    try:
        rows = await ledger_reads.unfinished_reaching(
            notice.org,
            notice.namespace,
            None,
            int(notice.observed_at),
            ledger_reads.LEDGER_CLOCK_MARGIN_S,
            skip_abandoned=False,
        )
    except Exception as e:  # noqa: BLE001 — an unreadable erasure ledger forbids delivery
        log.warning("%s erasure check failed: %s", notice.event, e)
        return True
    return any(
        (notice.user_scoped and row["scope_type"] == "user_id")
        or may_cover(str(row["scope_type"]), str(row["scope_value"]), notice.namespace)
        for row in rows
    )


async def inbox_owned_by(org: str, namespace: str, inbox: str) -> bool:
    row = await repo.fetch_inbox_row(org, inbox)
    return bool(row and row["owner_namespace"] == namespace)


async def deliver(notice: InboxNotice) -> bool:
    """Write `notice`'s event once; whether this call wrote it."""
    key = event_id(notice)
    if not await machines.fleet_at(get_client(), _FLEET_MIGRATION):
        return False
    async with AsyncExitStack() as stack:
        try:
            mark_uncertain = await stack.enter_async_context(
                lease_writes.fenced(writer_lease_name(notice.org))
            )
        except lease_writes.FenceUnavailableError:
            return False
        return await _deliver_claimed(notice, key, mark_uncertain)


async def _deliver_claimed(
    notice: InboxNotice, key: str, mark_uncertain: Callable[[bool], None]
) -> bool:
    if not await inbox_owned_by(notice.org, notice.namespace, notice.inbox):
        return False
    if await invalidated(notice):
        return False
    # Under Postgres one claim row per notice: of the processes that reach this send,
    # only the one whose claim lands goes on.
    if pg.enabled() and not await store.claim(notice.org, key, _day(notice)):
        _settled.put(key, True)
        return False
    try:
        if await store.event_seqs(notice.org, notice.inbox, key, notice.event):
            # Already stored, by an earlier send or one whose reply was lost: a claim, if
            # any, stays.
            _settled.put(key, True)
            return False
        row = _event_row(notice, key, await repo.server_version())
        try:
            mark_uncertain(True)
            emitted = await store.insert_event(row)
            mark_uncertain(False)
        finally:
            stale = await invalidated(notice)
            if stale:
                with governance_journal.not_journalled("erasure.fence"):
                    await store.remove_event(row)
    except BaseException:
        await _give_back(notice, key)
        raise
    if stale:
        await _give_back(notice, key)
        return False
    if emitted:
        _settled.put(key, True)
        wakeups.notify(wakeups.inbox_key(notice.org, notice.inbox))
    return emitted


async def _give_back(notice: InboxNotice, key: str) -> None:
    """The send failed or an erasure withdrew it: under Postgres, delete the claim so a
    later check sends the notice."""
    if pg.enabled():
        await store.release(notice.org, key, _day(notice))


def _event_row(notice: InboxNotice, key: str, seq: int) -> dict[str, Any]:
    return {
        "org": notice.org,
        "namespace": notice.namespace,
        "inbox": notice.inbox,
        "task_id": key,
        "seq": seq,
        "event": notice.event,
        "from_status": "",
        "to_status": "",
        "actor": notice.actor,
        "agent": "-",
        "user_id": notice.user_id or "-",
        "session_id": "-",
        "source_class": "derived",
        "from_subject": "",
        "fence": 0,
        "version": seq,
        "reason": "",
        "patch": json.dumps(dict(notice.payload), sort_keys=True),
        "note": notice.note,
        "ts": datetime.fromtimestamp(seq / 1_000_000, UTC).replace(tzinfo=None),
    }
