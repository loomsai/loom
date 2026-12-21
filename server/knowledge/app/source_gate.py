"""The sync gate: what a served source's turn may fetch.

Every served turn (Slack included) opens one `Gate` at turn start from the source's
controls, its exclusion rules and the namespace's held set, bound for the turn.
`sync_item` asks it before any fetch: an item past the source's retention, or one an
exclusion rule matches, is never fetched or written, and only its id, item time and
reason (`retention` or the rule id) are recorded in the sync state's `kept_out`. A rule
whose field comes with the text (an item's length) is decided before the write instead,
on what the fetch read (`Gate.check_fetched`). A rule saved during the turn is seen at the
next fetch or write (`recheck`, one point read of the rules version). Any read failing
stops the turn (`Blocked`) and the sync state reads `blocked`; no other code writes a
blocked status (docs/architecture/source-governance.md).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.knowledge.app import (
    attribution_optout,
    document_state,
    legal_holds,
    source_controls,
    source_rules,
    suppression,
)
from server.knowledge.domain import sources as domain
from server.knowledge.domain.attribution_optout import MEETING_MAP_KINDS, OptOut
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import (
    BLOCK_REASONS,
    HOLDS_UNREADABLE,
    OPTOUT_UNREADABLE,
    RETENTION_UNREADABLE,
    RULES_UNREADABLE,
    SUPPRESSION_UNREADABLE,
    Controls,
    ControlsUnreadable,
    utc_instant,
)
from server.knowledge.domain.source_fields import DATE_KEY
from server.knowledge.domain.source_rules import RuleSet, RulesUnreadable
from server.knowledge.domain.sources import GDRIVE_MIME_TYPES, KnowledgeSource
from server.knowledge.store import source_controls as store
from server.memory.domain.lineage import item_time_of

log = logging.getLogger(__name__)

PER_REASON = 500  # not a setting: bounds one source's stored sync state
TOTAL = 2000  # not a setting: bounds one source's stored sync state (~120 KB)
STALE_MAX = 200  # not a setting: stored copies a rule kept out at another revision, per source
RETENTION = "retention"
# Item metadata completed after the listing: Zoom's describe (topic, attendees), a Drive
# export's parse (attendees).
DESCRIBED_LATER = frozenset({"recording", "gdrive"})
# The kinds whose turn reads kept items (`_known_since`) and whose item reads the same
# while its item time does (a Drive file's modified time; a recording's transcript never
# changes): an item a rule keeps out at write is remembered, so the next listing skips it
# with no fetch. A chat thread's item time, its newest reply's, does not move on an edit.
REMEMBERED_AT_WRITE = frozenset({"recording", "gdrive"})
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
    checked: tuple[str, ...] = (RETENTION_UNREADABLE, HOLDS_UNREADABLE, RULES_UNREADABLE)
    rules: RuleSet | None = None  # None: no rule read (a gate built without them)
    rules_version: int = 0
    # The namespace's speaker suppression, read at turn start; None for a gate built
    # without it.
    suppressor: suppression.Suppressor | None = None
    # The namespace's attribution opt-out list, read at turn start by a source that writes
    # meeting maps; None for one that does not, or a gate built without it.
    optout: OptOut | None = None
    unchecked_now: dict[str, int] = field(default_factory=dict)  # rule id -> items written
    counted: set[str] = field(default_factory=set)  # item ids counted unchecked this turn
    # Item ids whose rules decided at write were counted unchecked this turn.
    counted_fetched: set[str] = field(default_factory=set)
    stale_before: dict[str, str] = field(default_factory=dict)  # the stored rule_stale
    rule_stale: dict[str, str] = field(default_factory=dict)  # address -> rule id
    written: set[str] = field(default_factory=set)  # addresses this turn stored a copy at

    def check(self, meta: ItemMeta, *, final: bool = True) -> str:
        """'' to fetch, else the reason it is kept out (`retention` or a rule id).
        `final` False: metadata completed later in the turn, so rules it cannot judge yet
        are not counted unchecked."""
        cutoff = self.controls.cutoff(self.now)
        if cutoff is not None and meta.item_time is not None and meta.item_time < cutoff:
            # An empty type (a Google Doc not fetched yet) is in scope only under `all`.
            if self.controls.in_scope(self.src.kind, meta.item_type):
                return RETENTION
            # A Drive file this source found to be a Meet export at this item time.
            if self._known(meta) == RETENTION:
                return RETENTION
        if self.rules is None:
            return ""
        if rule_id := self.rules.excludes(meta):
            return rule_id
        # Matched after describe or an export's parse, at this item time.
        if (known := self._known(meta)) and known != RETENTION and self.rules.active(known):
            return known
        if final and meta.item_id not in self.counted:
            self.counted.add(meta.item_id)  # once per item, however often it is checked
            for rule_id in self.rules.unchecked(meta):
                self.unchecked_now[rule_id] = self.unchecked_now.get(rule_id, 0) + 1
        return ""

    def check_fetched(self, meta: ItemMeta) -> str:
        """'' to write the fetched item `meta` (`source_rules.Fetched.onto`), else the rule
        that keeps it out now its text says what its listing could not; the caller records
        it, as for `check`. A rule decided only at write that `meta` still does not decide
        counts the item unchecked, once per item."""
        if self.rules is None:
            return ""
        if reason := self.rules.excludes(meta) or "":
            return reason
        if meta.item_id not in self.counted_fetched:
            self.counted_fetched.add(meta.item_id)
            for rule in self.rules.rules:
                if self.rules.at_write(rule) and self.rules.why_unchecked(rule, meta):
                    self.unchecked_now[rule.rule_id] = self.unchecked_now.get(rule.rule_id, 0) + 1
        return ""

    async def recheck(self, meta: ItemMeta) -> str:
        """'' to go on, else the rule that now keeps `meta` out: a rule saved during the
        turn is in force from its save. One point read; the rules again only when their
        version moved. RulesUnreadable propagates."""
        version = await source_rules.rules_version(self.src)
        if version == self.rules_version:
            return ""
        self.rules, self.rules_version = await source_rules.rules_of(self.src), version
        reason = self.check(meta, final=False)
        return reason if reason != RETENTION else ""

    def _known(self, meta: ItemMeta) -> str:
        # Both sides through utc_instant: the stored time came back from a DateTime64(3)
        # column, possibly naive; the listing's is aware and may carry microseconds.
        hit = self.known.get(meta.item_id)
        if hit is None or meta.item_time is None:
            return ""
        return hit[1] if hit[0] == utc_instant(meta.item_time) else ""

    def kept(self, reason: str, meta: ItemMeta, *, prior: Mapping[str, str] | None = None) -> None:
        """Record the item's id and item time in kept_out, within PER_REASON. A rule that
        keeps out an item whose stored copy it leaves served (`prior`) records the copy's
        address for governance to delete (`rule_stale`, within STALE_MAX)."""
        address = (prior or {}).get("source_uri", "")
        if address and reason != RETENTION and len(self.rule_stale) < STALE_MAX:
            self.rule_stale.setdefault(address, reason)
        ids = self.kept_now.setdefault(reason, {})
        if meta.item_id in ids:
            return
        if len(ids) >= PER_REASON:
            self.cut_now.add(reason)
            return
        ids[meta.item_id] = _iso(meta.item_time)

    def remember(
        self, reason: str, meta: ItemMeta, *, prior: Mapping[str, str] | None = None
    ) -> None:
        """An item read to recognize and kept out: a kept-items row, so the next listing
        skips it with no fetch while its item time is unchanged, and
        kept(reason, meta, prior=prior)."""
        if meta.item_time is not None:
            at = utc_instant(meta.item_time)
            self.known_new.append(store.kept_item_row(self.src, meta.item_id, at, reason))
            self.known[meta.item_id] = (at, reason)
        self.kept(reason, meta, prior=prior)

    def wrote(self, address: str) -> None:
        """A copy stored at `address` this turn. A note there named the copy it replaced,
        so the note goes, else governance would remove a copy no rule kept out; a note
        made after the write stays."""
        self.rule_stale.pop(address, None)
        self.written.add(address)

    def noted(self, address: str) -> bool:
        """Whether the copy at `address` is noted for governance to remove (`rule_stale`).
        A read that finds such a copy current writes it again rather than skip it, so the
        write's own check drops the note (`wrote`) or keeps it: an item edited back to the
        text its copy holds must not lose the copy."""
        return address in self.rule_stale or (
            address in self.stale_before and address not in self.written
        )

    def kind_state(self, *, whole: bool) -> dict[str, Any]:
        """{"kept_out": …, "kept_cut": […], "rule_stale": …, "kept_unchecked": …}: after a
        full, complete listing only this turn's, else merged with what is stored; reasons
        no longer in force dropped; PER_REASON and TOTAL bounds. `kept_cut` names the
        reasons whose ids a bound left out, so a count read from `kept_out` knows it is a
        lower bound. `rule_stale` keeps the stored entries of active rules beside this
        turn's, less the addresses the turn wrote a copy at since (absent when neither
        holds one); `kept_unchecked` is this turn's count per rule (absent on a source
        with no rule)."""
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
        out: dict[str, Any] = {
            "kept_out": {r: ids for r, ids in merged.items() if ids},
            "kept_cut": sorted(r for r in cut if r in live),
        }
        before = {a: r for a, r in self.stale_before.items() if a not in self.written}
        stale = {a: r for a, r in {**before, **self.rule_stale}.items() if r in live}
        if stale or self.stale_before:  # written when there is something to keep or clear
            out["rule_stale"] = dict(list(sorted(stale.items()))[:STALE_MAX])
        if self.rules is not None and self.rules.rules:
            unchecked = sorted(self.unchecked_now.items())
            out["kept_unchecked"] = {r: n for r, n in unchecked if r in live}
        return out

    def _in_force(self) -> set[str]:
        """The reasons that can still keep an item out."""
        live = {RETENTION} if self.controls.retention_days > 0 else set()
        return live | {r.rule_id for r in self.rules.rules} if self.rules is not None else live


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


def rule_stale_of(raw: object) -> dict[str, str]:
    """The stored rule_stale; anything else is dropped (governance rereads the head)."""
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str)}


async def open_gate(src: KnowledgeSource, state: Mapping[str, str]) -> Gate:
    """The turn's gate. Every read is attempted, so one turn reports every unreadable
    state; any → Blocked. The rules version is read before the rules: a rule saved
    between the two makes the first recheck read them again, harmlessly. The holds are
    those of where the documents live: a mirrored source's mirror reads only its
    namespace's source targets, never one naming an address of the namespace."""
    found: list[str] = []
    controls: Controls | None = None
    held: HeldSet | None = None
    rules: RuleSet | None = None
    version = 0
    try:
        controls = await source_controls.controls_for_turn(src)  # controls + acting changes
    except ControlsUnreadable as e:
        log.warning("source %s: retention unread: %s", src.source_id, e)
        found.append(RETENTION_UNREADABLE)
    try:
        held = await legal_holds.held_set(src.org, domain.home(src)[0])
    except HoldsUnreadable as e:
        log.warning("source %s: legal holds unread: %s", src.source_id, e)
        found.append(HOLDS_UNREADABLE)
    try:
        version = await source_rules.rules_version(src)
        rules = await source_rules.rules_of(src)
    except RulesUnreadable as e:
        log.warning("source %s: exclusion rules unread: %s", src.source_id, e)
        found.append(RULES_UNREADABLE)
    suppressor: suppression.Suppressor | None = None
    try:
        suppressor = await suppression.suppressor(src.org, src.namespace)
    except suppression.SuppressionUnreadable as e:
        log.warning("source %s: speaker suppression unread: %s", src.source_id, e)
        found.append(SUPPRESSION_UNREADABLE)
    checked: tuple[str, ...] = (
        RETENTION_UNREADABLE,
        HOLDS_UNREADABLE,
        RULES_UNREADABLE,
        SUPPRESSION_UNREADABLE,
    )
    optout: OptOut | None = None
    if src.kind in MEETING_MAP_KINDS:
        checked += (OPTOUT_UNREADABLE,)
        try:
            optout = await attribution_optout.read(src.org, src.namespace)
        except attribution_optout.OptOutUnreadable as e:
            log.warning("source %s: attribution opt-out unread: %s", src.source_id, e)
            found.append(OPTOUT_UNREADABLE)
    if found:
        raise Blocked(tuple(found), checked)
    assert controls is not None and held is not None and rules is not None  # else found
    assert suppressor is not None  # else found
    detail = domain.json_object(state.get("detail", ""))
    known = await _known_items(src, controls, rules, state)
    return Gate(
        src,
        controls,
        held,
        utc_now(),
        _kept(detail.get("kept_out")),
        known,
        _cut(detail.get("kept_cut")),
        checked=checked,
        rules=rules,
        rules_version=version,
        suppressor=suppressor,
        optout=optout,
        stale_before=rule_stale_of(detail.get("rule_stale")),
    )


def _known_since(
    src: KnowledgeSource, controls: Controls, rules: RuleSet, state: Mapping[str, str]
) -> tuple[bool, datetime | None]:
    """Whether the turn reads kept items, and from which item time. gdrive: with
    retention under `discussions`, a participant rule or a length rule, and a full
    listing coming (an incremental Drive listing names only files modified since the
    stamp, which no kept row recorded). recording: with a title, participant or length
    rule, every turn, the last ZOOM_LISTING_DAYS: those rules decide on `describe`'s
    answer or the transcript, and an incremental listing re-lists its last day."""
    # they import this module
    from server.knowledge.app import source_sync
    from server.knowledge.app.source_sync_recording import ZOOM_LISTING_DAYS

    kinds = {r.kind for r in rules.rules}
    if src.kind == "gdrive":
        wanted = (
            controls.retention_days > 0 and controls.retention_scope == "discussions"
        ) or bool(kinds & {"participant", "min_length"})
        return wanted and source_sync.full_listing_due(state), None
    if src.kind == "recording" and kinds & {"title_contains", "participant", "min_length"}:
        return True, utc_now() - timedelta(days=ZOOM_LISTING_DAYS)
    return False, None


async def _known_items(
    src: KnowledgeSource, controls: Controls, rules: RuleSet, state: Mapping[str, str]
) -> dict[str, tuple[datetime, str]]:
    """Kept items of the live source id, only when the turn can need them
    (`_known_since`). A failed read answers {} with one warning (the item is read again,
    never written)."""
    wanted, since = _known_since(src, controls, rules, state)
    if not wanted:
        return {}
    try:
        with sequential_reads():
            return await store.read_kept_items(
                src.org, src.namespace, src.name, src.source_id, since=since
            )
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


async def recheck(
    src: KnowledgeSource,
    f: Mapping[str, Any],
    uri: str,
    meta: ItemMeta | None = None,
    *,
    fetched: bool = False,
) -> str:
    """The sync's entry to `Gate.recheck`: '' outside a gate. `fetched`: `meta` holds what
    the fetch read (the check before a write), so once the version read has reloaded
    rules that moved, they decide what the listing could not (`Gate.check_fetched`). A
    rule that keeps such an item out, in either step, is recorded here, and remembered
    for a kind of REMEMBERED_AT_WRITE. The source's live copy at `uri` is noted for
    governance whatever its revision, where a listing's exclusion leaves a copy at the
    listed revision to the sweep (`stale_copy`): what the fetch read can differ from the
    copy at the same revision, since a chat thread's or day's revision, its newest
    message's time, does not move on an edit or a deleted message, and a wiki page read
    soon after an edit can share its stamp with a later one."""
    gate = current()
    if gate is None:
        return ""
    seen = meta or meta_of(src, f, uri)
    reason = await gate.recheck(seen)
    if not fetched:
        return reason
    if reason := reason or gate.check_fetched(seen):
        live = await _live_copy(src, uri)
        if src.kind in REMEMBERED_AT_WRITE:
            gate.remember(reason, seen, prior=live)
        else:
            gate.kept(reason, seen, prior=live)
    return reason


def stale_copy(f: Mapping[str, Any], prior: Mapping[str, str] | None) -> Mapping[str, str] | None:
    """The stored copy `prior` (its `source_uri` and `source_revision`) that a listing's
    exclusion of the item `f` leaves served, since no write replaces it: `Gate.kept` notes
    it for governance to remove (`rule_stale`). A copy at `f`'s revision is left to the
    rule's sweep, which judges it by itself."""
    if prior is None or prior["source_revision"] == str(f.get("modifiedTime") or ""):
        return None
    return prior


async def _live_copy(src: KnowledgeSource, uri: str) -> dict[str, str] | None:
    """The source's live copy at `uri`, as `Gate.kept` takes a stored copy; None when the
    address holds none, or another writer's. One head read, made only for a refused
    write."""
    head = (await document_state.head_facts(src.org, domain.home(src)[0], [uri])).get(uri)
    if head is None or head.deleted or domain.source_tag(src.name) not in head.tags:
        return None
    return {"source_uri": uri}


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
