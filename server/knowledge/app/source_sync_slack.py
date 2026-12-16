"""One sync turn of a `slack` source: its threads and channel-days are written with turn
maps and permalinks and follow Slack's edits, deletions and channel changes
(docs/architecture/document-sources.md, "A Slack source").

The token's scopes are checked first (`slack.auth_test`), then its workspace against the
source's, the legal holds, the exclusion list, and each channel's status: a stopped one
(private, shared with another organisation, deleted, or the app removed from it) is never
looked up again until it is read again, and a private, shared or deleted one has its
documents removed (`privacy_remove`, held ones deferred). Each readable channel then has
two legs, each listing whole UTC days of its history, newest first:

- leg 1 lists today and the two days before every turn, so a message, thread or day of
  the last two days that was posted, edited or deleted is followed at the next turn;
- leg 2, the walk, lists every day before today down to the read floor (or the oldest
  stored day after a Read again) once a day, resumable at day boundaries; a day whose
  messages alone fill a listing's pages is given up as too large.

A thread parent whose replies changed is fetched again and written as a thread; a day's
unthreaded messages are written as one channel-day. A reply edit is the one change
history does not show: two rounds re-read the stored threads with replies (`_recheck`),
the recent ones within 20 hours and the older within 7 days, paced by the measured
spacing of the turns. A document is removed as `store_deleted` only on two Slack
answers; a channel-day whose messages all got their first reply moved into its threads
and is retired, not removed. A rewrite that lost content queues a purge of the older
versions within the hour. The turn's Slack calls use at most `SLACK_TURN_SHARE` of the
pass's start window; one channel's failure ends only its legs, and the turn's state is
written however it ends.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from server.clients import slack
from server.code.app.index.pass_budget import PassBudget
from server.core import leases
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import ChecksRequiredError, ValidationError
from server.core.hashing import sha256_text
from server.core.ttl_cache import TtlCache
from server.knowledge.app import (
    discussion_writes,
    document_removals,
    document_state,
    legal_holds,
    slack_sources,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.discussion import DiscussionItem
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.slack import ADDRESS_PREFIX, Person, Rendered
from server.knowledge.domain.source_exclusions import UNREADABLE as EXCLUSIONS_UNREADABLE
from server.knowledge.domain.source_exclusions import ExclusionsUnreadable
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, home, json_object
from server.knowledge.store import discussion_turns, document_purge, documents
from server.knowledge.store import sources as store
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_sync")

APP_CHANNEL_PAGES = 5  # not a setting: users.conversations pages a channel check reads
MAX_WAIT_S = 3600  # not a setting: the longest Retry-After honoured
HISTORY_PAGES_PER_CHANNEL = 20  # not a setting: one listing of one channel (≈ 20,000 messages)
SLACK_TURN_SHARE = 0.25  # not a setting: share of the pass's start window a turn's calls use
RECENT_SHARE_LEFT = 0.5  # not a setting: channel check and leg 1 stop with half the share left
WALK_SHARE_LEFT = 0.25  # not a setting: the rotation stops with a quarter left for the walks
RECHECK_PER_TURN = 60  # not a setting: thread re-reads a turn (72 s paced)
RECENT_S = 7 * 86400  # not a setting: a thread with a younger last message is recent
RECHECK_ROUND_S = 20 * 3600  # not a setting: the recent round's target, measured time
RECHECK_OLD_ROUND_S = 7 * 86400  # not a setting: the older round's target
RECHECK_OLD_MIN = 5  # not a setting: older threads re-read each turn at least
RECHECK_MARKS = 24  # not a setting: cursor marks a round keeps
REWRITE_MIN_S = 3600  # not a setting: leg 1 rewrites an item that only grew at most this often
CHANNEL_REMOVALS_PER_TURN = 500  # not a setting: one privacy_remove call per channel a turn
MAX_ITEM_MESSAGES = 5000  # not a setting: messages of one item; more is too_large
PURGE_PER_TURN = 100  # not a setting: purges of one turn, one purge_documents call a queue
PURGE_MIN_AGE_S = 3600  # not a setting: the purge leg waits until its oldest entry is this old
PURGE_QUEUE_MAX = 500  # not a setting: purges waiting; past it knowledge_retired_purge takes them
USER_CACHE_MAX = 10_000  # not a setting: members whose names one sync leader keeps
USER_CACHE_TTL_S = 6 * 3600  # not a setting: the name cache's lifetime
REMOVAL_SLICE = 500  # not a setting: addresses one privacy_remove call of a flush names

RECENT, OLDER = "slack_recheck_recent", "slack_recheck_older"
# The served time of each reply round, under the field name list and inspect answer.
CHECKED_KEY = {
    RECENT: "slack_reply_edits_reflected_at",
    OLDER: "slack_old_reply_edits_reflected_at",
}
_SKEW = timedelta(seconds=60)  # as `sync.capped`: Slack's own indexing delay
_ROUND_KEYS: dict[str, Any] = {
    "after": "",
    "started": "",
    "marks": [],
    "prev_started": "",
    "prev_marks": [],
}

# The members whose names this process read: (team, member, whether the token held
# users:read.email) -> the person. An entry read without the email scope never stands
# in for one with it, nor the reverse.
_CACHE: TtlCache[tuple[str, str, bool], Person] = TtlCache(
    USER_CACHE_TTL_S, name="knowledge.slack_people", maxsize=USER_CACHE_MAX
)


def lane_of(src: KnowledgeSource) -> str:
    """The token lane a source's turns run in (`source_sync._slack_block`): its token's
    digest, as the client's pacing keys it; a credential that does not open is a lane of
    its own (its turn ends `credential_invalid` at once)."""
    try:
        token = slack.parse_credential(source_ops.credential_of(src, warn=False))
    except slack.VendorError:
        return "src:" + sync._cursor_of(src)
    return hashlib.sha256(token.encode()).hexdigest()[:16]


class _Users:
    """Members' names and emails for the items a turn writes, from the process's cache or
    one paced `users.info` each. Without users:read nothing is asked and a member is
    their id; without users:read.email no email is answered, even from the cache."""

    def __init__(self, team_id: str, scopes: frozenset[str], token: str) -> None:
        self.team_id = team_id
        self.names = "users:read" in scopes
        self.with_email = "users:read.email" in scopes
        self._token = token
        # Members whose lookup failed this turn: a day naming one stores no listing key.
        self.failed: set[str] = set()

    async def resolve(self, ids: set[str]) -> dict[str, Person]:
        if not self.names:
            return {i: Person(i, i) for i in ids}
        return {member: await self._one(member) for member in sorted(ids)}

    async def _one(self, member: str) -> Person:
        key = (self.team_id, member, self.with_email)
        hit = _CACHE.get(key)
        if hit is not None:
            return hit
        try:
            user = await slack.user_info(self._token, member)
            person = Person(member, user.name or member, user.email if self.with_email else "")
        except (slack.Throttled, slack.CredentialRefused):
            raise
        except slack.NotFound:
            person = Person(member, member)
        except slack.VendorError:
            self.failed.add(member)
            return Person(member, member)
        _CACHE.put(key, person)
        return person


@dataclass(slots=True)
class _Turn:
    src: KnowledgeSource
    run: sync.Pass
    result: sync.TurnResult
    token: str = field(repr=False)
    auth: slack.SlackAuth
    now: datetime
    # None: the holds could not be read, and every removal leg waits.
    held: HeldSet | None
    config: dict[str, Any]
    budget: PassBudget
    entries: dict[str, dict[str, Any]]
    # source_uri -> [head revision, queued_at]: older versions to purge.
    purge_below: dict[str, list[Any]]
    # source_uri -> [doc_id, queued_at]: channel-days retired because every message moved
    # into a thread, each waiting for its whole purge.
    purge_whole: dict[str, list[Any]]
    full_asked: datetime | None
    channel_cursor: str
    walk_cursor: str
    rounds: dict[str, dict[str, Any]]
    gap_s: float
    users: _Users
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    all: list[dict[str, str]] = field(default_factory=list)
    owed: dict[str, list[str] | None] = field(default_factory=dict)
    stored: dict[str, dict[str, str]] = field(default_factory=dict)
    by_day: dict[tuple[str, date], list[dict[str, str]]] = field(default_factory=dict)
    # Threads whose replies this turn read, and threads leg 1 left to grow (rewritten at
    # most once an hour): the reply rotation skips them.
    fetched: set[str] = field(default_factory=set)
    waiting: set[str] = field(default_factory=set)
    # Items a listing handed on this turn: a walk over the days leg 1 listed skips them.
    handled: set[str] = field(default_factory=set)
    excluded: set[str] = field(default_factory=set)
    # Addresses a legal hold keeps: never handed to a removal again, nor rewritten.
    deferred: set[str] = field(default_factory=set)
    # Channels whose legs ended on a Slack error this turn.
    unreadable: set[str] = field(default_factory=set)
    removals: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    # Addresses this turn handed to removal or retired: never asked about again.
    gone: set[str] = field(default_factory=set)
    stopped: bool = False

    @property
    def ns(self) -> str:
        return home(self.src)[0]

    def name(self, cid: str) -> str:
        return str(self.entries.get(cid, {}).get("name") or cid)

    def floor(self, cid: str) -> datetime:
        read_from = str(self.items.get(cid, {}).get("read_from") or "")
        return slack_domain.read_floor(read_from, int(self.config["backfill_days"])) or self.now

    def remove(self, uri: str, *, cause: str, rule_id: str = "") -> None:
        if uri not in self.deferred and uri not in self.gone:
            self.removals.setdefault((cause, rule_id), []).append(uri)
            self.gone.add(uri)

    def oldest_day(self, cid: str) -> date | None:
        return min((d for c, d in self.by_day if c == cid), default=None)


@dataclass(slots=True)
class _Listed:
    done: bool
    # Why a listing stopped short: `pages` (its page bound), `bound` (the phase spent),
    # `stop` (the document bound or a turn-wide stop) or `channel` (a Slack error).
    why: str = ""
    # The start of the oldest UTC day whose items were all handled.
    committed_before: str = ""


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """One turn: the token and channels checked, then the legs."""
    detail = json_object(state.get("detail", ""))
    result = sync.TurnResult()
    sync.start_waits(result, detail)
    entries = _entries(detail, src)
    result.kind_state["slack_channels"] = entries
    config = slack_sources.config_of(src, detail)
    result.kind_state["slack_config"] = _config_copy(config)
    now = utc_now()
    due = slack_domain.aware(detail.get("next_due_at"))
    if due is not None and due > now:
        # Slack asked this token to wait: nothing is sent before then.
        result.fail("rate_limited", "rate_limited")
        return result
    result.kind_state["next_due_at"] = ""
    credential = source_ops.credential_of(src)
    if not credential:
        # Fail closed: a credential that no longer opens is never read as "no auth".
        result.fail("credential_invalid", "the stored credential no longer opens; rotate it")
        return result
    try:
        token = slack.parse_credential(credential)
        auth = await slack.auth_test(token)
        team = str(config.get("team_id") or "") or await _team_of_documents(src)
    except slack.Throttled as e:
        _limited(result, e, now)
        return result
    except slack.CredentialRefused as e:
        result.fail("credential_invalid", sync.client_error(e))
        return result
    except slack.VendorError as e:
        result.fail("failed", sync.client_error(e))
        return result
    if team and team != auth.team_id:
        result.fail("credential_invalid", "the token belongs to another workspace; rotate it")
        return result
    config = {**config, "team_id": auth.team_id}
    result.kind_state["slack_config"] = _config_copy(config)
    t = _turn_of(src, run, result, token, auth, detail, config, now)
    t.held = await _held(src)
    await _legs(t)
    result.complete = not _stop_now(t) and _request_served(t)
    return result


def _turn_of(
    src: KnowledgeSource,
    run: sync.Pass,
    result: sync.TurnResult,
    token: str,
    auth: slack.SlackAuth,
    detail: dict[str, Any],
    config: dict[str, Any],
    now: datetime,
) -> _Turn:
    return _Turn(
        src=src,
        run=run,
        result=result,
        token=token,
        auth=auth,
        now=now,
        held=None,
        config=config,
        budget=_turn_budget(run),
        entries=result.kind_state["slack_channels"],
        purge_below=_queue(detail.get("slack_purge_below"), int),
        purge_whole=_queue(detail.get("slack_purge_whole"), str),
        full_asked=slack_domain.aware(detail.get("requested_at")) if detail.get("full") else None,
        channel_cursor=str(detail.get("slack_channel_cursor") or ""),
        walk_cursor=str(detail.get("slack_walk_cursor") or ""),
        rounds={k: _round_state(detail.get(k)) for k in (RECENT, OLDER)},
        gap_s=_turn_gap(detail, now),
        users=_Users(auth.team_id, auth.scopes, token),
        items={str(i.get("id") or ""): i for i in src.items},
    )


def _queue(stored: Any, kind: type) -> dict[str, list[Any]]:
    """A stored purge queue's well-formed entries: [revision or doc id, queued_at]."""
    raw = stored if isinstance(stored, dict) else {}
    return {
        uri: [entry[0], entry[1]]
        for uri, entry in raw.items()
        if isinstance(entry, list)
        and len(entry) == 2
        and isinstance(entry[0], kind)
        and slack_domain.aware(entry[1]) is not None
    }


async def _held(src: KnowledgeSource) -> HeldSet | None:
    try:
        return await legal_holds.held_set(src.org, home(src)[0])
    except HoldsUnreadable:
        log.warning(
            "slack source %s/%s: legal holds unreadable; removals wait for a later turn",
            src.namespace,
            src.name,
        )
        return None


async def _legs(t: _Turn) -> None:
    """The legs in order, the turn's state written however they end."""
    try:
        await _read_channels(t)
        await _remove_stopped(t)
        await _recent_legs(t)
        await _flush_removals(t)
        await _recheck(t)
        await _walks(t)
        await _flush_removals(t)
        await _retire_dropped(t)
        await _purge_queued(t)
    except ExclusionsUnreadable:
        t.result.fail("failed", EXCLUSIONS_UNREADABLE)
        t.stopped = True
    except slack.Throttled as e:
        _limited(t.result, e, t.now)
        t.stopped = True
    except slack.CredentialRefused as e:
        t.result.fail("credential_invalid", sync.client_error(e))
        t.stopped = True
    except slack.VendorError as e:
        t.result.fail("failed", sync.client_error(e))
        t.stopped = True
    except (sync.SourceGone, leases.LeaseLost):
        raise
    except Exception as e:  # noqa: BLE001 — the turn's state (cursors, walk positions, rounds, purge queue) must outlive one failure
        log.warning(
            "slack source %s/%s: turn failed: %s", t.src.namespace, t.src.name, type(e).__name__
        )
        t.result.fail("failed", type(e).__name__)
        t.stopped = True
    finally:
        _record_follow(t)
    if t.removals and t.held is not None:
        try:
            await _flush_removals(t)
        except Exception as e:  # noqa: BLE001 — the next walk finds these again; the turn's state must still be written
            log.warning(
                "slack source %s/%s: removals failed: %s",
                t.src.namespace,
                t.src.name,
                type(e).__name__,
            )


async def _read_channels(t: _Turn) -> None:
    """The exclusion list (before any channel call), each channel's status, and the
    source's stored copies."""
    # Imported here: source_exclusions imports source_sync.
    from server.knowledge.app import source_exclusions

    t.excluded = {e.source_uri for e in await source_exclusions.held(t.src)}
    await _probe_channels(t)
    if t.held is not None:
        # Postgres first: a copy it no longer names is in ClickHouse by the read below.
        t.owed = await _owed_stopped(t)
    with sequential_reads():  # a replica behind the last turn would hide a copy
        t.all = await store.every_copy(t.src.org, *home(t.src))
    t.stored = sync.index_with_room(t.result, [c for c in t.all if c.get("searchable")])
    t.by_day = _by_day(t.stored.values())
    if t.held is not None and not t.held.empty():
        t.deferred = await document_removals.deferred_uris(t.src.org, t.ns, source_name=t.src.name)


def _config_copy(config: dict[str, Any]) -> dict[str, Any]:
    return {"team_id": str(config.get("team_id") or ""), "backfill_days": config["backfill_days"]}


def _limited(result: sync.TurnResult, e: slack.Throttled, now: datetime) -> None:
    """End the turn rate-limited, recording when Slack lets the token ask again."""
    result.fail("rate_limited", "rate_limited")
    wait_s = min(max(e.retry_after_s, 1), MAX_WAIT_S)
    due = (now + timedelta(seconds=wait_s)).replace(microsecond=0)
    result.kind_state["next_due_at"] = due.isoformat()


def _entries(detail: dict[str, Any], src: KnowledgeSource) -> dict[str, dict[str, Any]]:
    """Each channel's entry for this turn, in item order. An entry made for another
    `read_from` (the channel was read again) starts over, keeping its name and when it
    was last seen stopped. An entry of a channel the source no longer holds is dropped,
    unless it is stopped and its documents are not all handed to removal yet."""
    raw = detail.get("slack_channels")
    stored = raw if isinstance(raw, dict) else {}
    entries: dict[str, dict[str, Any]] = {}
    for item in src.items:
        channel, read_from = str(item.get("id") or ""), str(item.get("read_from") or "")
        prev = stored.get(channel)
        entry = slack_domain.channel_entry(prev if isinstance(prev, dict) else None)
        if entry["read_from"] != read_from:
            entry = slack_domain.channel_entry(
                read_from=read_from, name=entry["name"], stopped_at=entry["stopped_at"]
            )
        entries[channel] = entry
    for channel, prev in stored.items():
        if (
            channel not in entries
            and isinstance(prev, dict)
            and prev.get("status") in slack_domain.STOPPED
            and prev.get("removal") != "done"
        ):
            entries[channel] = slack_domain.channel_entry(prev)
    return entries


async def _team_of_documents(src: KnowledgeSource) -> str:
    """The workspace of the source's stored documents, '' when it holds none. Asked only
    when neither the row nor the sync state names one: a token of another workspace must
    not be recorded as the source's while documents of the first are stored."""
    for copy in await store.every_copy(src.org, *home(src)):
        found = slack_domain.parse_address(str(copy.get("source_uri") or ""))
        if found is not None:
            return found.team_id
    return ""


def _turn_budget(run: sync.Pass) -> PassBudget:
    """The turn's share of the pass's start window, from now, never past its end."""
    start = time.monotonic()
    stop = min(run.budget.stop_after, start + SLACK_TURN_SHARE * run.budget.seconds)
    return PassBudget(start, stop)


def _turn_gap(detail: dict[str, Any], now: datetime) -> float:
    """The measured spacing of the source's turns: seconds since the last one, within
    the sync interval and the recent round."""
    least = float(settings.knowledge_source_sync_interval_seconds)
    last = slack_domain.aware(detail.get("last_synced_at"))
    gap = (now - last).total_seconds() if last is not None else least
    return min(max(gap, least), float(RECHECK_ROUND_S))


def _round_state(stored: Any) -> dict[str, Any]:
    """A stored reply round with every key, a value of the wrong shape defaulted."""
    raw = stored if isinstance(stored, dict) else {}
    out: dict[str, Any] = {}
    for key, default in _ROUND_KEYS.items():
        value = raw.get(key, default)
        out[key] = value if isinstance(value, type(default)) else type(default)()
    out["marks"] = [m for m in out["marks"] if isinstance(m, list) and len(m) == 2]
    out["prev_marks"] = [m for m in out["prev_marks"] if isinstance(m, list) and len(m) == 2]
    return out


def _stop_now(t: _Turn) -> bool:
    return t.stopped or t.result.error == EXCLUSIONS_UNREADABLE


def _request_served(t: _Turn) -> bool:
    """A full request is served once every readable channel's walk started after it."""
    if t.full_asked is None:
        return True
    ok = [e for cid, e in t.entries.items() if cid in t.items and e["status"] == "ok"]
    asked = t.full_asked
    return all((at := slack_domain.aware(e["walked_at"])) is not None and at >= asked for e in ok)


def _by_day(stored: Any) -> dict[tuple[str, date], list[dict[str, str]]]:
    """The stored copies by (channel, UTC day): a thread by its parent's day."""
    found: dict[tuple[str, date], list[dict[str, str]]] = {}
    for copy in stored:
        a = slack_domain.parse_address(copy["source_uri"])
        if a is None:
            continue
        at = slack_domain.parse_ts(a.thread_ts) if a.thread_ts else None
        day = slack_domain.utc_day(at) if at is not None else a.day
        if day is not None:
            found.setdefault((a.channel_id, day), []).append(copy)
    return found


def _rotation(t: _Turn, cursor: str) -> list[str]:
    """The readable channels in item order from `cursor`'s place among the items,
    wrapping: a cursor naming a channel that stopped or failed this turn starts at the
    next readable one, never back at the first, so a channel that spends every phase
    cannot keep the ones after it waiting."""
    order = list(t.items)
    i = order.index(cursor) if cursor in order else 0
    return [
        c for c in order[i:] + order[:i] if t.entries[c]["status"] == "ok" and c not in t.unreadable
    ]


def _next_channel(t: _Turn, cid: str) -> str:
    order = list(t.items)
    return order[(order.index(cid) + 1) % len(order)] if cid in order else ""


def _channel_error(e: BaseException) -> bool:
    """Whether a Slack error is the channel's: gone, the app removed, or turned private."""
    if isinstance(e, slack.MissingScope):
        return e.needed.startswith("groups:")
    return isinstance(e, (slack.ChannelNotFound, slack.NotInChannel))


def _channel_failed(t: _Turn, cid: str, e: BaseException) -> None:
    """One channel's Slack error: its legs end this turn, the others go on."""
    t.result.fail("failed", sync.client_error(e))
    t.unreadable.add(cid)


def _raise_unless_channel(e: slack.VendorError) -> None:
    """A rate limit and a refused token are the turn's; every other error is one
    channel's or one item's."""
    if isinstance(e, slack.Throttled) or (
        isinstance(e, slack.CredentialRefused) and not _channel_error(e)
    ):
        raise e


# ---- channels ---------------------------------------------------------------------------


async def _app_channels(token: str) -> dict[str, slack.ChannelInfo]:
    """The public channels the app is in, by id, from at most APP_CHANNEL_PAGES pages."""
    found: dict[str, slack.ChannelInfo] = {}
    cursor = ""
    for _ in range(APP_CHANNEL_PAGES):
        page, cursor = await slack.app_channels(token, cursor=cursor)
        found.update((c.id, c) for c in page)
        if not cursor:
            break
    return found


async def _probe_channels(t: _Turn) -> None:
    """Each held channel's status, into its entry. A failed list of the app's channels
    raises (nothing is read); one channel's other failure keeps it out of this turn."""
    result = t.result
    looked_up = [c for c in t.items if t.entries[c]["status"] not in slack_domain.STOPPED]
    listed = await _app_channels(t.token) if looked_up else {}
    stopped_at = slack_domain.iso_second(t.now)
    for channel in t.items:
        entry = t.entries[channel]
        if entry["status"] in slack_domain.STOPPED:
            if entry["status"] == "not_in_channel":
                result.fail("failed", f"not_in_channel: #{entry['name'] or channel}")
            continue
        try:
            status, name = await _status_of(t, channel, listed.get(channel))
        except slack.VendorError as e:
            _raise_unless_channel(e)
            _channel_failed(t, channel, e)
            continue
        if status is None:
            result.fail("failed", f"#{entry['name'] or channel}: Slack no longer shows it")
            t.unreadable.add(channel)
            continue
        changes = {"status": status, "name": name or entry["name"]}
        if status in ("channel_private", "channel_external"):
            changes["stopped_at"] = stopped_at
        t.entries[channel] = slack_domain.channel_entry(entry, **changes)
        if status == "not_in_channel":
            result.fail("failed", f"not_in_channel: #{changes['name'] or channel}")


async def _status_of(
    t: _Turn, channel: str, info: slack.ChannelInfo | None
) -> tuple[str | None, str]:
    """A channel's status and name; None when Slack's answers do not settle it."""
    try:
        if info is None:
            info = await slack.channel_info(t.token, channel)
    except slack.ChannelNotFound:
        return await _channel_gone(t, channel), ""
    except slack.MissingScope as e:
        if not e.needed.startswith("groups:"):
            raise
        return "channel_private", ""
    status = slack_domain.channel_status(
        private=info.is_private,
        external=info.is_external,
        archived=info.is_archived,
        member=info.is_member,
    )
    return status, info.name


async def _channel_gone(t: _Turn, channel: str) -> str | None:
    """Whether a channel Slack's lookup did not find is deleted (`channel_not_found`)
    or turned private, by one history read; None for any other answer."""
    oldest = slack_domain.ts_of(t.floor(channel))
    try:
        await slack.history(t.token, channel, oldest=oldest, limit=1)
    except slack.ChannelNotFound:
        return "channel_not_found"
    except slack.MissingScope as e:
        if not e.needed.startswith("groups:"):
            raise
        return "channel_private"
    except (slack.Throttled, slack.CredentialRefused):
        raise
    except slack.VendorError:
        return None
    # The history answers: the lookup's answer was not the channel's state.
    return None


# ---- stopped and dropped channels -------------------------------------------------------


def _pending_removal(entry: dict[str, Any]) -> str:
    """The cause a stopped channel's documents are removed for, '' when none is owed."""
    cause = slack_domain.REMOVAL_CAUSE.get(entry["status"], "")
    return cause if entry["removal"] != "done" else ""


async def _owed_stopped(t: _Turn) -> dict[str, list[str] | None]:
    """Per stopped channel whose removal is pending, the sync's copies whose publication
    to ClickHouse is owed under the Postgres authority; None for one not read."""
    owed: dict[str, list[str] | None] = {}
    for cid, entry in t.entries.items():
        if not _pending_removal(entry):
            continue
        prefix = slack_domain.channel_prefix(t.auth.team_id, cid)
        try:
            owed[cid] = await documents.copies_owed(
                t.src.org, t.ns, prefix, SYNC_WORKER_ACTOR, "", CHANNEL_REMOVALS_PER_TURN
            )
        except Exception as e:  # noqa: BLE001 — an unread list decides nothing; the channel's removal stays pending
            log.warning(
                "slack source %s/%s: unpublished copies of %s unread: %s",
                t.src.namespace,
                t.src.name,
                cid,
                type(e).__name__,
            )
            owed[cid] = None
    return owed


async def _remove_stopped(t: _Turn) -> None:
    """Hand each stopped channel's live documents to removal, unheld first, 500 a turn;
    `removal` is `done` only on a turn that finds none left with the owed list read."""
    if t.held is None:
        return
    for cid, entry in t.entries.items():
        cause = _pending_removal(entry)
        if not cause:
            continue
        prefix = slack_domain.channel_prefix(t.auth.team_id, cid)
        owed = t.owed.get(cid)
        listed = [c["source_uri"] for c in t.all if c["source_uri"].startswith(prefix)]
        listed = [u for u in dict.fromkeys(listed + (owed or [])) if u not in t.deferred]
        uris = await _live(t, cid, listed)
        if uris is None:
            continue
        if uris:
            await _privacy_remove(t, uris[:CHANNEL_REMOVALS_PER_TURN], cause=cause)
        elif owed is not None:
            entry["removal"] = "done"


async def _live(t: _Turn, cid: str, listed: list[str]) -> list[str] | None:
    """Which of `listed` have a live head, unheld first; None when the heads are unread."""
    if not listed:
        return []
    try:
        heads = await document_state.head_facts(t.src.org, t.ns, listed)
    except Exception as e:  # noqa: BLE001 — an unread head decides nothing; the channel is handed next turn
        log.warning(
            "slack source %s/%s: heads of %s unread: %s",
            t.src.namespace,
            t.src.name,
            cid,
            type(e).__name__,
        )
        return None
    held = t.held
    uris = [u for u in listed if (h := heads.get(u)) is not None and not h.deleted]
    uris.sort(key=lambda u: held is not None and held.covers(t.src.name, u))
    return uris


async def _privacy_remove(t: _Turn, uris: list[str], *, cause: str, rule_id: str = "") -> None:
    assert t.held is not None
    res = await document_removals.privacy_remove(
        t.src.org,
        t.ns,
        uris,
        cause=cause,
        rule_id=rule_id,
        source=t.src,
        pass_id=t.run.pass_id,
        actor=SYNC_WORKER_ACTOR,
        held=t.held,
    )
    t.result.removed += len(res.removed)
    t.result.deferred += len(res.deferred)


async def _flush_removals(t: _Turn) -> None:
    """Hand the turn's found deletions to `privacy_remove`, held ones deferred. Without
    readable holds nothing is removed: the next listing finds them again."""
    pending, t.removals = t.removals, {}
    if t.held is None:
        return
    for (cause, rule_id), uris in pending.items():
        wanted = list(dict.fromkeys(uris))
        for i in range(0, len(wanted), REMOVAL_SLICE):
            await _privacy_remove(t, wanted[i : i + REMOVAL_SLICE], cause=cause, rule_id=rule_id)


async def _retire_dropped(t: _Turn) -> None:
    """Retire the documents of channels the source no longer holds (restorable), held
    ones left for after the hold's release."""
    if t.held is None or _stop_now(t):
        return
    fresh: KnowledgeSource | None = None
    for copy in t.all:
        uri = copy["source_uri"]
        a = slack_domain.parse_address(uri)
        if a is None or a.channel_id in t.items or a.channel_id in t.entries:
            continue
        if t.held.covers(t.src.name, uri):
            continue
        fresh = fresh or await sync.require_current(t.src)
        if any(str(i.get("id") or "") == a.channel_id for i in fresh.items):
            continue
        if bound := t.run.cut_by():
            t.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            return
        t.run.left -= 1
        if await sync.retire(t.src, uri):
            t.result.removed += 1


# ---- leg 1 and the walk -----------------------------------------------------------------


def _day_start_at(at: datetime) -> datetime:
    return slack_domain.day_start(slack_domain.utc_day(at))


def _day_end(d: date) -> datetime:
    return slack_domain.day_start(d + timedelta(days=1)) - timedelta(microseconds=1)


def _walk_floor(t: _Turn, cid: str) -> datetime:
    """Where a channel's listings stop: its read floor, or its oldest stored day's start
    after a Read again moved the floor up, so stored copies below it are still followed."""
    oldest = t.oldest_day(cid)
    floor = t.floor(cid)
    return min(floor, slack_domain.day_start(oldest)) if oldest is not None else floor


async def _recent_legs(t: _Turn) -> None:
    """Leg 1 of each readable channel, from the channel cursor, under its phase."""
    phase = t.budget.phase(RECENT_SHARE_LEFT)
    for cid in _rotation(t, t.channel_cursor):
        if _stop_now(t) or phase.exhausted():
            return
        got = await _list_recent(t, cid, phase)
        if got == "stop":
            t.channel_cursor = cid
            return
        t.channel_cursor = _next_channel(t, cid)


async def _list_recent(t: _Turn, cid: str, phase: PassBudget) -> str:
    """List today and the two UTC days before (from the day of `since` less two days):
    `done`, `bound` or `stop`. Days a cut left unlisted go to the walk; `since` moves
    whatever was found."""
    entry = t.entries[cid]
    start = utc_now()
    relist = timedelta(seconds=slack_domain.RELIST_S)
    anchor = slack_domain.parse_ts(entry["since"]) or start
    lo = max(_walk_floor(t, cid), _day_start_at(anchor - relist))
    nxt = _day_start_at(start - _SKEW - relist)
    got = await _list_range(t, cid, lo, latest="", phase=phase, defer_from=nxt)
    if not got.done and lo < nxt:
        _hand_to_walk(t, cid, top=nxt)
    entry["since"] = slack_domain.ts_of(start - _SKEW)
    if got.done:
        return "done"
    return "stop" if got.why == "stop" else "bound"


def _hand_to_walk(t: _Turn, cid: str, *, top: datetime) -> None:
    entry = t.entries[cid]
    if not entry["before"]:
        _begin_walk(t, cid)
    entry["before"] = max(entry["before"], slack_domain.ts_of(top), key=slack_domain.ts_key)


def _begin_walk(t: _Turn, cid: str) -> None:
    """Start a channel's walk; each of its given-up items gets one more try."""
    t.entries[cid]["walk_started_at"] = slack_domain.iso_second(t.now)
    sync.grant_retries(
        t.result, lambda file_id, reason: file_id.startswith(f"{cid}/") and reason != "too_large"
    )


def _walk_due(t: _Turn, entry: dict[str, Any]) -> bool:
    walked = slack_domain.aware(entry["walked_at"])
    if walked is None or (t.full_asked is not None and walked < t.full_asked):
        return True
    full_s = float(settings.knowledge_source_sync_full_interval_seconds)
    return (t.now - walked).total_seconds() >= full_s


def _start_walk_if_due(t: _Turn, cid: str) -> None:
    """A walk starts once a day, and again for a full request newer than the pending one;
    it lists every day before today down to the walk floor."""
    entry = t.entries[cid]
    if entry["before"]:
        started = slack_domain.aware(entry["walk_started_at"])
        if t.full_asked is None or (started is not None and started >= t.full_asked):
            return
    elif not _walk_due(t, entry):
        return
    entry["before"] = slack_domain.ts_of(_day_start_at(t.now))
    _begin_walk(t, cid)


async def _walks(t: _Turn) -> None:
    """The walks due, from the walk cursor, with what is left of the share."""
    order = _rotation(t, t.walk_cursor)
    for cid in order:
        _start_walk_if_due(t, cid)
    for cid in order:
        if not t.entries[cid]["before"] or cid in t.unreadable:
            continue
        if _stop_now(t) or t.budget.exhausted():
            return
        got = await _walk(t, cid)
        t.walk_cursor = _next_channel(t, cid)
        if got == "stop":
            return


async def _walk(t: _Turn, cid: str) -> str:
    """Go on with a channel's walk: `done`, `bound` or `stop`; committed day by day."""
    entry = t.entries[cid]
    lo = _walk_floor(t, cid)
    bound = slack_domain.ts_of(lo)
    while slack_domain.ts_key(entry["before"]) > slack_domain.ts_key(bound):
        got = await _list_range(t, cid, lo, latest=entry["before"], phase=t.budget)
        if got.done:
            entry["before"] = bound
            break
        if got.why != "pages":
            if got.committed_before:
                entry["before"] = got.committed_before
            return "stop" if got.why == "stop" else "bound"
        # The page bound: go on below the days it completed, or past one day whose
        # messages alone fill every page.
        entry["before"] = got.committed_before or _give_up_day(t, cid, entry["before"], lo)
    walked = entry["walk_started_at"] or slack_domain.iso_second(t.now)
    entry.update(before="", walked_at=walked, walk_started_at="")
    return "done"


def _give_up_day(t: _Turn, cid: str, before: str, lo: datetime) -> str:
    """Give up the day just below `before`, whose messages fill more pages than one
    listing reads (its channel-day would pass MAX_ITEM_MESSAGES too), so the walk goes
    on below it and finishes; answers the walk's position past it."""
    top = slack_domain.parse_ts(before) or lo
    d = slack_domain.utc_day(top - timedelta(microseconds=1))
    sync.give_up({"id": f"{cid}/day/{d.isoformat()}", "modifiedTime": ""}, t.result, "too_large")
    return slack_domain.ts_of(max(slack_domain.day_start(d), lo))


def _parent(m: Mapping[str, Any]) -> bool:
    return bool(m.get("thread_ts")) and m.get("thread_ts") == m.get("ts")


def _unthreaded(m: Mapping[str, Any]) -> bool:
    return not m.get("thread_ts") and slack_domain.readable(m)


@dataclass(slots=True)
class _Range:
    """One listing of a channel's days, newest first, each day completed (written and its
    missing copies asked about) once the listing passed below it."""

    t: _Turn
    cid: str
    lo: datetime
    phase: PassBudget
    defer_from: datetime | None
    # The newest day not yet completed.
    day: date
    seen: set[str] = field(default_factory=set)
    days: dict[date, list[dict[str, Any]]] = field(default_factory=dict)
    # Per day, the ts of the readable thread parents listed.
    parents: dict[date, set[str]] = field(default_factory=dict)
    committed: str = ""

    def cut(self, why: str) -> _Listed:
        return _Listed(False, why, self.committed)

    async def message(self, m: dict[str, Any]) -> str:
        """Take one listed message: '' to go on, else why the listing stops."""
        at = slack_domain.parse_ts(str(m.get("ts") or ""))
        if at is None:
            return ""
        d = slack_domain.utc_day(at)
        if d < self.day and (why := await self.complete(d + timedelta(days=1))):
            return why
        if _parent(m):
            self.seen.add(f"{self.cid}/{m['ts']}")
            if m.get("subtype") != "tombstone":
                self.parents.setdefault(d, set()).add(str(m["ts"]))
            if self.phase.exhausted() or _stop_now(self.t):
                return "bound"
            ok = await _thread(self.t, self.cid, m, defer_from=self.defer_from)
            if self.cid in self.t.unreadable:
                return "channel"
            if not ok:
                return "stop"
        elif _unthreaded(m):
            self.days.setdefault(d, []).append(m)
        return ""

    async def complete(self, down_to: date) -> str:
        """Complete every day from the newest open one down to `down_to`."""
        while self.day >= down_to:
            d = self.day
            why = await _complete_day(self, d, self.days.pop(d, []))
            if why:
                return why
            self.committed = slack_domain.ts_of(max(slack_domain.day_start(d), self.lo))
            self.day = d - timedelta(days=1)
        return ""


async def _list_range(
    t: _Turn,
    cid: str,
    lo: datetime,
    *,
    latest: str,
    phase: PassBudget,
    defer_from: datetime | None = None,
) -> _Listed:
    """List a channel's messages from `lo` to `latest` (now when ''), newest first, at
    most HISTORY_PAGES_PER_CHANNEL pages; each UTC day is completed once the listing
    passed below it. A Slack error other than a rate limit or a refused token ends only
    this channel's legs."""
    top = slack_domain.parse_ts(latest) if latest else None
    head = top - timedelta(microseconds=1) if top is not None else utc_now()
    listing = _Range(t, cid, lo, phase, defer_from, slack_domain.utc_day(head))
    cursor, cursors = "", set()
    for _ in range(HISTORY_PAGES_PER_CHANNEL):
        if phase.exhausted() or _stop_now(t):
            return listing.cut("bound")
        try:
            page = await slack.history(
                t.token, cid, oldest=slack_domain.ts_of(lo), latest=latest, cursor=cursor
            )
        except slack.VendorError as e:
            _raise_unless_channel(e)
            _channel_failed(t, cid, e)
            return listing.cut("channel")
        for m in page.messages:
            if why := await listing.message(m):
                return listing.cut(why)
        cursor = page.next_cursor
        if not cursor:
            if why := await listing.complete(slack_domain.utc_day(lo)):
                return listing.cut(why)
            return _Listed(True, "", slack_domain.ts_of(lo))
        if cursor in cursors:
            return listing.cut("pages")
        cursors.add(cursor)
    return listing.cut("pages")


def _in_span(prior: dict[str, str], at: datetime) -> bool:
    """Whether a message time falls inside a stored day's span of messages."""
    first = slack_domain.aware(prior.get("first_message_at"))
    last = slack_domain.parse_ts(prior.get("last_message_ts") or "")
    return first is not None and last is not None and first <= at <= last


def _day_messages(
    t: _Turn, cid: str, messages: list[dict[str, Any]], prior: dict[str, str] | None
) -> list[dict[str, Any]]:
    """A day's messages a write may hold, oldest first: those at or after the read floor,
    and below it those inside a stored day's span (below the floor a stored copy is
    followed, nothing is added)."""
    floor = t.floor(cid)
    kept = []
    for m in messages:
        at = slack_domain.parse_ts(str(m.get("ts") or ""))
        if at is not None and (at >= floor or (prior is not None and _in_span(prior, at))):
            kept.append(m)
    return sorted(kept, key=lambda m: slack_domain.ts_key(str(m["ts"])))


async def _complete_day(listing: _Range, d: date, messages: list[dict[str, Any]]) -> str:
    """Write a day's channel-day item, then ask about its stored copies the listing did
    not show. '' when done, else why the listing stops."""
    t, cid = listing.t, listing.cid
    fid = f"{cid}/day/{d.isoformat()}"
    prior = t.stored.get(fid)
    kept = _day_messages(t, cid, messages, prior)
    if kept:
        listing.seen.add(fid)
        parents = listing.parents.get(d, set())
        ok = await _day_item(t, cid, d, kept, prior, listing.defer_from, parents)
        if cid in t.unreadable:
            return "channel"
        if not ok:
            return "stop"
    return await _missing(t, cid, d, listing)


# ---- threads ----------------------------------------------------------------------------


def _edited_after(message: Mapping[str, Any], prior: dict[str, str] | None) -> bool:
    """Whether a message was edited after the stored copy was read."""
    edited = message.get("edited")
    raw = str(edited.get("ts") or "") if isinstance(edited, Mapping) else ""
    at = slack_domain.parse_ts(raw)
    read = slack_domain.aware(prior.get("read_at", "")) if prior else None
    return at is not None and (read is None or at > read)


def _written_lately(t: _Turn, prior: dict[str, str]) -> bool:
    read = slack_domain.aware(prior.get("read_at", ""))
    return read is not None and (t.now - read).total_seconds() < REWRITE_MIN_S


def _count(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _thread_item(t: _Turn, cid: str, ts: str, last: str) -> dict[str, Any]:
    """A thread's listing item: its revision is its newest reply's time."""
    at = slack_domain.parse_ts(ts) or t.now
    return {
        "id": f"{cid}/{ts}",
        "name": slack_domain.thread_title(t.name(cid), at),
        "modifiedTime": sync.stamp_of(slack_domain.parse_ts(last) or at),
        "webViewLink": slack_domain.permalink(t.auth.url, cid, ts),
    }


async def _thread(
    t: _Turn, cid: str, parent: Mapping[str, Any], *, defer_from: datetime | None = None
) -> bool:
    """A listed thread parent: fetched and written when new, its replies changed, it was
    edited after the copy was read, or it became a tombstone; False when the turn must
    stop listing."""
    ts = str(parent["ts"])
    at = slack_domain.parse_ts(ts)
    uri = slack_domain.thread_address(t.auth.team_id, cid, ts)
    prior = t.stored.get(f"{cid}/{ts}")
    if at is None or uri in t.deferred or (at < t.floor(cid) and prior is None):
        return True
    f = _thread_item(
        t, cid, ts, max(ts, str(parent.get("latest_reply") or ts), key=slack_domain.ts_key)
    )
    if f["id"] in t.handled:
        return True
    t.handled.add(f["id"])
    t.result.documents_seen += 1
    replies = _count(parent.get("reply_count"))
    stored_replies = _count(prior["reply_count"]) if prior else 0
    edited = _edited_after(parent, prior)
    tomb = (
        parent.get("subtype") == "tombstone"
        and prior is not None
        and _count(prior["message_count"]) > replies
    )
    grew = prior is not None and not (edited or tomb) and replies > stored_replies
    if grew and defer_from is not None and at >= defer_from and _written_lately(t, prior or {}):
        t.result.skipped += 1  # it only grew, and was written within the hour
        t.waiting.add(f["id"])
        return True
    return await sync.sync_item(
        t.src,
        f,
        uri,
        prior,
        t.run,
        t.result,
        functools.partial(_fetch_thread, t, cid, f, uri, prior),
        refetch=prior is not None and (edited or tomb or replies != stored_replies),
        address_prefix=ADDRESS_PREFIX,
    )


async def _all_replies(t: _Turn, cid: str, ts: str) -> list[dict[str, Any]]:
    """A thread's parent and replies, every page; TooLarge past MAX_ITEM_MESSAGES."""
    found: list[dict[str, Any]] = []
    cursor = ""
    while True:
        page = await slack.replies(t.token, cid, ts, cursor=cursor)
        found += page.messages
        if len(found) > MAX_ITEM_MESSAGES:
            raise slack.TooLarge(f"conversations.replies: over {MAX_ITEM_MESSAGES} messages")
        cursor = page.next_cursor
        if not cursor:
            return found


async def _confirm_gone(t: _Turn, cid: str, ts: str) -> bool | None:
    """The second answer a deletion needs: the parent is not in its channel's history,
    or is a tombstone. None when Slack does not say so."""
    try:
        page = await slack.history(t.token, cid, oldest=ts, latest=ts, inclusive=True, limit=1)
    except slack.ChannelNotFound:
        return True
    except slack.VendorError as e:
        _raise_unless_channel(e)
        return None
    same = [m for m in page.messages if m.get("ts") == ts]
    return True if not same or same[0].get("subtype") == "tombstone" else None


async def _fetch_thread(
    t: _Turn, cid: str, f: dict[str, Any], uri: str, prior: dict[str, str] | None
) -> str:
    """Read and write one thread, as `sync.sync_item` expects."""
    ts = str(f["id"]).split("/", 1)[1]
    read_at = utc_now()
    try:
        messages = await _all_replies(t, cid, ts)
    except slack.ThreadNotFound:
        if prior is not None and await _confirm_gone(t, cid, ts):
            t.remove(uri, cause="store_deleted")
            return "unchanged"
        return "skipped"
    except slack.TooLarge:
        return sync.give_up(f, t.result, "too_large")
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "skipped"
        reason = f"http_{e.status}" if e.status else "unreachable"
        return sync.wait(f, t.result, reason, sync.client_error(e))
    t.fetched.add(str(f["id"]))
    rendered = await _render(t, cid, messages, "slack_thread", ts)
    if rendered is None:
        if prior is not None:
            t.remove(uri, cause="store_deleted")
        return "unchanged"
    replies = _reply_count(messages)
    return await _write(t, f, uri, rendered, prior, read_at=read_at, reply_count=replies)


def _reply_count(messages: list[dict[str, Any]]) -> int:
    return _count(messages[0].get("reply_count")) or max(len(messages) - 1, 0)


async def _render(
    t: _Turn, cid: str, messages: list[dict[str, Any]], item_type: str, thread_ts: str
) -> Rendered | None:
    people = await t.users.resolve(slack_domain.mentioned(messages))
    return slack_domain.render(
        messages,
        item_type=item_type,
        channel_id=cid,
        channel_name=t.name(cid),
        team_url=t.auth.url,
        thread_ts=thread_ts,
        people=people,
    )


# ---- channel-days -----------------------------------------------------------------------


def _lost(
    prior: dict[str, str], messages: list[dict[str, Any]], moved: frozenset[str] = frozenset()
) -> bool:
    """Whether writing `messages` over the stored copy drops what it held."""
    message_ts, newest_edit = slack_domain.shape(messages)
    return slack_domain.lost_content(
        prior_count=_count(prior["message_count"]),
        prior_last_ts=prior["last_message_ts"],
        prior_read_at=prior["read_at"],
        message_ts=message_ts,
        newest_edit=newest_edit,
        moved=moved,
    )


def _shrunk(prior: dict[str, str], messages: list[dict[str, Any]]) -> bool:
    """Whether fewer stored messages are listed than the copy holds."""
    last = slack_domain.parse_ts(prior["last_message_ts"])
    if last is None:
        return False
    listed = [slack_domain.parse_ts(ts) for ts in slack_domain.shape(messages)[0]]
    kept = sum(1 for at in listed if at is not None and at <= last)
    return kept < _count(prior["message_count"])


def _hash(f: dict[str, Any], rendered: Rendered) -> str:
    return sha256_text(f"{f['name']}\n{rendered.text}")


async def _day_item(
    t: _Turn,
    cid: str,
    d: date,
    messages: list[dict[str, Any]],
    prior: dict[str, str] | None,
    defer_from: datetime | None,
    parents: set[str],
) -> bool:
    """A day's unthreaded messages as its channel-day document; False when the turn must
    stop listing."""
    uri = slack_domain.day_address(t.auth.team_id, cid, d)
    fid = f"{cid}/day/{d.isoformat()}"
    if uri in t.deferred or fid in t.handled:
        return True
    t.handled.add(fid)
    t.result.documents_seen += 1
    message_ts, _ = slack_domain.shape(messages)
    f = {
        "id": fid,
        "name": slack_domain.day_title(t.name(cid), d),
        "modifiedTime": sync.stamp_of(slack_domain.parse_ts(message_ts[-1]) or t.now),
        "webViewLink": slack_domain.permalink(t.auth.url, cid, message_ts[0]),
    }
    if len(messages) > MAX_ITEM_MESSAGES:
        sync.give_up(f, t.result, "too_large")
        return True
    key = slack_domain.listing_sha256(f["name"], messages)
    if prior is not None and prior["listing_sha256"] == key:
        return True  # the same messages: no name lookup, no render
    if prior is not None and await _waits(t, uri, d, messages, prior, defer_from, parents):
        t.result.skipped += 1
        return True
    rendered = await _render(t, cid, messages, "slack_channel_day", "")
    if rendered is None:
        return True
    listing = "" if slack_domain.mentioned(messages) & t.users.failed else key
    write = functools.partial(
        _write, t, f, uri, rendered, prior, read_at=t.now, listing_sha256=listing
    )
    refetch = prior is not None and prior["text_sha256"] != _hash(f, rendered)
    return await sync.sync_item(
        t.src, f, uri, prior, t.run, t.result, write, refetch=refetch, address_prefix=ADDRESS_PREFIX
    )


async def _waits(
    t: _Turn,
    uri: str,
    d: date,
    messages: list[dict[str, Any]],
    prior: dict[str, str],
    defer_from: datetime | None,
    parents: set[str],
) -> bool:
    """Whether leg 1 leaves a channel-day written within the hour for a later turn: it
    only grew, or shrank only because messages became thread parents (read from the
    stored turn map, never from the listing alone)."""
    if defer_from is None or slack_domain.day_start(d) < defer_from:
        return False
    if not _written_lately(t, prior):
        return False
    if not _lost(prior, messages):
        return True
    in_span = {ts for ts in parents if (at := slack_domain.parse_ts(ts)) and _in_span(prior, at)}
    if not in_span or not _shrunk(prior, messages):
        return False
    got = await _stored_ts(t, uri)
    return got is not None and not _lost(prior, messages, got[0] & in_span)


async def _missing(t: _Turn, cid: str, d: date, listing: _Range) -> str:
    """Ask about each stored copy of a day the listing did not show (on a day entered
    inside, those from `lo` on): '' when done, else why the listing stops."""
    for copy in t.by_day.get((cid, d), []):
        uri = copy["source_uri"]
        if copy["file_id"] in listing.seen or uri in t.excluded or uri in t.deferred:
            continue
        if uri in t.gone:
            continue
        a = slack_domain.parse_address(uri)
        if a is None or not _from(copy, a, listing.lo):
            continue
        if listing.phase.exhausted() or _stop_now(t):
            return "bound"
        if a.thread_ts:
            why = await _missing_thread(t, cid, a.thread_ts, uri)
        else:
            why = await _missing_day(t, cid, d, copy)
        if why:
            return why
    return ""


def _from(copy: dict[str, str], a: slack_domain.SlackAddress, lo: datetime) -> bool:
    """Whether a stored copy's first message is at or after `lo`."""
    first = slack_domain.parse_ts(a.thread_ts) if a.thread_ts else None
    first = first or slack_domain.aware(copy.get("first_message_at"))
    return first is None or first >= lo


async def _missing_thread(t: _Turn, cid: str, ts: str, uri: str) -> str:
    """A stored thread whose parent the listing did not show: removed when Slack has no
    such thread."""
    try:
        await slack.replies(t.token, cid, ts, limit=1)
    except slack.ThreadNotFound:
        t.remove(uri, cause="store_deleted")
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "channel"
    return ""


async def _day_listing(t: _Turn, cid: str, d: date) -> list[dict[str, Any]] | None:
    """One day's messages, read again; None when they do not fit the page bound."""
    oldest = slack_domain.ts_of(max(slack_domain.day_start(d), _walk_floor(t, cid)))
    latest = slack_domain.ts_of(_day_end(d))
    found: list[dict[str, Any]] = []
    cursor = ""
    for _ in range(HISTORY_PAGES_PER_CHANNEL):
        page = await slack.history(
            t.token, cid, oldest=oldest, latest=latest, inclusive=True, cursor=cursor
        )
        found += page.messages
        cursor = page.next_cursor
        if not cursor:
            return found
    return None


def _parents_in_span(messages: list[dict[str, Any]], copy: dict[str, str]) -> set[str]:
    """The ts of the readable thread parents inside a stored day's span."""
    found = set()
    for m in messages:
        at = slack_domain.parse_ts(str(m.get("ts") or ""))
        if _parent(m) and m.get("subtype") != "tombstone" and at and _in_span(copy, at):
            found.add(str(m["ts"]))
    return found


async def _missing_day(t: _Turn, cid: str, d: date, copy: dict[str, str]) -> str:
    """A stored channel-day the listing did not show: written again on what is left,
    removed when a stored message is gone, retired when every stored message became a
    thread parent."""
    try:
        messages = await _day_listing(t, cid, d)
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "channel"
        return ""
    if messages is None:
        return ""
    kept = _day_messages(t, cid, [m for m in messages if _unthreaded(m)], copy)
    parents = _parents_in_span(messages, copy)
    if kept:
        ok = await _day_item(t, cid, d, kept, copy, None, parents)
        return "" if ok else "stop"
    uri = copy["source_uri"]
    if not parents:
        t.remove(uri, cause="store_deleted")
        return ""
    got = await _stored_ts(t, uri)
    if got is None:
        return ""  # unsure: asked again at the day's next listing
    stored, doc_id = got
    if stored <= parents:
        await _retire_moved(t, uri, doc_id)
    else:
        t.remove(uri, cause="store_deleted")
    return ""


async def _stored_ts(t: _Turn, uri: str) -> tuple[frozenset[str], str] | None:
    """The message ts a stored copy holds, from its turn map, and its head's doc id; None
    when the head, its map or a permalink in it cannot be read."""
    try:
        facts = (await document_state.head_facts(t.src.org, t.ns, [uri])).get(uri)
        if facts is None or facts.deleted:
            return None
        maps = await discussion_turns.turn_maps(t.src.org, t.ns, [(uri, facts.revision)])
    except Exception as e:  # noqa: BLE001 — an unread map decides nothing; the day is asked again at its next listing
        log.warning("slack turn map of %s unread: %s", address_sha256(uri), type(e).__name__)
        return None
    found = maps.get((uri, facts.revision))
    stored = slack_domain.stored_ts(found) if found is not None else None
    return (stored, facts.doc_id) if stored is not None else None


async def _retire_moved(t: _Turn, uri: str, doc_id: str) -> None:
    """Retire a channel-day whose every message moved into a thread, and queue its whole
    purge: no removal record, the text lives on in the threads."""
    if t.held is None or t.held.covers(t.src.name, uri):
        return  # retired at a listing after the release
    if len(t.purge_whole) >= PURGE_QUEUE_MAX or t.run.cut_by():
        return  # the day stays live and is asked about again at its next listing
    t.run.left -= 1
    t.gone.add(uri)
    if await sync.retire(t.src, uri):
        t.result.removed += 1
        # After the retire: a whole purge deletes the rows written before this time.
        t.purge_whole[uri] = [doc_id, utc_now().isoformat()]


# ---- the one write ----------------------------------------------------------------------


def _metadata(
    t: _Turn,
    a: slack_domain.SlackAddress,
    rendered: Rendered,
    *,
    h: str,
    read_at: datetime,
    reply_count: int,
    listing_sha256: str,
) -> dict[str, Any]:
    """A written item's metadata: ids, counts and keys, never text or a person."""
    where = {"source_thread_ts": a.thread_ts} if a.thread_ts else {"source_day": str(a.day)}
    return {
        "source_item_type": rendered.turn_map.item_type,
        "source_team_id": a.team_id,
        "source_channel_id": a.channel_id,
        "source_channel_name": t.name(a.channel_id),
        **where,
        "source_first_message_at": rendered.first_at.isoformat(),
        "source_message_count": rendered.message_count,
        "source_last_message_ts": rendered.message_ts[-1],
        "source_reply_count": reply_count,
        "source_listing_sha256": listing_sha256,
        "read_at": sync.stamp_of(read_at),
        "text_sha256": h,
    }


async def _write(
    t: _Turn,
    f: dict[str, Any],
    uri: str,
    rendered: Rendered,
    prior: dict[str, str] | None,
    *,
    read_at: datetime,
    reply_count: int = 0,
    listing_sha256: str = "",
) -> str:
    """Write one thread or channel-day with its turn map, as `sync.sync_item` expects; a
    rewrite that lost what the stored version held queues its older versions' purge."""
    h = _hash(f, rendered)
    if prior and prior["text_sha256"] == h and prior["reply_count"] == str(reply_count):
        return "unchanged"
    await sync.require_current(t.src)
    a = slack_domain.parse_address(uri)
    assert a is not None
    metadata = _metadata(
        t, a, rendered, h=h, read_at=read_at, reply_count=reply_count, listing_sha256=listing_sha256
    )
    meta = slack_domain.rendered_meta(
        rendered,
        item_id=str(f["id"]),
        address=uri,
        title=str(f["name"]),
        channel_id=a.channel_id,
        channel_name=t.name(a.channel_id),
        thread_ts=a.thread_ts,
    )
    item = DiscussionItem(meta, str(f["name"]), rendered.text, rendered.turn_map, metadata)
    kind = "Slack thread" if a.thread_ts else "Slack messages"
    try:
        written = await discussion_writes.write_item(
            t.src,
            f,
            item,
            ingested_format="slack",
            description=f"{kind} in #{t.name(a.channel_id)}",
        )
    except ChecksRequiredError as e:
        return sync.hold_for_checks(f, t.result, e)
    except ValidationError as e:
        code = e.to_detail().get("code") or "invalid"
        return sync.give_up(f, t.result, f"write_refused:{code}")
    except (sync.SourceGone, leases.LeaseLost):
        raise
    except Exception as e:  # noqa: BLE001 — one item's write must not stop the others
        log.warning("slack write of %s failed: %s", address_sha256(uri), type(e).__name__)
        return sync.wait(f, t.result, f"write_failed:{type(e).__name__}", type(e).__name__)
    if written:
        # The turn's later legs (a walk over the days leg 1 listed) see this copy.
        t.stored[str(f["id"])] = _row_of(f, uri, metadata)
    if written and prior and _lost_by(prior, rendered):
        await _queue_purge(t, uri)
    return sync.counted(t.result, written)


def _row_of(f: dict[str, Any], uri: str, metadata: dict[str, Any]) -> dict[str, str]:
    """A written item as `store.every_copy` reads it back."""
    return {
        "source_uri": uri,
        "file_id": str(f["id"]),
        "source_revision": str(f["modifiedTime"]),
        "read_at": metadata["read_at"],
        "text_sha256": metadata["text_sha256"],
        "message_count": str(metadata["source_message_count"]),
        "reply_count": str(metadata["source_reply_count"]),
        "last_message_ts": metadata["source_last_message_ts"],
        "first_message_at": metadata["source_first_message_at"],
        "listing_sha256": metadata["source_listing_sha256"],
        "searchable": "1",
    }


def _lost_by(prior: dict[str, str], rendered: Rendered) -> bool:
    """Whether a written version dropped what the stored one held; a message moved into a
    thread counts as dropped, so the version holding it is purged."""
    return slack_domain.lost_content(
        prior_count=_count(prior["message_count"]),
        prior_last_ts=prior["last_message_ts"],
        prior_read_at=prior["read_at"],
        message_ts=rendered.message_ts,
        newest_edit=rendered.newest_edit,
    )


async def _queue_purge(t: _Turn, uri: str) -> None:
    """Queue the purge of the versions below the head a rewrite just wrote."""
    try:
        facts = (await document_state.head_facts(t.src.org, t.ns, [uri])).get(uri)
    except Exception as e:  # noqa: BLE001 — a landed write must not fail on the purge queue's read
        log.warning(
            "slack purge queue: head of %s unread: %s", address_sha256(uri), type(e).__name__
        )
        return
    if facts is None or facts.deleted:
        return
    prev = t.purge_below.get(uri)
    t.purge_below[uri] = [facts.revision, prev[1] if prev else slack_domain.iso_second(t.now)]


# ---- the reply rotation -----------------------------------------------------------------


def _revision_time(d: dict[str, str]) -> datetime | None:
    return slack_domain.aware(d.get("source_revision", ""))


def _rechecked(t: _Turn) -> list[dict[str, str]]:
    """The stored threads with replies the rotation reads, in address order."""
    out = []
    for copy in sorted(t.stored.values(), key=lambda c: c["source_uri"]):
        a = slack_domain.parse_address(copy["source_uri"])
        if a is None or not a.thread_ts or _count(copy["reply_count"]) <= 0:
            continue
        entry = t.entries.get(a.channel_id)
        if entry is None or a.channel_id not in t.items or entry["status"] != "ok":
            continue
        uri = copy["source_uri"]
        if a.channel_id in t.unreadable or uri in t.excluded or uri in t.deferred:
            continue
        if uri in t.gone:
            continue
        if copy["file_id"] not in t.fetched and copy["file_id"] not in t.waiting:
            out.append(copy)
    return out


async def _recheck(t: _Turn) -> None:
    """Re-read stored threads for reply edits: the older round's floor first, then the
    recent round, then the rest of the older round's quota."""
    if _stop_now(t):
        return
    phase = t.budget.phase(WALK_SHARE_LEFT)
    threads = _rechecked(t)
    cut = t.now - timedelta(seconds=RECENT_S)
    recent = [d for d in threads if (_revision_time(d) or t.now) >= cut]
    older = [d for d in threads if (_revision_time(d) or t.now) < cut]
    want_recent = _quota(t, RECENT, recent, target_s=RECHECK_ROUND_S)
    want_older = _quota(t, OLDER, older, target_s=RECHECK_OLD_ROUND_S, least=RECHECK_OLD_MIN)
    floor_older = min(want_older, RECHECK_OLD_MIN)
    take_recent = min(want_recent, RECHECK_PER_TURN - floor_older)
    done = await _round(t, older, floor_older, phase, OLDER)
    await _round(t, recent, take_recent, phase, RECENT)
    await _round(t, older, min(want_older, RECHECK_PER_TURN - take_recent) - done, phase, OLDER)
    await _flush_removals(t)


def _quota(
    t: _Turn, key: str, queue: list[dict[str, str]], *, target_s: int, least: int = 0
) -> int:
    """What is left of the round over the turns left before its target, at the measured
    spacing."""
    r = t.rounds[key]
    rest = sum(1 for d in queue if d["source_uri"] > r["after"])
    started = slack_domain.aware(r["started"]) or t.now
    remaining = target_s - (t.now - started).total_seconds()
    return min(rest, max(least, math.ceil(rest * t.gap_s / max(remaining, t.gap_s))))


async def _round(t: _Turn, queue: list[dict[str, str]], n: int, phase: PassBudget, key: str) -> int:
    """Re-read up to `n` threads of a round from its cursor; answers how many."""
    r = t.rounds[key]
    if not queue:
        r.update(
            after="",
            started="",
            marks=[],
            prev_started=slack_domain.iso_second(t.now),
            prev_marks=[],
        )
        return 0
    if not r["after"] and not r["started"]:
        r["started"] = slack_domain.iso_second(t.now)
    rest = [d for d in queue if d["source_uri"] > r["after"]]
    done = 0
    for d in rest[: max(n, 0)]:
        if phase.exhausted() or _stop_now(t):
            break
        if await _recheck_thread(t, d) in ("stop", "channel"):
            break
        r["after"] = d["source_uri"]
        done += 1
    if done:
        _mark(r["marks"], r["after"], slack_domain.iso_second(t.now))
    if done == len(rest):
        prev = r["started"] or slack_domain.iso_second(t.now)
        r.update(prev_started=prev, prev_marks=r["marks"], after="", started="", marks=[])
    return done


def _mark(marks: list[list[str]], uri: str, at: str) -> None:
    """One mark per reading turn: [the cursor after its reads, its start]."""
    if marks and marks[-1][1] == at:
        marks[-1][0] = uri
    else:
        marks.append([uri, at])
    if len(marks) > RECHECK_MARKS:
        marks[:] = marks[1::2]


def _checked_at(r: dict[str, Any]) -> str:
    """A time at or before the last read of every thread of the round: a thread after the
    cursor was read in the previous round after its last mark at or before the cursor."""
    if not r["prev_started"]:
        return ""
    at = str(r["prev_started"])
    for uri, when in r["prev_marks"]:  # address order
        if uri > r["after"]:
            break
        at = str(when)
    return at


async def _recheck_thread(t: _Turn, d: dict[str, str]) -> str:
    """Re-read one stored thread: `unchanged`, `written` (or a write's other outcome),
    `removed`, `skipped`, `channel` or `stop`. Costs none of the document bound unless
    it writes."""
    uri = d["source_uri"]
    a = slack_domain.parse_address(uri)
    assert a is not None
    cid, ts = a.channel_id, a.thread_ts
    read_at = utc_now()
    try:
        messages = await _all_replies(t, cid, ts)
    except slack.ThreadNotFound:
        if await _confirm_gone(t, cid, ts):
            t.remove(uri, cause="store_deleted")
            return "removed"
        return "unchanged"
    except slack.TooLarge:
        return "skipped"
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "channel"
        t.result.fail("failed", sync.client_error(e))
        return "skipped"
    t.fetched.add(d["file_id"])
    rendered = await _render(t, cid, messages, "slack_thread", ts)
    if rendered is None:
        t.remove(uri, cause="store_deleted")
        return "removed"
    f = _thread_item(
        t, cid, ts, max(ts, str(messages[0].get("latest_reply") or ts), key=slack_domain.ts_key)
    )
    replies = _reply_count(messages)
    if d["text_sha256"] == _hash(f, rendered) and d["reply_count"] == str(replies):
        return "unchanged"
    if t.run.left <= 0:
        return "stop"
    t.run.left -= 1
    return await _write(t, f, uri, rendered, d, read_at=read_at, reply_count=replies)


# ---- older versions and moved days ------------------------------------------------------


async def _purge_queued(t: _Turn) -> None:
    """Purge what the queues hold once their oldest entry is an hour old (or a batch is
    full): older versions below each head, then retired moved days whole."""
    if t.held is None or _stop_now(t):
        return
    held = t.held
    for uri in [u for u in t.purge_below if held.covers(t.src.name, u)]:
        del t.purge_below[uri]  # holds win; the retired purge takes them once released
    await _purge_below(t)
    await _purge_whole(t, held)


def _batch(t: _Turn, queue: dict[str, list[Any]], held: HeldSet | None = None) -> list[str]:
    """The first PURGE_PER_TURN addresses of a queue by queued_at (none `held` covers),
    [] while the queue is short and its oldest entry younger than PURGE_MIN_AGE_S."""
    if not queue or t.run.budget.exhausted():
        return []
    order = sorted(
        (u for u in queue if held is None or not held.covers(t.src.name, u)),
        key=lambda u: slack_domain.aware(queue[u][1]) or t.now,
    )
    if not order:
        return []
    oldest = slack_domain.aware(queue[order[0]][1]) or t.now
    if len(order) < PURGE_PER_TURN and (t.now - oldest).total_seconds() < PURGE_MIN_AGE_S:
        return []
    return order[:PURGE_PER_TURN]


async def _purge_below(t: _Turn) -> None:
    uris = _batch(t, t.purge_below)
    if not uris:
        return
    try:
        res = await document_purge.purge_documents(
            t.src.org,
            t.ns,
            uris,
            below_revision={u: int(t.purge_below[u][0]) for u in uris},
            vectors="window",
        )
    except Exception as e:  # noqa: BLE001 — a failed purge must not lose the turn's listing state; the queue stays
        log.warning("slack purge of older versions failed: %s", type(e).__name__)
        return
    for uri in res.done:
        t.purge_below.pop(uri, None)


async def _purge_whole(t: _Turn, held: HeldSet) -> None:
    uris = _batch(t, t.purge_whole, held)
    if not uris:
        return
    # Naive UTC, as a ClickHouse time reads: the rows written before the retire go.
    removed_at = {
        u: (slack_domain.aware(t.purge_whole[u][1]) or t.now).astimezone(UTC).replace(tzinfo=None)
        for u in uris
    }
    try:
        res = await document_purge.purge_documents(
            t.src.org,
            t.ns,
            uris,
            removed_doc_ids={u: {str(t.purge_whole[u][0])} for u in uris},
            removed_at=removed_at,
            vectors="window",
        )
    except Exception as e:  # noqa: BLE001 — a failed purge must not lose the turn's listing state; the queue stays
        log.warning("slack purge of moved days failed: %s", type(e).__name__)
        return
    for uri in res.done:
        t.purge_whole.pop(uri, None)
    for uri in res.unremoved:
        # Restored before its purge: a live day again, which its next listing handles.
        t.purge_whole.pop(uri, None)
        log.info("slack moved day restored before its purge: %s", address_sha256(uri))


# ---- what the turn records --------------------------------------------------------------


def _changes_reflected(t: _Turn) -> str:
    """The oldest finished walk's start of the readable channels; '' while one has none."""
    ok = [e for cid, e in t.entries.items() if cid in t.items and e["status"] == "ok"]
    times = [(at, e["walked_at"]) for e in ok if (at := slack_domain.aware(e["walked_at"]))]
    if not ok or len(times) < len(ok):
        return ""
    return str(min(times)[1])


def _bounded(queue: dict[str, list[Any]], now: datetime) -> dict[str, list[Any]]:
    """At most PURGE_QUEUE_MAX entries, the newest kept."""
    if len(queue) <= PURGE_QUEUE_MAX:
        return queue
    newest = sorted(queue, key=lambda u: slack_domain.aware(queue[u][1]) or now, reverse=True)
    return {u: queue[u] for u in newest[:PURGE_QUEUE_MAX]}


def _record_follow(t: _Turn) -> None:
    """The turn's cursors, rounds, follow times and purge queues, into its state."""
    state = t.result.kind_state
    state["slack_channel_cursor"] = t.channel_cursor
    state["slack_walk_cursor"] = t.walk_cursor
    for key, r in t.rounds.items():
        state[key] = r
    for key, name in CHECKED_KEY.items():
        state[name] = _checked_at(t.rounds[key])
    walked = _changes_reflected(t)
    state["slack_changes_reflected_at"] = walked
    state["full_listed_at"] = walked
    state["slack_purge_below"] = _bounded(t.purge_below, t.now)
    state["slack_purge_whole"] = t.purge_whole


__all__ = [
    "APP_CHANNEL_PAGES",
    "CHECKED_KEY",
    "HISTORY_PAGES_PER_CHANNEL",
    "MAX_WAIT_S",
    "OLDER",
    "RECENT",
    "SLACK_TURN_SHARE",
    "lane_of",
    "turn",
]
