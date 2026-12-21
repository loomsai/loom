"""memory.changes: the keys of a namespace that changed between two record times.

One statement over the version history (`server.memory.store.past_time.changed_keys`)
names the keys whose newest counted version differs between the two times, with the
kind of each change (`server.memory.domain.past_time.change_kind`, as SQL); a second
reads who wrote the change for the keys of the page alone, and a third counts the keys
by kind. The first reads up to the key that ends the page, which a narrow pass finds,
so a page's time follows the page; the counts read the whole window, once a read, or
once a page under a retention window. No
entry carries a value, a hash or a label, so the op reads no head and probes no
refusal, and a delete stays listed after the deleted row itself is gone.

The answer applies the erasure fence read after its content: when the ledger names a
user, the statements run again without that user's keys and without any key that holds
a version a consolidation wrote, so no page and no count holds them, and the history
is taken to start where it would without those keys; when it names the namespace, the
answer is the one an empty namespace gives. A reading that named a version which was
gone before its details were read is dropped and the statements run again, so a page
is cut where the statement that names its keys cut it and lists every key that
statement named. A read whose fence or history changed on each reading is refused
with a 503.

A read is paged by a cursor that holds the last key listed, the counts of the first
page, how many keys the pages before listed and when the first page started, sealed
with the deployment's secret and bound to the request's scope, bounds and kinds. A
later page resolves the request as the first did: it takes the instant the first page
read when `until` was not sent, and the first page's counts unless an erasure has
since reached the namespace or a retention window is in force, when it counts again:
each page judges a key's deadline at its own now, so a key that has passed it since
the first page is in no later page and in no later count. Nothing is kept in a process.

The op writes nothing but the exposure-ledger row of the keys a page named.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from server.core.ch import caller_shaped, sequential_reads
from server.core.cursors import (
    decode_bound_cursor,
    encode_bound_cursor,
    not_issued,
    sent_instant,
)
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import BackendUnavailableError, KnownAsOfInFutureError, ValidationError
from server.core.past_time import (
    CLOCK_MARGIN_S,
    Gap,
    Instants,
    bound_time,
    build_coverage,
    kind_coverage,
    record_bound_ns,
    resolve_instants,
)
from server.core.read_envelope import Coverage
from server.core.secrets_at_rest import open_sealed, seal
from server.identity.app.request_scope import request_scope
from server.memory.api.models_temporal import (
    MemoryChange,
    MemoryChangesInput,
    MemoryChangesOutput,
)
from server.memory.app.past_time import (
    _PAGE_READINGS_MAX,
    Fence,
    HistoryStart,
    Window,
    _admit,
    _fence,
    _history_start,
    _window,
)
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.past_time import CHANGE_KINDS
from server.memory.store import past_time as store
from server.memory.store.past_time import ChangedKey, ChangedPage, ChangeQuery, KeyId

# How a read that passes a ceiling of one request asks for less.
_NARROW = "an agent, a user, a session or a shorter window"
# What the position in a cursor is sealed for.
_POSITION = "memory.changes position"


@dataclass(frozen=True, slots=True)
class _Position:
    """What a cursor carries from the pages before it."""

    # The last key listed.
    after: KeyId
    # The counts of the first page, by kind.
    counts: dict[str, int]
    # How many keys the pages before listed.
    listed: int
    # When the first page started: every page reads the erasure fence from then.
    started_s: int


def _axis(value: str | None) -> str | None:
    """One identity axis of the request: `*` names every value, as on the other
    memory reads, so a client that always sends its own agent can ask for all of them."""
    return None if value in (None, "*") else value


def _cursor_scope(input: MemoryChangesInput) -> list[str]:
    """What a cursor of this request is bound to: the op, the namespace, the three axes,
    the bounds as sent and the kinds. A cursor reads back only under them."""
    return [
        "memory.changes",
        input.org,
        input.namespace,
        json.dumps([input.agent, input.user_id, input.session_id]),
        sent_instant(input.since),
        sent_instant(input.until),
        ",".join(sorted(set(input.kinds))),
    ]


def _sealed(position: _Position) -> str:
    """The position as a cursor carries it: sealed, so a cursor names no key and holds
    only counts this deployment issued."""
    return seal(
        _POSITION,
        json.dumps([list(position.after), position.counts, position.listed, position.started_s]),
    )


def _opened(extra: str) -> _Position:
    """The position of a cursor. The cursor's MAC covers the sealed position, so one
    that does not open or parse was not issued here."""
    try:
        after, counts, listed, started_s = json.loads(open_sealed(_POSITION, extra) or "")
        agent, user_id, session_id, memory_key = after
        return _Position(
            (str(agent), str(user_id), str(session_id), str(memory_key)),
            {str(kind): int(n) for kind, n in counts.items()},
            int(listed),
            int(started_s),
        )
    except (ValueError, TypeError, AttributeError):
        raise not_issued() from None


def period_bounds(
    since: datetime, until: datetime | None, now: datetime, read_at: datetime | None = None
) -> tuple[int, Instants]:
    """The record bound of `since` and the instants of `until`, which is now when it is
    not sent. `read_at` is the instant the first page of a paged read used: a later
    page of a read that sent no `until` reads that instant, settled, and not its own
    now. A bound in the future is refused, and so is an `until` at or before `since`."""
    latest = record_bound_ns(now + timedelta(seconds=CLOCK_MARGIN_S))
    for field, at in (("since", since), ("until", until)):
        if at is not None and record_bound_ns(at) > latest:
            raise KnownAsOfInFutureError(
                f"{field} is a record time in the future; send an instant at or before now"
            )
    instants = resolve_instants(known_as_of=until, now=now)
    if instants is None:
        instants = Instants("record", record_bound_ns(read_at or now), record_defaulted=True)
    since_ns = record_bound_ns(since)
    if instants.record_ns <= since_ns:
        raise ValidationError(
            "until is at or before since; send a later until, or an earlier since"
        )
    return since_ns, instants


@dataclass(frozen=True, slots=True)
class _Read:
    """What the statements answered under the fence the ledger held after them."""

    # The page's keys, and whether the statement that names them found one more.
    page: ChangedPage
    counts: dict[str, int]
    # Where the history the fence leaves readable starts, against `since`; that of a
    # namespace that holds no history when an erasure may cover the whole namespace.
    history: HistoryStart


async def _read(
    input: MemoryChangesInput, query: ChangeQuery, position: _Position | None, started_s: int
) -> _Read:
    """The page's keys, the window's counts and where the history starts, under one
    erasure fence. The fence is read after the statements; when it holds a user the
    statements ran with, they run again without that user's keys, so the coverage too
    is that of a namespace that never held them. They also run again when a version
    the page named was gone before its details were read (`store.changed_keys`), so
    the page, its cut and the counts are of one history. The counts are the first
    page's unless a fence holds a user, when they are counted again without that
    user's keys, or a retention window is in force, when they are counted again at
    this page's now, without the keys whose deadline has passed since the first page."""
    scope = request_scope()
    fence = Fence()
    for _ in range(_PAGE_READINGS_MAX):
        fenced = replace(query, fenced_users=tuple(sorted(fence.users)))
        with sequential_reads(), caller_shaped(narrow=_NARROW):
            history = await _history_start(
                input.org,
                input.namespace,
                query.since_ns,
                held=False,
                fenced_users=fenced.fenced_users,
            )
            page = await store.changed_keys(
                fenced,
                scope=scope,
                kinds=sorted(set(input.kinds)),
                after=None if position is None else position.after,
                limit=input.limit,
            )
            if position is not None and not fence.users and query.retention_days is None:
                counts = position.counts
            else:
                counts = await store.change_counts(fenced, scope=scope)
        held = await _fence(input.org, input.namespace, started_s)
        if held.whole:
            return _Read(ChangedPage([], False), {}, HistoryStart())
        if page is not None and held == fence:
            return _Read(page, counts, history)
        fence = held
    raise BackendUnavailableError(
        f"the history or the erasure ledger changed during each of {_PAGE_READINGS_MAX} "
        "readings of the page; retry shortly",
        operation="memory_changes",
    )


def _coverage(
    instants: Instants,
    namespace: str,
    *,
    history: HistoryStart,
    window: Window | None,
    remaining: int,
) -> Coverage:
    """What the page covers. `remaining` is the number of keys of the asked kinds the
    read has not listed yet; above zero the page was cut."""
    gaps: list[Gap] = []
    if history.after_asked:
        gaps.append(Gap(kind="memory", reason="before_retained_history"))
    if window is not None and window.may_have_removed:
        gaps.append(Gap(kind="memory", reason="retention_window"))
    if not instants.settled:
        gaps.append(Gap(kind="memory", reason="pending"))
    if remaining:
        gaps.append(Gap(kind="memory", reason="cut", count=remaining))
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[kind_coverage("memory", retained_from=history.retained_from)],
        gaps=gaps,
        todays=["access"],
        retention_days=None if window is None else window.days,
    )


def _change(row: ChangedKey) -> MemoryChange:
    agent, user_id, session_id, memory_key = row.key
    recorded_after = bound_time(row.version_after)
    # A later write of a retired key carries the key's `invalid_at` forward, older than
    # the write's own stamp: the change is then dated by the write.
    retired_at = None if row.retired_at is None else as_aware_utc(row.retired_at)
    return MemoryChange(
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_key=memory_key,
        kind=row.kind,  # type: ignore[arg-type]
        version_before=row.version_before,
        recorded_before=None if row.version_before is None else bound_time(row.version_before),
        version_after=row.version_after,
        recorded_after=recorded_after,
        changed_at=recorded_after if retired_at is None else max(recorded_after, retired_at),
        actor=row.actor,
        source_class=row.source_class,
        source_trace=trace_body(row.source_trace),
        text_changed=row.text_changed,
        versions_in_window=row.versions_in_window,
    )


async def handle_memory_changes(input: MemoryChangesInput) -> MemoryChangesOutput:
    """One page of the keys that changed after `since` and by `until`, in key order,
    with the counts by kind for the whole window and what the answer covers.

    Under the Postgres authority the read first waits at the barrier a read by key
    waits at, or answers 503. The statements run under the ceilings of a caller-shaped
    read: a window that passes one is refused, never read in part. A store or a ledger
    that fails fails the request."""
    from server.memory.app.query import _record_read_exposure

    now, started_s = utc_now(), int(time.time())
    cursor_scope = _cursor_scope(input)
    position, read_at = None, None
    if input.cursor is not None:
        read_at, extra = decode_bound_cursor(input.cursor, cursor_scope)
        position = _opened(extra)
        started_s = position.started_s
    since_ns, instants = period_bounds(input.since, input.until, now, read_at)
    await _admit(input.org, input.namespace)
    scope = request_scope()
    with sequential_reads(), caller_shaped(narrow=_NARROW):
        _, _, registration = await store.bounds_and_heads(
            input.org, input.namespace, [], instants.record_ns, scope=scope
        )
        window = _window(registration, now)
    query = ChangeQuery(
        org=input.org,
        namespace=input.namespace,
        agent=_axis(input.agent),
        user_id=_axis(input.user_id),
        session_id=_axis(input.session_id),
        since_ns=since_ns,
        until_ns=instants.record_ns,
        retention_days=None if window is None else window.days,
        now_s=int(now.timestamp()),
    )
    read = await _read(input, query, position, started_s)
    rows, truncated = read.page.keys, read.page.more
    counts: dict[str, int] = {kind: int(read.counts.get(kind, 0)) for kind in CHANGE_KINDS}
    listed = (0 if position is None else position.listed) + len(rows)
    next_cursor, remaining = None, 0
    if truncated:
        asked = set(input.kinds) or set(CHANGE_KINDS)
        # At least the key that follows the page: counts taken again under an erasure
        # or a retention window may be below what the pages before listed.
        remaining = max(sum(counts[kind] for kind in asked) - listed, 1)
        next_cursor = encode_bound_cursor(
            cursor_scope,
            bound_time(instants.record_ns),
            _sealed(_Position(rows[-1].key, counts, listed, started_s)),
        )
    _record_read_exposure("memory.changes", input, list(dict.fromkeys(row.key[3] for row in rows)))
    return MemoryChangesOutput(
        since=as_aware_utc(input.since),
        until=bound_time(instants.record_ns),
        changes=[_change(row) for row in rows],
        counts=counts,
        truncated=truncated,
        next_cursor=next_cursor,
        coverage=_coverage(
            instants, input.namespace, history=read.history, window=window, remaining=remaining
        ),
    )
