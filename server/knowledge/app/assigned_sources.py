"""knowledge.source.worker_assign: a namespace administrator names the worker subject
that may sync one document source into a namespace.

A worker has no person to own a source and no credential Loom may hold: the host's tool
channel adds the credential. So the assignment names only who syncs (the worker
subject), through which reader and which of the host's connections, and the documents.
It writes no document and starts no turn.

The copies will live in the namespace itself, read by every reader of it, so the audience
is fixed where the source is assigned, never by the worker subject itself. The subject's
kind decides the place (`_require_place`). An agent's subject syncs only the agent's own
namespace, and not while the agent has lent it to another agent (`grants.share_agent`
refuses the other way round). Any other subject, a service account that runs a worker
for a team, syncs only a namespace no workload trust made for an agent and that takes a
shared source: its readers are the audience, as for a source added to the namespace.
Add and change are one op, since a host applies its wanted state repeatedly: a call
that changes nothing writes nothing. `knowledge.source.update` pauses and resumes an
assignment through `set_paused`, under the rule a re-sent assignment has.

knowledge.source.worker_assign_preview takes the assignment's input, makes the same
checks through the same two functions (`_request`, `_planned`) and answers what the
assignment would do and who would read the copies. It takes no lease and writes nothing.
"""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import pydantic

from server.auth import agents, claim_codes, machines
from server.auth.context import current_caller
from server.core import ch
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    AuthInsufficientError,
    BadConfigError,
    OverloadedError,
    SourceReplacedError,
    SourceWorkerNamespaceSharedError,
    ValidationError,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceUpdateOutput,
    KnowledgeSourceWorkerAssignInput,
    KnowledgeSourceWorkerAssignOutput,
    KnowledgeSourceWorkerAssignPreviewInput,
    KnowledgeSourceWorkerAssignPreviewOutput,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    MAX_ITEM_ID_BYTES,
    AssignedItem,
    AssignedSourceConfig,
    AssignedSourceRefused,
    decode_assigned_source,
    encode_assigned_source,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.settings import settings

# What a change keeps: another worker subject, reader or connection is another source,
# whose copies need a new id.
_FIXED = ("reader", "ref")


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
        )
    except pydantic.ValidationError as e:
        fields = sorted({str(error["loc"][0]) for error in e.errors()})
        raise BadConfigError(f"the assignment is refused: check {', '.join(fields)}") from None
    try:
        items = tuple(AssignedItem(id=item.id) for item in input.items)
    except pydantic.ValidationError:
        raise BadConfigError(
            "items: an id is text that is not blank, holds no control character and is "
            f"at most {MAX_ITEM_ID_BYTES} bytes"
        ) from None
    limit = settings.knowledge_source_max_documents
    if config.max_documents > limit:
        raise BadConfigError(f"max_documents is at most {limit} on this deployment")
    return config, items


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
    """Refuse while a live process of any deployment may run a build without the
    `worker_subject` column: its rewrite would drop the subject
    (docs/architecture/rolling-upgrades.md). An unread fleet refuses too."""
    if not await machines.fleet_at(ch.get_client(), domain.ASSIGNED_SOURCE_MIGRATION):
        raise OverloadedError(
            "not every Loom process reads an assigned source yet; retry once the rollout is done",
            retry_after_s=30,
        )


def _change(held: KnowledgeSource, row: KnowledgeSource, registrant: str) -> KnowledgeSource | None:
    """The version row that turns the assignment `held` into `row`, or None when they
    say the same. Refused for anyone but the subject that assigned it, and when the
    worker subject, reader or connection differs."""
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
    if (was, was_items) == (now, now_items):
        return None
    # The same registration: its id and creation carry on, so its copies stay its own.
    return dataclasses.replace(
        row, source_id=held.source_id, created_at=held.created_at, created_by=held.created_by
    )


@dataclasses.dataclass(frozen=True)
class _Request:
    """An assignment as sent, checked before any read: the worker subject's trust, the
    source's name, the configuration and the row it encodes to."""

    trust: str
    name: str
    config: AssignedSourceConfig
    row: KnowledgeSource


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
            config=config,
            items=items,
        )
    except AssignedSourceRefused:
        raise BadConfigError(
            "items: distinct ids, one or more for `selected` and exactly one for `listed`"
        ) from None
    return _Request(trust=trust, name=name, config=config, row=row)


async def _planned(request: _Request) -> _Plan:
    """The checks an assignment and its preview make against what is stored, in one
    order, and what the assignment then writes. It writes nothing itself."""
    row = request.row
    with sequential_reads():
        await _require_place(row.org, row.namespace, row.worker_subject, request.trust)
        await _require_fleet()
        held = await store.get_source(row.org, row.namespace, request.name)
    if held is not None and domain.is_assigned(held):
        changed = _change(held, row, row.registrant_subject)
        return _Plan(request.name, changed or held, created=False, changed=changed is not None)
    with sequential_reads():
        await source_ops._require_no_erasure(row.org, row.namespace)
    # A native or sealed source of the name refuses here, as for an add.
    await source_ops._require_free(row.org, row.namespace, request.name)
    return _Plan(request.name, row, created=True, changed=True)


async def handle_knowledge_source_worker_assign(
    input: KnowledgeSourceWorkerAssignInput,
) -> KnowledgeSourceWorkerAssignOutput:
    request = _request(input)
    async with source_ops.sources_lease(input.org, input.namespace):
        # Under the lease nothing else writes this namespace's sources, and an agent's
        # share waits for it, so the checks hold until the insert.
        plan = await _planned(request)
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
        if plan.changed:
            await store.insert_assigned_source(plan.row)
    return KnowledgeSourceWorkerAssignOutput(
        name=plan.name, source_id=plan.row.source_id, created=plan.created, changed=plan.changed
    )


async def handle_knowledge_source_worker_assign_preview(
    input: KnowledgeSourceWorkerAssignPreviewInput,
) -> KnowledgeSourceWorkerAssignPreviewOutput:
    """What the assignment `input` would do, by the assignment's own checks. It takes no
    lease and writes nothing, so it describes the moment it read: a change made between
    a preview and the assignment is found by the assignment, under the lease."""
    request = _request(input)
    plan = await _planned(request)
    # The rule list and inspect answer for the stored row, so the source then shows it.
    rule = source_ops._access_rule(plan.row, items_shown=True, selection=request.config.selection)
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
    )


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
            config=config.model_copy(update={"paused": paused}),
            items=items,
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
            copies = await store.count_assigned_copies(held.org, held.namespace, held.source_id)
        state = await source_ops._read_state(held) if copies else {}
    if not copies:
        return KnowledgeSourceUpdateOutput(name=held.name, copies="none")
    # The times of the source's list entry, which a pause does not move.
    sync = source_ops._assigned_sync(held, state, utc_now())
    return KnowledgeSourceUpdateOutput(
        name=held.name,
        copies="expiring",
        copies_withheld_at=sync.copies_withheld_at,
        copies_delete_at=sync.copies_delete_at,
    )


async def holds_assigned_source(org: str, namespace: str) -> bool:
    """Whether the namespace holds an active source assigned to a worker subject, read
    so that one written on another replica is found."""
    with sequential_reads():
        return await store.holds_assigned(org, namespace)


def worker_assign_audit_subject(
    input: KnowledgeSourceWorkerAssignInput, response: Any
) -> dict[str, Any]:
    """Which source was assigned to whom and whether a row was written; the items and
    the connection stay in the registry."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": response["name"],
        "source_id": response["source_id"],
        "worker_subject": input.worker_subject,
        "created": response["created"],
        "changed": response["changed"],
    }


__all__ = [
    "handle_knowledge_source_worker_assign",
    "handle_knowledge_source_worker_assign_preview",
    "holds_assigned_source",
    "set_paused",
    "worker_assign_audit_subject",
]
