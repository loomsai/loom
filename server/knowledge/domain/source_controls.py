"""A source's retention controls and the changes that delete its stored documents
(docs/architecture/source-governance.md): decoding, the partial-update merge, the preview
hash, the blocked reasons and the governance row's merge. Pure: no I/O.

A stored row that does not decode is `ControlsUnreadable`, never the defaults: a reader
taking it for "no retention" would fetch and keep what an admin asked to delete.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from server.core.errors import BadConfigError
from server.memory.domain.lineage import ITEM_TYPES

# The migration that creates the controls tables; tests/unit/test_source_controls.py ties
# it to the file.
SOURCE_CONTROLS_MIGRATION = 254
MAX_RETENTION_DAYS = 36500  # not a setting: the wire contract, as namespace and org retention
PENDING_DELAY = timedelta(hours=1)  # not a setting: the wire contract (a person may cancel)
PREVIEW_TTL = timedelta(hours=1)  # not a setting: the wire contract
PREVIEW_BUCKET = timedelta(minutes=5)  # not a setting: how finely a preview's as_of is kept
SCOPES = ("discussions", "all")
DISCUSSION_TYPES = frozenset({"meeting_transcript", "slack_thread", "slack_channel_day"})
ALL_DISCUSSIONS = frozenset({"recording", "slack"})  # every item of these is a discussion
NO_TRANSCRIPTS = frozenset({"notion", "linear"})  # retention there names `all` explicitly
FOLLOWS_ALWAYS = frozenset({"gdrive", "notion", "linear", "slack"})  # retire on evidence anyway
# The kinds whose turn feeds every listed item to the gate before its fetch.
RETENTION_KINDS = frozenset({"recording", "gdrive", "notion", "linear"})
# The kinds whose turn applies `optout_reaction`.
REACTION_KINDS: frozenset[str] = frozenset()
# What a change's `next` sets; any other key (a later build's) is not a control.
APPLIED_FIELDS = ("retention_days", "retention_scope", "follow_store")
CHANGE_CAUSES = ("retention", "rule", "store_check")
CHANGE_STATES = ("pending", "cancelled", "applied")
RETENTION_CAUSES = frozenset({"retention", "store_check"})  # "the" retention entry of a source
ACTING_STATES = ("pending", "applied")  # the change rows a sync turn or a pass acts on
# not a setting: applied rows the pass and the gate read; one day past the governance
# worker's SETTLE_AFTER, so an applied change settles with its row.
CHANGES_WINDOW = timedelta(days=9)
KIND_NAMES = {
    "slack": "Slack",
    "gdrive": "Google Drive",
    "notion": "Notion",
    "linear": "Linear",
    "recording": "Zoom",
}

RETENTION_UNREADABLE = "retention_unreadable"
RULES_UNREADABLE = "exclusion_rules_unreadable"
HOLDS_UNREADABLE = "holds_unreadable"
SUPPRESSION_UNREADABLE = "suppression_unreadable"
# Display priority: the first present is the one shown.
BLOCK_REASONS = (RETENTION_UNREADABLE, RULES_UNREADABLE, HOLDS_UNREADABLE, SUPPRESSION_UNREADABLE)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class ControlsUnreadable(ValueError):
    """A stored controls or change row this build does not read."""


def utc_instant(at: datetime) -> datetime:
    """`at` as an aware UTC time cut to the millisecond, the precision of a DateTime64(3)
    column: a naive value is UTC (Loom's convention, server/core/ch.py marks naive times
    UTC on insert), so one instant compares equal however it was read or built."""
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def not_governable(name: str) -> BadConfigError:
    return BadConfigError(
        "Retention, rules and legal holds apply to a source whose copies live in the "
        f"namespace; source {name!r} keeps its copies elsewhere.",
        reason="not_governable",
    )


def kind_not_ready(kind: str) -> BadConfigError:
    """Retention or a rule on a kind whose turn does not feed the gate yet."""
    return BadConfigError(
        f"This Loom version does not apply retention or exclusion rules to "
        f"{KIND_NAMES.get(kind, kind)} sources yet.",
        reason="kind_not_ready",
    )


@dataclass(frozen=True, slots=True)
class Controls:
    source_id: str
    retention_days: int = 0
    retention_scope: str = "all"  # resolved: never '' (`resolve_scope`)
    follow_store: bool = False
    recording_links: bool = False
    optout_reaction: str = ""

    def cutoff(self, now: datetime) -> datetime | None:
        """Item times strictly before it are past retention; None without retention."""
        return now - timedelta(days=self.retention_days) if self.retention_days > 0 else None

    def in_scope(self, kind: str, item_type: str) -> bool:
        """An empty item type (a Drive file not fetched yet) is in scope only under `all`."""
        if self.retention_scope == "all" or kind in ALL_DISCUSSIONS:
            return True
        return item_type in DISCUSSION_TYPES

    def retention_values(self) -> dict[str, Any]:
        """A pending change's `previous` and `next`."""
        return {"retention_days": self.retention_days, "retention_scope": self.retention_scope}


def resolve_scope(kind: str, raw: str) -> str:
    """The stored scope, else the kind's default (`discussions` for gdrive, `all` elsewhere)."""
    return raw or ("discussions" if kind == "gdrive" else "all")


def defaults(kind: str, source_id: str) -> Controls:
    return Controls(source_id=source_id, retention_scope=resolve_scope(kind, ""))


class StoredControls(NamedTuple):
    controls: Controls
    raw_scope: str  # '' when no call sent a scope: notion and linear need an explicit `all`
    version: int = 0  # the row's version; 0 with no row of the live source id


def decode_controls(row: Mapping[str, Any], *, kind: str, source_id: str) -> StoredControls:
    """A row of another source id answers the defaults. ControlsUnreadable for a value this
    build does not write or a control it does not apply to the kind."""
    if str(row.get("source_id") or "") != source_id:
        return StoredControls(defaults(kind, source_id), "")
    try:
        days = int(row["retention_days"])
        raw = str(row["retention_scope"] or "")
        follow = int(row["follow_store"])
        links = int(row["recording_links"])
        reaction = str(row["optout_reaction"] or "")
        version = int(row["version"])
    except (KeyError, TypeError, ValueError):
        raise ControlsUnreadable("a column is missing or not its type") from None
    if not 0 <= days <= MAX_RETENTION_DAYS or raw not in ("", *SCOPES):
        raise ControlsUnreadable("retention out of range")
    if days > 0 and kind not in RETENTION_KINDS:
        raise ControlsUnreadable("retention on a kind this build does not gate")
    if follow not in (0, 1) or links not in (0, 1) or (follow and kind in FOLLOWS_ALWAYS):
        raise ControlsUnreadable("a switch out of range")
    if len(reaction) > 100:
        raise ControlsUnreadable("a reaction name past its bound")
    if reaction and kind not in REACTION_KINDS:
        raise ControlsUnreadable("an opt-out reaction on a kind this build does not apply")
    controls = Controls(
        source_id, days, resolve_scope(kind, raw), bool(follow), bool(links), reaction
    )
    return StoredControls(controls, raw, version)


@dataclass(frozen=True, slots=True)
class RetentionRequest:
    retention_days: int | None = None
    retention_scope: str | None = None


def merge(kind: str, stored: StoredControls, request: RetentionRequest) -> Controls:
    """Partial update: an omitted field keeps its value. BadConfigError (`detail.reason`)."""
    before = stored.controls
    days = before.retention_days if request.retention_days is None else request.retention_days
    explicit = request.retention_scope or stored.raw_scope
    scope = request.retention_scope or before.retention_scope
    if not 0 <= days <= MAX_RETENTION_DAYS:  # the model bounds it too; kept for add's path
        raise BadConfigError(f"retention_days: 0 to {MAX_RETENTION_DAYS}", reason="out_of_range")
    if kind in NO_TRANSCRIPTS and days > 0 and explicit != "all":
        raise BadConfigError(
            "This source holds no meeting transcripts: send retention_scope 'all' to apply "
            "retention to every document.",
            reason="scope_required",
        )
    return replace(before, retention_days=days, retention_scope=scope)


@dataclass(frozen=True, slots=True)
class Change:
    change_id: str
    source_id: str
    cause: str  # CHANGE_CAUSES
    rule_id: str
    state: str  # CHANGE_STATES
    deletes_at: datetime
    documents: int
    by_type: Mapping[str, int]  # every key of ITEM_TYPES present
    previous: Mapping[str, Any]
    next: Mapping[str, Any]
    confirmed_by: str
    created_at: datetime
    changed_at: datetime

    def wire_cause(self, *, admin: bool) -> str:
        """retention, store_check, or rule:<id> (`rule` alone for a non-admin)."""
        if self.cause != "rule":
            return self.cause
        return f"rule:{self.rule_id}" if admin else "rule"


def _object(raw: Any) -> dict[str, Any]:
    value = json.loads(raw) if isinstance(raw, str | bytes) else raw
    if not isinstance(value, dict):
        raise ControlsUnreadable("a JSON column is not an object")
    return value


def _time(raw: Any) -> datetime:
    if not isinstance(raw, datetime):
        raise ControlsUnreadable("a time column is not a time")
    return utc_instant(raw)


def _check_values(values: Mapping[str, Any]) -> None:
    """The APPLIED_FIELDS of a change's `previous` or `next` that decode_controls would
    refuse; other keys are kept as stored and never applied."""
    days = values.get("retention_days")
    if "retention_days" in values and (
        isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= MAX_RETENTION_DAYS
    ):
        raise ControlsUnreadable("retention_days out of range")
    if "retention_scope" in values and values["retention_scope"] not in SCOPES:
        raise ControlsUnreadable("retention_scope out of range")
    if "follow_store" in values and not isinstance(values["follow_store"], bool):
        raise ControlsUnreadable("follow_store is not a switch")


def decode_change(row: Mapping[str, Any]) -> Change:
    """One change row; ControlsUnreadable for an unknown cause or state, a JSON column that
    is not an object, a `by_type` key outside ITEM_TYPES or a count that is not one, or a
    value of APPLIED_FIELDS this build would not store."""
    try:
        cause, state = str(row["cause"]), str(row["state"])
        by_type = _object(row["by_type"])
        previous, next_ = _object(row["previous"]), _object(row["next"])
        documents = int(row["documents"])
        times = (_time(row["deletes_at"]), _time(row["created_at"]), _time(row["changed_at"]))
        change_id, source_id = str(row["change_id"]), str(row["source_id"])
        rule_id, confirmed_by = str(row.get("rule_id") or ""), str(row.get("confirmed_by") or "")
    except (KeyError, TypeError, ValueError):
        raise ControlsUnreadable("a column is missing or not its type") from None
    if cause not in CHANGE_CAUSES or state not in CHANGE_STATES:
        raise ControlsUnreadable("an unknown cause or state")
    if any(
        k not in ITEM_TYPES or isinstance(v, bool) or not isinstance(v, int)
        for k, v in by_type.items()
    ):
        raise ControlsUnreadable("by_type names an unknown item type or a count that is not one")
    _check_values(previous)
    _check_values(next_)
    return Change(
        change_id=change_id,
        source_id=source_id,
        cause=cause,
        rule_id=rule_id,
        state=state,
        deletes_at=times[0],
        documents=documents,
        by_type={t: int(by_type.get(t, 0)) for t in ITEM_TYPES},
        previous=previous,
        next=next_,
        confirmed_by=confirmed_by,
        created_at=times[1],
        changed_at=times[2],
    )


def decode_acting(rows: Iterable[Mapping[str, Any]], source_id: str) -> list[Change]:
    """The rows of `source_id` (others ignored) through decode_change; ControlsUnreadable at
    the first that does not decode. The one judge of `retention_unreadable` for both of its
    writers: the sync gate (on the acting rows it reads) and governance step 1."""
    return [decode_change(r) for r in rows if str(r.get("source_id") or "") == source_id]


def applied(now: StoredControls, change: Change) -> Controls:
    """The stored controls with the APPLIED_FIELDS of `change.next` replaced; the switches
    a later build applies keep what is stored (a build applies a change a later one
    opened)."""
    return replace(now.controls, **{k: v for k, v in change.next.items() if k in APPLIED_FIELDS})


def by_type_of(item_types: Iterable[str]) -> dict[str, int]:
    """Counts over ITEM_TYPES, zeros included, in order."""
    counts = dict.fromkeys(ITEM_TYPES, 0)
    for t in item_types:
        if t in counts:
            counts[t] += 1
    return counts


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def restored_sentence(change: Change, *, rule_label: str = "") -> str:
    """What a cancel of `change` keeps, as a sentence."""
    if change.cause == "store_check":
        return "Loom keeps transcripts Zoom deleted, as before."
    if change.cause == "rule":
        return f"The rule {rule_label!r} is removed."
    days = change.previous.get("retention_days")
    if isinstance(days, int) and not isinstance(days, bool) and days > 0:
        return f"Retention goes back to {_days(days)}."
    return "Retention goes back to none."


UNREADABLE_RESTORED = (
    "A change Loom couldn't read was cancelled; nothing it would have deleted is deleted."
)


def bucket_of(at: datetime) -> datetime:
    """`at` rounded down to PREVIEW_BUCKET (UTC): a preview's as_of."""
    step = int(PREVIEW_BUCKET.total_seconds())
    return _EPOCH + timedelta(seconds=int(utc_instant(at).timestamp()) // step * step)


def live_buckets(now: datetime) -> list[datetime]:
    """Newest first: bucket_of(now) and each earlier bucket whose preview has not expired."""
    out: list[datetime] = []
    b = bucket_of(now)
    while b + PREVIEW_TTL > now:
        out.append(b)
        b -= PREVIEW_BUCKET
    return out


def _as_of_text(as_of: datetime) -> str:
    return utc_instant(as_of).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def digest_sorted(values: Mapping[str, Any], as_of: datetime, sorted_uris: Sequence[bytes]) -> str:
    """The preview hash over presorted, unique, encoded addresses: one join, one digest."""
    body = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    parts = (b"loom-source-preview:v1\n", body, b"\n", _as_of_text(as_of).encode(), b"\n")
    return hashlib.sha256(b"".join([*parts, b"\n".join(sorted_uris), b"\n"])).hexdigest()


def preview_sha256(values: Mapping[str, Any], as_of: datetime, uris: Sequence[str]) -> str:
    """The hash a confirming call sends: the change's values, the preview's as_of and the
    addresses it deletes, in any order and with duplicates."""
    return digest_sorted(values, as_of, [u.encode() for u in sorted(set(uris))])


class Item(NamedTuple):
    uri: str
    item_time: datetime | None
    item_type: str


def newly_eligible(item: Item, kind: str, before: Controls, after: Controls, at: datetime) -> bool:
    """Past `after`'s retention at `at` and in its scope, and not already past `before`'s;
    an item with no item time never counts."""
    if item.item_time is None:
        return False
    after_cut, before_cut = after.cutoff(at), before.cutoff(at)
    if after_cut is None or not after.in_scope(kind, item.item_type) or item.item_time >= after_cut:
        return False
    return not (
        before_cut is not None
        and before.in_scope(kind, item.item_type)
        and item.item_time < before_cut
    )


def would_delete(
    items: Iterable[Item], kind: str, before: Controls, after: Controls, at: datetime
) -> list[Item]:
    """The items the change from `before` to `after` deletes at `at`, in address order."""
    return sorted(
        (i for i in items if newly_eligible(i, kind, before, after, at)), key=lambda i: i.uri
    )


def merge_blocked(stored: object, *, checked: Iterable[str], found: Iterable[str]) -> list[str]:
    """Checked-and-readable reasons leave, found ones stay or join, unchecked ones are
    kept as stored. Unknown stored values are dropped."""
    before = {r for r in stored if r in BLOCK_REASONS} if isinstance(stored, list) else set()
    after = (before - set(checked)) | set(found)
    return [r for r in BLOCK_REASONS if r in after]


def new_pass_id() -> str:
    return "p_" + uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------------------
# The governance row: one `loom.code_index_state` row per source,
# `knowledge_source_governance:<name>`, its `state_value` the source id it was written for.
# ---------------------------------------------------------------------------------------

GOVERNANCE_KEY_PREFIX = "knowledge_source_governance:"
COUNT_KEYS = ("retention_pending", "retention_pending_held", "retention_unknown_time")


@dataclass(frozen=True, slots=True)
class StateDelta:
    """What one writer changes in a governance row; the defaults change nothing."""

    add_unsettled: tuple[str, ...] = ()
    drop_unsettled: tuple[str, ...] = ()
    counts: Mapping[str, int] | None = None  # replaces `counts` when given
    pass_at: datetime | None = None
    more: bool | None = None
    blocked: tuple[str, ...] | None = None  # governance's finding, replaced when given
    swept_add: tuple[str, ...] = ()
    swept_drop: tuple[str, ...] = ()  # rules no longer active
    cursor_set: Mapping[str, str] = field(default_factory=dict)
    cursor_drop: tuple[str, ...] = ()
    rule_removed_add: Mapping[str, int] = field(default_factory=dict)  # added to stored counts
    retention_after: Mapping[str, Any] | None = None  # replaces when given; {} drops
    reset: bool = False  # a source's removal: every field but `unsettled` emptied

    def __post_init__(self) -> None:
        for name in ("add_unsettled", "drop_unsettled", "swept_add", "swept_drop", "cursor_drop"):
            if isinstance(getattr(self, name), str):
                raise TypeError(f"{name} takes a sequence of ids, not one string")


def _strings(raw: Any) -> list[str]:
    return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []


def unsettled_of(detail: Mapping[str, Any]) -> list[str]:
    return _strings(detail.get("unsettled"))


def apply_state_delta(
    stored: Mapping[str, Any] | None, stored_id: str, source_id: str, delta: StateDelta
) -> dict[str, Any]:
    """The governance row `delta` leaves. A row of another source id (or one that does not
    decode) starts empty except its `unsettled` ids; unsettled = stored + added - dropped,
    in first-seen order."""
    row = stored if isinstance(stored, Mapping) else {}
    own = dict(row) if stored_id == source_id and not delta.reset else {}
    dropped = set(delta.drop_unsettled)
    unsettled = list(
        dict.fromkeys(x for x in [*unsettled_of(row), *delta.add_unsettled] if x not in dropped)
    )
    out = {k: v for k, v in own.items() if k not in ("v", "unsettled")}
    if delta.counts is not None:
        out["counts"] = {k: int(v) for k, v in delta.counts.items()}
    if delta.pass_at is not None:
        out["pass_at"] = utc_instant(delta.pass_at).isoformat()
    if delta.more is not None:
        out["more"] = delta.more
    if delta.blocked is not None:
        out["blocked"] = list(delta.blocked)
    if delta.swept_add or delta.swept_drop:
        swept = [r for r in _strings(out.get("swept_rules")) if r not in delta.swept_drop]
        out["swept_rules"] = list(dict.fromkeys([*swept, *delta.swept_add]))
    if delta.cursor_set or delta.cursor_drop:
        kept = out.get("sweep_cursor")
        cursor: dict[str, Any] = kept if isinstance(kept, dict) else {}
        cursor = {k: v for k, v in cursor.items() if k not in delta.cursor_drop}
        out["sweep_cursor"] = {**cursor, **delta.cursor_set}
    if delta.rule_removed_add:
        removed = out.get("rule_removed")
        counted: dict[str, Any] = removed if isinstance(removed, dict) else {}
        counted = {k: v for k, v in counted.items() if isinstance(v, int)}
        for rule, n in delta.rule_removed_add.items():
            counted[rule] = counted.get(rule, 0) + n
        out["rule_removed"] = counted
    if delta.retention_after is not None:
        out.pop("retention_after", None)
        if delta.retention_after:
            out["retention_after"] = dict(delta.retention_after)
    return {"v": 1, **out, "unsettled": unsettled}


def counts_of(detail: Mapping[str, Any]) -> dict[str, int]:
    """The governance row's counts, each 0 when absent or not a count."""
    raw = detail.get("counts")
    raw = raw if isinstance(raw, dict) else {}
    return {
        k: v if isinstance(v := raw.get(k), int) and not isinstance(v, bool) else 0
        for k in COUNT_KEYS
    }


def retention_after_of(detail: Mapping[str, Any], version: int) -> tuple[datetime, str] | None:
    """Where the retention leg stopped, when it read under the controls `version`; None
    when the row holds none, or one of other controls."""
    raw = detail.get("retention_after")
    if not isinstance(raw, dict) or raw.get("version") != version:
        return None
    try:
        at = datetime.fromisoformat(str(raw["time"]))
    except (KeyError, ValueError):
        return None
    uri = raw.get("uri")
    return (utc_instant(at), uri) if isinstance(uri, str) else None


def after_value(after: tuple[datetime, str], version: int) -> dict[str, Any]:
    """`retention_after` as a governance row stores it."""
    return {"time": utc_instant(after[0]).isoformat(), "uri": after[1], "version": version}


def epoch_after() -> tuple[datetime, str]:
    return _EPOCH, ""
