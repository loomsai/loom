"""knowledge.source.* for a `slack` source: its add options and attestation, the probe
of its channels, the notice to their members, its config and channel answers, and
`update`, which adds, removes and reads again channels.

A slack source reads named public channels through an internal app's bot token. Each
channel is read from when it was added (`read_from`, stamped here, never a caller's),
and the threads started `backfill_days` before. The person adding a channel says its
members were told (`members_notified`) after posting the notice `notice_for` builds;
without that, a call checks the channels and answers the notice, writing nothing.

Every write of a slack source waits until each live process knows the kind
(`require_fleet`): an older build's sync would run its folder turn on the row.
"""

from __future__ import annotations

import dataclasses
import logging
import math
from collections.abc import Iterable
from datetime import datetime
from typing import Any, NamedTuple

from server.auth import machines
from server.core import ch
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    BackendUnavailableError,
    BadConfigError,
    OverloadedError,
    SourceReplacedError,
    ValidationError,
)
from server.core.ttl_cache import TtlCache
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceChannel,
    KnowledgeSourceProbe,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
)
from server.knowledge.app import source_probes
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import (
    DEFAULT_BACKFILL_DAYS,
    MAX_BACKFILL_DAYS,
    MAX_SLACK_CHANNELS,
    SLACK_SOURCE_MIGRATION,
    KnowledgeSource,
)
from server.knowledge.store import sources as store

log = logging.getLogger("loom.knowledge.sources")

MEMBERS_NOT_NOTIFIED = (
    "members_notified: true is required: post the notice (detail.notice) in each channel, "
    "then try again with members_notified true"
)
# Why a channel cannot be added, by its status: what a refusal says of it.
_REFUSED_WORDS = {
    "channel_private": "Loom reads public channels only",
    "channel_external": "Loom does not read channels shared with another organisation",
    "not_in_channel": "invite the app to the channel, then try again",
    "channel_not_found": "no such channel in this workspace",
    "archived": "an archived channel has nothing new to read",
}
# A channel's status in the words a check's summary uses.
_STATUS_WORDS = {
    "ok": "readable",
    "channel_private": "private",
    "channel_external": "shared with another organisation",
    "archived": "archived",
    "not_in_channel": "the app is not in it",
    "channel_not_found": "deleted in Slack",
}
_NAMED = 10  # not a setting: channels one message names
# The sources whose lost config was logged by this process, by source id: once each.
_CONFIG_LOST: TtlCache[str, bool] = TtlCache(math.inf, name="slack.config_lost", maxsize=10_000)


def require_add_fields(input: KnowledgeSourceAddInput, kind: str) -> int:
    """The `backfill_days` a slack add reads with (DEFAULT_BACKFILL_DAYS unless given);
    0 for another kind, which takes neither of the slack options."""
    if kind != "slack":
        if input.backfill_days is not None or input.members_notified:
            raise BadConfigError("backfill_days and members_notified: a slack source's options")
        return 0
    if input.credential_mode != "shared":
        raise BadConfigError(
            "a slack source reads with a shared credential: an internal app's bot token"
        )
    return DEFAULT_BACKFILL_DAYS if input.backfill_days is None else input.backfill_days


async def require_attested(input: KnowledgeSourceAddInput, kind: str, backfill_days: int) -> None:
    """A slack add that writes needs `members_notified`: BAD_CONFIG
    `members_not_notified` with the notice to post, before any Slack request. A dry run
    passes: it answers the notice itself. Another kind takes no attestation."""
    if kind != "slack" or input.dry_run or input.members_notified:
        return
    notice = await notice_for(
        input.org, input.namespace, backfill_days=backfill_days, mining=input.mine_decisions
    )
    raise BadConfigError(MEMBERS_NOT_NOTIFIED, reason="members_not_notified", notice=notice)


async def require_fleet() -> None:
    """503 until every live process knows the slack kind
    (docs/architecture/rolling-upgrades.md). An unread fleet refuses too."""
    if not await machines.fleet_at(ch.get_client(), SLACK_SOURCE_MIGRATION):
        raise OverloadedError(
            "not every Loom process reads a Slack source yet; retry once the rollout is done",
            retry_after_s=30,
        )


async def _title(org: str, namespace: str) -> str | None:
    """The namespace's title as a notice names it; None when it could not be read."""
    # Imported here: server.identity.app.namespace imports server.knowledge.app.sources.
    from server.identity.app.namespace import namespace_title

    try:
        return await namespace_title(org, namespace)
    except Exception as e:  # noqa: BLE001 — an unread title answers no notice, never a guessed one
        log.warning("slack notice of %s: the namespace title was not read: %s", namespace, e)
        return None


def _notice(title: str | None, *, backfill_days: int, mining: bool) -> str:
    if title is None:
        return ""
    return slack_domain.notice_text(
        backfill_days=backfill_days, namespace_title=title, mining=mining
    )


async def notice_for(org: str, namespace: str, *, backfill_days: int, mining: bool) -> str:
    """The notice the person adding channels posts in each, for a source of `namespace`
    with these options; '' when a read it needs failed, so a client offers no
    attestation of a notice it could not show."""
    return _notice(await _title(org, namespace), backfill_days=backfill_days, mining=mining)


async def _attested_title(org: str, namespace: str, attested: bool) -> str | None:
    """The namespace title a notice names. A write the caller attests is refused, before
    it writes, when the title was not read: its audit row records which notice the
    members were shown, and an empty one names none."""
    title = await _title(org, namespace)
    if title is None and attested:
        raise BackendUnavailableError(
            "the namespace title was not read, so the notice to channel members could not be "
            "built and nothing was written; retry"
        )
    return title


def _label(channel: str, name: str) -> str:
    return f"#{name}" if name else channel


def _status(found: source_probes.Probe, channel: str) -> str:
    # The probe answers every channel it was given; one it did not is not found.
    return found.statuses.get(channel, "channel_not_found")


def require_channels_readable(found: source_probes.Probe, ids: Iterable[str]) -> None:
    """SOURCE_UNREACHABLE naming each of the channels `ids` that is not readable, with
    the first one's status as `reason`, every one in `channels` and the app's bot name,
    so a client can say whom to invite."""
    failing = [(i, found.names.get(i, ""), s) for i in ids if (s := _status(found, i)) != "ok"]
    if not failing:
        return
    words = "; ".join(
        f"{_label(i, name)}: {s}, {_REFUSED_WORDS.get(s, s)}" for i, name, s in failing[:_NAMED]
    )
    more = f"; and {len(failing) - _NAMED} more" if len(failing) > _NAMED else ""
    raise ValidationError(
        f"the source could not be listed: {words}{more}",
        code="SOURCE_UNREACHABLE",
        reason=failing[0][2],
        channels=[{"id": i, "name": name, "reason": s} for i, name, s in failing],
        bot_name=found.bot_name,
    )


async def probe_for_add(
    items: list[dict[str, Any]], backfill_days: int, credential: str
) -> tuple[KnowledgeSourceProbe, dict[str, Any], source_probes.Probe]:
    """Probe the token and every channel of a new source, refusing a channel that is not
    readable; the probe's answer, the config the source stores and the probe."""
    with source_ops._store_refusals():
        found = await source_probes.probe("slack", {}, credential, items=items)
    require_channels_readable(found, [i["id"] for i in items])
    config = {"backfill_days": backfill_days, "team_id": found.found_config["team_id"]}
    return source_ops._probe_answer(found, len(items), len(items)), config, found


async def add_answer(
    input: KnowledgeSourceAddInput,
    src: KnowledgeSource,
    probe: KnowledgeSourceProbe,
    initial: dict[str, Any],
    backfill_days: int,
) -> dict[str, Any]:
    """What an add answers of a slack source beside every kind's fields: its channels
    (a dry run's as probed), `backfill_days` and the notice; {} for another kind."""
    if src.kind != "slack":
        return {}
    # A real add carries the attestation: `require_attested` refused one without it.
    title = await _attested_title(input.org, input.namespace, not input.dry_run)
    notice = _notice(title, backfill_days=backfill_days, mining=input.mine_decisions)
    return {
        "channels": probe.channels if input.dry_run else channels_answer(src, initial),
        "backfill_days": backfill_days,
        "notice": notice,
    }


def stamp(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Channel items as stored: each read from `now`, ISO UTC to the second. A caller's
    `read_from` is never kept."""
    at = slack_domain.iso_second(now)
    return [{"type": "channel", "id": i["id"], "read_from": at} for i in items]


def initial_state(
    items: list[dict[str, Any]], found: source_probes.Probe, config: dict[str, Any]
) -> dict[str, Any]:
    """The sync-state keys an add writes for its stamped channels `items`: an entry per
    channel with the name the probe read, and the copy of the config."""
    return {
        "slack_channels": _entries(items, found),
        "slack_config": {
            "team_id": str(config.get("team_id") or ""),
            "backfill_days": config["backfill_days"],
        },
    }


def _entries(items: list[dict[str, Any]], found: source_probes.Probe) -> dict[str, Any]:
    return {
        i["id"]: slack_domain.channel_entry(
            read_from=i["read_from"], name=found.names.get(i["id"], "")
        )
        for i in items
    }


def _read_again(
    items: list[dict[str, Any]], found: source_probes.Probe, prior: dict[str, Any]
) -> dict[str, Any]:
    """The entries of channels read again: started over from their new `read_from`, as
    the next turn would start them, keeping when each was last seen stopped."""
    out = {}
    for i in items:
        prev = prior.get(i["id"])
        entry = slack_domain.channel_entry(prev if isinstance(prev, dict) else None)
        out[i["id"]] = slack_domain.channel_entry(
            read_from=i["read_from"],
            name=found.names.get(i["id"], "") or entry["name"],
            stopped_at=entry["stopped_at"],
        )
    return out


def _backfill(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_BACKFILL_DAYS:
        return value
    return None


def config_of(src: KnowledgeSource, detail: dict[str, Any]) -> dict[str, Any]:
    """A slack source's `backfill_days` and, when known, `team_id`: the row's values,
    else the copy in its sync state (`slack_config`), which an older build's rewrite of
    the row does not touch. A `backfill_days` neither holds is 0, never the default: the
    members were told of a window Loom no longer knows, so nothing before each
    channel's `read_from` is read."""
    copy = detail.get("slack_config")
    places = [src.config, copy if isinstance(copy, dict) else {}]
    backfill = next(
        (b for p in places if (b := _backfill(p.get("backfill_days"))) is not None), None
    )
    team = next((t for p in places if isinstance(t := p.get("team_id"), str) and t), "")
    if backfill is None:
        backfill = 0
        if src.source_id not in _CONFIG_LOST:
            _CONFIG_LOST.put(src.source_id, True)
            log.warning(
                "slack source %s/%s: backfill_days unknown (row and sync-state copy lost); "
                "reading from each channel's read_from",
                src.namespace,
                src.name,
            )
    config: dict[str, Any] = {"backfill_days": backfill}
    if team:
        config["team_id"] = team
    return config


def channels_answer(src: KnowledgeSource, detail: dict[str, Any]) -> list[KnowledgeSourceChannel]:
    """The source's channels in item order, each with the name and status of its sync
    entry while that entry is the item's (the same `read_from`), else its name and `ok`."""
    stored = detail.get("slack_channels")
    entries = stored if isinstance(stored, dict) else {}
    answer = []
    for item in src.items:
        channel, read_from = str(item.get("id") or ""), str(item.get("read_from") or "")
        raw = entries.get(channel)
        entry = slack_domain.channel_entry(raw if isinstance(raw, dict) else None)
        current = entry["read_from"] == read_from
        status = entry["status"] if current else "ok"
        if status not in slack_domain.CHANNEL_STATUSES:
            status = "ok"
        answer.append(
            KnowledgeSourceChannel(
                id=channel, name=entry["name"], status=status, read_from=read_from
            )
        )
    return answer


def check_summary(found: source_probes.Probe) -> str:
    """A check's line: how many channels are readable, and why the first others are
    not, in words."""
    n = len(found.statuses)
    unread = [(i, s) for i, s in found.statuses.items() if s != "ok"]
    channels = "1 channel" if n == 1 else f"{n} channels"
    if not unread:
        return f"{channels}, all readable"
    named = "; ".join(
        f"#{found.names.get(i) or i}: {_STATUS_WORDS.get(s, s)}" for i, s in unread[:_NAMED]
    )
    more = f"; and {len(unread) - _NAMED} more" if len(unread) > _NAMED else ""
    return f"{channels}, {n - len(unread)} readable; {named}{more}"


async def listed(
    src: KnowledgeSource, state: dict[str, str] | None, titles: dict[str, str | None]
) -> dict[str, Any]:
    """`channels`, `backfill_days` and `notice` of a slack source as list and inspect
    answer them to a caller shown its items; {} for another kind. `titles` keeps the
    namespace titles one answer read, so a page reads each once."""
    if src.kind != "slack":
        return {}
    detail = domain.json_object((state or {}).get("detail", ""))
    config = config_of(src, detail)
    if src.namespace not in titles:
        titles[src.namespace] = await _title(src.org, src.namespace)
    notice = _notice(
        titles[src.namespace], backfill_days=config["backfill_days"], mining=domain.mines(src)
    )
    return {
        "channels": channels_answer(src, detail),
        "backfill_days": config["backfill_days"],
        "notice": notice,
    }


class _Change(NamedTuple):
    """An update's change of a slack source, checked and its new and read-again channels
    probed before the lease."""

    new: list[dict[str, Any]]
    # The held channels to read again from now.
    again: list[str]
    # Whether it names a channel to add, held or not, or to read again: without the
    # attestation it is the update's check, which writes nothing.
    adds: bool
    removed: list[dict[str, Any]]
    kept: list[dict[str, Any]]
    repo: str | None
    config: dict[str, Any]
    found: source_probes.Probe | None
    probe: KnowledgeSourceProbe


async def _change(src: KnowledgeSource, input: KnowledgeSourceUpdateInput) -> _Change:
    """What `input` changes of `src`, refused before any probe when it cannot be made,
    and every added channel probed and found readable."""
    if input.include is not None:
        raise BadConfigError("include: not an option of a slack source")
    added = source_ops._items_of("slack", input.add_items, input.add_links, "add_")
    removed = source_ops._items_of("slack", input.remove_items, input.remove_links, "remove_")
    held = {i["id"]: i for i in src.items}
    gone = {i["id"] for i in removed}
    both = [i["id"] for i in added if i["id"] in gone]
    if both:
        raise BadConfigError(f"a channel both added and removed: {both[0]}")
    absent = [i["id"] for i in removed if i["id"] not in held]
    if absent:
        raise BadConfigError(f"not a channel of the source: {absent[0]}")
    again = domain.channel_ids(input.read_again)
    if unknown := [i for i in again if i not in held]:
        raise BadConfigError(f"read_again: {unknown[0]} is not a channel of this source")
    if both := [i for i in again if i in gone]:
        raise BadConfigError(f"read_again: {both[0]} is also removed by this call")
    # A held channel sent again changes nothing.
    new = [i for i in added if i["id"] not in held]
    if not (new or removed or again) and input.mine_decisions is None and input.repo is None:
        raise BadConfigError("name a channel to add, remove or read again, mine_decisions or repo")
    await source_ops._require_source_namespace(src.org, src.namespace)
    await source_ops._require_no_erasure(src.org, src.namespace)
    repo = await source_ops._source_repo(src.org, input.repo) if input.repo is not None else None
    kept = [i for i in src.items if i["id"] not in gone]
    if not kept and not new:
        raise BadConfigError("that removes every channel; knowledge.source.remove ends a source")
    if len(kept) + len(new) > MAX_SLACK_CHANNELS:
        raise BadConfigError(f"at most {MAX_SLACK_CHANNELS} channels for a slack source")
    read = await source_ops._read_state(src)
    config = config_of(src, domain.json_object(read.get("detail", "")))
    dropped = [held[i["id"]] for i in removed]
    if not new and not again:
        empty = KnowledgeSourceProbe()
        return _Change(new, again, bool(added), dropped, kept, repo, config, None, empty)
    probed = new + [{"type": "channel", "id": i} for i in again]
    credential = source_ops._stored_credential(src)
    with source_ops._store_refusals():
        found = await source_probes.probe("slack", config, credential, items=probed)
    require_channels_readable(found, [i["id"] for i in probed])
    probe = source_ops._probe_answer(found, len(probed), len(probed))
    return _Change(new, again, True, dropped, kept, repo, config, found, probe)


async def _require_attested_update(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput, change: _Change
) -> None:
    """An update naming channels to add or read again needs `members_notified` true:
    without it, BAD_CONFIG `members_not_notified` with the notice to post and each such
    channel as probed. One whose channels are all held is refused alike, so the check never writes
    the removals or switches sent with it."""
    if not change.adds or input.members_notified is True:
        return
    mining = domain.mines(src) if input.mine_decisions is None else input.mine_decisions
    notice = await notice_for(
        src.org, src.namespace, backfill_days=change.config["backfill_days"], mining=mining
    )
    raise BadConfigError(
        MEMBERS_NOT_NOTIFIED,
        reason="members_not_notified",
        notice=notice,
        channels=[{"id": c.id, "name": c.name, "status": c.status} for c in change.probe.channels],
    )


async def _write(
    src: KnowledgeSource,
    input: KnowledgeSourceUpdateInput,
    change: _Change,
    items: list[dict[str, Any]],
    stamped: list[dict[str, Any]],
) -> tuple[KnowledgeSource, dict[str, Any]]:
    """Store the change under the sources lease; the source as updated and its sync
    state's detail. Added channels start with their entries and a sync request; a
    channel read again keeps its entry, which its new `read_from` makes the next turn
    start over (keeping when it was last seen stopped)."""
    async with source_ops.sources_lease(src.org, src.namespace):
        # The probe ran outside the lease: what it checked holds only for the source as
        # it was read, so a source another change moved meanwhile is retried.
        with sequential_reads():
            fresh = await source_ops._source_or_404(src.org, src.namespace, src.name)
            await source_ops._require_source_namespace(src.org, src.namespace)
            await source_ops._require_no_erasure(src.org, src.namespace)
        if fresh.source_id != src.source_id:
            raise SourceReplacedError(
                f"source {src.name!r} was removed and added again while its new items were "
                "probed; update the current source"
            )
        if source_ops._moved(fresh, src):
            raise OverloadedError("the source changed during the probe; retry", retry_after_s=1)
        # The config is written back whole: a row an older build rewrote lost it.
        updated = dataclasses.replace(fresh, items=items, config={**fresh.config, **change.config})
        if input.mine_decisions is not None:
            updated = dataclasses.replace(updated, mine_decisions=input.mine_decisions)
        if change.repo is not None:
            updated = dataclasses.replace(updated, repo=change.repo)
        columns = ("items", "config", "mine_decisions", "repo")
        if any(getattr(updated, c) != getattr(fresh, c) for c in columns):
            # A slack source's credential never moves column: every other one is carried.
            await store.insert_source(updated)
        state = await source_ops._read_state(updated)
        detail = domain.json_object(state.get("detail", ""))
        if change.found is not None:
            stored = detail.get("slack_channels")
            prior = stored if isinstance(stored, dict) else {}
            again = [i for i in items if i["id"] in change.again]
            entries = {
                **prior,
                **_entries(stamped, change.found),
                **_read_again(again, change.found, prior),
            }
            detail["slack_channels"] = entries
            await source_ops._update_state(
                updated, state, {"slack_channels": entries, **source_ops._asked(full=False)}
            )
            await source_ops.start_soon(updated, state)
    return updated, detail


async def update(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput
) -> KnowledgeSourceUpdateOutput:
    """Add, remove and read again a slack source's channels, and set its switches. Every
    refusal runs and every added or read-again channel is found readable before the
    attestation is asked: without `members_notified` true, an update naming channels to
    add or read again answers the notice and writes nothing."""
    await require_fleet()
    change = await _change(src, input)
    await _require_attested_update(src, input, change)
    title = await _attested_title(src.org, src.namespace, input.members_notified is True)
    now = utc_now()
    stamped = stamp(change.new, now)
    at = slack_domain.iso_second(now)
    items = [{**i, "read_from": at} if i["id"] in change.again else i for i in change.kept]
    items += stamped
    updated, detail = await _write(src, input, change, items, stamped)
    notice = _notice(
        title, backfill_days=change.config["backfill_days"], mining=domain.mines(updated)
    )
    return KnowledgeSourceUpdateOutput(
        name=updated.name,
        items=updated.items,
        include=[],
        config={},
        added=stamped,
        removed=change.removed,
        probe=change.probe,
        repo=updated.repo,
        channels=channels_answer(updated, detail),
        notice=notice,
    )


__all__ = [
    "MEMBERS_NOT_NOTIFIED",
    "add_answer",
    "channels_answer",
    "check_summary",
    "config_of",
    "initial_state",
    "listed",
    "notice_for",
    "probe_for_add",
    "require_add_fields",
    "require_attested",
    "require_channels_readable",
    "require_fleet",
    "stamp",
    "update",
]
