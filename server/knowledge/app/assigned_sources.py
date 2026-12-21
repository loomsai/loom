"""knowledge.source.worker_assign: a namespace administrator names the worker subject
that may sync one document source into a namespace.

A worker has no person to own a source and no credential Loom may hold: the host's tool
channel adds the credential. So the assignment names only who syncs (the worker
subject), through which reader and which of the host's connections, and the documents.
It writes no document and starts no turn.

The copies will live in the namespace itself, read by every reader of it, or with
`access: mirrored` in the namespace's mirror, each read by the readers its upload's
access list admits, so the audience is fixed where the source is assigned, never by the
worker subject itself. A mirrored assignment is written only once every live process
stores access lists. A call that leaves `access` out keeps the held source's access and
its `permission_lag_bound_s` (`_kept`), and one that leaves `discover_org_wide` out keeps
`discover_org_wide`. A call that sends another access switches the source (`_Plan.switch`): its
copies at the previous home are retired, and its next turn, a full one once they are
gone, sends every document to the new home. A switch to `mirrored` narrows who reads the
copies and applies at once; one to `namespace` widens it, so the call confirms it with
the `preview_sha256` its preview answered (`_hash_of`). The subject's kind decides the
place (`_require_place`). An agent's subject syncs only the agent's own
namespace, and not while the agent has lent it to another agent (`grants.share_agent`
refuses the other way round). Any other subject, a service account that runs a worker
for a team, syncs only a namespace no workload trust made for an agent and that takes a
shared source: its readers are the audience, as for a source added to the namespace.
Add and change are one op, since a host applies its wanted state repeatedly: a call
that changes nothing writes nothing. `knowledge.source.update` pauses and resumes an
assignment through `set_paused`, and sets its `discover_org_wide` through
`set_discovery`, under the rule a re-sent assignment has.

knowledge.source.worker_assign_preview takes the assignment's input, makes the same
checks through the same two functions (`_request`, `_planned`) and answers what the
assignment would do and who would read the copies. It takes no lease and writes nothing.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hmac
import uuid
from datetime import timedelta
from typing import Any

import pydantic

from server.auth import agents, claim_codes, machines
from server.auth.context import current_caller
from server.core import ch, request_work
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.diagnostics import private_work
from server.core.errors import (
    AuthInsufficientError,
    BadConfigError,
    PreconditionFailedError,
    SourceReplacedError,
    SourceRetiringError,
    SourceWorkerNamespaceSharedError,
    ValidationError,
)
from server.identity.app import direct_roles
from server.identity.domain import widening
from server.knowledge.api.models_sources import (
    AccessSwitch,
    KnowledgeSourceUpdateOutput,
    KnowledgeSourceWorkerAssignInput,
    KnowledgeSourceWorkerAssignOutput,
    KnowledgeSourceWorkerAssignPreviewInput,
    KnowledgeSourceWorkerAssignPreviewOutput,
)
from server.knowledge.app import copy_freshness, mirrors
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import DISCOVERABILITY_MIGRATION
from server.knowledge.domain.assigned_source import (
    MAX_ASSIGNED_DOCUMENTS,
    MAX_ITEM_ID_BYTES,
    AssignedItem,
    AssignedSourceConfig,
    AssignedSourceRefused,
    assigned_bound_s,
    bound_floor_s,
    decode_assigned_source,
    default_bound_s,
    encode_assigned_source,
    with_discovery,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import sources as store
from server.knowledge.store.source_retirements import ACCESS_CHANGED
from server.settings import PERMISSION_LAG_CAP_SETTING, settings

# What a change keeps: another worker subject, reader or connection is another source,
# whose copies need a new id.
_FIXED = ("reader", "ref")


async def access_lists_stored() -> bool:
    """Whether every live process stores the access list a mirrored source's upload
    carries (`ACCESS_LISTS_MIGRATION`), which every claim and every ops.capabilities call
    asks: read at most once per `machines.FLEET_CACHE_S` per process, False on a failed
    read. An assignment's own gate reads the fleet afresh (`_planned`)."""
    return await machines.fleet_at_cached(domain.ACCESS_LISTS_MIGRATION)


def _registration(
    input: KnowledgeSourceWorkerAssignInput,
) -> tuple[AssignedSourceConfig, tuple[AssignedItem, ...]]:
    """The assignment as sent, checked; BAD_CONFIG names the fields refused, never
    their values."""
    try:
        config = AssignedSourceConfig(
            version=1,
            reader=input.reader,
            ref=input.ref,
            generation=input.generation,
            profile_digest=input.profile_digest,
            selection=input.selection,  # type: ignore[arg-type]  # the model refuses another
            changed_since=input.changed_since,
            max_documents=input.max_documents,
            paused=input.paused,
            permission_lag_bound_s=input.permission_lag_bound_s,
        )
    except pydantic.ValidationError as e:
        fields = sorted({str(error["loc"][0]) for error in e.errors()})
        raise BadConfigError(f"the assignment is refused: check {', '.join(fields)}") from None
    if config.permission_lag_bound_s is not None:
        _check_bound(config.permission_lag_bound_s, access=input.access)
    try:
        items = tuple(AssignedItem(id=item.id) for item in input.items)
    except pydantic.ValidationError:
        raise BadConfigError(
            "items: an id is text that is not blank, holds no control character and is "
            f"at most {MAX_ITEM_ID_BYTES} bytes"
        ) from None
    limit = min(settings.knowledge_source_max_documents, MAX_ASSIGNED_DOCUMENTS)
    if config.max_documents > limit:
        raise BadConfigError(f"max_documents is at most {limit} on this deployment")
    return config, items


def _check_bound(bound: int, *, access: str | None) -> None:
    """Refuse a sent `permission_lag_bound_s` that is not a mirrored assignment's or lies
    outside the deployment's limits. A bound a held source keeps is not checked again:
    the reader clamps it (`assigned_bound_s`)."""
    if access != MIRRORED_ACCESS:
        raise BadConfigError(
            "permission_lag_bound_s: only a mirrored source has one; send it with "
            "access=mirrored (--access mirrored)"
        )
    if bound < (floor := bound_floor_s()):
        raise BadConfigError(
            f"permission_lag_bound_s is at least {floor} s on this deployment: each list "
            "must be read again before it expires"
        )
    if bound > (cap := int(settings.knowledge_source_permission_lag_max_seconds)):
        raise BadConfigError(
            f"permission_lag_bound_s is at most {cap} s on this deployment, the cap "
            f"{PERMISSION_LAG_CAP_SETTING} sets: send a bound within it, or have a platform "
            "admin raise the cap",
            reason="bound_above_cap",
            setting=PERMISSION_LAG_CAP_SETTING,
            limit=cap,
        )


def _not_home(namespace: str) -> ValidationError:
    return ValidationError(
        f"{namespace!r} is not the own namespace of the agent worker_subject names; an "
        "agent's source is assigned only there",
        code="SOURCE_WORKER_NAMESPACE",
    )


def _trust_of(namespace: str, worker_subject: str) -> str:
    """The trust of the agent `worker_subject` names, when `namespace` is that agent's
    own by name; '' for a subject that is no agent's, whose place the directory decides
    (`_require_place`). An agent's subject anywhere else is refused, and so is no
    subject: an assigned row is the one that names its worker."""
    found = agents.parse(worker_subject)
    if found is None:
        if not worker_subject.strip():
            raise ValidationError(
                "worker_subject names the subject whose token syncs the source",
                code="SOURCE_WORKER_NAMESPACE",
            )
        return ""
    if agents.home_of(worker_subject) != namespace:
        raise _not_home(namespace)
    return found[0]


async def _require_place(org: str, namespace: str, worker_subject: str, trust: str) -> None:
    """Where an assigned source may live, by its worker subject's kind. An agent's
    (`trust` is its trust): the directory row that trust made for it, while the agent
    has lent the namespace to nobody. Any other subject's: a namespace no trust made,
    released ones included, that takes a shared source (`_require_source_namespace`)."""
    if trust:
        if not await store.is_agent_home(
            org, namespace, tag=agents.tag(trust), agent=worker_subject
        ):
            raise _not_home(namespace)
        if await store.lent_by(org, namespace, worker_subject):
            raise SourceWorkerNamespaceSharedError(
                f"the agent of {namespace!r} has lent it to another agent; a source "
                "is assigned once it has taken its shares back"
            )
        return
    # A namespace claimed at sign-up carries the claim's mark, not a trust's: it is a
    # person's own place, which the shared-source check refuses.
    if await store.trust_made(
        org, namespace, prefix=agents.TAG_PREFIX, claim_tag=claim_codes.CLAIMED_TAG
    ):
        raise ValidationError(
            f"{namespace!r} is an agent's own namespace; only that agent's subject syncs "
            "a source there",
            code="SOURCE_WORKER_NAMESPACE",
        )
    await source_ops._require_source_namespace(org, namespace)


async def _require_fleet() -> None:
    """Refuse, 503 `rollout_incomplete`, while a live process of any deployment may run a
    build without the `worker_subject` column: its rewrite would drop the subject
    (docs/architecture/rolling-upgrades.md). An unread fleet refuses too. This gate
    answers before the access lists one, so a mirrored assignment names the same reason
    beside any older build."""
    await machines.require_fleet(ch.get_client(), domain.ASSIGNED_SOURCE_MIGRATION)


def _kept(request: _Request, held: KnowledgeSource) -> KnowledgeSource:
    """The row of an assignment sent without `access`: the held source keeps who reads its
    copies and its `permission_lag_bound_s`, so a pause or a change of its items never
    switches it or resets the bound. A held row this build does not read keeps the sent
    row, which `_change` refuses as replaced."""
    try:
        was, _items = decode_assigned_source(held)
    except AssignedSourceRefused:
        return request.row
    sent = request.row
    return encode_assigned_source(
        org=sent.org,
        namespace=sent.namespace,
        name=sent.name,
        source_id=sent.source_id,
        worker_subject=sent.worker_subject,
        registrant=sent.registrant_subject,
        access=held.access,
        config=request.config.model_copy(
            update={"permission_lag_bound_s": was.permission_lag_bound_s}
        ),
        items=request.items,
        discover_org_wide=sent.discover_org_wide,
    )


def _change(held: KnowledgeSource, row: KnowledgeSource, registrant: str) -> KnowledgeSource | None:
    """The version row that turns the assignment `held` into `row`, or None when they
    say the same. Refused for anyone but the subject that assigned it, and when the
    worker subject, reader or connection differs. Another access is a change: the
    switch `_planned` names."""
    if held.registrant_subject != registrant:
        raise AuthInsufficientError(
            f"source {held.name!r} is managed by {held.registrant_subject}; only that "
            "subject changes it",
            code="SOURCE_MANAGED_BY_REGISTRANT",
        )
    replaced = SourceReplacedError(
        f"source {held.name!r} is assigned to another worker subject, reader or connection; "
        "remove it and assign the new source under another name"
    )
    try:
        was, was_items = decode_assigned_source(held)
    except AssignedSourceRefused:
        # A stored assignment this build does not read is never changed in place.
        raise replaced from None
    now, now_items = decode_assigned_source(row)
    if held.worker_subject != row.worker_subject or any(
        getattr(was, field) != getattr(now, field) for field in _FIXED
    ):
        raise replaced
    same = (was, was_items, held.discover_org_wide) == (now, now_items, row.discover_org_wide)
    if held.access == row.access and same:
        return None
    # The same registration: its id and creation carry on, so its copies stay its own.
    return dataclasses.replace(
        row, source_id=held.source_id, created_at=held.created_at, created_by=held.created_by
    )


@dataclasses.dataclass(frozen=True)
class _Request:
    """An assignment as sent, checked before any read: the worker subject's trust, the
    source's name, the configuration, its items and the row it encodes to, and whether
    the call sent `access` and `discover_org_wide` (a row of a call that did not reads
    `namespace` and off until `_planned` reads the held source)."""

    trust: str
    name: str
    config: AssignedSourceConfig
    items: tuple[AssignedItem, ...]
    row: KnowledgeSource
    access_sent: bool
    discovery_sent: bool


@dataclasses.dataclass(frozen=True)
class _Switch:
    """A switch of a held source's access: the source as held, and which way."""

    held: KnowledgeSource
    way: AccessSwitch


@dataclasses.dataclass(frozen=True)
class _Plan:
    """What an assignment does to the registry, decided before any write."""

    name: str
    # The row the source holds once the assignment is made: the stored one when the
    # assignment is already as sent.
    row: KnowledgeSource
    # Whether the assignment makes the source, and whether it writes `row`.
    created: bool
    changed: bool
    # The switch of the held source's access the assignment makes; None for none.
    switch: _Switch | None = None


def _request(input: KnowledgeSourceWorkerAssignInput) -> _Request:
    """The checks an assignment and its preview make before any read, in one order."""
    registrant, _org = current_caller()
    if not registrant:
        # With sign-in off no subject assigns, and so none could later be held to it.
        raise AuthInsufficientError("a signed-in namespace administrator assigns a source")
    if input.worker_subject == registrant:
        raise AuthInsufficientError(
            "a worker subject does not assign a source to itself",
            code="SOURCE_WORKER_SELF_ASSIGNED",
        )
    trust = _trust_of(input.namespace, input.worker_subject)
    name = domain.normalize_name(input.name)
    if not domain.valid_name(name):
        raise ValidationError(
            "source name: 2-32 lower-case letters, digits, - or _, starting with a letter",
            code="BAD_NAME",
        )
    config, items = _registration(input)
    try:
        row = encode_assigned_source(
            org=input.org,
            namespace=input.namespace,
            name=name,
            source_id=str(uuid.uuid4()),
            worker_subject=input.worker_subject,
            registrant=registrant,
            access=input.access or NAMESPACE_ACCESS,
            config=config,
            items=items,
            discover_org_wide=bool(input.discover_org_wide),
        )
    except AssignedSourceRefused:
        raise BadConfigError(
            "items: distinct ids, one or more for `selected` and exactly one for `listed`"
        ) from None
    return _Request(
        trust=trust,
        name=name,
        config=config,
        items=items,
        row=row,
        access_sent=input.access is not None,
        discovery_sent=input.discover_org_wide is not None,
    )


async def _planned(request: _Request) -> _Plan:
    """The checks an assignment and its preview make against what is stored, in one
    order, and what the assignment then writes. It writes nothing itself."""
    row = request.row
    with sequential_reads():
        await _require_place(row.org, row.namespace, row.worker_subject, request.trust)
        await _require_fleet()
        held = await store.get_source(row.org, row.namespace, request.name)
    assigned = held if held is not None and domain.is_assigned(held) else None
    if assigned is not None and not request.access_sent:
        row = _kept(request, assigned)
    if assigned is not None and not request.discovery_sent:
        row = with_discovery(row, assigned.discover_org_wide)
    # Before the fleet gates on what the assignment asks for (access lists, discovery, an
    # access switch): a change the held source refuses is refused for good, never answered
    # with one of their retries. The gate above answers first, before the held row is read.
    changed = _change(assigned, row, row.registrant_subject) if assigned is not None else None
    if row.access == MIRRORED_ACCESS:
        if request.config.changed_since:
            raise BadConfigError(
                "changed_since: a mirrored source lists every document on each pass, to "
                "read each access list again"
            )
        await machines.require_fleet(ch.get_client(), domain.ACCESS_LISTS_MIGRATION)
    if row.discover_org_wide and not (assigned is not None and assigned.discover_org_wide):
        await machines.require_fleet(ch.get_client(), DISCOVERABILITY_MIGRATION)
    if assigned is None:
        with sequential_reads():
            await source_ops._require_no_erasure(row.org, row.namespace)
        # A native or sealed source of the name refuses here, as for an add.
        await source_ops._require_free(row.org, row.namespace, request.name)
        return _Plan(request.name, row, created=True, changed=True)
    switch: _Switch | None = None
    if assigned.access != row.access:
        await machines.require_fleet(ch.get_client(), domain.ACCESS_SWITCH_MIGRATION)
        with sequential_reads():
            if await source_ops._retirement_pending(assigned):
                raise SourceRetiringError(
                    "copies of this source are still being retired; switch it once the "
                    "retirement finishes"
                )
        switch = _Switch(assigned, "narrow" if row.access == MIRRORED_ACCESS else "widen")
    return _Plan(
        request.name, changed or assigned, created=False, changed=changed is not None, switch=switch
    )


def _hash_of(held: KnowledgeSource, row: KnowledgeSource, grants: list[tuple[str, str]]) -> str:
    """The `preview_sha256` of the switch of `held` to `row`'s access: the source, the
    version it switches from, the access it takes and `grants`, the live grants made on
    the namespace itself (`direct_roles.namespace_grants`), whose holders then read its
    copies. Who reads by another path is not in it: a group's members, a grant on a
    collection the namespace sits under, a service account that inherits its creator's
    grants, a token's own claims. No count either: ingestion moves the counts between the
    preview and the confirm."""
    return widening.decision_hash(
        {
            "op": "knowledge.source.worker_assign",
            "org": held.org,
            "namespace": held.namespace,
            "name": held.name,
            "source_id": held.source_id,
            "version": held.version,
            "access": row.access,
        },
        grants=grants,
    )


async def _require_confirmed(plan: _Plan, sent: str) -> None:
    """Refuse a widening sent without the `preview_sha256` of its preview, or with one
    that no longer matches what the switch does now."""
    switch = plan.switch
    if switch is None or switch.way != "widen":
        return
    if not sent:
        raise PreconditionFailedError(
            "widening a source to every reader of the namespace needs the preview_sha256 "
            "of knowledge.source.worker_assign_preview for the switch",
            reason="preview_required",
        )
    held = switch.held
    grants = await direct_roles.namespace_grants(held.org, held.namespace)
    # The field's pattern holds `sent` to lower-case hex, as the hash is written.
    if not hmac.compare_digest(sent, _hash_of(held, plan.row, grants)):
        raise PreconditionFailedError(
            "what the change does has changed since its preview; preview it again and "
            "confirm the new preview_sha256",
            reason="preview_changed",
        )


async def handle_knowledge_source_worker_assign(
    input: KnowledgeSourceWorkerAssignInput,
) -> KnowledgeSourceWorkerAssignOutput:
    request = _request(input)
    async with source_ops.sources_lease(input.org, input.namespace):
        # Under the lease nothing else writes this namespace's sources, and an agent's
        # share waits for it, so the checks hold until the insert.
        plan = await _planned(request)
        await _require_confirmed(plan, input.preview_sha256)
        if plan.created:
            # A new source starts with a full listing, never on the stamp an earlier
            # source of this name left; reset before the row goes active.
            await store.write_state(
                input.org,
                input.namespace,
                plan.name,
                source_id=plan.row.source_id,
                state_value="",
                detail={},
            )
        if plan.switch is not None:
            await _switch_from(plan.switch.held, plan.row)
        if plan.changed:
            await store.insert_assigned_source(plan.row)
        if plan.switch is not None:
            # This replica withholds the copies a narrowing left at once; every other
            # within `copy_freshness.STAMP_CACHE_SECONDS`.
            copy_freshness.forget(plan.row.org, plan.row.namespace)
    return KnowledgeSourceWorkerAssignOutput(
        name=plan.name,
        source_id=plan.row.source_id,
        created=plan.created,
        changed=plan.changed,
        switch=plan.switch.way if plan.switch is not None else "",
    )


async def _switch_from(held: KnowledgeSource, row: KnowledgeSource) -> None:
    """Before the row that switches `held` to `row`'s access is written, under the sources
    lease: queue the retirement of the copies at the previous home, filed with the held
    row so it names that home, and ask for a full turn, which starts once the entry is
    cleared and sends every document to the new home. Written first, so a row write
    that fails leaves copies retired and sent again to the home they had, never copies a
    narrowing left in the namespace with no entry that withholds them."""
    await source_ops._queue_retirement(held, reason=ACCESS_CHANGED)
    await source_ops.request_full_turn(row)


async def handle_knowledge_source_worker_assign_preview(
    input: KnowledgeSourceWorkerAssignPreviewInput,
) -> KnowledgeSourceWorkerAssignPreviewOutput:
    """What the assignment `input` would do, by the assignment's own checks. It takes no
    lease and writes nothing, so it describes the moment it read: a change made between
    a preview and the assignment is found by the assignment, under the lease."""
    request = _request(input)
    plan = await _planned(request)
    # The rule list and inspect answer for the stored row, so the source then shows it.
    config, _items = decode_assigned_source(plan.row)
    rule = source_ops._access_rule(plan.row, items_shown=True, assignment=config)
    limits: dict[str, Any] = (
        {
            "permission_lag_bound_min_s": bound_floor_s(),
            "permission_lag_bound_max_s": int(settings.knowledge_source_permission_lag_max_seconds),
            "permission_lag_bound_default_s": default_bound_s(),
        }
        if plan.row.access == MIRRORED_ACCESS
        else {}
    )
    return KnowledgeSourceWorkerAssignPreviewOutput(
        name=plan.name,
        # A new source's id is made by the assignment.
        source_id="" if plan.created else plan.row.source_id,
        created=plan.created,
        changed=plan.changed,
        access_rule=rule,
        stores_copy=rule.stores_copy is True,
        includes_later_matches=request.config.selection == "listed",
        item_count=len(input.items),
        **limits,
        **(await _switch_preview(plan)),
    )


async def _switch_preview(plan: _Plan) -> dict[str, Any]:
    """What a preview answers of the switch `plan` makes, as of this read: which way, the
    copies the source holds where they live now and, of a mirrored source's, those whose
    list is past its bound; for a widening the live grants of the namespace and the
    `preview_sha256` that confirms it. {} for no switch. The counts are not in the hash."""
    switch = plan.switch
    if switch is None:
        return {}
    held = switch.held
    mirrored = held.access == MIRRORED_ACCESS
    # A mirror's copies are counted only on a request that is marked as reading one.
    if mirrored and not request_work.mark_mirrored():
        return {"switch": switch.way, **(await _widening(switch, plan.row))}
    with sequential_reads(), private_work() if mirrored else contextlib.nullcontext():
        home = await mirrors.assigned_home(held)
        copies = await store.count_assigned_copies(held.org, home, held.source_id) if home else 0
        stale = 0
        if home and mirrored:
            cutoff = utc_now() - timedelta(
                seconds=assigned_bound_s(decode_assigned_source(held)[0])
            )
            stale = (await store.count_stale_lists(held.org, home, {held.source_id: cutoff})).get(
                held.source_id, 0
            )
    return {
        "switch": switch.way,
        "copies": copies,
        "access_stale": stale,
        **(await _widening(switch, plan.row)),
    }


async def _widening(switch: _Switch, row: KnowledgeSource) -> dict[str, Any]:
    """What a preview of a widening to `row` adds: the live grants on the namespace, read
    once, and the hash over them that confirms it; {} for a narrowing."""
    if switch.way != "widen":
        return {}
    held = switch.held
    grants = await direct_roles.namespace_grants(held.org, held.namespace)
    return {"readers": len(grants), "preview_sha256": _hash_of(held, row, grants)}


async def set_paused(src: KnowledgeSource, paused: bool) -> KnowledgeSourceUpdateOutput:
    """Pause or resume the assigned source `src`, for `knowledge.source.update`: the stored
    assignment with the flag changed, under the checks and the rule a re-sent assignment
    has (`_change`), so only the subject that assigned it changes it and a value it
    already holds writes nothing. A resume also needs namespace administration, the role
    a re-sent assignment needs; a pause needs the writer role alone. A pause answers what
    becomes of the copies: nothing verifies a paused source, so the copies it holds are
    withheld and then deleted at the two times its list entry shows (`expiring`), and
    `none` when it holds no copy. A resume keeps them."""
    registrant, _org = current_caller()
    trust = _trust_of(src.namespace, src.worker_subject)
    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            await _require_place(src.org, src.namespace, src.worker_subject, trust)
            await _require_fleet()
            held = await source_ops._source_or_404(src.org, src.namespace, src.name)
        if held.source_id != src.source_id:
            raise SourceReplacedError(
                f"source {src.name!r} was removed and added again; call "
                "knowledge.source.update again for the current source"
            )
        try:
            config, items = decode_assigned_source(held)
        except AssignedSourceRefused:
            # A worker row this build does not read as an assignment is not changed.
            source_ops._require_native(held)
            raise
        row = encode_assigned_source(
            org=held.org,
            namespace=held.namespace,
            name=held.name,
            source_id=held.source_id,
            worker_subject=held.worker_subject,
            registrant=held.registrant_subject,
            access=held.access,
            config=config.model_copy(update={"paused": paused}),
            items=items,
            discover_org_wide=held.discover_org_wide,
        )
        changed = _change(held, row, registrant)
        if not paused:
            # A resume restarts the worker subject's writes, so it needs the role a
            # re-sent assignment needs, whatever the flag holds now.
            await source_ops._require_source_admin(held.org, held.namespace)
        if changed is not None:
            await store.insert_assigned_source(changed)
        if not paused:
            return KnowledgeSourceUpdateOutput(name=held.name, copies="kept")
        with sequential_reads():
            home = await mirrors.assigned_home(held)
            copies = (
                await store.count_assigned_copies(held.org, home, held.source_id) if home else 0
            )
        state = await source_ops._read_state(held) if copies else {}
    if not copies:
        return KnowledgeSourceUpdateOutput(name=held.name, copies="none")
    # The times of the source's list entry, which a pause does not move.
    sync = source_ops._assigned_sync(held, source_ops._state_detail(state), utc_now())
    return KnowledgeSourceUpdateOutput(
        name=held.name,
        copies="expiring",
        copies_withheld_at=sync.copies_withheld_at,
        copies_delete_at=sync.copies_delete_at,
    )


async def set_discovery(src: KnowledgeSource, on: bool) -> None:
    """Set the assigned source `src`'s `discover_org_wide`, for `knowledge.source.update`:
    the stored assignment with the switch changed, under the rule a re-sent assignment
    has (`_change`), so only the subject that assigned it changes it and a value it
    already holds writes nothing. The caller checks the role and, to turn it on, the
    fleet."""
    registrant, _org = current_caller()
    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            await _require_fleet()
        held = await source_ops._fresh_under_lease(src, "knowledge.source.update")
        try:
            decode_assigned_source(held)
        except AssignedSourceRefused:
            # A worker row this build does not read as an assignment is not changed.
            source_ops._require_native(held)
            raise
        if (changed := _change(held, with_discovery(held, on), registrant)) is not None:
            await store.insert_assigned_source(changed)


async def holds_assigned_source(org: str, namespace: str) -> bool:
    """Whether the namespace holds an active source assigned to a worker subject, read
    so that one written on another replica is found."""
    with sequential_reads():
        return await store.holds_assigned(org, namespace)


def worker_assign_audit_subject(
    input: KnowledgeSourceWorkerAssignInput, response: Any
) -> dict[str, Any]:
    """Which source was assigned to whom and whether a row was written; the items and
    the connection stay in the registry. `access`, `permission_lag_bound_s` and
    `discover_org_wide` are named only when the call sent them: a call that leaves one out
    keeps the held source's value, which the registry holds. A switch of the source's
    access is named, and whether a `preview_sha256` was sent, never its value."""
    sent = {
        field: value
        for field in ("access", "permission_lag_bound_s", "discover_org_wide")
        if (value := getattr(input, field)) is not None
    }
    switch = response.get("switch") or ""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": response["name"],
        "source_id": response["source_id"],
        "worker_subject": input.worker_subject,
        **sent,
        **({"switch": switch} if switch else {}),
        "preview_sha256_sent": bool(input.preview_sha256),
        "created": response["created"],
        "changed": response["changed"],
    }


__all__ = [
    "access_lists_stored",
    "handle_knowledge_source_worker_assign",
    "handle_knowledge_source_worker_assign_preview",
    "holds_assigned_source",
    "set_discovery",
    "set_paused",
    "worker_assign_audit_subject",
]
