"""A decision key's state as the system reads it, and what a reader or a writer may know of
each decision.

`key_states` is the one read of a key's state (live, how it left, its successor, its
digests, its version ordinal, a fingerprint of the versions read): the system's view,
never served as is. `reader_view` answers what the current caller may read of each
decision, `resolve_refs` how a write links each reference for its writer, and
`namespace_hints` where else a bare key holds a live decision the caller reads.
`changed_since` and `lapsed_since` read the decision keys of a namespace that changed or
lapsed since a cursor. The knowledge plane reaches the memory store's decision state only
through this module.

Liveness and departures follow the upstream rule (`server.memory.domain.upstream`): a
row is live while standing and neither ended nor expired, and under the Postgres
authority a head the history does not hold yet counts as live (`lagging`). Records and
their history are read from ClickHouse under both authorities.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Literal, NamedTuple, cast

from server.auth.authz import row_in_scope
from server.core.background import bounded_gather, gather_or_cancel
from server.core.datetimes import as_aware_utc, to_naive_utc, utc_now
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory.app import decisions as svc
from server.memory.app import upstream
from server.memory.domain.decision_digest import claims_digest, outcome_digest
from server.memory.domain.decision_schema import Stage, is_decision_key
from server.memory.domain.upstream import (
    NO_UNTIL,
    Change,
    ChangeCursor,
    DecisionChanges,
    DecisionLapses,
    Edge,
    LapseCursor,
    SameClaims,
    Version,
    alive,
    changes,
)
from server.memory.store import records, upstream_reads
from server.memory.store.past_time import KeyId
from server.memory.store.records import DecisionRecord, RecordHistory, ScopedRow
from server.operations.base import Role

Ref = tuple[str, str]  # (namespace, decision key)
Departure = Literal["superseded", "retired", "expired"]
KeyStage = Stage | Literal[""]  # '' with no current record

FINGERPRINT_HEX: Final = 16  # not a setting: hex of a key's version fingerprint
ELSEWHERE_MAX: Final = 3  # not a setting: the other namespaces a bare key's hint names
_HINT_CANDIDATES: Final = 10  # not a setting: the holders a hint checks per key
_HINT_KEYS_AT_ONCE: Final = 4  # not a setting: the keys a hint checks concurrently


@dataclass(frozen=True, slots=True)
class KeyState:
    """One decision key as the system reads it (no reader scope): never served as is."""

    key: str
    exists: bool  # the history holds a version of the key (False: erased or never written)
    live: bool  # a decision row is live at the key now (Postgres heads count)
    stage: KeyStage  # of the current record
    # The highest `revision` a record of the key stores, else the record ids written at it.
    ordinal: int
    claims: str  # 32 hex claims digest of the current record; '' with none
    outcome: str  # 32 hex outcome digest of the current record; '' with none
    success: bool | None  # the current record's `success`
    team_live: bool  # a live row has user_id '-'
    # The user_id of the newest live row, a lagging Postgres head included; with none live,
    # that of the key's newest row, live or not; '' when the key holds no row.
    last_user_id: str
    departure: Departure | None  # not live: how the last live row left; None otherwise
    # The departure time, else the current record's created_at, else the last record's;
    # naive UTC.
    changed_at: datetime | None
    successor_key: str  # superseded: the successor row's key in the same namespace; ''
    lagging: bool  # Postgres: a head ClickHouse's history does not hold yet
    fingerprint: str  # 16 hex over the versions this state was computed from

    @property
    def digest(self) -> str:
        """The 64-hex `target_sha256` of a rests_on edge."""
        return self.claims + self.outcome


@dataclass(frozen=True, slots=True)
class ReaderView:
    """What the current reader may know of one decision: nothing when not readable."""

    readable: bool
    scenario: str = ""
    outcome: str = ""
    realized_outcome: str = ""
    success: bool | None = None
    stage: KeyStage = ""
    # The actor (`memory.actor`) of the newest version among the key's decision rows in
    # the reader's scope: who last wrote the decision the reader sees. '' unless readable.
    writer: str = ""


@dataclass(frozen=True, slots=True)
class Resolution:
    """One reference as a write resolves it for its writer."""

    code: Literal["linkable", "unknown", "not_live", "own_namespace_only"]
    state: KeyState | None = None  # linkable and not_live: the key's state
    successor: str = ""  # not_live, superseded: `<ns>/decision:<hex>` the writer reads; ''
    # unknown bare key: other namespaces the writer reads that hold a live decision at it
    elsewhere: tuple[str, ...] = ()


_UNREADABLE: Final = ReaderView(False)
_UNKNOWN: Final = Resolution("unknown")


class _KeyRead(NamedTuple):
    """One key of a read: its state, and the identities holding a row at it (live or
    not) and a live row, a lagging Postgres head counted as both."""

    state: KeyState
    held: frozenset[KeyId]
    live: frozenset[KeyId]


async def key_states(
    org: str,
    namespace: str,
    keys: Iterable[str],
    *,
    scope: ReadFilters = WHOLE_NAMESPACE,
    now: datetime | None = None,
) -> dict[str, KeyState]:
    """Each decision key of `keys` (others are dropped) as the system reads it. Four
    reads in two rounds: the version ladder with the Postgres heads (`upstream.read_keys`),
    the record history and the active records together; then the successors' keys.

    `now` may be naive or aware UTC. Every time a `KeyState` carries is naive UTC, as
    ClickHouse answers, so a caller compares it with `naive_utc_now()`."""
    found = await _read(org, namespace, keys, scope=scope, now=now)
    return {k: r.state for k, r in found.items()}


async def _read(
    org: str, namespace: str, keys: Iterable[str], *, scope: ReadFilters, now: datetime | None
) -> dict[str, _KeyRead]:
    wanted = sorted({k for k in keys if is_decision_key(k)})
    if not wanted:
        return {}
    at = as_aware_utc(now) if now is not None else utc_now()
    read, history, active = cast(
        tuple[upstream.KeysRead, dict[str, RecordHistory], list[DecisionRecord]],
        await gather_or_cancel(
            upstream.read_keys(org, namespace, wanted, scope=scope),
            records.decision_record_history(org, namespace, wanted),
            records.active_decision_records(org, namespace, wanted),
        ),
    )
    # Grouped once: a scan of the whole read per key would cost the square of the keys.
    lagging: dict[str, set[KeyId]] = {}
    for i in upstream.lagging_ids(read.versions, read.heads):
        lagging.setdefault(i[3], set()).add(i)
    heads: dict[str, list[tuple[KeyId, int]]] = {}
    for i, (_memory_id, version) in read.heads.items():
        heads.setdefault(i[3], []).append((i, version))
    current = _current(active)
    rows = {k: upstream.key_rows(read, k) for k in wanted}
    live = {k: _live_ids(rows[k], lagging.get(k, set()), at) for k in wanted}
    left = {k: _departure(k, rows[k], at) if not live[k] else None for k in wanted}
    # A superseded key's successor row, by id: its key is read in the same namespace.
    via = {k: c.successor_id for k, c in left.items() if c and c.kind == "superseded"}
    ids = sorted({i for i in via.values() if i})
    succ = await upstream_reads.keys_of_ids(org, namespace, ids, scope=scope) if ids else {}
    out: dict[str, _KeyRead] = {}
    for k in wanted:
        state = _state(
            k,
            rows[k],
            live[k],
            history.get(k),
            current.get(k),
            left[k],
            successor=succ.get(via.get(k, ""), ""),
            lagging=[(v, i[1]) for i, v in heads.get(k, []) if i in lagging.get(k, ())],
            fingerprint=_fingerprint(read.versions.get(k, []), heads.get(k, []), history.get(k)),
            now=at,
        )
        held = {vs[-1].identity for vs in rows[k].values()} | lagging.get(k, set())
        out[k] = _KeyRead(state, frozenset(held), frozenset(live[k]))
    return out


def _current(active: Sequence[DecisionRecord]) -> dict[str, DecisionRecord]:
    """Each key's newest active record, by (created_at, record_id)."""
    out: dict[str, DecisionRecord] = {}
    for rec in sorted(active, key=lambda r: (r.created_at, r.record_id)):
        out[rec.memory_key] = rec
    return out


def _live_ids(rows: Mapping[str, list[Version]], lagging: set[KeyId], now: datetime) -> set[KeyId]:
    """The identities live at a key: a row whose newest state is alive, or a Postgres head
    the history does not hold yet (`upstream.live_identities`, over one key's rows)."""
    return {vs[-1].identity for vs in rows.values() if alive(vs[-1], now)} | lagging


def _departure(key: str, rows: Mapping[str, list[Version]], now: datetime) -> Change | None:
    """How the key's last live row left, None when none ever was: the upstream rule's
    changes (`changes`) from the last instant a row was live."""
    t = max((v.at for vs in rows.values() for v in vs if alive(v, v.at)), default=None)
    if t is None:
        return None
    edge = Edge(from_key="", to_key=key, relation="rests_on", written_at=t)
    found = changes(edge, t, rows, SameClaims(), now) or []
    return max((c for c in found if c.kind != "revised"), key=lambda c: c.changed_at, default=None)


def _state(
    key: str,
    rows: Mapping[str, list[Version]],
    live: set[KeyId],
    history: RecordHistory | None,
    current: DecisionRecord | None,
    left: Change | None,
    *,
    successor: str,
    lagging: Sequence[tuple[int, str]],
    fingerprint: str,
    now: datetime,
) -> KeyState:
    """`lagging` holds the (version, user_id) of each Postgres head of the key the history
    does not hold yet."""
    newest = [vs[-1] for vs in rows.values()]
    live_users = [(v.version, v.user_id) for v in newest if alive(v, now)] + [*lagging]
    latest = max(((v.version, v.user_id) for v in newest), default=(0, ""))
    raw = current.record_json if current else (history.newest_json if history else "")
    rec = svc.parse_record_json(raw) if raw else None
    success = rec.get("success") if rec is not None else None
    if left is not None:
        changed_at: datetime | None = left.changed_at
    else:
        changed_at = current.created_at if current else (history.newest_at if history else None)
    return KeyState(
        key=key,
        exists=bool(rows) or bool(live) or history is not None,
        live=bool(live),
        stage=svc.stage_of(current.proposed, rec or {}) if current else "",
        ordinal=history.ordinal if history else 0,
        claims=claims_digest(rec) if rec is not None else "",
        outcome=outcome_digest(rec) if rec is not None else "",
        success=success if isinstance(success, bool) else None,
        team_live=any(i[1] == "-" for i in live),
        last_user_id=max(live_users, default=latest)[1],
        departure=cast(Departure, left.kind) if left is not None else None,
        changed_at=to_naive_utc(changed_at),
        successor_key=successor if is_decision_key(successor) else "",
        lagging=bool(lagging),
        fingerprint=fingerprint,
    )


def _fingerprint(
    versions: Sequence[Version], heads: Sequence[tuple[KeyId, int]], history: RecordHistory | None
) -> str:
    """16 hex over what a key's state was computed from: every ladder version of the key
    (row id and version), its Postgres heads' versions, the record ordinal and the newest
    record version. A version that reaches ClickHouse after a newer one of the key (its
    stamp drawn before an embedder call, a scan or a Postgres publication) changes it,
    though the newest version does not move."""
    seen = (
        sorted((v.memory_id, v.version) for v in versions),
        sorted((i[:3], version) for i, version in heads),
        (history.ordinal, history.newest_version) if history else (0, 0),
    )
    return hashlib.sha256(repr(seen).encode()).hexdigest()[:FINGERPRINT_HEX]


async def reader_view(
    org: str, refs: Iterable[Ref], *, scope: ReadFilters | None = None
) -> dict[Ref, ReaderView]:
    """What the current caller may know of each decision: readable when it holds VIEWER on
    the namespace (`row_in_scope`, an unverifiable grant counting as none and noted) and a
    decision row at the key, live or not, lies in its read scope (`scope`, else the
    request's; a scope that does not resolve reads nothing). The text served is the key's
    active record, else its last record, and only when the identity that wrote it is in
    the read scope too: a key's one active record may be another identity's than the row
    the reader holds, and no older text is served in its place. One read round per
    namespace, the namespaces concurrently."""
    wanted = list(dict.fromkeys(refs))
    reader = _caller_scope(scope)
    if reader is None:
        return dict.fromkeys(wanted, _UNREADABLE)
    found: dict[Ref, ReaderView] = {}
    for part in await gather_or_cancel(
        *(_namespace_view(org, ns, keys, reader) for ns, keys in _by_namespace(wanted).items())
    ):
        found.update(part)
    return {r: found.get(r, _UNREADABLE) for r in wanted}


async def _namespace_view(
    org: str, namespace: str, keys: list[str], scope: ReadFilters
) -> dict[Ref, ReaderView]:
    if not await row_in_scope(org, namespace, Role.VIEWER):
        return {}
    rows, active, history = cast(
        tuple[dict[str, list[ScopedRow]], list[DecisionRecord], dict[str, RecordHistory]],
        await gather_or_cancel(
            records.decision_rows_in_scope(org, namespace, keys, scope=scope),
            records.active_decision_records(org, namespace, keys),
            records.decision_record_history(org, namespace, keys),
        ),
    )
    current = _current(active)
    return {
        (namespace, k): _view(rows[k], current.get(k), history.get(k), scope)
        for k in keys
        if k in rows
    }


def _view(
    rows: Sequence[ScopedRow],
    current: DecisionRecord | None,
    history: RecordHistory | None,
    scope: ReadFilters,
) -> ReaderView:
    """A key with a row in the reader's scope, as that reader sees it."""
    writer = max(rows, key=lambda r: r.version).actor
    if current is not None:
        raw, (_agent, user_id, session_id) = current.record_json, current.identity
    elif history is not None:
        raw, user_id, session_id = (
            history.newest_json,
            history.newest_user_id,
            history.newest_session_id,
        )
    else:  # a decision row no record was written for: nothing more to read
        return ReaderView(True, writer=writer)
    if not row_in_read_scope(scope, user_id, session_id):
        return _UNREADABLE
    rec = svc.parse_record_json(raw)
    success = rec.get("success")
    return ReaderView(
        True,
        scenario=str(rec.get("scenario") or ""),
        outcome=str(rec.get("outcome") or ""),
        realized_outcome=str(rec.get("realized_outcome") or ""),
        success=success if isinstance(success, bool) else None,
        stage=svc.stage_of(current.proposed, rec) if current is not None else "",
        writer=writer,
    )


async def resolve_refs(
    org: str,
    refs: Iterable[Ref],
    *,
    home_ns: str,
    may_read_ns: Callable[[str], Awaitable[bool]] | None,
    bare: Collection[Ref] = (),
    scope: ReadFilters | None = None,
) -> dict[Ref, Resolution]:
    """How a write links each reference, for its writer.

    `may_read_ns` None is a write no request makes (the repository mirror, a source sync,
    the reconcile pass): a reference outside `home_ns` is `own_namespace_only`, one inside
    is judged with the whole namespace in scope. Otherwise `may_read_ns(ns)` False (no
    grant, or one that could not be verified) makes every reference there `unknown`, and
    the writer's read scope (`scope`, else the request's; one that does not resolve makes
    every reference `unknown`) decides the rest, over the rows the key's state was read
    from:

    - a live decision row in scope at the key: `linkable`, with the key's `KeyState`;
    - a decision row in scope and none live: `not_live`, naming the successor when the
      writer has a row of it in scope;
    - else `unknown`; for a ref in `bare` (written without a namespace), `elsewhere`
      names up to `ELSEWHERE_MAX` other namespaces the writer reads that hold a live
      decision at the key in scope (`namespace_hints`)."""
    wanted = list(dict.fromkeys(refs))
    writer = WHOLE_NAMESPACE if may_read_ns is None else _caller_scope(scope)
    if writer is None:
        return dict.fromkeys(wanted, _UNKNOWN)

    async def judged(ns: str, keys: list[str]) -> dict[Ref, Resolution]:
        if may_read_ns is None and ns != home_ns:
            return dict.fromkeys(((ns, k) for k in keys), Resolution("own_namespace_only"))
        if may_read_ns is not None and not await may_read_ns(ns):
            return {}
        return await _resolve_in(org, ns, keys, writer)

    found: dict[Ref, Resolution] = {}
    for part in await gather_or_cancel(
        *(judged(ns, ks) for ns, ks in _by_namespace(wanted).items())
    ):
        found.update(part)
    out = {r: found.get(r, _UNKNOWN) for r in wanted}
    hinted = [r for r in wanted if r in bare and out[r].code == "unknown"]
    if hinted and may_read_ns is not None:
        hints = await namespace_hints(
            org, [k for _, k in hinted], home_ns=home_ns, may_read_ns=may_read_ns, scope=writer
        )
        out.update({r: replace(out[r], elsewhere=hints.get(r[1], ())) for r in hinted})
    return out


async def _resolve_in(
    org: str, namespace: str, keys: list[str], scope: ReadFilters
) -> dict[Ref, Resolution]:
    """`resolve_refs` inside one readable namespace: the writer's rows are those of the
    key-state read that lie in `scope`, so liveness is the upstream rule's in both
    authorities."""
    found = await _read(org, namespace, keys, scope=WHOLE_NAMESPACE, now=None)

    def in_scope(ids: Iterable[KeyId]) -> bool:
        return any(row_in_read_scope(scope, i[1], i[2]) for i in ids)

    out: dict[Ref, Resolution] = {}
    for k, r in found.items():
        if in_scope(r.live):
            out[(namespace, k)] = Resolution("linkable", r.state)
        elif in_scope(r.held):
            out[(namespace, k)] = Resolution("not_live", r.state)
    named = {
        res.state.successor_key
        for res in out.values()
        if res.code == "not_live" and res.state and res.state.successor_key
    }
    if named and scope.narrowed:
        seen = await records.decision_rows_in_scope(org, namespace, sorted(named), scope=scope)
        named &= seen.keys()
    for ref, res in out.items():
        if res.state and res.state.successor_key in named:
            out[ref] = replace(res, successor=f"{namespace}/{res.state.successor_key}")
    return out


async def namespace_hints(
    org: str,
    keys: Iterable[str],
    *,
    home_ns: str,
    may_read_ns: Callable[[str], Awaitable[bool]],
    scope: ReadFilters | None = None,
) -> dict[str, tuple[str, ...]]:
    """For each bare decision key, up to `ELSEWHERE_MAX` namespaces other than `home_ns`
    that the caller reads (`may_read_ns`) and that hold a live decision at the key in the
    caller's read scope (`scope`, else the request's; one that does not resolve hints
    nothing), in name order; () for a key with none. The write answer asks it for its
    writer, a document read for its reader, so a hint never names a namespace the person
    shown it cannot read."""
    wanted = sorted({k for k in keys if is_decision_key(k)})
    reader = _caller_scope(scope)
    if reader is None or not wanted:
        return dict.fromkeys(wanted, ())

    async def hint(key: str) -> tuple[str, ...]:
        # One more than the candidates checked: `home_ns` may be among them.
        held = await records.namespaces_holding(org, key, limit=_HINT_CANDIDATES + 1)
        holders = [ns for ns in held if ns != home_ns]
        found: list[str] = []
        for ns in holders[:_HINT_CANDIDATES]:
            if not await may_read_ns(ns):
                continue
            rows = await records.decision_rows_in_scope(org, ns, [key], scope=reader)
            if any(r.live for r in rows.get(key, ())):
                found.append(ns)
                if len(found) == ELSEWHERE_MAX:
                    break
        return tuple(found)

    hints = await bounded_gather(_HINT_KEYS_AT_ONCE, (hint(k) for k in wanted))
    return dict(zip(wanted, hints, strict=True))


async def changed_since(
    org: str, namespace: str, cursor: ChangeCursor, *, limit: int, until: int = NO_UNTIL
) -> DecisionChanges:
    """The decision keys of `namespace` whose rows or records took a version after
    `cursor` and below `until`, oldest first, at most `limit`, and where the next read
    starts when cut (`upstream_reads.decision_changes_since`). System scope: a caller
    serves no text from it."""
    return await upstream_reads.decision_changes_since(
        org, namespace, cursor, limit=limit, until=until
    )


async def lapsed_since(
    org: str, namespace: str, cursor: LapseCursor, *, until: datetime, limit: int
) -> DecisionLapses:
    """The decision keys of `namespace` whose live rows lapsed after `cursor` and before
    `until`, and the next lapse ahead (`upstream_reads.decision_lapses_since`): a lapse
    writes no version, so no delta read sees it."""
    return await upstream_reads.decision_lapses_since(
        org, namespace, cursor, until=until, limit=limit
    )


def _caller_scope(scope: ReadFilters | None) -> ReadFilters | None:
    """`scope`, else the current request's read scope; None when that does not resolve."""
    if scope is not None:
        return scope
    try:
        return request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return None


def _by_namespace(refs: Iterable[Ref]) -> dict[str, list[str]]:
    """The decision keys of `refs` by namespace; a reference to any other key reads as
    nothing."""
    out: dict[str, list[str]] = {}
    for ns, key in refs:
        if is_decision_key(key):
            out.setdefault(ns, []).append(key)
    return out
