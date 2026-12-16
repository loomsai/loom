"""The sync gate: what a served source's turn may fetch.

Every served turn (Slack included) opens one `Gate` at turn start from the source's
controls and the namespace's held set, bound for the turn. `sync_item` asks it before any
fetch: an item past the source's retention is never fetched or written, and only its id,
item time and reason are recorded in the sync state's `kept_out`. Any read failing stops
the turn (`Blocked`) and the sync state reads `blocked`; no other code writes a blocked
status (docs/architecture/source-governance.md).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.knowledge.app import legal_holds, source_controls
from server.knowledge.domain import sources as domain
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import (
    BLOCK_REASONS,
    HOLDS_UNREADABLE,
    RETENTION_UNREADABLE,
    Controls,
    ControlsUnreadable,
    utc_instant,
)
from server.knowledge.domain.source_fields import DATE_KEY
from server.knowledge.domain.sources import GDRIVE_MIME_TYPES, KnowledgeSource
from server.knowledge.store import source_controls as store
from server.memory.domain.lineage import item_time_of

log = logging.getLogger(__name__)

PER_REASON = 500  # not a setting: bounds one source's stored sync state
TOTAL = 2000  # not a setting: bounds one source's stored sync state (~120 KB)
RETENTION = "retention"
# Item metadata completed after the listing: Zoom's describe (topic, attendees), a Drive
# export's parse (attendees).
DESCRIBED_LATER = frozenset({"recording", "gdrive"})
_CURRENT: ContextVar[Gate | None] = ContextVar("source_gate", default=None)


class Blocked(Exception):
    """`reason`: the first unreadable state in BLOCK_REASONS order; `found`: every
    unreadable state; `checked`: every state open_gate tried (merge_blocked clears the
    readable ones)."""

    def __init__(self, found: tuple[str, ...], checked: tuple[str, ...]) -> None:
        self.found = tuple(r for r in BLOCK_REASONS if r in found)
        self.reason, self.checked = self.found[0], checked
        super().__init__(self.reason)


@dataclass(slots=True)
class Gate:
    src: KnowledgeSource
    controls: Controls
    held: HeldSet  # the namespace's held set, read at turn start
    now: datetime
    kept_before: dict[str, dict[str, str]]  # stored kept_out: reason -> {item id: item time}
    known: dict[str, tuple[datetime, str]]  # kept items: item id -> (item time, reason)
    cut_before: tuple[str, ...] = ()  # the stored kept_cut
    kept_now: dict[str, dict[str, str]] = field(default_factory=dict)
    cut_now: set[str] = field(default_factory=set)
    known_new: list[dict[str, Any]] = field(default_factory=list)  # inserted at turn end
    checked: tuple[str, ...] = (RETENTION_UNREADABLE, HOLDS_UNREADABLE)

    def check(self, meta: ItemMeta, *, final: bool = True) -> str:
        """'' to fetch, else the reason it is kept out (`retention`). `final` False:
        metadata completed later in the turn, so rules it cannot judge yet are not
        counted unchecked."""
        del final  # read by the exclusion rules
        cutoff = self.controls.cutoff(self.now)
        if cutoff is not None and meta.item_time is not None and meta.item_time < cutoff:
            # An empty type (a Google Doc not fetched yet) is in scope only under `all`.
            if self.controls.in_scope(self.src.kind, meta.item_type):
                return RETENTION
            # A Drive file this source found to be a Meet export at this item time.
            if self._known(meta) == RETENTION:
                return RETENTION
        return ""

    def _known(self, meta: ItemMeta) -> str:
        # Both sides through utc_instant: the stored time came back from a DateTime64(3)
        # column, possibly naive; the listing's is aware and may carry microseconds.
        hit = self.known.get(meta.item_id)
        if hit is None or meta.item_time is None:
            return ""
        return hit[1] if hit[0] == utc_instant(meta.item_time) else ""

    def kept(self, reason: str, meta: ItemMeta, *, prior: Mapping[str, str] | None = None) -> None:
        """Record the item's id and item time in kept_out, within PER_REASON."""
        del prior  # the stored copy, which an exclusion rule's stale-copy list reads
        ids = self.kept_now.setdefault(reason, {})
        if meta.item_id in ids:
            return
        if len(ids) >= PER_REASON:
            self.cut_now.add(reason)
            return
        ids[meta.item_id] = _iso(meta.item_time)

    def remember(self, reason: str, meta: ItemMeta) -> None:
        """An item read to recognize and kept out: a kept-items row, so the next listing
        skips it with no fetch while its item time is unchanged, and kept(reason, meta)."""
        if meta.item_time is not None:
            at = utc_instant(meta.item_time)
            self.known_new.append(store.kept_item_row(self.src, meta.item_id, at, reason))
            self.known[meta.item_id] = (at, reason)
        self.kept(reason, meta)

    def kind_state(self, *, whole: bool) -> dict[str, Any]:
        """{"kept_out": …, "kept_cut": […]}: after a full, complete listing only this
        turn's, else merged with what is stored; reasons no longer in force dropped;
        PER_REASON and TOTAL bounds. `kept_cut` names the reasons whose ids a bound left
        out, so a count read from `kept_out` knows it is a lower bound."""
        live = self._in_force()
        cut = set(self.cut_now) if whole else {*self.cut_before, *self.cut_now}
        merged: dict[str, dict[str, str]] = {}
        for reason in sorted({*self.kept_before, *self.kept_now}):
            if reason not in live:
                continue
            ids = dict(self.kept_now.get(reason, {}))
            if not whole:
                ids = {**self.kept_before.get(reason, {}), **ids}
            if len(ids) > PER_REASON:
                ids = dict(sorted(ids.items(), key=lambda kv: kv[1], reverse=True)[:PER_REASON])
                cut.add(reason)
            merged[reason] = ids
        total = 0
        for reason, ids in merged.items():
            room = max(0, TOTAL - total)
            if len(ids) > room:
                merged[reason] = dict(list(ids.items())[:room])
                cut.add(reason)
            total += len(merged[reason])
        return {
            "kept_out": {r: ids for r, ids in merged.items() if ids},
            "kept_cut": sorted(r for r in cut if r in live),
        }

    def _in_force(self) -> set[str]:
        """The reasons that can still keep an item out."""
        return {RETENTION} if self.controls.retention_days > 0 else set()


def _iso(at: datetime | None) -> str:
    return utc_instant(at).isoformat().replace("+00:00", "Z") if at is not None else ""


def _kept(raw: object) -> dict[str, dict[str, str]]:
    """The stored kept_out; anything else is dropped (it serves counts only)."""
    if not isinstance(raw, dict):
        return {}
    return {
        str(reason): {str(k): str(v) for k, v in ids.items()}
        for reason, ids in raw.items()
        if isinstance(ids, dict)
    }


def _cut(raw: object) -> tuple[str, ...]:
    return tuple(str(r) for r in raw) if isinstance(raw, list) else ()


async def open_gate(src: KnowledgeSource, state: Mapping[str, str]) -> Gate:
    """The turn's gate. Every read is attempted, so one turn reports every unreadable
    state; any → Blocked."""
    found: list[str] = []
    controls: Controls | None = None
    held: HeldSet | None = None
    try:
        controls = await source_controls.controls_for_turn(src)  # controls + acting changes
    except ControlsUnreadable as e:
        log.warning("source %s: retention unread: %s", src.source_id, e)
        found.append(RETENTION_UNREADABLE)
    try:
        held = await legal_holds.held_set(src.org, src.namespace)
    except HoldsUnreadable as e:
        log.warning("source %s: legal holds unread: %s", src.source_id, e)
        found.append(HOLDS_UNREADABLE)
    checked = (RETENTION_UNREADABLE, HOLDS_UNREADABLE)
    if found:
        raise Blocked(tuple(found), checked)
    assert controls is not None and held is not None  # else a reason was found
    detail = domain.json_object(state.get("detail", ""))
    known = await _known_items(src, controls, state)
    return Gate(
        src,
        controls,
        held,
        utc_now(),
        _kept(detail.get("kept_out")),
        known,
        _cut(detail.get("kept_cut")),
        checked=checked,
    )


async def _known_items(
    src: KnowledgeSource, controls: Controls, state: Mapping[str, str]
) -> dict[str, tuple[datetime, str]]:
    """Kept items of the live source id, only when the turn can need them: gdrive with
    retention under `discussions` and a full listing coming. An incremental Drive listing
    names only files modified since the stamp, which no kept row recorded. A failed read
    answers {} with one warning (the item is read again, never written)."""
    from server.knowledge.app import source_sync  # it imports this module

    if not (
        src.kind == "gdrive"
        and controls.retention_days > 0
        and controls.retention_scope == "discussions"
        and source_sync.full_listing_due(state)
    ):
        return {}
    try:
        with sequential_reads():
            return await store.read_kept_items(src.org, src.namespace, src.name, src.source_id)
    except Exception as e:  # noqa: BLE001 — an unread list costs a fetch, never a write
        log.warning("source %s: kept items unread: %s", src.source_id, type(e).__name__)
        return {}


async def flush(gate: Gate) -> None:
    """Insert the turn's new kept items (one statement); not for a blocked turn. A failure
    is a warning: the items are read once more."""
    try:
        await store.insert_kept_items(gate.known_new)
    except Exception as e:  # noqa: BLE001 — a lost record costs a fetch, never a write
        log.warning("source %s: kept items not written: %s", gate.src.source_id, type(e).__name__)
    gate.known_new = []


@contextlib.contextmanager
def bound(gate: Gate | None) -> Iterator[None]:
    token = _CURRENT.set(gate)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current() -> Gate | None:
    return _CURRENT.get()


def meta_of(src: KnowledgeSource, f: Mapping[str, Any], uri: str) -> ItemMeta:
    """Listing meta when the turn gave none: id, address, item time (`modifiedTime`), title
    (`name`, '' when absent) and item type (`meeting_transcript` for a recording,
    `other_document` for notion, linear and a Drive file that is no Google Doc, '' for a
    Google Doc, whose type is known after its export is read)."""
    if src.kind == "recording":
        item_type = "meeting_transcript"
    elif src.kind == "gdrive" and f.get("mimeType") == GDRIVE_MIME_TYPES["docs"]:
        item_type = ""
    else:
        item_type = "other_document"
    return ItemMeta(
        item_id=str(f.get("id") or ""),
        address=uri,
        item_type=item_type,
        item_time=item_time_of({DATE_KEY: f.get("modifiedTime")}),
        title=str(f.get("name") or ""),
    )
