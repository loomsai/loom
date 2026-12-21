"""What the catalogue shows of a source that a read cannot afford to compute: its items and
their states, its copies counted per item and access list, and its four clocks, written to
`loom.knowledge_source_stats` one generation at a time (docs/features/knowledge.md,
Catalogue).

`refresh` runs for a source shown to every reader of its namespace from the catalogue leg
of the governance pass, under its sync turn's lease, and for a mirrored source at the end
of its sync turn, in the turn's private scope: every row of a mirrored source lives in its
mirror, so nothing derived from a mirror leaves it. A generation is one `computed_at`.
The clocks row is written every refresh and names the item and count generations that
stand (`Standing`), so a read takes their rows by key; the item rows and the count rows
are each written only when they changed (their digest) or the generation that stands is
older than STATS_REWRITE_S, so an unchanged source writes one row a refresh. A generation
stands for STANDS_MAX_S at most, a day short of the table's TTL: a count kept through
failed count reads stops standing then, and a read takes no generation older, so the TTL
never takes the rows of a generation that stands.

The copies are counted again only when they changed since the last count (their mark,
`catalog_store.copies_marks`: a write or a delete of a copy that carries the source's
ownership tag moves it, and another source's write in the same namespace does not) or that
count is older than STATS_REWRITE_S. The governance pass counts the copies of every due
source of one namespace in one read (`count_owners`); a mirrored source's turn counts its
own. A source with more than STATS_ROWS_MAX item and access-list groups gets no count rows
at all (`too_many`), never a partial figure, and is not counted again for STATS_REWRITE_S.
Nothing is written until every live replica runs the table's migration
(`require_stats_fleet`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, get_args

from server.auth import machines
from server.core import ch
from server.core.datetimes import as_aware_utc, parse_iso_aware, to_whole_ms, utc_now
from server.core.errors import BackendUnavailableError
from server.knowledge.app import catalog_tags, slack_sources
from server.knowledge.app.catalog_tags import Owner
from server.knowledge.domain import catalog_card, modes, slack, slack_follow
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.source_contract import (
    ClockName,
    LagBounds,
    clamp_deletion,
    default_bounds,
)
from server.knowledge.domain.sources import (
    NAMESPACE_ACCESS,
    KnowledgeSource,
    follow_item,
    is_worker_source,
    item_key,
    json_object,
    private_slack,
    sync_of_state,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.catalog import ShownStat, StatRow, stat_row
from server.observability.metrics import record_source_clock_lag
from server.settings import settings

ROUTE = "knowledge.catalog.refresh"
STATS_ROWS_MAX = 20_000  # not a setting: item and access-list groups one source's count reads
STATS_REWRITE_S = 86_400  # not a setting: an unchanged generation is rewritten daily, in the TTL
STATS_TTL_S = 7 * 86_400  # not a setting: the stats table's TTL, which its migration sets
STANDS_MAX_S = STATS_TTL_S - 86_400  # not a setting: a generation stands a day short of the TTL
REFRESH_AFTER_S = 900  # not a setting: the worker's cadence; a newer clocks row is not refreshed
CLOCKS: tuple[ClockName, ...] = get_args(ClockName)
CHAT_KIND = "slack"


async def require_stats_fleet() -> bool:
    """Whether every live replica runs the stats table's migration, so every build that
    erases a namespace deletes its rows. Until then nothing is written. Heartbeats that
    could not be read raise, so the pass notes the failure rather than skip in silence."""
    upgraded = await machines.fleet_state(ch.get_client(), catalog_store.STATS_MIGRATION)
    if upgraded is None:
        raise BackendUnavailableError("the replicas' heartbeats could not be read")
    return upgraded


def refresh_due(newest: datetime | None, now: datetime) -> bool:
    """Whether a source whose newest clocks row is `newest` (None: none) is refreshed."""
    return newest is None or now - as_aware_utc(newest) >= timedelta(seconds=REFRESH_AFTER_S)


@dataclass(frozen=True, slots=True)
class Item:
    """One item of a source as its item row records it."""

    key: str
    name: str
    follow_state: str = ""
    content_at: datetime | None = None
    confirmation: str = catalog_card.CONFIRMED
    pending_since: datetime | None = None


def items_of(
    src: KnowledgeSource, detail: Mapping[str, Any], *, notice_sha256: str = ""
) -> list[Item]:
    """The items the source is configured with, each named by its `name` or id, a chat
    source's channels by the name, status and last recent listing its sync state holds;
    an item with no `<type>:<id>` key (a filter) is none. Then a chat source's followed
    channels (`followed_items`), `notice_sha256` naming its current notice."""
    channels = detail.get("slack_channels") if src.kind == CHAT_KIND else None
    out: dict[str, Item] = {}
    for raw in src.items:
        key = item_key(raw)
        if not catalog_card.ITEM_KEY_RE.fullmatch(key) or key in out:
            continue
        name = str(raw.get("name") or raw.get("id") or key)
        entry = channels.get(str(raw.get("id"))) if isinstance(channels, Mapping) else None
        if isinstance(entry, Mapping):
            out[key] = Item(
                key,
                str(entry.get("name") or name),
                follow_state=str(entry.get("status") or ""),
                content_at=slack.parse_ts(str(entry.get("since") or "")),
            )
        else:
            out[key] = Item(key, name)
    follow = follow_item(src.items) if src.kind == CHAT_KIND else None
    if follow is not None and isinstance(channels, Mapping):
        confirmed = detail.get("follow_confirmed")
        for item in followed_items(channels, follow, confirmed, notice_sha256):
            out.setdefault(item.key, item)
    return list(out.values())


def followed_items(
    channels: Mapping[str, Any], follow: Mapping[str, Any], confirmed: Any, notice_sha256: str
) -> list[Item]:
    """The channels a follow item follows, by id: each one it reads or the follow limit
    left out, and each one waiting for its notice (`slack_follow.waits`, the rule every
    reader of them applies: its patterns still match and no confirmation of the current
    notice, `notice_sha256`, was given since it began to wait), with when it began. A
    confirmed one is read from the next sync turn on, so it waits no longer here; one the
    patterns no longer match is dropped by the next resolution, nothing of it read."""
    rule = slack_follow.FollowItem.of(follow)
    given = slack_follow.confirmations(confirmed)
    out: list[Item] = []
    for cid, raw in sorted(channels.items()):
        if not isinstance(raw, Mapping) or raw.get("follow") not in slack_follow.FOLLOWED:
            continue
        entry = slack.channel_entry(dict(raw))
        state = entry["follow"]
        if state == catalog_card.PENDING_NOTICE:
            if slack_follow.waits(entry, given.get(cid), rule, notice_sha256):
                out.append(
                    Item(
                        catalog_card.CHANNEL_ITEM + cid,
                        entry["name"] or cid,
                        follow_state=state,
                        confirmation=catalog_card.PENDING_NOTICE,
                        pending_since=parse_iso_aware(entry["pending_since"]),
                    )
                )
                continue
            if not slack_follow.still_matches(entry, rule):
                continue
        out.append(
            Item(
                catalog_card.CHANNEL_ITEM + cid,
                entry["name"] or cid,
                follow_state=state if state == "follow_capped" else entry["status"],
                content_at=slack.parse_ts(entry["since"]),
            )
        )
    return out


async def _notice_sha256(src: KnowledgeSource, detail: Mapping[str, Any]) -> str:
    """The hash of the notice a confirmation of the source's followed channels names now,
    built only for a chat source with a follow item and a waiting channel confirmed since
    it began to wait (`slack_follow.confirmed_waiting`, as the worklist builds it); ''
    for any other, whose waiting channels no notice decides."""
    if src.kind != CHAT_KIND or follow_item(src.items) is None:
        return ""
    if not slack_follow.confirmed_waiting(detail):
        return ""
    return await slack_sources.follow_notice_sha256(src, dict(detail))


def bounds_for(src: KnowledgeSource) -> LagBounds:
    """The source's lag bounds from the settings, its deletion bound clamped to
    `knowledge_source_deletion_lag_max_seconds`."""
    deletion_max = settings.knowledge_source_deletion_lag_max_seconds
    bounds = default_bounds(
        sync_interval_s=settings.knowledge_source_sync_interval_seconds,
        content_factor=settings.knowledge_source_age_objective_factor,
        acl_stale_s=settings.knowledge_source_acl_stale_seconds,
        deletion_max_s=deletion_max,
        worker_withhold_s=settings.knowledge_source_worker_copy_withhold_seconds,
        worker=is_worker_source(src),
    )
    return clamp_deletion(bounds, deletion_max)


def synced_at(src: KnowledgeSource, detail: Mapping[str, Any]) -> datetime | None:
    """When the source last synced: a worker's last verified turn, else its last turn."""
    if is_worker_source(src):
        return schedule.parsed_time(schedule.turn_state(dict(detail)).verified_at)
    return schedule.parsed_time(sync_of_state(dict(detail)).get("last_synced_at"))


def clocks_of(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    *,
    listed_at: datetime | None,
    now: datetime,
) -> modes.Clocks:
    """The four clocks: content from the last complete turn (else the last sync, a
    worker's last verified turn); permissions, for a mirrored source, from its mirror's
    listing start (`listed_at`); discoverability, which no source has yet; deletion from
    the last complete listing (a worker's last verified turn), which always withholds for
    mirrored and worker copies."""
    worker = is_worker_source(src)
    mirrored = src.access != NAMESPACE_ACCESS
    bounds = bounds_for(src)
    written = synced_at(src, detail)
    content_at = written if worker else parse_iso_aware(detail.get("last_complete_at")) or written
    deletion_at = written if worker else parse_iso_aware(detail.get("full_listed_at"))
    evidence: dict[ClockName, tuple[datetime | None, int, bool]] = {
        "content": (content_at, bounds.content_s, True),
        "permissions": (listed_at, bounds.permissions_s, mirrored),
        "discoverability": (None, bounds.discoverability_s, False),
        "deletion": (deletion_at, bounds.deletion_s, True),
    }
    return modes.Clocks(
        **{
            name: _clock(name, at, bound, now, applies=applies, withhold=mirrored or worker)
            for name, (at, bound, applies) in evidence.items()
        }
    )


def _clock(
    name: ClockName,
    at: datetime | None,
    bound_s: int,
    now: datetime,
    *,
    applies: bool,
    withhold: bool,
) -> modes.Clock:
    """One clock judged at `now`: its time when it applies, its bound and its state, the
    deletion clock withheld past its bound when the copies always withhold (`withhold`)."""
    return modes.Clock(
        at if applies else None,
        bound_s,
        modes.clock_state(
            name,
            at,
            bound_s,
            now,
            applies=applies,
            deletion_action="flag",
            always_withhold=withhold,
        ),
    )


def judged(src: KnowledgeSource, clocks: modes.Clocks, now: datetime) -> modes.Clocks:
    """The clocks a clocks row holds, each state judged again at `now` from its time and
    bound, so a state never outlives the refresh that wrote it; one that did not apply
    still does not."""
    withhold = src.access != NAMESPACE_ACCESS or is_worker_source(src)
    stored = {name: getattr(clocks, name) for name in CLOCKS}
    return modes.Clocks(
        **{
            name: _clock(
                name, c.at, c.bound_s, now, applies=c.state != "not_applicable", withhold=withhold
            )
            for name, c in stored.items()
        }
    )


def content_clock(at: datetime | None, bound_s: int, now: datetime) -> modes.Clock:
    """A content clock judged at `now`: it applies to every source, and past its bound it
    reads behind, whoever holds the copies."""
    return _clock("content", at, bound_s, now, applies=True, withhold=False)


def content_state(at: datetime | None, content: modes.Clock, now: datetime) -> modes.ClockState:
    """An item's content state at `now`: its own time (a channel's last recent listing),
    else the source's content clock's, against the content bound."""
    return content_clock(at or content.at, content.bound_s, now).state


def listing_state(clocks: modes.Clocks, mirrored: bool) -> str:
    """A mirrored item's listing-state code: fresh within the permissions bound, stale past
    it, unknown with no listing; '' for an item shown to every reader."""
    if not mirrored:
        return ""
    if clocks.permissions.at is None:
        return "unknown"
    return "fresh" if clocks.permissions.state == "current" else "stale"


def _iso(at: datetime | None) -> str | None:
    return as_aware_utc(at).isoformat() if at is not None else None


@dataclass(frozen=True, slots=True)
class Generation:
    """A generation of a source's item or count rows: its `computed_at`, which with the
    source and the kind is the key its rows are read by, and the digest of its rows."""

    at: datetime
    digest: str


@dataclass(frozen=True, slots=True)
class CountRead:
    """A source's last count of its copies: when it ran, its copies' mark then
    (`catalog_store.copies_marks`), and the count generation it left; None when it found
    more than STATS_ROWS_MAX groups (`too_many`), which counts nothing."""

    read_at: datetime
    mark: str
    generation: Generation | None


@dataclass(frozen=True, slots=True)
class Standing:
    """What a source's newest clocks row says stands: its item generation and its last
    count of its copies."""

    items: Generation | None = None
    counts: CountRead | None = None

    @property
    def count_generation(self) -> Generation | None:
        """The count generation that stands; None before a count, or after one that found
        too many groups."""
        return self.counts.generation if self.counts is not None else None


def stands(g: Generation | None, now: datetime) -> Generation | None:
    """`g` while it stands: younger than STANDS_MAX_S, so the table's TTL is a day or more
    from taking its rows; None after, and for none."""
    if g is None or now - g.at >= timedelta(seconds=STANDS_MAX_S):
        return None
    return g


def kept(last: CountRead | None, now: datetime) -> CountRead | None:
    """The last count when no count is read now: none once its generation no longer
    stands (`stands`), so the card answers no count rather than one of rows the TTL took,
    and the next refresh counts again."""
    if last is not None and last.generation is not None and stands(last.generation, now) is None:
        return None
    return last


def _generation(raw: Any) -> Generation | None:
    if not isinstance(raw, Mapping):
        return None
    at = parse_iso_aware(raw.get("at"))
    return Generation(at, str(raw.get("digest") or "")) if at is not None else None


def standing(body: str) -> Standing:
    """The generations a clocks row's body points at; none for a body this build cannot
    read, so the next refresh writes both again."""
    found = json_object(body)
    raw = found.get("counts")
    read_at = parse_iso_aware(raw.get("read_at")) if isinstance(raw, Mapping) else None
    counts = (
        CountRead(read_at, str(raw.get("mark") or ""), _generation(raw))
        if isinstance(raw, Mapping) and read_at is not None
        else None
    )
    return Standing(_generation(found.get("items")), counts)


# A generation's namespace, source id and kind, which its `computed_at` completes to the
# key its rows are read by.
GenerationOf = tuple[str, str, catalog_store.StatKind]


async def latest_and_pinned[T](
    read: Callable[[datetime | None], Awaitable[T]], pin: datetime | None
) -> tuple[T, T]:
    """What `read` answers of the newest rows, and of the newest written at or before
    `pin` (the same with none), read at once."""
    if pin is None:
        latest = await read(None)
        return latest, latest
    return await asyncio.gather(read(None), read(pin))


@dataclass(frozen=True, slots=True)
class HeldRows:
    """What `read_held` serves: the rows, in key order, and the generations it read whole.
    A STATS_READ_MAX cut (`cut`) leaves out every row of the (namespace, source id) the
    row past the bound belongs to and of each later one, and none of their generations is
    whole."""

    rows: list[ShownStat]
    whole: frozenset[GenerationOf]
    cut: bool = False


def _identity(r: ShownStat) -> tuple[str, str, str, str, str]:
    """What a row stands for in its generation: its item and its access list."""
    return (r["namespace"], r["source_id"], r["kind"], r["item_key"], r["access_json"])


async def read_held(
    org: str, read: Mapping[GenerationOf, datetime], current: Mapping[GenerationOf, datetime]
) -> HeldRows:
    """The rows of the generations `read` names that the generations standing now
    (`current`) still hold: every row of one that still stands, none of one with no
    generation now, and of one replaced since, the rows whose item and access list its
    successor holds too. A later page of a catalogue reads its first page's generations,
    so its entries sort by the same counts, and serves none of their rows the newest no
    longer holds: an item removed since, or an access list its copies no longer carry,
    admits no reader. One read when no generation was replaced."""
    replaced = {g: at for g, at in current.items() if read.get(g, at) != at}
    found = catalog_store.read_stats(org, [(*g, at) for g, at in read.items()])
    successors: list[ShownStat] = []
    if replaced:
        newer = catalog_store.read_stats(org, [(*g, at) for g, at in replaced.items()])
        rows, successors = await asyncio.gather(found, newer)
    else:
        rows = await found
    # Rows come in key order: the (namespace, source id) of the row past the bound, and
    # every later one, may be cut.
    cuts = [
        (part[-1]["namespace"], part[-1]["source_id"])
        for part in (rows, successors)
        if len(part) > catalog_store.STATS_READ_MAX
    ]
    cut_from = min(cuts, default=None)
    kept = {_identity(r) for r in successors}

    def whole(g: tuple[str, str, str]) -> bool:
        return g in current and (cut_from is None or g[:2] < cut_from)

    def served(r: ShownStat) -> bool:
        row = _identity(r)
        return whole(row[:3]) and (row[:3] not in replaced or row in kept)

    return HeldRows(
        [r for r in rows if served(r)], frozenset(g for g in read if whole(g)), cut=bool(cuts)
    )


def _generation_json(g: Generation | None) -> dict[str, Any]:
    return {"at": _iso(g.at), "digest": g.digest} if g is not None else {"at": None}


def clocks_body(
    clocks: modes.Clocks,
    *,
    incident_at: datetime | None,
    items: Generation | None,
    counts: CountRead | None,
) -> dict[str, Any]:
    """The clocks row's body: each clock's time, bound and state; from when a source that
    raises the deletion incident raises it (`deletion_incident_at`); and what stands, the
    item generation and the last count with its generation, so a read names their rows by
    key."""
    shown = {name: getattr(clocks, name) for name in CLOCKS}
    return {
        "clocks": {
            name: {"at": _iso(c.at), "bound_s": c.bound_s, "state": c.state}
            for name, c in shown.items()
        },
        "deletion_incident_at": _iso(incident_at),
        "items": _generation_json(items) if items is not None else None,
        "counts": (
            {
                "read_at": _iso(counts.read_at),
                "mark": counts.mark,
                **_generation_json(counts.generation),
            }
            if counts is not None
            else None
        ),
    }


def clocks_from_body(body: str) -> modes.Clocks | None:
    """The clocks a clocks row's body holds; None for a body this build cannot read."""
    raw = json_object(body).get("clocks")
    if not isinstance(raw, Mapping):
        return None
    try:
        return modes.Clocks(
            **{
                name: modes.Clock(
                    parse_iso_aware(raw[name]["at"]), int(raw[name]["bound_s"]), raw[name]["state"]
                )
                for name in CLOCKS
            }
        )
    except (KeyError, TypeError, ValueError):
        return None


def digest(rows: Sequence[Mapping[str, Any]]) -> str:
    """The digest of a generation's rows, over every column but its time and its body."""
    shown = [{k: v for k, v in r.items() if k not in ("computed_at", "body")} for r in rows]
    return hashlib.sha256(json.dumps(shown, sort_keys=True, default=str).encode()).hexdigest()


def rewrite_due(standing: Generation | None, d: str, now: datetime) -> bool:
    """Whether a generation of digest `d` is written: none stands, another digest does, or
    the one that stands is older than STATS_REWRITE_S."""
    if standing is None or standing.digest != d:
        return True
    return now - standing.at >= timedelta(seconds=STATS_REWRITE_S)


def counts_due(last: CountRead | None, mark: str, now: datetime) -> bool:
    """Whether the copies are counted again: never counted, the last count older than
    STATS_REWRITE_S, or a write or delete of one of them since it (another mark). A count
    that found too many groups waits STATS_REWRITE_S, whatever was written since."""
    if last is None or now - last.read_at >= timedelta(seconds=STATS_REWRITE_S):
        return True
    return last.generation is not None and last.mark != mark


def count_stats(groups: Sequence[Mapping[str, Any]], *, mirrored: bool) -> list[dict[str, Any]]:
    """One count per (item key, access list) of the copies' groups: a mirrored source's
    keyed by each list's digest, a namespace-wide source's summed per item."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for g in groups:
        access = str(g["access_json"]) if mirrored else ""
        key = (str(g["item_key"]), catalog_card.access_digest(access, mirrored=mirrored))
        oldest, newest = as_aware_utc(g["oldest_at"]), as_aware_utc(g["newest_at"])
        held = out.setdefault(
            key,
            {
                "item_key": key[0],
                "access_digest": key[1],
                "access_json": access,
                "documents": 0,
                "oldest_at": oldest,
                "newest_at": newest,
            },
        )
        held["documents"] += int(g["documents"])
        held["oldest_at"] = min(held["oldest_at"], oldest)
        held["newest_at"] = max(held["newest_at"], newest)
    return [out[k] for k in sorted(out)]


@dataclass(frozen=True, slots=True)
class Counted:
    """One source's copies as a count read found them: when it ran, their mark then, and
    their groups; None past STATS_ROWS_MAX."""

    read_at: datetime
    mark: str
    groups: list[dict[str, Any]] | None


async def count_owners(
    org: str,
    namespace: str,
    owners: Sequence[tuple[Owner, CountRead | None]],
    now: datetime,
) -> dict[str, Counted]:
    """{source id: its copies} of each source among `owners`, all with copies in
    `namespace` and each with its last count, whose count is due (`counts_due` on its own
    copies' mark): one mark read of the namespace for all of them and, when any is due, one
    count read for those, each owner's groups taken by its ownership tag and writer."""
    sources = [(o.source.source_id, o, last) for o, last in owners if o.source is not None]
    if not sources:
        return {}
    marks = await catalog_store.copies_marks(org, namespace, [o.copies[1] for _, o, _ in sources])
    due = [(sid, o) for sid, o, last in sources if counts_due(last, marks[o.copies[1]], now)]
    if not due:
        return {}
    rows = await catalog_store.count_rows(
        org,
        namespace,
        tags=[o.copies[1] for _, o in due],
        actors=[o.actor for _, o in due],
        per_owner=STATS_ROWS_MAX + 1,
    )
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault((str(r["owner_tag"]), str(r["actor"])), []).append(r)
    out: dict[str, Counted] = {}
    for sid, o in due:
        found = groups.get((o.copies[1], o.actor), [])
        out[sid] = Counted(now, marks[o.copies[1]], found if len(found) <= STATS_ROWS_MAX else None)
    return out


async def _state(src: KnowledgeSource, at: str) -> dict[str, Any]:
    """The source's sync state: a mirrored source's own row under its mirror and id, else
    its namespace row. A failed read raises: nothing is written for the source."""
    if src.access == NAMESPACE_ACCESS:
        found = await source_store.read_states(src.org, src.namespace, {src.name: src.source_id})
        return json_object((found.get(src.name) or {}).get("detail", ""))
    found = await source_store.read_states(src.org, at, {src.source_id: src.source_id})
    return json_object((found.get(src.source_id) or {}).get("detail", ""))


async def _listed_at(src: KnowledgeSource, at: str) -> datetime | None:
    """When the mirror's last complete listing of a mirrored source started."""
    if src.access == NAMESPACE_ACCESS:
        return None
    rows = await access_store.listings(src.org, [(at, src.source_id)])
    return as_aware_utc(rows[0]["started_at"]) if rows else None


def deletion_incident_at(
    src: KnowledgeSource, clocks: modes.Clocks, now: datetime
) -> datetime | None:
    """From when the source raises the deletion incident, which a read judges against its
    own time: twice the deletion bound after its last complete listing, or after it was
    added while it has none, so a new one raises none before its first listing could have
    completed; `now` when that is past or unreadable (`modes.deletion_incident`). None for
    a source that raises none: a mirrored one or a worker's."""
    if src.access != NAMESPACE_ACCESS or is_worker_source(src):
        return None
    since = clocks.deletion.at or (as_aware_utc(src.created_at) if src.created_at else None)
    bound = clocks.deletion.bound_s
    if since is None or modes.deletion_incident(since, bound, now):
        return now
    return as_aware_utc(since) + timedelta(seconds=2 * bound)


async def refresh(
    src: KnowledgeSource, *, counted: Counted | None = None, read_counts: bool = True
) -> int:
    """One generation of the source's rows, in its copies' namespace (`domain.home`): its
    items, its copies counted when due, and its clocks; the rows it wrote. `counted` is a
    count the caller read for it; without one, `read_counts` counts the copies here when
    their count is due. A source whose newest clocks row is younger than REFRESH_AFTER_S,
    or whose copies have no known namespace, writes nothing. The rows are stamped once
    everything they hold is read: a catalogue's later pages read the rows stamped by
    their first page's time (`catalog`), so a row stamped before a long count would land
    after that page yet be read by the pages after it."""
    owner = catalog_tags.source_owner(src)
    if owner is None:
        return 0
    at = owner.copies[0]
    mirrored = src.access != NAMESPACE_ACCESS
    judged = to_whole_ms(utc_now())  # the column's precision
    newest = (await catalog_store.newest_clocks_of(src.org, [at], [src.source_id])).get(
        (at, src.source_id)
    )
    if not refresh_due(newest[0] if newest else None, judged):
        return 0
    before = standing(newest[1]) if newest else Standing()
    detail = await _state(src, at)
    listed_at = await _listed_at(src, at)
    notice = await _notice_sha256(src, detail)
    if counted is None and read_counts:
        found = await count_owners(src.org, at, [(owner, before.counts)], judged)
        counted = found.get(src.source_id)
    now = to_whole_ms(utc_now())
    clocks = clocks_of(src, detail, listed_at=listed_at, now=now)

    def row(kind: catalog_store.StatKind, **columns: Any) -> StatRow:
        return stat_row(
            src.org,
            at,
            src.source_id,
            home_namespace=src.namespace,
            source_name=src.name,
            kind=kind,
            computed_at=now,
            **columns,
        )

    listed = listing_state(clocks, mirrored)
    # No viewer learns of a channel a source of private channels waits to read before its
    # notice is confirmed: such a waiting channel shows to admins alone.
    hides_waiting = private_slack(src)
    items = [
        row(
            "item",
            item_key=i.key,
            item_name=i.name,
            item_private=mirrored
            or (hides_waiting and i.confirmation == catalog_card.PENDING_NOTICE),
            follow_state=i.follow_state,
            confirmation=i.confirmation,
            pending_since=i.pending_since,
            listing_state=listed,
            content_at=i.content_at,
            content_state=content_state(i.content_at, clocks.content, now),
        )
        for i in items_of(src, detail, notice_sha256=notice)
    ]
    out: list[StatRow] = []
    item_digest = digest(items)
    shown_items = before.items
    if rewrite_due(shown_items, item_digest, now):
        out += items
        shown_items = Generation(now, item_digest)

    last = kept(before.counts, now)
    if counted is not None and counted.groups is None:
        last = CountRead(counted.read_at, counted.mark, None)  # too many groups
    elif counted is not None and counted.groups is not None:
        counts = [row("count", **c) for c in count_stats(counted.groups, mirrored=mirrored)]
        count_digest = digest(counts)
        generation = before.count_generation
        if rewrite_due(generation, count_digest, now):
            out += counts
            generation = Generation(now, count_digest)
        last = CountRead(counted.read_at, counted.mark, generation)

    body = clocks_body(
        clocks,
        incident_at=deletion_incident_at(src, clocks, now),
        items=shown_items,
        counts=last,
    )
    out.append(row("clocks", body=json.dumps(body)))
    await catalog_store.write_stats(out)
    for name in CLOCKS:
        if (clock := getattr(clocks, name)).at is not None:
            record_source_clock_lag(name, (now - as_aware_utc(clock.at)).total_seconds())
    return len(out)
