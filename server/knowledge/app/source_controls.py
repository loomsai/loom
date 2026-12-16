"""knowledge.source.set_retention — one source's retention, previewed, confirmed and
pending for an hour (docs/architecture/source-governance.md).

A change that deletes nothing (lengthen, clear, a scope that reaches less) is in force at
once. One that deletes stored documents needs a dry run's `preview_sha256` and the
source's name in `confirm`; it is then a pending change for `PENDING_DELAY`, which
`cancel_pending` stops and the governance worker applies. Every plan, count and hash is
read outside the namespace's sources lease; under it the op re-reads the state, compares
its fingerprint with the one the plan was read on, and writes (`preview_stale` when the
state moved).

The state access here (`controls_of`, `controls_for_turn`, `write_controls`) is what the
sync gate and governance read; an unreadable row is `ControlsUnreadable`, never the
defaults.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, NamedTuple, TypeVar

from server.auth import authz, machines
from server.core import ch
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    HoldsUnreadableError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.app import registration
from server.knowledge.api.models_sources import (
    EffectiveRetention,
    KnowledgeSourceSetRetentionInput,
    KnowledgeSourceSetRetentionOutput,
    PendingChange,
    RetentionByType,
    RetentionValues,
    WouldDelete,
)
from server.knowledge.app import document_removals, legal_holds
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, unreadable_message
from server.knowledge.domain.source_controls import (
    ACTING_STATES,
    CHANGE_CAUSES,
    CHANGE_STATES,
    CHANGES_WINDOW,
    PENDING_DELAY,
    PREVIEW_TTL,
    RETENTION_CAUSES,
    RETENTION_KINDS,
    RETENTION_UNREADABLE,
    SOURCE_CONTROLS_MIGRATION,
    UNREADABLE_RESTORED,
    Change,
    Controls,
    ControlsUnreadable,
    Item,
    RetentionRequest,
    StateDelta,
    StoredControls,
    bucket_of,
    by_type_of,
    counts_of,
    decode_acting,
    decode_change,
    decode_controls,
    defaults,
    digest_sorted,
    kind_not_ready,
    live_buckets,
    merge,
    merge_blocked,
    not_governable,
    restored_sentence,
    utc_instant,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_controls as store
from server.knowledge.store import source_governance as gov_store
from server.memory.app import decision_lineage
from server.memory.app.provenance import writer_actor
from server.memory.domain.lineage import ITEM_TYPES
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from server.storage import retention_overrides

log = logging.getLogger(__name__)

# Addresses one preview counts decisions for (5 calls of removal_effects); past it the
# counts are lower bounds and `decisions_exact` false.
# not a setting: it holds one preview to at most 30 statements
DECISION_COUNT_MAX = 5_000
CANDIDATE_PAGE = document_removals.MAX_CANDIDATES
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_STALE = "The documents changed since this preview. Review the new counts and confirm again."
T = TypeVar("T")


# ======================================================================================
# Who takes controls
# ======================================================================================


async def require_controls_fleet() -> None:
    """A write of source controls is refused until every live replica runs the controls
    migration: a build before it would fetch an item past a retention it does not read."""
    if not await machines.fleet_at(ch.get_client(), SOURCE_CONTROLS_MIGRATION):
        raise OverloadedError(
            "not every Loom server runs this version yet; try again in a minute",
            retry_after_s=30,
        )


def require_governable(src: KnowledgeSource) -> None:
    """Only a source whose copies live in the namespace takes controls."""
    if not domain.served(src):
        raise not_governable(src.name)


def require_controls_kind(src: KnowledgeSource) -> None:
    """Retention above 0 only on a kind whose turn feeds every listed item to the gate."""
    if src.kind not in RETENTION_KINDS:
        raise kind_not_ready(src.kind)


# ======================================================================================
# State access
# ======================================================================================


async def stored_controls(src: KnowledgeSource) -> StoredControls:
    """The source's stored controls; the defaults with no row or a row of another source
    id. ControlsUnreadable for an unreadable row or a failed read."""
    try:
        with sequential_reads():  # a replica behind an op's write would answer the old value
            rows = await store.read_controls(src.org, src.namespace, [src.name])
    except Exception as e:  # a failed read is an unreadable row: fail closed
        raise ControlsUnreadable("the controls could not be read") from e
    row = rows.get(src.name)
    if row is None:
        return StoredControls(defaults(src.kind, src.source_id), "")
    return decode_controls(row, kind=src.kind, source_id=src.source_id)


async def controls_of(src: KnowledgeSource) -> Controls:
    """Defaults with no row or a row of another source id; ControlsUnreadable for an
    unreadable row or a failed read."""
    return (await stored_controls(src)).controls


async def controls_for_turn(src: KnowledgeSource) -> Controls:
    """controls_of, and ControlsUnreadable when an acting change row of the source id
    (pending, or applied within CHANGES_WINDOW) does not decode or cannot be read: the rows
    governance judges, so the two writers of retention_unreadable agree. Two statements."""
    controls = await controls_of(src)
    try:
        with sequential_reads():
            rows = await store.read_changes(
                src.org,
                src.namespace,
                [src.name],
                states=ACTING_STATES,
                since=utc_now() - CHANGES_WINDOW,
            )
    except Exception as e:  # a failed read is an unreadable row: fail closed
        raise ControlsUnreadable("the change rows could not be read") from e
    decode_acting(rows, src.source_id)
    return controls


async def write_controls(
    src: KnowledgeSource, controls: Controls, *, actor: str, raw_scope: str | None = None
) -> None:
    """The caller holds the sources lease and read the row it replaces. `raw_scope` None
    keeps the stored explicit scope. Two statements (version, insert)."""
    if raw_scope is None:
        raw_scope = (await stored_controls(src)).raw_scope
    version = await store.controls_next_version(src.org, src.namespace, src.name)
    await store.insert_controls(
        [store.controls_row(src, controls, raw_scope, actor=actor, version=version)]
    )


class UnreadableChange(NamedTuple):
    change_id: str  # a String column: always readable
    cause: str  # as stored ('' when not one of CHANGE_CAUSES)
    rule_id: str
    row: Mapping[str, Any]  # the raw row, rewritten as `cancelled` by the recovery


@dataclass(slots=True)
class SourceState:
    stored: StoredControls | None  # None: unreadable
    changes: list[Change]  # every change of this source id that decodes
    unreadable_changes: list[UnreadableChange]  # rows of this source id that do not decode
    versions: tuple[int, tuple[tuple[str, int], ...]]  # controls, every (change_id, version)
    source_id: str = ""

    @property
    def changes_readable(self) -> bool:
        return not self.unreadable_changes

    def pending_retention(self) -> Change | None:
        return next(
            (c for c in self.changes if c.cause in RETENTION_CAUSES and c.state == "pending"),
            None,
        )

    def change(self, change_id: str) -> Change | None:
        return next((c for c in self.changes if c.change_id == change_id), None)

    def fingerprint(self) -> tuple[Any, ...]:
        """Equal before the plan and under the lease = nothing was written meanwhile."""
        return (self.source_id, *self.versions)


async def read_state(src: KnowledgeSource) -> SourceState:
    """Controls and every change of the source: two statements, sequential_reads()."""
    with sequential_reads():
        controls = await store.read_controls(src.org, src.namespace, [src.name])
        rows = await store.read_changes(src.org, src.namespace, [src.name], states=CHANGE_STATES)
    row = controls.get(src.name)
    try:
        stored: StoredControls | None = (
            decode_controls(row, kind=src.kind, source_id=src.source_id)
            if row is not None
            else StoredControls(defaults(src.kind, src.source_id), "")
        )
    except ControlsUnreadable:
        stored = None
    changes: list[Change] = []
    unreadable: list[UnreadableChange] = []
    versions: list[tuple[str, int]] = []
    for r in rows:
        if str(r.get("source_id") or "") != src.source_id:
            continue
        versions.append((str(r["change_id"]), int(r.get("version") or 0)))
        try:
            changes.append(decode_change(r))
        except ControlsUnreadable:
            cause = str(r.get("cause") or "")
            unreadable.append(
                UnreadableChange(
                    str(r["change_id"]),
                    cause if cause in CHANGE_CAUSES else "",
                    str(r.get("rule_id") or ""),
                    r,
                )
            )
    own_version = (
        int(row.get("version") or 0) if row and str(row.get("source_id")) == src.source_id else 0
    )
    return SourceState(
        stored, changes, unreadable, (own_version, tuple(sorted(versions))), src.source_id
    )


# ======================================================================================
# The plan
# ======================================================================================


@dataclass(slots=True)
class Plan:
    """The source's items past the new cut-off at `now`, read once: every live bucket's
    set is a subset of it (an earlier bucket's cut-off is earlier)."""

    src: KnowledgeSource
    before: Controls
    after: Controls
    now: datetime
    items: list[Item]  # in address order, unique, each with an item time
    unknown_time: int
    values: dict[str, Any]  # the hash's `values`
    fingerprint: tuple[Any, ...]  # SourceState.fingerprint() the plan was read on
    _encoded: list[bytes] = field(init=False, repr=False)
    _times: list[datetime] = field(init=False, repr=False)
    _was_in: list[bool] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        kind = self.src.kind
        self._encoded = [i.uri.encode() for i in self.items]
        self._times = [i.item_time for i in self.items if i.item_time is not None]
        self._was_in = [self.before.in_scope(kind, i.item_type) for i in self.items]

    def at(self, as_of: datetime) -> list[Item]:
        """The items the change deletes at `as_of`, in address order."""
        return self._select(as_of, self.items)

    def preview(self, as_of: datetime) -> str:
        return digest_sorted(self.values, as_of, self._select(as_of, self._encoded))

    async def match(self, sha: str) -> datetime | None:
        """The bucket whose preview `sha` is, or None: newest first, stopping at the first
        match, in a thread."""
        if len(sha) != 64:
            return None
        return await asyncio.to_thread(self._match, sha)

    def _match(self, sha: str) -> datetime | None:
        for b in live_buckets(self.now):
            chosen = self._select(b, self._encoded)
            if chosen and digest_sorted(self.values, b, chosen) == sha:
                return b
        return None

    def _select(self, at: datetime, column: Sequence[T]) -> list[T]:
        """Entries of `column` (parallel to `items`) newly past retention at `at`: the
        cut-offs once per call, one zip, no call per item."""
        after_cut, before_cut = self.after.cutoff(at), self.before.cutoff(at)
        if after_cut is None:
            return []
        return [
            x
            for x, t, w in zip(column, self._times, self._was_in, strict=True)
            if t < after_cut and not (w and before_cut is not None and t < before_cut)
        ]


def _values(src: KnowledgeSource, after: Controls) -> dict[str, Any]:
    return {
        "op": "set_retention",
        "source_id": src.source_id,
        "retention_days": after.retention_days,
        "retention_scope": after.retention_scope,
    }


def scope_types(src: KnowledgeSource, controls: Controls) -> list[str]:
    return [t for t in ITEM_TYPES if controls.in_scope(src.kind, t)]


async def plan_retention(
    src: KnowledgeSource, state: SourceState, before: Controls, after: Controls, now: datetime
) -> Plan:
    """Read outside the sources lease."""
    rows = await gov_store.plan_items(
        src.org,
        src.namespace,
        domain.source_tag(src.name),
        types=scope_types(src, after),
        cutoff=after.cutoff(now) or _EPOCH,
    )
    items = [r for r in rows if r.item_time is not None]
    return Plan(
        src,
        before,
        after,
        now,
        items,
        len(rows) - len(items),
        _values(src, after),
        state.fingerprint(),
    )


async def would_delete_answer(
    plan: Plan, as_of: datetime, held: HeldSet, *, with_hash: bool
) -> WouldDelete:
    items = await asyncio.to_thread(plan.at, as_of)
    unheld = [i for i in items if not held.covers(plan.src.name, i.uri)]
    counted = [i.uri for i in unheld[:DECISION_COUNT_MAX]]  # address order: the same subset
    unfrozen = frozen = 0
    for page in itertools.batched(counted, decision_lineage.REMOVAL_EFFECTS_MAX):
        effects = await decision_lineage.removal_effects(
            plan.src.org, plan.src.namespace, list(page)
        )
        for a, b in effects.values():
            unfrozen, frozen = unfrozen + a, frozen + b
    return WouldDelete(
        documents=len(unheld),
        by_type=RetentionByType(**by_type_of(i.item_type for i in unheld)),
        decisions_deleted=unfrozen,
        restorable=False,
        decisions_kept=frozen,
        decisions_exact=len(unheld) <= DECISION_COUNT_MAX,
        documents_on_hold=len(items) - len(unheld),
        unknown_time=plan.unknown_time,
        as_of=as_of,
        expires_at=as_of + PREVIEW_TTL,
        preview_sha256=await asyncio.to_thread(plan.preview, as_of) if with_hash else "",
    )


# ======================================================================================
# Effective retention and the views list and inspect serve
# ======================================================================================


async def namespace_retention(org: str, namespace: str) -> tuple[int, str]:
    """(days, owner) of the namespace's documents TTL; (0, '') under the Postgres
    authority, where document TTLs are refused."""
    if not retention_overrides.namespace_retention_applies("loom.documents"):
        return 0, ""
    row = await registration.namespace_row(org, namespace) or {}
    own = int(row.get("retention_days") or 0)
    if own:
        return own, "namespace"
    inherited = await registration.namespace_retention_days(org, namespace)
    if inherited:
        return inherited, "org"
    return int(settings.retention_documents_days), "namespace"


def effective_retention(
    controls: Controls, ns_days: int, ns_owner: str
) -> EffectiveRetention | None:
    """The one that deletes first: fewest days; a tie goes to the source (item time is
    never later than ingest time)."""
    own = controls.retention_days
    if own and (not ns_days or own <= ns_days):
        return EffectiveRetention(days=own, owner="source", clock="item_time")
    if ns_days and ns_owner in ("namespace", "org"):
        return EffectiveRetention(days=ns_days, owner=ns_owner, clock="ingest_time")  # type: ignore[arg-type]
    return None


def pending_view(change: Change, *, admin: bool) -> PendingChange:
    return PendingChange(
        id=change.change_id,
        cause=change.wire_cause(admin=admin),
        deletes_at=change.deletes_at,
        documents=change.documents,
        by_type=RetentionByType(**change.by_type),
        previous=dict(change.previous) if admin else None,
        next=dict(change.next) if admin else None,
        confirmed_by=change.confirmed_by if admin else None,
    )


@dataclass(slots=True)
class GovernanceView:
    unreadable: bool  # the controls row or an acting change row did not decode (blocks)
    controls_unreadable: bool  # the controls row did not decode: the values are defaults
    retention_days: int
    retention_scope: str
    effective: EffectiveRetention | None
    unknown_time: int
    pending: int  # held included for an admin, left out otherwise
    pending_changes: list[PendingChange]
    recording_links: bool = False  # a recording source's switch; off when unreadable

    def fields(self) -> dict[str, Any]:
        """The entry fields list and inspect set."""
        return {
            "retention_days": self.retention_days,
            "retention_scope": self.retention_scope,
            "effective_retention": self.effective,
            "retention_unknown_time": self.unknown_time,
            "retention_pending": self.pending,
            "pending_changes": self.pending_changes,
            "retention_unreadable": self.controls_unreadable,
            "recording_links": self.recording_links,
        }


async def governance_views(
    org: str, namespace: str, sources: Sequence[KnowledgeSource], *, admin: bool
) -> dict[str, GovernanceView]:
    """One view per served source: three statements (controls, acting changes, governance
    rows) and the namespace's retention, whatever the count. A failed read answers every
    view unreadable (the source's sync reads blocked too), never the defaults."""
    served = [s for s in sources if domain.served(s)]
    if not served:
        return {}
    names = [s.name for s in served]
    now = utc_now()
    try:
        controls = await store.read_controls(org, namespace, names)
        changes = await store.read_changes(
            org, namespace, names, states=ACTING_STATES, since=now - CHANGES_WINDOW
        )
        states = await gov_store.read_states(org, namespace, names)
        ns_days, ns_owner = await namespace_retention(org, namespace)
    except Exception as e:  # noqa: BLE001 — the list answers; the sources read unreadable
        degradations.partial("knowledge.source", "governance_unread", e)
        return {s.name: _unread_view(s) for s in served}
    by_source: dict[str, list[Mapping[str, Any]]] = {}
    for r in changes:
        by_source.setdefault(str(r["source_name"]), []).append(r)
    return {
        s.name: _view(
            s,
            controls.get(s.name),
            by_source.get(s.name, []),
            states.get(s.name),
            ns_days,
            ns_owner,
            admin=admin,
        )
        for s in served
    }


def _unread_view(src: KnowledgeSource) -> GovernanceView:
    controls = defaults(src.kind, src.source_id)
    return GovernanceView(True, True, 0, controls.retention_scope, None, 0, 0, [])


def _view(
    src: KnowledgeSource,
    row: Mapping[str, Any] | None,
    rows: Sequence[Mapping[str, Any]],
    state: gov_store.StoredState | None,
    ns_days: int,
    ns_owner: str,
    *,
    admin: bool,
) -> GovernanceView:
    controls_unreadable = False
    try:
        controls = (
            decode_controls(row, kind=src.kind, source_id=src.source_id).controls
            if row is not None
            else defaults(src.kind, src.source_id)
        )
    except ControlsUnreadable:
        controls, controls_unreadable = defaults(src.kind, src.source_id), True
    pending: list[PendingChange] = []
    changes_unreadable = False
    for r in rows:
        if str(r.get("source_id") or "") != src.source_id:
            continue
        try:
            change = decode_change(r)
        except ControlsUnreadable:
            changes_unreadable = True
            continue
        if change.state == "pending":
            pending.append(pending_view(change, admin=admin))
    counts = (
        counts_of(state.detail) if state and state.source_id == src.source_id else counts_of({})
    )
    held = counts["retention_pending_held"]
    return GovernanceView(
        unreadable=controls_unreadable or changes_unreadable,
        controls_unreadable=controls_unreadable,
        retention_days=controls.retention_days,
        retention_scope=controls.retention_scope,
        effective=effective_retention(controls, ns_days, ns_owner),
        unknown_time=counts["retention_unknown_time"],
        pending=counts["retention_pending"]
        if admin
        else max(0, counts["retention_pending"] - held),
        pending_changes=pending,
        recording_links=src.kind == "recording" and controls.recording_links,
    )


async def is_admin(org: str, namespace: str) -> bool:
    """One admin check per response; None counts as not admin."""
    return await authz.row_reach(org, namespace, Role.ADMIN) is True


# ======================================================================================
# The op
# ======================================================================================


async def handle_knowledge_source_set_retention(
    input: KnowledgeSourceSetRetentionInput,
) -> KnowledgeSourceSetRetentionOutput:
    name = domain.normalize_name(input.name)
    if input.cancel_pending:
        return await _cancel_call(input, name)
    # Everything below reads outside the sources lease; a dry run never takes it.
    with sequential_reads():
        src = await source_ops._source_or_404(input.org, input.namespace, name)
    require_governable(src)
    if input.retention_days:
        require_controls_kind(src)
    state = await read_state(src)
    if not state.changes_readable:
        raise _change_unreadable(state)
    if not input.dry_run:
        await require_controls_fleet()
    stored = state.stored or StoredControls(defaults(src.kind, src.source_id), "")
    before = stored.controls
    after = merge(src.kind, stored, RetentionRequest(input.retention_days, input.retention_scope))
    if state.stored is not None and after == before and not input.dry_run:
        return await _answer(src, before, changed=False, state=state)
    if (waiting := state.pending_retention()) is not None:
        raise _change_pending(waiting)
    held = await _held(src)
    now = utc_now()
    plan = await plan_retention(src, state, before, after, now)
    as_of = bucket_of(now)
    if input.dry_run:
        would = await would_delete_answer(plan, as_of, held, with_hash=True)
        return await _answer(
            src, before, changed=False, unreadable=state.stored is None, would_delete=would
        )
    deletes = bool(await asyncio.to_thread(plan.at, as_of))
    matched = await _confirmed(src, input, plan, as_of, held) if deletes else None
    chosen = await asyncio.to_thread(plan.at, matched) if matched is not None else []
    change: Change | None = None
    async with source_ops.sources_lease(input.org, input.namespace):  # re-read, compare, write
        with sequential_reads():
            again = await source_ops._source_or_404(input.org, input.namespace, name)
        fresh = await read_state(again)
        moved = fresh.fingerprint() != plan.fingerprint
        if not moved and not deletes:  # deletes nothing: in force at once
            await write_controls(src, after, actor=writer_actor(), raw_scope=_raw(stored, input))
            await _clear_blocked(src, (RETENTION_UNREADABLE,))
        elif not moved:
            if state.stored is None:  # rewrite an unreadable row with the values in force
                await write_controls(src, before, actor=writer_actor(), raw_scope="")
            change = await _open_change_row(src, before, after, chosen, held)
            await _clear_blocked(src, (RETENTION_UNREADABLE,))
    if moved:
        raise await _refusal_on(again, fresh, input, held)
    if change is not None:
        await _record_change_candidates(src, change, chosen)
        await _after_controls_change(src, before, held)
        return await _answer(src, before, changed=True, pending_change=change)
    await _after_controls_change(src, after, held)
    return await _answer(
        src,
        after,
        changed=True,
        previous=RetentionValues(**before.retention_values()),
    )


async def _confirmed(
    src: KnowledgeSource,
    input: KnowledgeSourceSetRetentionInput,
    plan: Plan,
    as_of: datetime,
    held: HeldSet,
) -> datetime:
    """The bucket of the dry run a deleting change confirms: the source's name typed in
    `confirm`, and a hash one of the live buckets still answers."""
    if domain.normalize_name(input.confirm) != src.name:
        would = await would_delete_answer(plan, as_of, held, with_hash=False)
        raise ValidationError(
            f"Type the source's name ({domain.shown(src.name)}) in `confirm` to delete "
            "these documents.",
            code="CONFIRM_REQUIRED",
            would_delete=would.model_dump(mode="json"),
        )
    if (matched := await plan.match(input.preview_sha256)) is None:
        raise await _stale(plan, as_of, held)
    return matched


def _raw(stored: StoredControls, input: KnowledgeSourceSetRetentionInput) -> str:
    """The scope a call sent, else the stored explicit one (notion keeps its `all`)."""
    return input.retention_scope or stored.raw_scope


async def _held(src: KnowledgeSource) -> HeldSet:
    """The namespace's held set; HOLDS_UNREADABLE when it cannot be read, since an unread
    hold state would count everything held."""
    try:
        return await legal_holds.held_set(src.org, src.namespace)
    except HoldsUnreadable as e:
        log.warning("legal holds unread: %s", type(e).__name__)
        raise HoldsUnreadableError(unreadable_message("holds")) from e


async def _stale(plan: Plan, as_of: datetime, held: HeldSet) -> PreconditionFailedError:
    would = await would_delete_answer(plan, as_of, held, with_hash=False)
    return PreconditionFailedError(
        _STALE, reason="preview_stale", would_delete=would.model_dump(mode="json")
    )


async def _refusal_on(
    src: KnowledgeSource,
    fresh: SourceState,
    input: KnowledgeSourceSetRetentionInput,
    held: HeldSet,
) -> Exception:
    """The refusal of a confirm whose state moved after its plan: the state the person
    confirms against now, with its counts."""
    if not fresh.changes_readable:
        return _change_unreadable(fresh)
    if (waiting := fresh.pending_retention()) is not None:
        return _change_pending(waiting)
    stored = fresh.stored or StoredControls(defaults(src.kind, src.source_id), "")
    after = merge(src.kind, stored, RetentionRequest(input.retention_days, input.retention_scope))
    now = utc_now()
    plan = await plan_retention(src, fresh, stored.controls, after, now)
    return await _stale(plan, bucket_of(now), held)


def _change_unreadable(state: SourceState) -> PreconditionFailedError:
    ids = [c.change_id for c in state.unreadable_changes]
    return PreconditionFailedError(
        f"Loom couldn't read a pending change of this source ({', '.join(ids)}). Cancel it "
        "to go on: nothing it would delete is deleted.",
        reason="change_unreadable",
        change_ids=ids,
    )


def _change_pending(c: Change) -> PreconditionFailedError:
    return PreconditionFailedError(
        f"A deletion is pending: {c.documents} documents will be deleted at "
        f"{c.deletes_at:%H:%M} UTC. Stop it with cancel_pending {c.change_id}, or wait until "
        "it applies.",
        reason="change_pending",
        pending_change=pending_view(c, admin=True).model_dump(mode="json"),
    )


async def _open_change_row(
    src: KnowledgeSource, before: Controls, after: Controls, chosen: Sequence[Item], held: HeldSet
) -> Change:
    """Under the lease: the next `pc_<n>` of the namespace, pending for PENDING_DELAY from
    the confirm, its counts those of the confirmed set without the held documents. Three
    statements."""
    unheld = [i for i in chosen if not held.covers(src.name, i.uri)]
    change_id = f"pc_{await store.next_change_no(src.org, src.namespace)}"
    now = utc_now()
    change = Change(
        change_id=change_id,
        source_id=src.source_id,
        cause="retention",
        rule_id="",
        state="pending",
        deletes_at=now + PENDING_DELAY,
        documents=len(unheld),
        by_type=by_type_of(i.item_type for i in unheld),
        previous=before.retention_values(),
        next=after.retention_values(),
        confirmed_by=writer_actor(),
        created_at=now,
        changed_at=now,
    )
    version = await store.change_next_version(src.org, src.namespace, src.name, change_id)
    await store.insert_changes([store.change_row(src, change, version=version)])
    return change


async def _write_change_state(src: KnowledgeSource, change: Change, state: str) -> None:
    """The full change row with a new state: two statements."""
    rewritten = replace(change, state=state, changed_at=utc_now())
    version = await store.change_next_version(src.org, src.namespace, src.name, change.change_id)
    await store.insert_changes([store.change_row(src, rewritten, version=version)])


async def _record_change_candidates(
    src: KnowledgeSource, change: Change, items: Sequence[Item]
) -> None:
    """After the lease: a candidate record per confirmed address, then one re-read of the
    change; a cancel that won meanwhile cancels the candidates again. Partial candidates
    are harmless: the apply is driven by the controls."""
    uris = [i.uri for i in items]
    for start in range(0, len(uris), CANDIDATE_PAGE):
        await document_removals.record_candidates(
            src.org,
            src.namespace,
            uris[start : start + CANDIDATE_PAGE],
            cause="retention",
            source=src,
            change_id=change.change_id,
            deletes_at=change.deletes_at,
        )
    with sequential_reads():
        rows = await store.read_changes(src.org, src.namespace, [src.name], states=("pending",))
    if not any(str(r["change_id"]) == change.change_id for r in rows):
        await document_removals.cancel_candidates(src.org, src.namespace, change.change_id)


async def recount(src: KnowledgeSource, controls: Controls, held: HeldSet | None) -> dict[str, int]:
    """The governance row's counts under `controls`: one statement (and one more per
    further list of held addresses one parameter carries)."""
    found = await gov_store.counts(
        src.org,
        src.namespace,
        domain.source_tag(src.name),
        types=scope_types(src, controls),
        cutoff=controls.cutoff(utc_now()) or _EPOCH,
        held=sorted(held.docs) if held is not None else (),
        whole_source_held=held is not None and src.name in held.sources,
    )
    return {
        "retention_pending": found.past,
        "retention_pending_held": found.past_held,
        "retention_unknown_time": found.unknown_time,
    }


async def _after_controls_change(
    src: KnowledgeSource, controls: Controls, held: HeldSet | None
) -> None:
    """After the lease: the counts under the controls in force, then a short hold of the
    lease to write them. A failure leaves the old counts until the next pass."""
    try:
        counts = await recount(src, controls, held)
        async with source_ops.sources_lease(src.org, src.namespace):
            await gov_store.update_state(
                src.org,
                src.namespace,
                src.name,
                source_id=src.source_id,
                delta=StateDelta(counts=counts),
            )
    except Exception as e:  # noqa: BLE001 — the counts are a hint; the next pass writes them
        log.warning("knowledge.source.set_retention: %s: counts not written: %s", src.name, e)


async def _add_unsettled(src: KnowledgeSource, ids: Sequence[str]) -> None:
    """Under the caller's lease: ids whose candidates governance cancels if this call's
    own cancel does not finish. A concurrent pass keeps them (it drops only what it
    settled)."""
    if isinstance(ids, str):
        raise TypeError("_add_unsettled takes a sequence of change ids, not one id")
    await gov_store.update_state(
        src.org,
        src.namespace,
        src.name,
        source_id=src.source_id,
        delta=StateDelta(add_unsettled=tuple(ids)),
    )


async def merge_sync_blocked(
    src: KnowledgeSource, *, checked: Sequence[str], found: Sequence[str]
) -> None:
    """The caller holds the sources lease: re-read the sync state inside it (never a copy
    read earlier, which would put back a turn's old cursor), merge the blocked reasons,
    and write only when they differ. One read, at most one write."""
    state = await source_ops._read_state(src)
    stored = domain.json_object(state.get("detail", "")).get("blocked")
    merged = merge_blocked(stored, checked=checked, found=found)
    if merged != (stored if isinstance(stored, list) else []):
        await source_ops._update_state(src, state, {"blocked": merged})


async def _clear_blocked(src: KnowledgeSource, reasons: Sequence[str]) -> None:
    await merge_sync_blocked(src, checked=reasons, found=())


async def _answer(
    src: KnowledgeSource,
    controls: Controls,
    *,
    changed: bool,
    state: SourceState | None = None,
    unreadable: bool = False,
    would_delete: WouldDelete | None = None,
    pending_change: Change | None = None,
    previous: RetentionValues | None = None,
    restored: str = "",
) -> KnowledgeSourceSetRetentionOutput:
    pending = pending_change or (state.pending_retention() if state is not None else None)
    ns_days, ns_owner = await namespace_retention(src.org, src.namespace)
    return KnowledgeSourceSetRetentionOutput(
        name=src.name,
        retention_days=controls.retention_days,
        retention_scope=controls.retention_scope,
        effective_retention=effective_retention(controls, ns_days, ns_owner),
        changed=changed,
        would_delete=would_delete,
        pending_change=pending_view(pending, admin=True) if pending is not None else None,
        previous=previous,
        restored=restored,
        retention_unreadable=unreadable,
    )


# ======================================================================================
# Cancel, and the recovery of a change Loom cannot read
# ======================================================================================


async def _cancel_call(
    input: KnowledgeSourceSetRetentionInput, name: str
) -> KnowledgeSourceSetRetentionOutput:
    if (
        input.retention_days is not None
        or input.retention_scope
        or input.dry_run
        or input.confirm
        or input.preview_sha256
    ):
        raise ValidationError("cancel_pending: send it alone")
    async with source_ops.sources_lease(input.org, input.namespace):  # keyed reads, two inserts
        with sequential_reads():
            src = await source_ops._source_or_404(input.org, input.namespace, name)
        require_governable(src)
        state = await read_state(src)
        change, written = await _cancel(src, state, input.cancel_pending)
    if written:  # after the lease: paged and idempotent
        await document_removals.cancel_candidates(src.org, src.namespace, change.change_id)
    controls, unreadable = _in_force(src, state)  # a cancel writes no controls
    restored = (
        UNREADABLE_RESTORED if isinstance(change, UnreadableChange) else restored_sentence(change)
    )
    return await _answer(
        src, controls, unreadable=unreadable, changed=written, state=None, restored=restored
    )


def _in_force(src: KnowledgeSource, state: SourceState) -> tuple[Controls, bool]:
    """The controls a read under the lease found, without another statement; the
    defaults, marked unreadable, when the row does not decode."""
    if state.stored is not None:
        return state.stored.controls, False
    return defaults(src.kind, src.source_id), True


async def _cancel(
    src: KnowledgeSource, state: SourceState, change_id: str
) -> tuple[Change | UnreadableChange, bool]:
    if (
        bad := next((c for c in state.unreadable_changes if c.change_id == change_id), None)
    ) is not None:
        await _cancel_unreadable(src, state, bad)
        return bad, True
    change = state.change(change_id)
    if change is None:
        raise NotFoundError(
            f"no change {domain.shown(change_id)} of source {src.name!r}",
            reason="change_not_found",
        )
    if change.cause == "rule":
        raise ValidationError(
            f"{change_id} is an exclusion rule's change: cancel it with knowledge.source.set_rules"
        )
    if change.state == "cancelled":
        return change, True  # its candidates are cancelled again: a retry finishes the job
    if change.state == "applied":
        raise PreconditionFailedError(
            f"This change applied at {change.deletes_at:%H:%M} UTC; set retention again to "
            "change it.",
            reason="change_applied",
        )
    await _write_change_state(src, change, "cancelled")
    await _add_unsettled(src, (change.change_id,))
    return change, True


async def _cancel_unreadable(
    src: KnowledgeSource, state: SourceState, bad: UnreadableChange
) -> None:
    """Write the row again as `cancelled` from its readable columns, so it decodes; its id
    into `unsettled`; the block cleared when nothing else blocks. Nothing is deleted."""
    raw, now = bad.row, utc_now()

    def at(key: str) -> datetime:
        value = raw.get(key)
        return utc_instant(value) if isinstance(value, datetime) else now

    cancelled = Change(
        change_id=bad.change_id,
        source_id=src.source_id,
        cause=bad.cause or "retention",  # a cause this build reads, so the row decodes
        rule_id=bad.rule_id,
        state="cancelled",
        deletes_at=at("deletes_at"),
        documents=0,
        by_type={},
        previous={},
        next={},
        confirmed_by=str(raw.get("confirmed_by") or ""),
        created_at=at("created_at"),
        changed_at=now,
    )
    version = await store.change_next_version(src.org, src.namespace, src.name, bad.change_id)
    await store.insert_changes([store.change_row(src, cancelled, version=version)])
    await _add_unsettled(src, (bad.change_id,))
    since = now - CHANGES_WINDOW
    others = [
        c
        for c in state.unreadable_changes
        if c.change_id != bad.change_id and _acting(c.row, since)
    ]
    if state.stored is not None and not others:  # the rows blocking judges read now
        await _clear_blocked(src, (RETENTION_UNREADABLE,))


def _acting(row: Mapping[str, Any], since: datetime) -> bool:
    """Whether a row is one the sync gate and governance step 1 read (`read_changes` with
    ACTING_STATES and `since`)."""
    state = str(row.get("state") or "")
    if state == "pending":
        return True
    changed = row.get("changed_at")
    return state == "applied" and (
        not isinstance(changed, datetime) or utc_instant(changed) >= since
    )


# ======================================================================================
# Audit subject: values and counts, never an address or a title
# ======================================================================================

AUDITED_FIELDS = ("retention_days", "retention_scope")


def set_retention_audit_subject(
    input: KnowledgeSourceSetRetentionInput, response: Any
) -> dict[str, Any]:
    change = response.get("pending_change") or {}
    would = response.get("would_delete") or {}
    if input.cancel_pending:
        action = "cancel"
    elif input.dry_run:
        action = "preview"
    elif change and response["changed"]:
        action = "pending"
    else:
        action = "set" if response["changed"] else "unchanged"
    in_force = {k: response[k] for k in AUDITED_FIELDS if k in response}
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": response["name"],
        "action": action,
        "before": response.get("previous") or in_force,
        "after": (change.get("next") if action == "pending" else None) or _asked(input, in_force),
        "change_id": input.cancel_pending or (change.get("id", "") if action == "pending" else ""),
        "documents": change.get("documents", 0)
        if action == "pending"
        else would.get("documents", 0),
        "by_type": change.get("by_type", {}) if action == "pending" else would.get("by_type", {}),
        "restored": response.get("restored", ""),
    }


def _asked(input: KnowledgeSourceSetRetentionInput, in_force: Mapping[str, Any]) -> dict[str, Any]:
    """The asked values, unset fields taken as in force (preview, unchanged, set; for a
    cancel the values restored)."""
    return {
        k: v if (v := getattr(input, k, None)) is not None else in_force.get(k)
        for k in AUDITED_FIELDS
    }
