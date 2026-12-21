"""A namespace's attribution opt-out list (`server.knowledge.domain.attribution_optout`):
its read for a meeting write, the plan of a change that its settings call previews, and
the rewrite of the stored meeting maps that name a listed person, run right after the
change is confirmed and again by the source governance worker as a backstop
(docs/architecture/speaker-erasure.md, Attribution opt-out).

A rewrite keeps every word: each listed person's turns read `Participant`, and their
name and email leave the map's participants and speaker keys. The versions below a head
that no longer names them, which still do, are purged: a rewrite's, a meeting write's that
read the list, or one whose rewrite ClickHouse holds since its publication. A held map is
left as it is until its hold is released.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from server.core import governance_journal
from server.core.background import create_deferred_task
from server.core.ch import own_write_reads, sequential_reads, set_query_tag
from server.core.datetimes import utc_now
from server.core.errors import BadConfigError, HoldsUnreadableError
from server.erasure.domain.person_hash import key_prefix, person_hash
from server.erasure.domain.speaker_match import match_turn_map
from server.knowledge.app import legal_holds, speaker_documents
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import kinds, speaker_text
from server.knowledge.domain.attribution_optout import (
    MAX_ENTRIES,
    OptOut,
    OptOutEntry,
    attribution_hash,
    changed_list,
    decode,
    entry_of,
    parse_person,
)
from server.knowledge.domain.legal_holds import HoldsUnreadable, unreadable_message
from server.knowledge.domain.source_controls import OPTOUT_UNREADABLE
from server.knowledge.domain.sources import json_object
from server.knowledge.store import attribution_optout as store
from server.knowledge.store import speaker_matches
from server.knowledge.store.mirrors import mirrors_of
from server.memory.app.provenance import writer_actor
from server.workers import pass_context

log = logging.getLogger(__name__)

# The migration that adds the list's column: a change waits until every replica runs it,
# since an older build writes the namespace row without the column and clears the list.
ATTRIBUTION_OPT_OUT_MIGRATION = 305
PREVIEW_MAX = 10_000  # not a setting: the stored maps one preview reads
REWRITE_PAGE = 50  # not a setting: the maps one rewrite page loads
REWRITE_SECONDS = 60.0  # not a setting: the rewrite run right after a confirm
RERUN_SECONDS = 24 * 3600  # not a setting: a listed namespace's rewrite runs again after it
REVIEW_ROUTE = "internal:attribution-opt-out"
ACTOR = "process:attribution-opt-out"
CAUSE: Final = "attribution_opt_out"

_BAD_PERSON = "Write a person as an email, or as Name <email>."
_TOO_MANY = f"A namespace's opt-out list holds at most {MAX_ENTRIES:,} people."
_TOO_LARGE = (
    f"More than {PREVIEW_MAX:,} stored meeting maps name these people; add fewer at a time."
)


class OptOutUnreadable(Exception):
    """The list could not be read or decoded: the namespace's meeting writes stop
    (`source_controls.OPTOUT_UNREADABLE`) rather than write a name the list may hold."""

    reason = OPTOUT_UNREADABLE


async def read(org: str, namespace: str) -> OptOut:
    """The namespace's list, read with sequential consistency so a write right after an
    admin's confirm applies it on any replica. No row reads as an empty list."""
    try:
        with own_write_reads():
            raw = await store.read_list(org, namespace)
        return OptOut(org, decode(raw))
    except Exception as e:  # an unread list stops the namespace's meeting writes
        raise OptOutUnreadable(type(e).__name__) from e


@dataclass(frozen=True, slots=True)
class Planned:
    """A change to the list: what to store, and what its preview counts."""

    entries: tuple[OptOutEntry, ...]  # the list to store
    added: tuple[OptOutEntry, ...]
    removed: tuple[str, ...]  # email hashes
    maps: tuple[tuple[str, int], ...]  # (address, revision) of the namespace's own maps
    held: int
    mirrored: bool
    attribution_hash: str
    # The people the list gains and loses, counted on the list the change leaves: an
    # added person already listed, or a removed one not listed, is in neither.
    joining: int
    leaving: int


async def plan_change(
    org: str,
    namespace: str,
    current: Sequence[OptOutEntry],
    add: Sequence[str],
    remove: Sequence[str],
    *,
    actor: str,
) -> Planned:
    """The list after adding `add` and removing `remove` (people as `parse_person` reads
    them), and the namespace's stored meeting maps that name an added person, read as the
    rewrite reads them. A map in a mirror is rewritten too but never counted. 422
    BAD_CONFIG for a person it cannot read (`optout_person`), a list past MAX_ENTRIES
    (`optout_limit`) or more maps than one preview reads (`optout_too_large`); 503
    HOLDS_UNREADABLE when the holds are not read."""
    at = utc_now()
    try:
        added = tuple(entry_of(org, a, actor=actor, at=at) for a in add)
        removed = tuple(sorted({person_hash(org, "email", parse_person(r)[0]) for r in remove}))
    except ValueError as e:
        raise BadConfigError(_BAD_PERSON, reason="optout_person") from e
    entries = changed_list(current, added, removed)
    if len(entries) > MAX_ENTRIES:
        raise BadConfigError(_TOO_MANY, reason="optout_limit")
    uris = sorted(await _naming(org, namespace, OptOut(org, added), limit=PREVIEW_MAX + 1))
    if len(uris) > PREVIEW_MAX:
        raise BadConfigError(_TOO_LARGE, reason="optout_too_large")
    try:
        held = await legal_holds.held_documents(org, namespace, uris)
    except HoldsUnreadable as e:
        raise HoldsUnreadableError(unreadable_message("holds")) from e
    heads = await speaker_documents.version_heads(org, namespace, uris)
    maps = tuple(sorted((u, heads[u]) for u in uris if u in heads and u not in held))
    mirrored = bool(await mirrors_of(org, [namespace], live_only=True))
    before = {e.sha256 for e in current}
    after = {e.sha256 for e in entries}
    return Planned(
        entries,
        added,
        removed,
        maps,
        len(held),
        mirrored,
        attribution_hash(org, namespace, added, removed, maps),
        joining=len(after - before),
        leaving=len(before - after),
    )


async def _naming(
    org: str, namespace: str, optout: OptOut, *, limit: int, after: str = ""
) -> dict[str, int]:
    """{address: head revision} of the heads of `namespace` after `after` whose meeting
    map names a listed person, by email or by a display name alone: the first `limit` in
    address order."""
    if optout.empty():
        return {}
    person = optout.person()
    found: dict[str, int] = {}
    for name_only in (False, True):
        found.update(
            await speaker_matches.matching_by_hash(
                org,
                namespace,
                prefix=key_prefix(org),
                emails=person.emails,
                slack_ids=(),
                names=person.names,
                name_only=name_only,
                deleted=False,
                limit=limit,
                after=after,
                kind="meeting",
            )
        )
    return dict(sorted(found.items())[:limit])


@dataclass(slots=True)
class Tally:
    rewritten: int = 0
    purged: int = 0  # maps whose older versions were purged
    held: int = 0
    unread: bool = False  # the list, or the holds over a page, did not read
    # A rewrite whose head moved since its load, or that ClickHouse is still owed: its
    # purge waits for a later run.
    owed: bool = False
    behind: bool = False  # stopped at its deadline with maps left

    def settled(self) -> bool:
        """Whether the run left nothing for the leg's next pass, which records it then."""
        return not (self.unread or self.owed or self.behind)


async def rewrite_namespace(org: str, namespace: str, *, stop_at: float, actor: str) -> Tally:
    """Rewrite every free meeting map of `namespace` and of its mirrors that names a
    listed person, then purge the versions below every free head that no longer names
    them while a version below does, a page at a time until none is left or `stop_at`.
    Idempotent: a rewritten map names no listed person, and a purged one has no version
    that does. A map whose head moved since its load, or whose head ClickHouse is still
    owed, leaves the run `owed`."""
    tally = Tally()
    try:
        optout = await read(org, namespace)
    except OptOutUnreadable as e:
        log.warning("attribution opt-out list unread: %s", e)
        tally.unread = True
        return tally
    if optout.empty():
        return tally
    run_id = "oo_" + uuid.uuid4().hex[:12]
    for target in [namespace, *await mirrors_of(org, [namespace], live_only=True)]:
        await _rewrite_target(
            org, target, optout, run_id, stop_at=stop_at, actor=actor, tally=tally
        )
        await _purge_target(org, target, optout, run_id, stop_at=stop_at, actor=actor, tally=tally)
    return tally


async def _free(org: str, target: str, uris: Sequence[str], tally: Tally) -> list[str]:
    """`uris` less those a legal hold keeps, which `tally` counts; none when the holds do
    not read, which leaves the run `unread`."""
    try:
        held = await legal_holds.held_documents(org, target, uris)
    except HoldsUnreadable:
        tally.unread = True
        return []
    tally.held += len(held)
    return [u for u in uris if u not in held]


async def _rewrite_target(
    org: str,
    target: str,
    optout: OptOut,
    run_id: str,
    *,
    stop_at: float,
    actor: str,
    tally: Tally,
) -> None:
    """The rewrite of each free head of `target` whose meeting map names a listed person."""
    after, person = "", optout.person()
    while True:
        if time.monotonic() >= stop_at:
            tally.behind = True
            return
        heads = await _naming(org, target, optout, limit=REWRITE_PAGE, after=after)
        if not heads:
            return
        free = await _free(org, target, sorted(heads), tally)
        for d in (await speaker_documents.load_current(org, target, free)).values():
            if d.row.revision > heads[d.source_uri]:
                tally.owed = True  # ClickHouse is still owed the head loaded
                continue
            m = match_turn_map(person, d.turn_map, d.text, selected=None)
            if not (m.turn_ids or m.participants):
                continue
            r = speaker_text.relabel_turns(
                d.text,
                d.turn_map,
                d.row.title,
                turn_ids=m.turn_ids,
                participants=m.participants,
            )
            metadata, tags = kinds.author_kept(json_object(d.row.metadata), d.row.tags, r.turn_map)
            w = await speaker_documents.store_rewrite(
                org,
                target,
                d,
                r,
                cause=CAUSE,
                run_id=run_id,
                actor=actor,
                review_route=REVIEW_ROUTE,
                metadata=metadata,
                tags=tags,
                writer=ACTOR,
            )
            tally.rewritten += int(w.written)
            # A write since, or a delivery to ClickHouse still owed: the versions below
            # are purged by a run that reads the head ClickHouse then holds.
            tally.owed |= w.conflict or w.pending
        after = max(heads)
        if len(heads) < REWRITE_PAGE:
            return


async def _purge_target(
    org: str,
    target: str,
    optout: OptOut,
    run_id: str,
    *,
    stop_at: float,
    actor: str,
    tally: Tally,
) -> None:
    """The versions below each free head of `target` whose meeting map names no listed
    person while a version below does (`speaker_matches.versions_naming`)."""
    after, person = "", optout.person()
    while True:
        if time.monotonic() >= stop_at:
            tally.behind = True
            return
        with sequential_reads():  # the heads this run's rewrites just stored
            found = dict(
                await speaker_matches.versions_naming(
                    org,
                    target,
                    prefix=key_prefix(org),
                    emails=person.emails,
                    names=person.names,
                    limit=REWRITE_PAGE,
                    after=after,
                )
            )
        if not found:
            return
        if below := {u: found[u] for u in await _free(org, target, sorted(found), tally)}:
            await _purge(org, target, below, run_id, actor=actor)
            tally.purged += len(below)
        after = max(found)
        if len(found) < REWRITE_PAGE:
            return


async def _purge(org: str, target: str, below: dict[str, int], run_id: str, *, actor: str) -> None:
    """The versions below each map of `below`, which name the listed people: a removal
    recorded first, by the maps' address hashes."""
    async with governance_journal.removal(
        "namespace.attribution_opt_out",
        org=org,
        namespace=target,
        body=governance_journal.paged(
            "addresses", sorted(address_sha256(u) for u in below), run_id=run_id
        ),
        actor=actor,
    ):
        await speaker_documents.purge_older_versions(
            org, target, below, pass_id=run_id, actor=actor, cause=CAUSE
        )


def schedule_rewrite(org: str, namespace: str) -> None:
    """Start the namespace's rewrite after the response, for REWRITE_SECONDS; the source
    governance worker's leg finishes what it leaves."""
    actor = writer_actor(ACTOR)
    create_deferred_task(_rewrite_now(org, namespace, actor), name="attribution-opt-out")


async def _rewrite_now(org: str, namespace: str, actor: str) -> Tally | None:
    set_query_tag("attribution_opt_out_rewrite")
    try:
        return await rewrite_namespace(
            org, namespace, stop_at=time.monotonic() + REWRITE_SECONDS, actor=actor
        )
    except Exception as e:  # noqa: BLE001 — the governance worker's leg finishes the rewrite
        log.warning("attribution opt-out rewrite stopped: %s", type(e).__name__)
        return None


@dataclass(slots=True)
class LegTally:
    namespaces: int = 0  # namespaces whose rewrite ran
    rewritten: int = 0
    behind: bool = False

    def counts(self) -> dict[str, int]:
        return {"optout_namespaces": self.namespaces, "optout_rewritten": self.rewritten}

    def any(self) -> bool:
        return bool(self.namespaces or self.rewritten)


async def optout_leg(*, stop_at: float) -> LegTally:
    """The backstop: the rewrite of each namespace whose list changed since the leg last
    ran it, or that it last ran RERUN_SECONDS ago (a hold released since, a confirm whose
    rewrite stopped), read a page of listed namespaces at a time in key order, up to
    `stop_at`. A namespace it does not reach, or leaves with maps, marks the pass behind;
    one that failed is noted on the pass, and one that failed or left a purge owed or a
    read undone runs again at the next pass."""
    tally = LegTally()
    after = ("", "")
    while True:
        listed = await store.namespaces_with_lists(after=after)
        states = await store.read_leg_states([(n.org, n.namespace) for n in listed])
        now = utc_now()
        for n in listed:
            if _fresh(states.get((n.org, n.namespace)), n.digest, now):
                continue
            if time.monotonic() >= stop_at:
                tally.behind = True
                return tally
            try:
                done = await _run_listed(n, now, stop_at=stop_at)
            except Exception as e:  # noqa: BLE001 — one namespace's rewrite must not stop the others
                pass_context.note_failure(e, "attribution opt-out")
                continue
            tally.namespaces += 1
            tally.rewritten += done.rewritten
            if done.behind:
                tally.behind = True
                return tally
        if len(listed) < store.LISTS_PAGE:
            return tally
        after = (listed[-1].org, listed[-1].namespace)


def _fresh(state: store.LegState | None, digest: str, now: datetime) -> bool:
    """Whether the leg ran the namespace's list as it stands less than RERUN_SECONDS ago."""
    return (
        state is not None
        and state.digest == digest
        and (now - state.ran_at).total_seconds() < RERUN_SECONDS
    )


async def _run_listed(n: store.Listed, now: datetime, *, stop_at: float) -> Tally:
    """One listed namespace's rewrite, its digest and time recorded when it settled."""
    done = await rewrite_namespace(n.org, n.namespace, stop_at=stop_at, actor=ACTOR)
    if done.settled():
        await store.write_leg_state(n.org, n.namespace, digest=n.digest, ran_at=now)
    return done


__all__ = [
    "ATTRIBUTION_OPT_OUT_MIGRATION",
    "OptOutUnreadable",
    "Planned",
    "Tally",
    "optout_leg",
    "plan_change",
    "read",
    "rewrite_namespace",
    "schedule_rewrite",
]
