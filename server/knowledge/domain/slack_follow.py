"""A Slack follow item's pure rules: which joined channels its patterns match, and how
each resolution of the channels the app is in moves the follow entries of the source's
sync state. No I/O.

A newly matched channel waits for its notice (`pending_notice`), and nothing of it is
read until an admin confirms the notice was posted in it (`confirm_channels`); it is then
read from the confirmation (`reading`). A channel the app left, or one gone private or
deleted, stops after ABSENT_LIMIT complete resolutions without it, its copies retired
(restorable); one the app rejoined is read again while the confirmed notice still reads as
it did, and one back from private waits for its notice again. One read that a pattern no
longer matches stops at once. A channel that waits for its notice, or that the follow
limit left out before it was read, is dropped instead, nothing of it read: when the app
left it, when a pattern no longer matches it, and a waiting one when it turned shared or
archived. Past the follow limit the channels left out are named (`follow_capped`), the
read ones keeping their places first, and a channel an older source of the workspace reads
is left to it (`overlap`). A read channel the limit left out that the listing shows
private or shared takes that status, so its copies are removed as a read one's. An entry
whose copies owe their privacy removal is kept until it is done. A resolution that failed
changes nothing, and its turn reads on only the read channels its listing showed
(`still_read`).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Final

from server.knowledge.domain.slack import (
    REMOVAL_CAUSE,
    STOPPED,
    channel_entry,
    channel_status,
    checked_entry,
)

ABSENT_LIMIT: Final = 2  # not a setting: complete resolutions without a channel before it stops
MAX_SKIPPED_NAMES: Final = 1000  # not a setting: the skipped names the sync state keeps
FOLLOW_STOPPED_KEPT: Final = 1000  # not a setting: stopped entries kept for a rejoin
# The states whose channel the follow item still follows.
FOLLOWED: Final = frozenset({"pending_notice", "reading", "follow_capped"})
# What a lookup of a channel whose copies are kept (`holds_copies`), missing from the
# listing, answered.
NOT_IN_CHANNEL: Final = "not_in_channel"  # the app left it
GONE: Final = "gone"  # private, shared or deleted: the privacy removal takes its copies
UNREAD: Final = "unread"  # nothing settled: it is not counted missing
# Who takes the follow limit's places first: the channels read, then the waiting ones, then
# the ones back after they stopped, then new ones. A lower limit leaves out a waiting
# channel, which reads nothing yet, before a read one.
_PLACE_GROUP: Final = {"reading": 0, "pending_notice": 1, "stopped": 2, "overlap": 2}


@dataclass(frozen=True, slots=True)
class Candidate:
    """A public channel the app is in, as the listing answered it."""

    channel_id: str
    name: str
    private: bool
    shared: bool
    archived: bool


@dataclass(frozen=True, slots=True)
class FollowItem:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @classmethod
    def of(cls, item: Mapping[str, Any]) -> FollowItem:
        return cls(tuple(item.get("include") or ()), tuple(item.get("exclude") or ()))


@dataclass(frozen=True, slots=True)
class Confirmation:
    """An admin's confirmation that a channel's notice was posted: when, and the SHA-256 of
    the notice it was given for."""

    at: str
    notice_sha256: str


@dataclass(frozen=True, slots=True)
class Resolution:
    # False: the resolution failed, and `entries` are the ones given.
    read: bool
    # Every follow entry after the resolution.
    entries: Mapping[str, Mapping[str, str]]
    # Channels that began to wait for their notice.
    pending: tuple[str, ...] = ()
    # Listed channels read this turn.
    reading: tuple[str, ...] = ()
    # Names of the channels past the follow limit, in name order, at most
    # MAX_SKIPPED_NAMES, and how many there are.
    capped: tuple[str, ...] = ()
    capped_count: int = 0
    # Names of the channels an older source reads.
    overlap: tuple[str, ...] = ()
    # Channels whose copies the follow item stopped holding, and those read again.
    retire: tuple[str, ...] = ()
    restore: tuple[str, ...] = ()
    # Channel id -> its new name.
    renamed: Mapping[str, str] = field(default_factory=dict)


def matches(name: str, follow: FollowItem) -> bool:
    """Whether a channel name is followed: an `include` pattern matches it (any name
    without one) and no `exclude` pattern does. `*` matches any run of characters, `?`
    one."""
    if follow.include and not any(fnmatchcase(name, g) for g in follow.include):
        return False
    return not any(fnmatchcase(name, g) for g in follow.exclude)


def confirmations(stored: Any) -> dict[str, Confirmation]:
    """The well-formed confirmations of a sync state's `follow_confirmed` map."""
    raw = stored if isinstance(stored, dict) else {}
    return {
        cid: Confirmation(c["at"], c["notice_sha256"])
        for cid, c in raw.items()
        if isinstance(c, dict)
        and isinstance(c.get("at"), str)
        and isinstance(c.get("notice_sha256"), str)
    }


def _settled(entry: Mapping[str, Any], confirmation: Confirmation | None) -> bool:
    """Whether a waiting channel was confirmed since it began to wait."""
    return confirmation is not None and confirmation.at >= str(entry.get("pending_since") or "")


def _for_notice(confirmation: Confirmation | None, notice_sha256: str) -> Confirmation | None:
    """The confirmation while it was given for the current notice (`notice_sha256`, ''
    when it was not built, which no confirmation names); else None."""
    if confirmation is not None and confirmation.notice_sha256 == notice_sha256 != "":
        return confirmation
    return None


def starting(
    entry: Mapping[str, Any], confirmation: Confirmation | None, notice_sha256: str
) -> Confirmation | None:
    """The confirmation that starts a waiting channel's reading: one given since it began
    to wait, for the current notice; None when it does not."""
    current = _for_notice(confirmation, notice_sha256)
    return current if _settled(entry, current) else None


def holds_copies(entry: Mapping[str, Any]) -> bool:
    """Whether the source keeps a followed channel's copies: it is read, or the follow
    limit left it out after it was read."""
    return entry["follow"] in ("reading", "follow_capped") and bool(entry["confirmed_at"])


def still_matches(entry: Mapping[str, Any], follow: FollowItem) -> bool:
    """Whether the `follow` patterns match a followed channel's entry by its name; one
    whose name no listing gave yet is matched until a resolution names it."""
    name = str(entry.get("name") or "")
    return not name or matches(name, follow)


def waits(
    entry: Mapping[str, Any],
    confirmation: Confirmation | None,
    follow: FollowItem,
    notice_sha256: str,
) -> bool:
    """The one rule every reader of the waiting channels applies; a channel the patterns
    no longer match waits for nothing, and a resolution that lists it drops it."""
    return (
        entry.get("follow") == "pending_notice"
        and still_matches(entry, follow)
        and starting(entry, confirmation, notice_sha256) is None
    )


def _waits_of(
    entries: Mapping[str, Any],
    confirmed: Mapping[str, Confirmation],
    follow: FollowItem,
    notice_sha256: str,
) -> list[tuple[str, str, str]]:
    """The channels of `entries` that wait for their notice (`waits`), each (since, id,
    name), in no order."""
    return [
        (str(e.get("pending_since") or ""), cid, str(e.get("name") or ""))
        for cid, e in entries.items()
        if isinstance(e, Mapping) and waits(e, confirmed.get(cid), follow, notice_sha256)
    ]


def pending_summary(
    entries: Mapping[str, Any],
    confirmed: Mapping[str, Confirmation],
    follow: FollowItem,
    notice_sha256: str,
    *,
    named: bool = True,
) -> tuple[int, dict[str, str]]:
    """The count of channels waiting for their notice (`waits`), and the one waiting
    longest as {id, name, since} ({} when none waits), or as {since} alone without
    `named`: a private channel's id and name never reach a namespace's viewers."""
    found = _waits_of(entries, confirmed, follow, notice_sha256)
    if not found:
        return 0, {}
    since, cid, name = min(found)
    return len(found), {"id": cid, "name": name, "since": since} if named else {"since": since}


def cleared_state() -> dict[str, Any]:
    """A sync state's follow keys as a source that holds no follow item keeps them, built
    new on each call so a caller may change them in place."""
    return {
        "follow_confirmed": {},
        "follow_resolved_at": "",
        "follow_read": "",
        "follow_skipped": [],
        "follow_skipped_count": 0,
        "follow_pending_count": 0,
        "follow_pending_oldest": {},
        "follow_lookup_cursor": "",
    }


def clear_follow_state(detail: dict[str, Any]) -> None:
    """Clear the follow keys `detail` holds: a turn that resolved the follow item before its
    removal and ended after it writes them back, and no later turn writes them."""
    detail.update((key, value) for key, value in cleared_state().items() if key in detail)


def confirmed_waiting(detail: Mapping[str, Any]) -> bool:
    """Whether a channel of a sync state's `detail` that waits for its notice was confirmed
    since it began to wait: only then does the current notice decide what `waiting`
    answers, so a reader builds the notice only then."""
    stored = detail.get("slack_channels")
    entries = stored if isinstance(stored, dict) else {}
    return any(
        isinstance(entry := entries.get(cid), dict)
        and entry.get("follow") == "pending_notice"
        and _settled(entry, confirmation)
        for cid, confirmation in confirmations(detail.get("follow_confirmed")).items()
    )


def waiting(
    detail: Mapping[str, Any], follow: FollowItem, notice_sha256: str
) -> list[tuple[str, str, str]]:
    """The channels of a sync state's `detail` waiting for their notice (`waits`), each
    (since, id, name), in no order: the lister orders them."""
    stored = detail.get("slack_channels")
    entries = stored if isinstance(stored, dict) else {}
    confirmed = confirmations(detail.get("follow_confirmed"))
    return _waits_of(entries, confirmed, follow, notice_sha256)


def resolve(
    candidates: Sequence[Candidate] | None,
    entries: Mapping[str, Mapping[str, str]],
    *,
    follow: FollowItem,
    explicit: frozenset[str],
    claimed: frozenset[str],
    cap: int,
    notice_sha256: str,
    private_allowed: bool,
    looked_up: Mapping[str, str],
    confirmed: Mapping[str, Confirmation],
    now: str,
) -> Resolution:
    """The follow entries after one resolution of the listing `candidates` (None: the
    resolution failed). `explicit` are the source's channel items, which read their channels
    themselves; `claimed` the channels an older source of the workspace holds; `looked_up`
    each missing reading channel's own answer (NOT_IN_CHANNEL, GONE or UNREAD);
    `confirmed` the source's confirmations, which no turn writes, each counted only when
    it names `notice_sha256`, the current notice's; `private_allowed` whether the source
    reads private channels; `now` ISO UTC to the second."""
    if candidates is None:
        return Resolution(read=False, entries=entries)
    out = {cid: channel_entry(e) for cid, e in entries.items() if cid not in explicit}
    listed = {c.channel_id: c for c in candidates}
    renamed = _seen(out, listed)
    matched = [c for c in candidates if c.channel_id not in explicit and matches(c.name, follow)]
    retire = _leave_unmatched(out, listed.keys() - {c.channel_id for c in matched})
    eligible = []
    for c in matched:
        if (private_allowed or not c.private) and not c.shared and not c.archived:
            eligible.append(c)
        elif c.channel_id in out:
            _turned(out, c, now, private_source=private_allowed)
    overlap, handed = _left_to_older(out, [c for c in eligible if c.channel_id in claimed], now)
    retire += handed
    places = sorted((c for c in eligible if c.channel_id not in claimed), key=_rank(out))
    pending, restore, capped = _place(out, places, cap, confirmed, notice_sha256, now)
    for cid in [cid for cid, e in out.items() if e["follow"] == "overlap"]:
        if cid not in overlap:
            _drop(out, cid)  # no longer listed, matched or held by an older source
    retire += _stop_absent(out, listed, looked_up)
    stopped = sorted(
        (e["followed_since"], cid)
        for cid, e in out.items()
        if e["follow"] == "stopped" and not _owes_removal(e)
    )
    for _, cid in stopped[: max(0, len(stopped) - FOLLOW_STOPPED_KEPT)]:
        del out[cid]
    return Resolution(
        read=True,
        entries=out,
        pending=tuple(pending),
        reading=tuple(cid for cid, e in out.items() if cid in listed and e["follow"] == "reading"),
        capped=tuple(capped[:MAX_SKIPPED_NAMES]),
        capped_count=len(capped),
        overlap=tuple(sorted(listed[cid].name for cid in overlap)),
        retire=tuple(retire),
        restore=tuple(restore),
        renamed=renamed,
    )


def still_read(
    entries: Mapping[str, Mapping[str, str]], listing: Sequence[Candidate], follow: FollowItem
) -> tuple[str, ...]:
    """The channels a turn whose resolution failed goes on reading: the ones read under a
    confirmation that the listing, complete or cut short, shows and the follow item still
    matches. Nothing new is read and nothing stops; an unlisted channel waits for a
    resolution that reads."""
    return tuple(
        c.channel_id
        for c in listing
        if (e := entries.get(c.channel_id)) is not None
        and e["follow"] == "reading"
        and e["status"] not in STOPPED
        and matches(c.name, follow)
    )


def _seen(out: dict[str, dict[str, Any]], listed: Mapping[str, Candidate]) -> dict[str, str]:
    """Reset the absence count of each listed entry and take its new name; the renamed."""
    renamed: dict[str, str] = {}
    for cid, e in out.items():
        if (c := listed.get(cid)) is not None:
            e["absent_resolutions"] = "0"
            if c.name and c.name != e["name"]:
                renamed[cid] = e["name"] = c.name
    return renamed


def _leave_unmatched(out: dict[str, dict[str, Any]], unmatched: Collection[str]) -> list[str]:
    """Each followed channel listed that a pattern no longer matches leaves the follow
    item at this resolution: one whose copies are kept stops, and any other is dropped
    (`_drop`); the stopped, whose copies are retired."""
    retire = []
    for cid in [cid for cid, e in out.items() if cid in unmatched and e["follow"] in FOLLOWED]:
        if holds_copies(out[cid]):
            out[cid]["follow"] = "stopped"
            retire.append(cid)
        else:
            _drop(out, cid)
    return retire


def _turned(
    out: dict[str, dict[str, Any]], c: Candidate, now: str, *, private_source: bool
) -> None:
    """A followed channel the listing shows private (on a source of public channels),
    shared or archived. A waiting one leaves the follow item, nothing of it read
    (`_drop`). A read one is left to the channel check, which reads it; one the follow
    limit left out after it was read, which no check reads, takes the listing's status
    here as the check of the source (`private_source`) would give it, so the privacy
    removal takes its copies as a read one's. A status that stopped the channel is kept,
    as the check keeps it."""
    entry = out[c.channel_id]
    if entry["follow"] == "pending_notice":
        _drop(out, c.channel_id)
    elif (
        entry["follow"] == "follow_capped"
        and holds_copies(entry)
        and entry["status"] not in STOPPED
    ):
        status = channel_status(
            private=c.private,
            external=c.shared,
            archived=c.archived,
            member=True,
            private_source=private_source,
        )
        out[c.channel_id] = checked_entry(entry, status, c.name, now)


def _left_to_older(
    out: dict[str, dict[str, Any]], claimed: Sequence[Candidate], now: str
) -> tuple[list[str], list[str]]:
    """Mark each matched channel an older source holds `overlap`; the marked, and those
    whose copies were kept, which are retired."""
    retire = []
    for c in claimed:
        prior = out.get(c.channel_id)
        if prior is not None and holds_copies(prior):
            retire.append(c.channel_id)
        since = (prior or {}).get("followed_since") or now
        out[c.channel_id] = channel_entry(
            prior, name=c.name, follow="overlap", followed_since=since
        )
    return [c.channel_id for c in claimed], retire


def _place(
    out: dict[str, dict[str, Any]],
    places: Sequence[Candidate],
    cap: int,
    confirmed: Mapping[str, Confirmation],
    notice_sha256: str,
    now: str,
) -> tuple[list[str], list[str], list[str]]:
    """Give the first `cap` of `places` their entries (`_placed`) and mark the rest
    `follow_capped`; the channels that began to wait, the ones read again, and the names
    of the capped, sorted."""
    pending: list[str] = []
    restore: list[str] = []
    capped: list[str] = []
    for n, c in enumerate(places):
        prior = out.get(c.channel_id)
        if n >= cap:
            since = (prior or {}).get("followed_since") or now
            out[c.channel_id] = channel_entry(
                prior, name=c.name, follow="follow_capped", followed_since=since
            )
            capped.append(c.name)
            continue
        entry, moved = _placed(prior, c.name, confirmed.get(c.channel_id), notice_sha256, now)
        out[c.channel_id] = entry
        if moved == "pending":
            pending.append(c.channel_id)
        elif moved == "restore":
            restore.append(c.channel_id)
    return pending, restore, sorted(capped)


def _stop_absent(
    out: dict[str, dict[str, Any]], listed: Mapping[str, Candidate], looked_up: Mapping[str, str]
) -> list[str]:
    """Count each followed channel the listing missed (`_absent`): at ABSENT_LIMIT one whose
    copies are kept stops, and any other is dropped (`_drop`); the stopped."""
    retire = []
    for cid, e in list(out.items()):
        if cid not in listed and _absent(e, looked_up.get(cid, UNREAD)):
            if holds_copies(e):
                e["follow"] = "stopped"
                retire.append(cid)
            else:
                _drop(out, cid)
    return retire


def _drop(out: dict[str, dict[str, Any]], cid: str) -> None:
    """Drop the entry of a followed channel the source holds no copies of: one waiting,
    left out before it was read, or an older source's. One whose copies, read before it
    turned private, shared or was deleted, still owe their privacy removal stops instead,
    so the removal goes on."""
    if _owes_removal(out[cid]):
        out[cid]["follow"] = "stopped"
    else:
        del out[cid]


def _owes_removal(entry: Mapping[str, Any]) -> bool:
    """Whether a channel's copies still owe the privacy removal its status calls for: its
    entry is kept until the removal is done, or the copies would be retired instead."""
    return entry["status"] in REMOVAL_CAUSE and entry["removal"] != "done"


def _rank(entries: Mapping[str, Mapping[str, str]]) -> Callable[[Candidate], tuple[int, str, str]]:
    """The order channels take the follow limit's places in (`_PLACE_GROUP`), each group
    by name."""

    def rank(c: Candidate) -> tuple[int, str, str]:
        entry = entries.get(c.channel_id)
        return _PLACE_GROUP.get(entry["follow"] if entry else "", 3), c.name, c.channel_id

    return rank


def _placed(
    prior: dict[str, Any] | None,
    name: str,
    conf: Confirmation | None,
    notice_sha256: str,
    now: str,
) -> tuple[dict[str, Any], str]:
    """A channel's entry once it holds a place, and how it moved: `pending`, `restore`,
    or '' (it stays, or a confirmation starts its reading). A confirmation counts only
    for the current notice (`notice_sha256`)."""
    if prior is None:
        return _waiting(None, name, now), "pending"
    state = prior["follow"]
    current = _for_notice(conf, notice_sha256)
    if prior["status"] in REMOVAL_CAUSE and state != "pending_notice":
        # It was private, shared or gone: its audience changed, so its members are told again.
        return _waiting(prior, name, now), "pending"
    if state == "reading":
        return prior, ""
    if state == "pending_notice":
        if not _settled(prior, conf):
            return prior, ""
        if current is not None:
            return _confirmed(prior, name, current), ""
        # Confirmed for a notice that changed since: it waits for the current one.
        return _waiting(prior, name, now), "pending"
    if state == "follow_capped" and prior["confirmed_at"] and current is not None:
        # Read before the limit left it out; its copies were kept, and so is its walk.
        return channel_entry(prior, follow="reading"), ""
    if state in ("stopped", "overlap") and current is not None:
        return _confirmed(prior, name, current), "restore"
    return _waiting(prior, name, now), "pending"


def _waiting(prior: dict[str, Any] | None, name: str, now: str) -> dict[str, Any]:
    since = (prior or {}).get("followed_since") or now
    return channel_entry(
        prior,
        name=name,
        follow="pending_notice",
        followed_since=since,
        pending_since=now,
        absent_resolutions="0",
    )


def _confirmed(prior: dict[str, Any], name: str, conf: Confirmation) -> dict[str, Any]:
    """A channel read from its confirmation: a fresh entry, its walk starting over."""
    return channel_entry(
        read_from=conf.at,
        name=name,
        follow="reading",
        followed_since=prior["followed_since"],
        confirmed_at=conf.at,
        notice_sha256=conf.notice_sha256,
    )


def _absent(entry: dict[str, Any], answer: str) -> bool:
    """Count a resolution that missed a followed channel: one whose copies are kept only
    when its own lookup says the app left it or it is gone, any other by the listing
    alone. True at ABSENT_LIMIT."""
    if entry["follow"] not in FOLLOWED or (holds_copies(entry) and answer == UNREAD):
        return False
    raw = entry["absent_resolutions"]
    absent = (int(raw) if raw.isdecimal() else 0) + 1
    entry["absent_resolutions"] = str(absent)
    return absent >= ABSENT_LIMIT


__all__ = [
    "ABSENT_LIMIT",
    "FOLLOWED",
    "FOLLOW_STOPPED_KEPT",
    "GONE",
    "MAX_SKIPPED_NAMES",
    "NOT_IN_CHANNEL",
    "UNREAD",
    "Candidate",
    "Confirmation",
    "FollowItem",
    "Resolution",
    "confirmations",
    "confirmed_waiting",
    "holds_copies",
    "matches",
    "pending_summary",
    "resolve",
    "starting",
    "still_matches",
    "still_read",
    "waiting",
    "waits",
]
