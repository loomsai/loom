"""knowledge.source.worker.claim, .stored, .put and .commit: a worker subject opens one
turn of one document source assigned to it, reads what the source holds, uploads its
documents and closes the turn.

A worker has no listener, and the server holds no credential for it, so the worker asks
for work. `claim` answers the caller's source that has been due longest and takes the
source's turn lease, the one a native sync turn of the name would hold, for the turn's
whole bound; `commit` records progress and, with `done`, the outcome that schedules the
next turn (`domain.source_worker_schedule`). An agent's subject is offered the sources of
its own namespace and no other; a subject that is no agent's has no namespace of its
own and is offered the sources that name it across its org (`_offers_across`), in the
namespaces where its token holds the writer role (`_row_of`).

Inside the turn `stored` lists the source's copies (ids, revisions and hashes, never
text), all of them or those of the documents a call names, `put` writes one document
as the source's copy at the source's own address (`assigned_uri`), and a commit's
`observations` retire the copies of documents the upstream no longer serves
(`domain.source_worker_observations`). A copy is the sync's document: its actor is
`SYNC_WORKER_ACTOR`, set here from the proved turn, and its metadata names the calling
subject.

The source's exclusion list (`source_exclusions`) is read by two of them. `put` answers
`unchanged` for a listed document and stores nothing: a worker that does not know the
list takes that answer as any other. `claim` retires the copies the source still holds
of listed documents before it starts a turn, and answers the turn the upstream ids of
the list it read, which the worker drops from its listing. A list that cannot be read
starts no turn and ends the one an upload belongs to.

Every op requires the assignment: the caller is a service account calling as itself whose
subject is the row's `worker_subject`. Anyone else is answered as for a source that does
not exist: `none` by claim, CLAIM_LOST by the others. The others name their namespace,
so the transport requires the writer role there first. A claim names none: across the
org it starts a turn only where the caller holds that role, so it hands out no turn
its caller cannot commit.

A put a required regression suite refuses is recorded in the source's sync state
(`domain.source_worker_held`), so the source's status lists the address and the hash
results are recorded under; a later put of the document that is admitted removes the
entry (`_record`). The record is a report: the refusal never depends on it.

A claim is `w1.<row version>.<32 random bytes>`. Only its SHA-256 is kept, as the holder
of the lease row and, beside the row version, as the state's `turn`. A turn ends by its
last commit, by its age (the lease's TTL, never renewed), and by any rewrite of the
registry row, which changes the version the claim names.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import json
import logging
import math
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any, NamedTuple

from server.auth import agents, authz
from server.auth.context import current_auth, current_caller
from server.core import leases
from server.core.ch import own_write_reads, sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    ChecksRequiredError,
    ClaimLostError,
    ModelCallDeferred,
    ModelCallRefused,
    SourceAddressTakenError,
    ValidationError,
)
from server.core.hashing import sha256_document_text, sha256_text
from server.core.pg_lease import PublicationPending
from server.core.ratelimit import admit_route, org_charged
from server.core.shielded import finish_cleanup, shielded
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerAttention,
    KnowledgeSourceWorkerClaimInput,
    KnowledgeSourceWorkerClaimOutput,
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
    KnowledgeSourceWorkerItem,
    KnowledgeSourceWorkerPutInput,
    KnowledgeSourceWorkerPutOutput,
    KnowledgeSourceWorkerStoredInput,
    KnowledgeSourceWorkerStoredItem,
    KnowledgeSourceWorkerStoredOutput,
    KnowledgeSourceWorkerTurn,
)
from server.knowledge.app import (
    copy_freshness,
    document_effects,
    document_gate,
    source_claims,
    source_exclusions,
    source_retirements,
    writes,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.mcp_worker_read import MAX_LIVE_TEXT_BYTES
from server.knowledge.domain import convert
from server.knowledge.domain import source_exclusions as exclusions
from server.knowledge.domain import source_worker_held as holds
from server.knowledge.domain import source_worker_observations as observations
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    MAX_ITEM_ID_BYTES,
    AssignedItem,
    AssignedSourceConfig,
    AssignedSourceRefused,
    assigned_config,
    assigned_prefix,
    assigned_uri,
    decode_assigned_source,
)
from server.knowledge.domain.source_fields import DATE_KEY, stored_date, stored_link
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import source_retirements as retirement_queue
from server.knowledge.store import sources as store
from server.observability.budget_shape import note_budget_shape
from server.observability.traffic_class import current_traffic_class
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

_CLAIM_FORM = "w1"
ATTENTION_MAX = 8  # not a setting: the claim op's wire contract
MIN_RETRY_SECONDS = 15  # not a setting: the claim op's wire contract
# What a commit that reports revoked access spends retiring copies before it answers;
# the retirement worker finishes from the queued entry.
REVOKED_RETIRE_SECONDS = 10.0  # not a setting: bounds the commit's answer
# How long a put waits for the namespace's sources lease to record what a suite holds;
# past it the record is left to the next put of the document.
RECORD_LEASE_WAIT_SECONDS = 1.0  # not a setting: bounds what a record adds to a put's answer
# The end of a copy's address, which a page of `stored` names as its cursor.
_ADDRESS_END = re.compile(r"[0-9a-f]{64}")
# Why the audit row of a retirement a commit's observations asked for says it happened.
_REPORTED = retirement_queue.REPORTED


def _worker_subject(org: str) -> str:
    """The subject of a service account calling as itself in `org`; '' for a call with no
    auth context, a token acting for another subject or pinned to a reader, and any
    other caller."""
    auth = current_auth()
    if (
        auth is None
        or not auth.is_service_account
        or auth.impersonated_by
        or auth.read_user_id
        or auth.reads_as_creator
        or auth.org != org
    ):
        return ""
    return auth.subject or ""


def _holder(claim: str) -> str:
    """The turn lease's holder for `claim`: its digest, never the claim."""
    return "ws:" + hashlib.sha256(claim.encode("utf-8")).hexdigest()


def _new_claim(version: int) -> str:
    nonce = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    return f"{_CLAIM_FORM}.{version}.{nonce}"


def _claimed_version(claim: str) -> int | None:
    """The row version a claim names; None for text that is no claim."""
    form, _, rest = claim.partition(".")
    version, _, nonce = rest.partition(".")
    if form != _CLAIM_FORM or not version.isdecimal() or not nonce:
        return None
    return int(version)


def _turn_id(version: int, holder: str) -> str:
    """A turn as the sync state names it: the row version it runs on and its holder."""
    return f"{version}.{holder}"


def _lost() -> ClaimLostError:
    return ClaimLostError("the claim is not current; claim the source's next turn")


class _Offer(NamedTuple):
    """One of the caller's sources as a poll weighs it: its key, the row version read,
    its registration and its turn state. It holds no item."""

    namespace: str
    name: str
    version: int
    config: AssignedSourceConfig
    state: schedule.TurnState


class _Due(NamedTuple):
    src: KnowledgeSource
    config: AssignedSourceConfig
    items: tuple[AssignedItem, ...]
    state: schedule.TurnState

    def offer(self) -> _Offer:
        src = self.src
        return _Offer(src.namespace, src.name, src.version, self.config, self.state)


def _poll_slot(subject: str) -> str:
    """Where the poll of a subject with no namespace of its own draws its namespace
    bucket: a slot per subject, a name no namespace can have, so one worker's polls
    spend no other's."""
    return f"source-worker:{subject}"


async def _rows_at_home(org: str, home: str, subject: str) -> dict[tuple[str, str], _Due]:
    """The caller's sources in its own namespace, by key: one read of that namespace's
    key range and one of its sync states."""
    rows = await store.assigned_to(
        org, home, subject, limit=int(settings.knowledge_sources_max_per_namespace)
    )
    states = await store.read_states(org, home, {row.name: row.source_id for row in rows})
    found: dict[tuple[str, str], _Due] = {}
    for src in rows:
        try:
            config, items = decode_assigned_source(src)
        except AssignedSourceRefused:
            continue
        detail = domain.json_object((states.get(src.name) or {}).get("detail", ""))
        found[(src.namespace, src.name)] = _Due(src, config, items, schedule.turn_state(detail))
    return found


async def _offers_across(org: str, subject: str) -> list[_Offer]:
    """The sources that name `subject` as their worker, whichever namespace of the org
    holds them: one statement over the registry that answers only such rows, and one
    over their sync states, never a read per namespace. The rows come without their
    items; `_row_of` reads the one a turn is about to start on."""
    rows = await store.assigned_across(org, subject)
    states = await store.read_states_of(
        org, {(row.namespace, row.name): row.source_id for row in rows}
    )
    offers: list[_Offer] = []
    for row in rows:
        try:
            config = assigned_config(row.config_json)
        except AssignedSourceRefused:
            continue
        stored = states.get((row.namespace, row.name)) or {}
        state = schedule.turn_state(domain.json_object(stored.get("detail", "")))
        offers.append(_Offer(row.namespace, row.name, row.version, config, state))
    return offers


def _writer_gate(org: str) -> Callable[[str], Awaitable[bool]]:
    """Whether the calling token holds the writer role on a namespace of `org`, the role
    the transport requires of a turn's commit there. One gate answers for a claim
    (`authz.CachedGate`): it reads the caller's grants once, and each namespace is
    decided once, however many of the caller's sources it holds. A role the gate cannot
    confirm is not held, and grants that cannot be read refuse the claim (503)."""
    auth = current_auth()
    gate = authz.CachedGate(auth, org) if auth is not None else None
    verdicts: dict[str, bool] = {}

    async def may_write(namespace: str) -> bool:
        if namespace not in verdicts:
            verdicts[namespace] = gate is not None and await gate.admits(namespace, Role.WRITER)
        return verdicts[namespace]

    return may_write


async def _row_of(
    org: str, subject: str, offer: _Offer, may_write: Callable[[str], Awaitable[bool]]
) -> _Due | None:
    """The whole row of a due `offer`, read fresh; None where the caller could not
    commit the turn (`may_write`), so no claim starts one it cannot end, and when the
    row is no longer the assignment the poll read: rewritten, removed, or handed to
    another subject."""
    if not await may_write(offer.namespace):
        return None
    with sequential_reads():
        src = await store.get_source(org, offer.namespace, offer.name)
    if src is None or src.version != offer.version or src.worker_subject != subject:
        return None
    try:
        config, items = decode_assigned_source(src)
    except AssignedSourceRefused:
        return None
    return _Due(src, config, items, offer.state)


async def handle_knowledge_source_worker_claim(
    input: KnowledgeSourceWorkerClaimInput,
) -> KnowledgeSourceWorkerClaimOutput:
    idle = int(settings.knowledge_source_sync_interval_seconds)
    subject = _worker_subject(input.org)
    if not subject:
        return KnowledgeSourceWorkerClaimOutput(status="none", retry_after_s=idle)
    # An agent's subject reads its own namespace and nothing else, whatever names it.
    home = agents.home_of(subject)
    # A claim names no namespace, so the transport draws no namespace bucket for it: the
    # poll's is drawn here, on the caller's home or its own slot, before the first read.
    # The org's bucket, and with it the share of the agent's trust domain, only when
    # the transport's early charge did not draw them.
    admit_route(
        "knowledge.source.worker.claim",
        home or _poll_slot(subject),
        org=input.org,
        actor=subject,
        traffic_class=current_traffic_class(),
        org_tier=not org_charged(),
        group=agents.trust_of(subject),
    )
    rows: dict[tuple[str, str], _Due] = {}
    with sequential_reads():  # a registration another replica just wrote is the current one
        if home:
            rows = await _rows_at_home(input.org, home, subject)
            offers = [found.offer() for found in rows.values()]
        else:
            offers = await _offers_across(input.org, subject)
    now = utc_now()
    waiting: list[KnowledgeSourceWorkerAttention] = []
    next_due: datetime | None = None

    def claimable(offer: _Offer) -> bool:
        """Whether `offer` may start a turn now; one that may not is counted among the
        sources that wait for a person, or towards the earliest due time."""
        nonlocal next_due
        if schedule.needs_person(offer.state, offer.version):
            waiting.append(
                KnowledgeSourceWorkerAttention(
                    namespace=offer.namespace,
                    name=offer.name,
                    status=offer.state.status,
                    reason=offer.state.reason,
                )
            )
            return False
        at = schedule.due_at(
            offer.state,
            version=offer.version,
            interval=source_ops.assigned_interval(offer.config),
            now=now,
        )
        if at > now:
            next_due = at if next_due is None else min(next_due, at)
            return False
        return True

    due = [
        offer
        for offer in offers
        if not offer.config.paused
        and offer.config.reader in input.readers
        and offer.config.profile_digest in input.profile_digests
        and claimable(offer)
    ]
    may_write = _writer_gate(input.org)
    # The turn that ended longest ago first, so a busy source hides no other.
    for offer in sorted(due, key=lambda o: o.state.turn_ended_at):
        key = (offer.namespace, offer.name)
        found = rows.get(key) or await _row_of(input.org, subject, offer, may_write)
        if found is None:
            continue
        src = found.src
        claim = await _take(src)
        if not claim:
            continue
        # Another replica of the caller may have ended the source's turn between the
        # read above and the lease: the state read under the lease decides whether a
        # turn starts, and is the one the answer is built from.
        started = await _under_lease(found, claim, claimable, waiting)
        if started is not None:
            return _claimed(started[0], claim, now, *started[1:])
        # No longer due, and nobody was told this claim: a request cancelled here still
        # gives the lease back.
        await shielded(
            _release(domain.turn_lease_name(src.org, src.namespace, src.name), _holder(claim)),
            name="knowledge.source.worker.claim.release",
        )
    retry = idle
    if next_due is not None:
        retry = max(MIN_RETRY_SECONDS, min(idle, math.ceil((next_due - now).total_seconds())))
    return KnowledgeSourceWorkerClaimOutput(
        status="none", retry_after_s=retry, attention=waiting[:ATTENTION_MAX]
    )


async def _under_lease(
    found: _Due,
    claim: str,
    claimable: Callable[[_Offer], bool],
    waiting: list[KnowledgeSourceWorkerAttention],
) -> tuple[_Due, int, list[str]] | None:
    """What the turn `claim` just took the lease of starts from: `found` with the sync
    state read under that lease, how many copies the source holds once those of
    excluded documents are retired, and the upstream ids of the exclusion list read
    here; None when that state is not `claimable`, and for a source whose exclusion
    list cannot be read, which joins `waiting`. Nobody was told the claim yet, so a
    read that fails or is cancelled gives the lease back, to the end, before it
    raises."""
    src = found.src
    try:
        stored = await source_ops._read_state(src)
        fresh = found._replace(
            state=schedule.turn_state(domain.json_object(stored.get("detail", "")))
        )
        if not claimable(fresh.offer()):
            return None
        try:
            # Before the count: a copy of an excluded document, written through a
            # replica that does not read the list or by an upload that passed its check
            # before the document was listed, takes none of the turn's room.
            listed = await source_exclusions.held(src)
            await source_exclusions.retire_held(src, listed)
        except exclusions.ExclusionsUnreadable:
            waiting.append(
                KnowledgeSourceWorkerAttention(
                    namespace=src.namespace,
                    name=src.name,
                    status=schedule.BLOCKED,
                    reason=exclusions.UNREADABLE,
                )
            )
            return None
        with sequential_reads():  # a replica behind the last turn's uploads
            copies = await store.count_assigned_copies(src.org, src.namespace, src.source_id)
        return fresh, copies, exclusions.upstream_ids(src.source_id, listed)
    except BaseException:
        await finish_cleanup(
            _release(domain.turn_lease_name(src.org, src.namespace, src.name), _holder(claim)),
            name="knowledge.source.worker.claim.release",
        )
        raise


async def _take(src: KnowledgeSource) -> str:
    """A claim of `src`'s turn, taken now, or '' while the source is being retired or
    another holder keeps its turn lease. The lease lives for the turn's whole bound and
    is never renewed."""
    with sequential_reads():
        # Queued before the row goes inactive: a removal in progress starts no turn.
        if await source_ops._retirement_pending(src):
            return ""
    claim = _new_claim(src.version)
    # An attempt that failed or was cancelled may have landed: `take` deletes a key
    # nobody was told of.
    lease = await leases.take(
        domain.turn_lease_name(src.org, src.namespace, src.name),
        ttl_s=float(settings.knowledge_source_sync_max_pass_seconds),
        holder=_holder(claim),
    )
    return claim if lease is not None else ""


def _claimed(
    found: _Due, claim: str, now: datetime, copies: int, excluded: list[str]
) -> KnowledgeSourceWorkerClaimOutput:
    src, config, items, state = found
    # A cursor is the registration's it was stored for: another row version starts over.
    same = state.turn.startswith(f"{src.version}.")
    return KnowledgeSourceWorkerClaimOutput(
        status="claimed",
        claim=claim,
        turn_ends_in_s=int(settings.knowledge_source_sync_max_pass_seconds),
        source=KnowledgeSourceWorkerTurn(
            namespace=src.namespace,
            name=src.name,
            source_id=src.source_id,
            reader=config.reader,
            ref=config.ref,
            generation=config.generation,
            profile_digest=config.profile_digest,
            selection=config.selection,
            changed_since=config.changed_since,
            items=[KnowledgeSourceWorkerItem(id=item.id) for item in items],
            full=schedule.full(
                state,
                version=src.version,
                full_interval=int(settings.knowledge_source_sync_full_interval_seconds),
                now=now,
            ),
            checkpoint=state.checkpoint if same else "",
            remaining_documents=max(0, config.max_documents - copies),
            excluded=excluded,
        ),
    )


class Turn(NamedTuple):
    """A proved turn: the registry row read fresh, its assignment, the turn's holder and
    when its lease was taken (None for a turn already recorded as ended)."""

    src: KnowledgeSource
    config: AssignedSourceConfig
    holder: str
    claimed_at: datetime | None
    # The stored sync state, read with the row.
    stored: dict[str, str]


async def current(
    org: str, namespace: str, name: str, claim: str, *, ended_ok: bool = False
) -> Turn:
    """Prove `claim` is the current turn of the caller's source, in order: the caller
    rule; the row read fresh still names the caller and has the version inside the
    claim; one read of the lease row shows the claim's digest holds it and the hold has
    not lapsed. Any failure: CLAIM_LOST, and a row that is gone or has another version
    also releases the lease.
    `ended_ok`: a turn the state records as ended by this claim passes without its
    lease, which its last commit released; without it that turn is CLAIM_LOST, whether
    or not its lease row is still there. A commit holds `sources_lease`, so no rewrite
    of the row lands between this proof and its write of the state; an upload proves the
    turn again around its storage writes (`_still_current`)."""
    subject = _worker_subject(org)
    version = _claimed_version(claim)
    if not subject or version is None:
        raise _lost()
    holder = _holder(claim)
    lease_name = domain.turn_lease_name(org, namespace, name)
    with sequential_reads():
        src = await store.get_source(org, namespace, name)
        if src is None or src.version != version:
            # The row the claim names is gone or rewritten: its turn ended. The release
            # is keyed by the claim's digest, so it frees no lease another claim holds.
            await _release(lease_name, holder)
            raise _lost()
        if not domain.is_assigned(src) or src.worker_subject != subject:
            raise _lost()
        try:
            config, _items = decode_assigned_source(src)
        except AssignedSourceRefused:
            raise _lost() from None
        stored = await source_ops._read_state(src)
    state = schedule.turn_state(domain.json_object(stored.get("detail", "")))
    if state.turn == _turn_id(version, holder) and state.turn_done:
        # The state decides, not the lease row: a release that failed leaves the row
        # until it lapses, and a turn that ended lists and uploads nothing.
        if ended_ok:
            return Turn(src, config, holder, None, stored)
        raise _lost()
    try:
        row = await store.turn_holder(lease_name)
    except Exception as e:  # noqa: BLE001 — an unreadable lease row proves no turn
        log.warning("knowledge.source.worker: the turn lease read failed: %s", type(e).__name__)
        raise _lost() from None
    if row is None or row.holder != holder or row.stale:
        raise _lost()
    return Turn(src, config, holder, row.acquired_at, stored)


async def _release(lease_name: str, holder: str) -> None:
    """Give the turn lease up; a failure leaves it to expire by its TTL."""
    try:
        await store.release_turn(lease_name, holder)
    except Exception as e:  # noqa: BLE001 — the lease expires by its TTL
        log.warning("knowledge.source.worker: the turn lease release failed: %s", type(e).__name__)


def _next_due_s(after: dict[str, Any], version: int, interval: int, now: datetime) -> int:
    state = schedule.turn_state(after)
    if schedule.needs_person(state, version):
        return int(settings.knowledge_source_sync_interval_seconds)
    wait = schedule.due_at(state, version=version, interval=interval, now=now) - now
    return max(0, math.ceil(wait.total_seconds()))


async def handle_knowledge_source_worker_commit(
    input: KnowledgeSourceWorkerCommitInput,
) -> KnowledgeSourceWorkerCommitOutput:
    if input.error and input.error not in schedule.ERROR_CODES:
        raise ValidationError(f"error: '' or one of {', '.join(schedule.ERROR_CODES)}")
    if len(input.checkpoint.encode("utf-8")) > schedule.MAX_CHECKPOINT_BYTES:
        raise ValidationError(f"checkpoint: at most {schedule.MAX_CHECKPOINT_BYTES} bytes")
    # The setting has no ceiling, and one bulk delete retires a commit's observations.
    most = min(
        int(settings.knowledge_source_retire_documents_per_pass), source_retirements.ASSIGNED_PAGE
    )
    if len(input.observations) > most:
        raise ValidationError(f"observations: at most {most} a commit")
    name = domain.normalize_name(input.name)
    revoked = input.done and input.error == "access_revoked"
    async with source_ops.sources_lease(input.org, input.namespace):
        turn = await current(input.org, input.namespace, name, input.claim, ended_ok=True)
        src = turn.src
        lease_name = domain.turn_lease_name(src.org, src.namespace, src.name)
        answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id=src.source_id)
        detail = domain.json_object(turn.stored.get("detail", ""))
        state = schedule.turn_state(detail)
        turn_id = _turn_id(src.version, turn.holder)
        now = utc_now()
        interval = source_ops.assigned_interval(turn.config)
        if turn.claimed_at is None:
            # The turn's last commit landed and this is its retry: the release is too,
            # and the answer names the next turn as the first one did. A turn that ended
            # revoked keeps its lease: the commit that ended it may still retire the
            # copies under it, and releases it when it is done.
            if not (state.status == schedule.REVOKED and state.decided_version == src.version):
                await _release(lease_name, turn.holder)
            answer.next_due_s = _next_due_s(detail, src.version, interval, now)
            return answer
        if state.turn == turn_id and input.seq <= state.turn_seq:
            return answer  # a replay: an older commit moves nothing back
        if state.status == schedule.REVOKED and state.decided_version == src.version:
            raise _lost()  # no commit clears `revoked`: only a new row version does
        full_interval = int(settings.knowledge_source_sync_full_interval_seconds)
        full = schedule.claimed_full(
            state, version=src.version, full_interval=full_interval, claimed_at=turn.claimed_at
        )
        whole = _whole_listing(turn, input, full=full)
        same_turn = state.turn == turn_id
        absent = await _absent_share(
            turn,
            input,
            before=state.absent_seen if same_turn else 0,
            measured=(state.absent_held, state.copies),
            accepted=schedule.accepts_absent(state, turn.claimed_at),
        )
        answer.absent_held = absent.held
        # Before the checkpoint: a commit never moves the cursor past a removal it did
        # not apply, so a retirement that fails fails the commit.
        answer.retired = await _retire_observed(turn, input, absent_held=absent.held > 0)
        # What the source's readers are shown as removed: the turn's total so far.
        retired = (state.retired if same_turn else 0) + answer.retired
        held = await _queue_revoked(turn) if revoked else 0
        after = dict(detail)
        if input.done:
            after = schedule.ended(
                detail,
                version=src.version,
                listing=input.listing,
                error=input.error,
                interval=interval,
                full_interval=full_interval,
                claimed_at=turn.claimed_at,
                now=now,
            )
        # A document reported gone, denied or absent is no longer one a suite holds.
        after = holds.observed(
            after, [assigned_uri(src.source_id, seen.document_id) for seen in input.observations]
        )
        after.update(
            checkpoint=input.checkpoint,
            turn=turn_id,
            turn_seq=input.seq,
            turn_done=input.done,
            counts=input.counts.model_dump(),
            # With revoked access every copy the source holds goes: the entry is queued.
            retired=retired + held,
            **_absent_state(absent, turn_id, listed_all=input.done and whole),
        )
        await store.write_state(
            src.org,
            src.namespace,
            src.name,
            source_id=src.source_id,
            state_value=turn.stored.get("state_value", ""),
            detail=after,
        )
        if input.done:
            # A turn that ended without an error verified the source: this process
            # reads the new stamp on its next request and serves the copies again.
            copy_freshness.forget(src.org, src.namespace)
            answer.next_due_s = _next_due_s(after, src.version, interval, now)
            if not revoked:
                await _release(lease_name, turn.holder)
    if revoked:
        # Outside the sources lease, which every write of the namespace's sources waits
        # for: the entry is queued and the state written, so the retirement worker
        # finishes whatever this request's bound leaves.
        answer.retired += await _retire_revoked(turn, held)
    return answer


def _retirement(src: KnowledgeSource, reason: str) -> retirement_queue.Retirement:
    return retirement_queue.Retirement(
        src.org, src.namespace, src.name, src.source_id, src.kind, src.namespace, reason=reason
    )


def _whole_listing(turn: Turn, input: KnowledgeSourceWorkerCommitInput, *, full: bool) -> bool:
    """Whether the commit's listing is evidence about every copy of the source: a full,
    complete listing of a `listed` source, without an error, that names at least one
    document. A commit that carries an `absent` observation without it is refused
    whole."""
    refusal = observations.absent_refusal(
        [observations.ABSENT],
        full=full,
        selection=turn.config.selection,
        listing=input.listing,
        error=input.error,
        listed=input.counts.listed,
    )
    if refusal and any(seen.kind == observations.ABSENT for seen in input.observations):
        raise ValidationError(refusal)
    return not refusal


class _Absent(NamedTuple):
    """What the share guard makes of a commit's `absent` observations."""

    # `absent` observations the turn's commits carried so far, this commit's included.
    seen: int
    # The turn's absent total while its `absent` observations are held; 0 when they
    # are applied.
    held: int
    # The copies the share was measured against; None for a commit that carries no
    # `absent` observation, which measures nothing.
    copies: int | None


async def _absent_share(
    turn: Turn,
    input: KnowledgeSourceWorkerCommitInput,
    *,
    before: int,
    measured: tuple[int, int],
    accepted: bool,
) -> _Absent:
    """Whether the commit's `absent` observations are held. `before` is how many the
    turn's earlier commits carried, and `measured` what the last of those left: the
    held total and the copies it was measured against. The turn's absent total is what
    the engine declares (`counts.absent`), or the `absent` observations its commits
    carried so far when that is more: an engine that declares none is held from the
    commit that takes it over the share. The share is of the copies the source held
    before the turn's first `absent` observation, counted once a turn, so every commit
    of a turn is measured against the same source. A turn that started with an
    acceptance (`accepted`) is never held. Nothing is written here."""
    carried = sum(seen.kind == observations.ABSENT for seen in input.observations)
    held_before, copies = measured
    if not carried:
        # A later commit of a turn that holds answers the held total again.
        return _Absent(before, held_before if before else 0, None)
    if not before:
        src = turn.src
        with sequential_reads():  # the turn's own uploads are counted
            copies = await store.count_assigned_copies(src.org, src.namespace, src.source_id)
    seen = before + carried
    total = max(input.counts.absent, seen)
    held = not accepted and observations.absent_over_share(
        total, copies=copies, share_max=float(settings.knowledge_source_absent_share_max)
    )
    return _Absent(seen, total if held else 0, copies)


def _absent_state(absent: _Absent, turn_id: str, *, listed_all: bool) -> dict[str, Any]:
    """The state keys a commit of turn `turn_id` writes for the share guard.
    `listed_all` says the commit ends a turn whose listing is evidence about every copy
    (`_whole_listing`): a listing that could not report a copy absent, an empty one
    included, clears no held count."""
    # The turn the count is of: a commit a build without the guard recorded leaves the
    # count of an earlier turn, which this turn does not read.
    keys: dict[str, Any] = {"absent_seen": absent.seen, "absent_turn": turn_id}
    if absent.copies is not None:
        keys.update(absent_held=absent.held, copies=absent.copies)
    elif listed_all and not absent.seen:
        # A whole listing that reported no copy absent: nothing is held.
        keys.update(absent_held=0, copies=0)
    return keys


async def _retire_observed(
    turn: Turn, input: KnowledgeSourceWorkerCommitInput, *, absent_held: bool
) -> int:
    """Retire the source's copies of the documents `input.observations` name, the rule
    for `absent` already passed: one bulk delete under the turn's lease, proved again
    first. With `absent_held` the `absent` ones are left out: over the share nothing a
    listing lacks is retired. A document the source holds no copy of is ignored. How
    many were retired."""
    src = turn.src
    uris = [
        assigned_uri(src.source_id, seen.document_id)
        for seen in input.observations
        if not (absent_held and seen.kind == observations.ABSENT)
    ]
    if not uris:
        return 0
    item = _retirement(src, _REPORTED)
    held = await source_retirements.copies_at(item, uris)
    if not held:
        return 0
    await _still_current(turn)
    await source_retirements.retire_listed(
        item, held, records=source_retirements.Deferrals.of(item)
    )
    return len(held)


async def _queue_revoked(turn: Turn) -> int:
    """Queue the retirement of the copies of a source whose access was revoked, and
    answer how many it holds. Queued before the state says `revoked` and before the
    copies go, so whatever the commit leaves, and an upload still in flight, is the
    retirement worker's. The turn is proved again first: a lost claim queues nothing.
    The caller holds the sources lease."""
    src = turn.src
    await _still_current(turn)
    await source_ops._queue_retirement(src, reason=retirement_queue.REVOKED)
    return await source_retirements.copies_left(_retirement(src, retirement_queue.REVOKED))


async def _retire_revoked(turn: Turn, before: int) -> int:
    """Retire the source's copies, `before` of them when the entry was queued, for at
    most REVOKED_RETIRE_SECONDS under the turn's own lease, then give that lease back
    for the retirement worker, to the end even when the request is cancelled. How many
    went. A page or a count that fails is no error: the commit is recorded, the entry
    is queued and the retirement worker finishes."""
    src = turn.src
    note_budget_shape("revoked")  # the request retires copies before it answers
    item = _retirement(src, retirement_queue.REVOKED)
    left = before
    deadline = time.monotonic() + REVOKED_RETIRE_SECONDS
    try:
        try:
            await source_retirements.retire_copies(item, lambda: time.monotonic() >= deadline)
        finally:
            left = await source_retirements.copies_left(item)
    except Exception as e:  # noqa: BLE001 — the entry is queued; the worker retires the rest
        log.warning(
            "knowledge.source.worker: retiring revoked copies stopped: %s", type(e).__name__
        )
    finally:
        await shielded(
            _release(domain.turn_lease_name(src.org, src.namespace, src.name), turn.holder),
            name="knowledge.source.worker.commit.release",
        )
    return max(0, before - left)


async def _still_current(turn: Turn) -> None:
    """CLAIM_LOST unless the turn's claim still holds the source's turn lease and the
    registry row still has the version the claim names; a lease store that cannot answer
    refuses (LeaseUnavailable). A row that is gone or rewritten also releases the lease,
    as `current` does: whoever retired the source (a removal, an erasure) waits for it."""
    src = turn.src
    lease_name = domain.turn_lease_name(src.org, src.namespace, src.name)
    if not await leases.held_by(lease_name, turn.holder):
        raise _lost()
    with sequential_reads():
        row = await store.get_source(src.org, src.namespace, src.name)
    if row is None or row.version != src.version:
        await _release(lease_name, turn.holder)
        raise _lost()


@contextlib.asynccontextmanager
async def _commit_guard(turn: Turn) -> AsyncIterator[None]:
    """A put's guard: the turn proved again immediately before the storage writes it
    wraps. A statement already sent can still land after the lease moves; the next
    turn's `stored` lists that copy and a pending retirement retires it."""
    await _still_current(turn)
    yield


async def handle_knowledge_source_worker_stored(
    input: KnowledgeSourceWorkerStoredInput,
) -> KnowledgeSourceWorkerStoredOutput:
    if input.after and not _ADDRESS_END.fullmatch(input.after):
        raise ValidationError("after: '' or the `next` of the page before")
    turn = await current(input.org, input.namespace, domain.normalize_name(input.name), input.claim)
    src = turn.src
    prefix = assigned_prefix(src.source_id)
    after = prefix + input.after if input.after else ""
    with sequential_reads():  # the turn's own uploads are listed
        if input.document_ids:
            # An address is built from the turn's own source id: an id names a copy of
            # this source or nothing.
            asked = {assigned_uri(src.source_id, one) for one in input.document_ids}
            rows = await store.assigned_stored_at(
                src.org, src.namespace, src.source_id, [uri for uri in asked if uri > after]
            )
        else:
            rows = await store.assigned_stored(
                src.org,
                src.namespace,
                src.source_id,
                after,
                input.limit + 1,  # one more says whether a page follows
            )
    answer = KnowledgeSourceWorkerStoredOutput()
    size = 0
    for row in rows[: input.limit]:
        item = KnowledgeSourceWorkerStoredItem(
            document_id=row["document_id"],
            revision=row["source_revision"],
            content_sha256=row["content_sha256"],
            searchable=row["searchable"],
        )
        size += len(json.dumps(item.model_dump()).encode("utf-8")) + 1
        if answer.items and size > observations.MAX_STORED_PAGE_BYTES:
            break
        answer.items.append(item)
        answer.next = str(row["source_uri"]).removeprefix(prefix)
    if len(answer.items) == len(rows):
        answer.next = ""  # this page ends the source
    return answer


async def _excluded(turn: Turn, uri: str) -> bool:
    """Whether the source's exclusion list keeps the document at `uri` out. A list that
    cannot be read ends the turn (CLAIM_LOST, its lease given back): it is never read
    as empty, and the source starts no turn until the list is written again."""
    src = turn.src
    try:
        return await source_exclusions.refuses(src, uri)
    except exclusions.ExclusionsUnreadable:
        await _release(domain.turn_lease_name(src.org, src.namespace, src.name), turn.holder)
        raise _lost() from None


def _checked_upload(input: KnowledgeSourceWorkerPutInput) -> tuple[str, str, str]:
    """The stored link, the stored source date ('' for none) and the stored title of an
    upload, or invalid input. No message echoes a field."""
    for field in ("document_id", "revision"):
        if len(getattr(input, field).encode("utf-8", "replace")) > MAX_ITEM_ID_BYTES:
            raise ValidationError(f"{field}: at most {MAX_ITEM_ID_BYTES} bytes")
    link = ""
    if input.source_link:
        link = stored_link(input.source_link) or ""
        if not link:
            raise ValidationError("source_link: '' or an https link with a host and no user name")
    date = ""
    if input.modified_at:
        try:
            aware = datetime.fromisoformat(input.modified_at).tzinfo is not None
        except ValueError:
            aware = False
        if not aware:
            raise ValidationError("modified_at: '' or an ISO 8601 time with an offset")
        # A time outside the range a document stores costs the copy its date, not the
        # document: the worker counts a refused put as a failed document.
        date = stored_date(input.modified_at) or ""
    if any(map(observations.reserved_tag, input.tags)):
        # The three tags that mark a copy are the server's to set.
        raise ValidationError("tags: no tag starts with `source:`, `source-id:` or `source-kind:`")
    return link, date, observations.clean_title(input.title)


async def _keeps_chunks(
    turn: Turn, uri: str, upload: tuple[str, str, list[str]], metadata: dict[str, Any]
) -> bool:
    """Write the copy at `uri` as its document row alone when it holds the `upload`'s
    title, text and tags, character for character, and say whether it did. The copy's
    chunks hold what the upload would embed, so they stay, with their embeddings, and no
    version is retired; the row takes the upload's `metadata` and keeps the source date
    the copy holds, since its text did not change. A text that differs in spacing alone
    has the copy's hash and is not the copy's text: the upsert stores it as sent.

    The row is written under the source's claim, over the version read there, and under
    the turn's commit guard, as the upsert's writes are. A copy another write changed
    since the put read it is left to the upsert, and so is one whose claim another write
    holds: the upsert waits for the claim."""
    # not served: compares an upload with the stored text
    src = turn.src
    async with source_claims.claim_source(src.org, src.namespace, uri, wait_s=0) as held:
        if not held:
            return False
        with own_write_reads():
            live = await documents_repo.get_one(src.org, src.namespace, uri)
        if (
            live is None
            or live.actor != SYNC_WORKER_ACTOR
            or (live.title, live.content, live.tags) != upload
        ):
            return False
        kept = {key: value for key, value in metadata.items() if key != DATE_KEY}
        if date := domain.json_object(live.metadata).get(DATE_KEY):
            kept[DATE_KEY] = date
        row = documents_repo.build_document_row(
            live,
            version=documents_repo.version_past(live.version),
            metadata=json.dumps(kept, sort_keys=True),
        )
        # The row holds the copy's title and text, and so its hash: the read admits it.
        admission = await document_gate.admit(src.org, src.namespace, [(uri, live.content_sha256)])
        async with _commit_guard(turn):
            try:
                await documents_repo.insert_one(row, admission=admission, over=live.version)
            except PublicationPending:  # committed; the worker publishes it
                return True
        await document_effects.after_publish(
            WriteContext.stored(
                row, route="knowledge.source.worker.put", actor=SYNC_WORKER_ACTOR, prior=live
            )
        )
    return True


async def handle_knowledge_source_worker_put(
    input: KnowledgeSourceWorkerPutInput,
) -> KnowledgeSourceWorkerPutOutput:
    turn = await current(input.org, input.namespace, domain.normalize_name(input.name), input.claim)
    src = turn.src
    try:
        text = observations.inflate(
            input.payload, input.payload_encoding, limit=MAX_LIVE_TEXT_BYTES
        )
    except observations.PayloadTooLarge:
        return KnowledgeSourceWorkerPutOutput(status="too_large")
    except observations.PayloadRefused as e:
        raise ValidationError(e.rule) from None
    if sha256_text(text) != input.text_sha256:
        raise ValidationError("text_sha256: not the SHA-256 of the payload's text")
    link, modified_at, title = _checked_upload(input)
    uri = assigned_uri(src.source_id, input.document_id)
    if await _excluded(turn, uri):
        # No status of its own: a worker that does not know one fails its turn on it.
        await _admitted(turn, uri)
        return KnowledgeSourceWorkerPutOutput(status="unchanged", source_uri=uri)
    tags = [
        "source-kind:design_doc",
        domain.source_tag(src.name),
        domain.source_id_tag(src.source_id),
        *input.tags,
    ]
    metadata = {
        "source_kind": src.kind,
        "source_reader": turn.config.reader,
        "source_name": src.name,
        "source_revision": input.revision,
        "source_document_id": input.document_id,
        "source_link": link,
        "ingested_from": input.document_id,
        "ingested_format": observations.MIME_TYPES[input.mime_type],
    }
    if modified_at:
        metadata[DATE_KEY] = modified_at
    with sequential_reads():  # a replica behind a person's write would say free
        held = await store.document_at(src.org, src.namespace, uri)
        if held is not None and held["actor"] != SYNC_WORKER_ACTOR:
            raise SourceAddressTakenError(
                "a document the source does not own is at this document's address"
            )
        # `unchanged` is the server's call: the hash the row builder would write equals
        # that of a copy that can be searched, and either the revision is the copy's
        # too, and nothing is written, or the title, text and tags are, and the row
        # alone is.
        digest = sha256_document_text(f"{title}\n{text}")
        if held is not None and held["searchable"] and held["content_sha256"] == digest:
            if held["source_revision"] == input.revision or await _keeps_chunks(
                turn,
                uri,
                (title, text, tags),
                {**metadata, "source_worker_subject": src.worker_subject},
            ):
                await _admitted(turn, uri)
                return KnowledgeSourceWorkerPutOutput(status="unchanged", source_uri=uri)
        if held is None and (
            await store.count_assigned_copies(src.org, src.namespace, src.source_id)
            >= turn.config.max_documents
        ):
            return KnowledgeSourceWorkerPutOutput(status="over_cap")
    request = KnowledgeUpsertInput(
        org=src.org,
        namespace=src.namespace,
        source_uri=uri,
        content=text,
        title=title,
        description=convert.description_of(text),
        tags=tags,
        metadata=metadata,
        source_class="imported",
    )
    try:
        with contextlib.suppress(PublicationPending):  # committed; the worker publishes it
            await writes.handle_knowledge_upsert(
                request,
                author=src.worker_subject,
                commit_guard=functools.partial(_commit_guard, turn),
                duplicate_hints=False,  # no caller reads a sync write's answer
                review_route="knowledge.source.worker.put",
            )
    except ModelCallDeferred:
        raise  # the gateway asked for a wait: the worker retries the put
    except ModelCallRefused:
        # The model gateway refused the embedding call for the namespace's identity,
        # over its budget or not allowed: nothing was written.
        return KnowledgeSourceWorkerPutOutput(status="over_budget")
    except ChecksRequiredError as e:
        # The entry is the refusal's own, with the state and counts a narrowed request
        # is not served; the worker is answered the refusal whatever the record does.
        entry = e.held[0]
        await _record(turn, lambda detail, full: holds.hold(detail, entry, full=full))
        raise
    await _admitted(turn, uri)
    return KnowledgeSourceWorkerPutOutput(status="stored", source_uri=uri)


async def _admitted(turn: Turn, uri: str) -> None:
    """Drop the record's entry of the document at `uri`, whose put was admitted. A
    document the record does not name costs no statement."""
    await _record(turn, lambda detail, full: holds.admit(detail, uri))


async def _record(
    turn: Turn, change: Callable[[dict[str, Any], bool], dict[str, Any] | None]
) -> None:
    """Apply `change` to the source's record of the puts a required suite holds.
    `change` answers the sync detail it leaves, or None for none, from a detail and
    whether the turn lists everything.

    The change is computed first on the state the turn's proof read, with no statement:
    one that leaves it as it is takes no lease. Otherwise the state is read again under
    the sources lease, which every writer of it holds, with the turn proved again, and
    the change is applied to that read: a commit may have landed since the proof, and a
    removal or an erasure may have retired the source.

    The record is a report, so nothing here reaches the caller: a lease busy past a
    second, a lost claim, a lease store or a ClickHouse that cannot answer are logged by
    type and the put answers what it would have. The next put of the document, or the
    next full listing that completes, sets the record right."""
    src = turn.src
    claimed_at = turn.claimed_at
    if claimed_at is None:  # an ended turn puts nothing
        return

    def changed(stored: dict[str, str]) -> dict[str, Any] | None:
        detail = domain.json_object(stored.get("detail", ""))
        full = schedule.claimed_full(
            schedule.turn_state(detail),
            version=src.version,
            full_interval=int(settings.knowledge_source_sync_full_interval_seconds),
            claimed_at=claimed_at,
        )
        return change(detail, full)

    if changed(turn.stored) is None:
        return
    try:
        async with source_ops.sources_lease(
            src.org, src.namespace, wait_s=RECORD_LEASE_WAIT_SECONDS
        ):
            await _still_current(turn)
            stored = await source_ops._read_state(src)
            after = changed(stored)
            if after is not None:
                await store.write_state(
                    src.org,
                    src.namespace,
                    src.name,
                    source_id=src.source_id,
                    state_value=stored.get("state_value", ""),
                    detail=after,
                )
    except Exception as e:  # noqa: BLE001 — the put's answer does not depend on its record
        log.warning(
            "knowledge.source.worker: the record of a held put was not written: %s",
            type(e).__name__,
        )


def worker_commit_audit_subject(
    input: KnowledgeSourceWorkerCommitInput, response: Any
) -> dict[str, Any]:
    """Which source's turn a worker subject committed and how it ended: never the claim,
    the checkpoint or a document's id."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": domain.normalize_name(input.name),
        "source_id": response["source_id"],
        "worker_subject": current_caller()[0],
        "done": input.done,
        "listing": input.listing,
        "error": input.error,
        "counts": input.counts.model_dump(),
        "retired": response.get("retired", 0),
        "absent_held": response.get("absent_held", 0),
    }


__all__ = [
    "Turn",
    "current",
    "handle_knowledge_source_worker_claim",
    "handle_knowledge_source_worker_commit",
    "handle_knowledge_source_worker_put",
    "handle_knowledge_source_worker_stored",
    "worker_commit_audit_subject",
]
