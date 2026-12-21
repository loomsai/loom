"""knowledge.schema_checks.set, knowledge.schema_checks.run,
knowledge.schema_checks.get and knowledge.schema_checks.list.

A namespace admin attaches a schema check to a shared memory or a document of the
namespace: the databases, tables, columns and types of a registered source the content
depends on. A definition is one appended `define` row of the schema-check table
that binds the content hash the admin read, the registration's name and the declared
objects; an empty `objects` appends a `remove` row that ends it. The credential stays
in the registration: a check stores its name and nothing else of it.

A call runs in this order: the request's own shape; the fleet; the namespace's lease;
for a declaration the registration, its database allowlist, the target's head and the
hash; the target's newest `define` or `remove` row; the ceiling; the fenced write. The
answer is built from what the call read and the row it writes, so no read follows the
insert.

The target's head is read by the readers stewardship uses, so a check and a review
bind the same hash and refuse the same targets. Only a head is read: no stewardship
state is derived here.

A writer runs an attached check. A run reads the source's grants and metadata once
(`server.knowledge.store.schema_check_remote`), judges each declared object and
appends one `result` row; it is answered only after that row is stored. One run of a
target at a time holds the target's claim, and a target runs at most once in
`MIN_RUN_INTERVAL_S`. A run changes nothing else and calls no model.

Whoever reads the namespace reads its checks. `get` answers one target's check and
its results, and `list` every attached check of the namespace, each with a state
derived from the target's live head and newest result on that read and stored nowhere.
Neither reads the registration, so its name and the opaque id a result holds are all
of it an answer can carry, and no answer carries a content hash. A check's state
changes no read, rank, approval or review of its target.

The weekly reminder of a namespace counts its checks that need a person
(`failing_count`), from the derivation `list` serves.

Every statement on the table runs under `own_write_reads()`: a call that lands on
another replica than the last write still reads it.

Under the Postgres authority an attached target's definition is a Postgres row
(`server.knowledge.store.pg_schema_checks`), which a detach deletes, and the results stay
ClickHouse rows. A set reads the registration, the head and the newest result first, then
decides and writes in one transaction holding the namespace's lock and the org's
schema-check lock shared, in place of the namespace's lease and the write fence
(`_set_in_postgres`).
"""

from __future__ import annotations

import json
import math
import time
import uuid
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from server.auth.context import current_auth
from server.core import lease_writes, leases, pg
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import as_aware_utc, naive_utc_now, to_naive_utc
from server.core.errors import (
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_schema_checks import (
    SchemaCheckCounts,
    SchemaCheckFinding,
    SchemaCheckGetInput,
    SchemaCheckGetOutput,
    SchemaCheckItem,
    SchemaCheckLastResult,
    SchemaCheckListInput,
    SchemaCheckListOutput,
    SchemaCheckObject,
    SchemaCheckResult,
    SchemaCheckRunInput,
    SchemaCheckRunOutput,
    SchemaCheckSetInput,
    SchemaCheckSetOutput,
    SchemaCheckSummary,
)
from server.knowledge.app import document_reads
from server.knowledge.app.gaps import erasure_since
from server.knowledge.domain import schema_checks as rules
from server.knowledge.store import pg_schema_checks, schema_check_remote
from server.knowledge.store import query_history as registrations
from server.knowledge.store import schema_checks as store
from server.memory.app.provenance import label_actor
from server.memory.app.stewardship import stewardship_heads
from server.memory.domain.provenance import source_class_for
from server.memory.domain.stewardship import (
    REVIEWED_VALUE_MAX_BYTES,
    Head,
    document_head_of,
    next_at,
)
from server.settings import settings

# The first build whose erasure has a step for the schema-check table: the number
# of the migration that makes it (tests/unit/test_schema_check_set.py ties it to
# the file).
SCHEMA_CHECKS_MIGRATION = 157
# The seconds a run's own statements take around the source read: the claim's work
# share covers the source deadline plus this.
# not a setting: the op's client timeout and the claim's lifetime are derived from it.
_OWN_STATEMENTS_S = 15
# A result waits this long for the write fence: its run has already spent the source's
# time, and another target's insert should not lose it.
# not a setting: it is part of the op's latency budget, which is the knob.
_RESULT_FENCE_WAIT_S = 5.0
# The states the weekly reminder counts: a check that failed, one nobody has an answer
# from, and one that stopped running because its content changed. `missing` is not
# among them: a check whose target is gone asks for no investigation of guidance.
FAILING_STATES: Final = frozenset({"drift", "unable", "out_of_date"})
# A target as the table keys it: (target_kind, target_key, agent). A document's key is
# its `source_uri` and its agent is '-': the address of a document names no agent.
_Target = tuple[rules.TargetKind, str, str]


async def _fleet_holds_the_table() -> bool:
    """Whether every live replica has the migration that makes the table; an unread
    fleet answers no."""
    from server.auth.machines import fleet_at

    return await fleet_at(get_client(), SCHEMA_CHECKS_MIGRATION)


async def require_fleet() -> None:
    """Refuse a write while a live replica predates the table: its erasure has no step
    for the rows, and an unread fleet refuses."""
    if not await _fleet_holds_the_table():
        raise OverloadedError(
            "not every replica records schema checks; retry after the rollout", retry_after_s=30
        )


def _target(
    input: SchemaCheckSetInput | SchemaCheckGetInput | SchemaCheckRunInput,
) -> _Target:
    """The target a call addresses. A document is addressed by its `source_uri` alone,
    whatever `agent` the call carries: the SDK, the CLI and MCP put the caller's agent
    on a call that leaves it out."""
    if not input.target_key:
        raise ValidationError(
            "target_key: a document target names its source_uri"
            if input.target_kind == "document"
            else "target_key: a memory target names its key"
        )
    if input.target_kind == "document":
        return ("document", input.target_key, "-")
    return ("memory", input.target_key, input.agent)


def _refuse_malformed(input: SchemaCheckSetInput) -> None:
    """The rules a request breaks whatever is stored. In the handler, not a model
    validator: the transport validates a body before it authorizes the caller."""
    if not input.objects:
        return
    if input.if_match_sha256 is None:
        raise ValidationError(
            "if_match_sha256: a check binds the content_sha256 served with the content"
        )
    if not input.source:
        raise ValidationError("source: a check names a registered source of the namespace")


async def handle_schema_checks_set(input: SchemaCheckSetInput) -> SchemaCheckSetOutput:
    """Attach, change or detach the target's check. One call at a time in a namespace:
    the reads and the write run under the namespace's lease, so the equal-definition
    answer and the ceiling are exact."""
    started = int(time.time())
    target = _target(input)
    _refuse_malformed(input)
    await require_fleet()
    if pg.enabled():
        return await _set_in_postgres(input, target, started)
    org, ns = input.org, input.namespace
    async with leases.holding(f"schema_checks.set/{org}/{ns}", ttl_s=30) as held:
        if not held:
            raise OverloadedError(
                "schema checks of this namespace are being changed", retry_after_s=1
            )
        await require_fleet()
        if not input.objects:
            return await _detach(org, ns, target, started)
        return await _attach(input, target, started)


async def _attach(
    input: SchemaCheckSetInput, target: _Target, started: int
) -> SchemaCheckSetOutput:
    org, ns, source = input.org, input.namespace, input.source
    declared, head = await _declaration(input, target)
    with own_write_reads():
        newest = await store.newest_definition_event(org, ns, *target)
        last = await _newest_result(org, ns, target)
    objects = rules.encode(declared)
    attached = newest is not None and newest["event"] == rules.DEFINE
    if newest is not None and attached and _same(newest, objects, source, head):
        return _unchanged(target, source, declared, newest, head, last)
    if not attached:
        await _admit(org, ns)
    definition_id, actor = str(uuid.uuid4()), label_actor()
    at = next_at(_now_ms(), to_naive_utc(newest["at"]) if newest is not None else None)
    await _write(
        _define_row(input, target, head, at, definition_id, objects, actor),
        started,
    )
    return _defined(target, source, declared, definition_id, actor, at, head, last)


async def _declaration(
    input: SchemaCheckSetInput, target: _Target
) -> tuple[list[rules.DeclaredObject], Head]:
    """The declaration as the registration admits it, and the target's head, which must
    hold the content the call names."""
    org, ns, source = input.org, input.namespace, input.source
    registration = await registrations.find(org, ns, source)
    if registration is None or registration["tombstoned_at"] is not None:
        raise ValidationError(f"source: {source} is not a registered source of {ns}")
    declared = rules.canonical(
        [(o.database, o.table, o.column, o.type) for o in input.objects],
        registration["databases"],
    )
    head = await _reviewable_head(org, ns, target)
    if head.content_sha256 != input.if_match_sha256:
        raise PreconditionFailedError(
            "the content changed since it was read; read it again and attach the check to "
            "what it says",
            current_sha256=head.content_sha256,
        )
    return declared, head


def _same(newest: Mapping[str, Any], objects: str, source: str, head: Head) -> bool:
    """Whether the attached definition `newest` declares what a set would write."""
    return (newest["objects"], newest["source_name"], newest["target_sha256"]) == (
        objects,
        source,
        head.content_sha256,
    )


def _unchanged(
    target: _Target,
    source: str,
    declared: list[rules.DeclaredObject],
    newest: Mapping[str, Any],
    head: Head,
    last: Mapping[str, Any] | None,
) -> SchemaCheckSetOutput:
    return SchemaCheckSetOutput(
        changed=False,
        item=_item(
            target,
            source,
            declared,
            definition_id=str(newest["definition_id"]),
            defined_by=str(newest["actor"]),
            defined_at=to_naive_utc(newest["at"]),
            head=head,
            last=last,
        ),
    )


def _define_row(
    input: SchemaCheckSetInput,
    target: _Target,
    head: Head,
    at: datetime,
    definition_id: str,
    objects: str,
    actor: str,
) -> dict[str, Any]:
    return store.define_row(
        input.org,
        input.namespace,
        target,
        at=at,
        definition_id=definition_id,
        target_sha256=head.content_sha256,
        target_version=head.version,
        source_name=input.source,
        objects=objects,
        actor=actor,
        source_class=source_class_for(default="asserted"),
    )


def _defined(
    target: _Target,
    source: str,
    declared: list[rules.DeclaredObject],
    definition_id: str,
    actor: str,
    at: datetime,
    head: Head,
    last: Mapping[str, Any] | None,
) -> SchemaCheckSetOutput:
    return SchemaCheckSetOutput(
        changed=True,
        item=_item(
            target,
            source,
            declared,
            definition_id=definition_id,
            defined_by=actor,
            defined_at=at,
            head=head,
            last=last,
        ),
    )


def _remove_row(
    org: str, ns: str, target: _Target, newest: Mapping[str, Any], actor: str
) -> dict[str, Any]:
    return store.remove_row(
        org,
        ns,
        target,
        at=next_at(_now_ms(), to_naive_utc(newest["at"])),
        definition_id=str(newest["definition_id"]),
        actor=actor,
        source_class=source_class_for(default="asserted"),
    )


async def _detach(org: str, ns: str, target: _Target, started: int) -> SchemaCheckSetOutput:
    """End the target's check. No head is read, so a check whose target is gone can be
    detached; with no check attached nothing is written."""
    with own_write_reads():
        newest = await store.newest_definition_event(org, ns, *target)
    if newest is None or newest["event"] != rules.DEFINE:
        return SchemaCheckSetOutput(changed=False)
    await _write(_remove_row(org, ns, target, newest, label_actor()), started)
    return SchemaCheckSetOutput(changed=True)


async def _set_in_postgres(
    input: SchemaCheckSetInput, target: _Target, started: int
) -> SchemaCheckSetOutput:
    """The set under the Postgres authority. The registration, the head and the newest
    result are read first; then one transaction holding the namespace's lock and the
    org's schema-check lock shared reads the target's definition, counts the ceiling,
    reads the erasure ledger and writes. An erasure of the namespace's checks takes the
    org's lock exclusive, so a set either commits before it and is deleted with the rest,
    or reads the registered erasure and refuses; a set that finds either lock held
    answers 503, as a busy lease does. Text Postgres cannot store is refused in the row's
    key, the source and the actor before any read, and in the objects once the
    registration and the head are read. A detach deletes the target's row: it writes
    nothing an erasure would have to reach."""
    org, ns, source = input.org, input.namespace, input.source
    bound = {"org": org, "namespace": ns, "target_key": target[1], "agent": target[2]}
    if not input.objects:
        pg_schema_checks.refuse_unstorable(bound)
        async with pg_schema_checks.turn(org, ns) as conn:
            dropped = await pg_schema_checks.drop(conn, org, ns, target)
        return SchemaCheckSetOutput(changed=dropped)
    actor = label_actor()
    pg_schema_checks.refuse_unstorable({**bound, "source": source, "actor": actor})
    declared, head = await _declaration(input, target)
    objects = rules.encode(declared)
    pg_schema_checks.refuse_unstorable({"objects": objects})
    with own_write_reads():
        last = await _newest_result(org, ns, target)
    async with pg_schema_checks.turn(org, ns) as conn:
        # A Postgres row is always an attached definition.
        newest = await pg_schema_checks.newest(org, ns, target, conn=conn)
        if newest is not None and _same(newest, objects, source, head):
            return _unchanged(target, source, declared, newest, head, last)
        if newest is None:
            held = await pg_schema_checks.attached_count(conn, org, ns, rules.MAX_CHECKS)
            if held >= rules.MAX_CHECKS:
                raise ValidationError(_CEILING.format(ns=ns, cap=rules.MAX_CHECKS))
        definition_id = str(uuid.uuid4())
        at = next_at(_now_ms(), to_naive_utc(newest["at"]) if newest is not None else None)
        await _put(
            conn, _define_row(input, target, head, at, definition_id, objects, actor), started
        )
    return _defined(target, source, declared, definition_id, actor, at, head, last)


async def _put(conn: Any, row: dict[str, Any], started: int) -> None:
    """Write the definition row in the set's transaction, unless an erasure reached the
    namespace or the caller since the call began. The ledger, and the caller's spellings
    a user erasure is matched against, are read on the transaction's connection, so a
    set holds one pooled connection, not two."""
    if await erasure_since(row["org"], row["namespace"], started, _callers(), conn=conn):
        raise ValidationError("an erasure reached this namespace or the caller; retry the change")
    await pg_schema_checks.put(conn, row)


async def handle_schema_checks_get(input: SchemaCheckGetInput) -> SchemaCheckGetOutput:
    """The target's attached check, its state and a page of its results, newest
    first. A target with no check, or whose check was detached, is `found: false`: its
    head is not read and no result is served."""
    target = _target(input)
    org, ns = input.org, input.namespace
    with own_write_reads():
        newest = await store.newest_definition_event(org, ns, *target)
    if newest is None or newest["event"] != rules.DEFINE:
        return SchemaCheckGetOutput(found=False)
    head = (await _heads(org, ns, [target]))[target]
    with own_write_reads():
        page = await store.results(
            org, ns, *target, before=to_naive_utc(input.before), limit=input.limit + 1
        )
        # The state comes from the target's newest result, whatever page is read.
        if input.before is None:
            last = page[0] if page else None
        else:
            last = await _newest_result(org, ns, target)
    more, page = len(page) > input.limit, page[: input.limit]
    definition_id = str(newest["definition_id"])
    return SchemaCheckGetOutput(
        found=True,
        item=_item(
            target,
            str(newest["source_name"]),
            _declared(newest),
            definition_id=definition_id,
            defined_by=str(newest["actor"]),
            defined_at=to_naive_utc(newest["at"]),
            definition_sha256=str(newest["target_sha256"]),
            head=head,
            last=last,
        ),
        # A finding a newer build wrote is no value of the wire model either.
        results=[
            _result(r, head, definition_id)
            for r in page
            if rules.known(r)
            and all(f.get("finding") in rules.FINDINGS for f in json.loads(r["evidence"]))
        ],
        next_before=as_aware_utc(to_naive_utc(page[-1]["at"])) if more else None,
    )


async def handle_schema_checks_run(input: SchemaCheckRunInput) -> SchemaCheckRunOutput:
    """Run the target's attached check once and store what it saw. The refusals come
    first and write nothing: an older replica, no attached check, a definition of
    earlier content, a target with no content, a run under way, a run inside the
    interval. A result that was not stored is never answered."""
    target = _target(input)
    started = int(time.time())
    await require_fleet()
    org, ns = input.org, input.namespace
    with own_write_reads():
        newest = await store.newest_definition_event(org, ns, *target)
    if newest is None or newest["event"] != rules.DEFINE:
        raise ValidationError(
            f"{target[1]} has no schema check; a namespace admin attaches one with "
            "knowledge.schema_checks.set"
        )
    head = (await _heads(org, ns, [target]))[target]
    state = rules.state_of(head, str(newest["target_sha256"]))
    if state == "out_of_date":
        raise PreconditionFailedError(
            "the check is attached to earlier content; a namespace admin attaches it to the "
            "current content"
        )
    if state == "missing":
        raise PreconditionFailedError(
            "the checked item has no content to check; a namespace admin detaches the check "
            "or restores the item"
        )
    # A claim's work is cut at a share of its TTL (`leases.work_left`), so the TTL is
    # the source deadline plus Loom's own statements over that share.
    budget_s = settings.knowledge_query_history_read_timeout_s + _OWN_STATEMENTS_S
    claim = leases.holding(
        rules.run_claim_name(org, ns, target), ttl_s=leases.claim_ttl_s(budget_s)
    )
    async with claim as held:
        if not held:
            raise OverloadedError("this check is running; retry", retry_after_s=1)
        return await _run(org, ns, target, newest, head, started)


async def _run(
    org: str, ns: str, target: _Target, definition: dict[str, Any], head: Head, started: int
) -> SchemaCheckRunOutput:
    """The run under the target's claim: the interval, the registration, the source,
    the judgement, the stored row. The answer is built from what the call read and the
    row, so no read follows the insert."""
    with own_write_reads():
        last = await _newest_result(org, ns, target)
    newest_at = to_naive_utc(last["at"]) if last is not None else None
    if newest_at is not None:
        age_s = (_now_ms() - newest_at).total_seconds()
        # A result stamped ahead of this replica's clock waits the interval, no longer.
        wait_s = min(rules.MIN_RUN_INTERVAL_S, math.ceil(rules.MIN_RUN_INTERVAL_S - age_s))
        if wait_s > 0:
            raise OverloadedError(
                f"this check ran a moment ago; run it again in {wait_s} seconds",
                retry_after_s=wait_s,
            )
    declared, source = _declared(definition), str(definition["source_name"])
    registration = await registrations.find(org, ns, source)
    # A registration removed and added again under the name is the live one.
    if registration is not None and registration["tombstoned_at"] is not None:
        registration = None
    allowlist = list(registration["databases"]) if registration is not None else []
    read = rules.SourceRead()
    if registration is not None:
        read = await schema_check_remote.read(registration, rules.tables_in(declared, allowlist))
    verdict = rules.evaluate(declared, registration is not None, allowlist, read)
    definition_id = str(definition["definition_id"])
    row = store.result_row(
        org,
        ns,
        target,
        at=next_at(_now_ms(), newest_at),
        result_id=str(uuid.uuid4()),
        definition_id=definition_id,
        target_sha256=head.content_sha256,
        target_version=head.version,
        source_name=source,
        source_id=str(registration["source_id"]) if registration is not None else "",
        outcome=verdict.outcome,
        reason=verdict.reason,
        ok_count=verdict.ok_count,
        evidence=json.dumps(verdict.findings, separators=(",", ":"), ensure_ascii=False),
        actor=label_actor(),
        source_class="derived",
    )
    await _write(row, started, wait_s=_RESULT_FENCE_WAIT_S, retry="the check")
    return SchemaCheckRunOutput(
        item=_item(
            target,
            source,
            declared,
            definition_id=definition_id,
            defined_by=str(definition["actor"]),
            defined_at=to_naive_utc(definition["at"]),
            head=head,
            last=row,
        ),
        result=_result(row, head, definition_id),
    )


async def handle_schema_checks_list(input: SchemaCheckListInput) -> SchemaCheckListOutput:
    """Every attached check of the namespace in the statement's order (target_kind,
    target_key, agent), each with its state. The counts cover every attached check;
    `state` filters the items alone. A result that reaches the read's bound fails the
    call: a cut list is never served as the whole."""
    items = await _attached(input.org, input.namespace)
    keep = set(input.state)
    return SchemaCheckListOutput(
        items=[i for i in items if not keep or i.state in keep],
        counts=SchemaCheckCounts(total=len(items), by_state=dict(Counter(i.state for i in items))),
    )


async def failing_count(org: str, namespace: str) -> int | None:
    """How many attached checks of the namespace have a state in `FAILING_STATES`, by
    the derivation `list` serves, so the two cannot disagree. None while a live replica
    predates the table: an unfinished rollout is not a failed read, and not a zero. It
    raises what the derivation raises. It authorizes nothing: the reminder pass calls
    it for a namespace that passed the pass's gates."""
    if not await _fleet_holds_the_table():
        return None
    return sum(1 for item in await _attached(org, namespace) if item.state in FAILING_STATES)


async def _attached(org: str, ns: str) -> list[SchemaCheckSummary]:
    """Every attached check of the namespace with its state, in the statement's order:
    one statement on the table, then the heads of the targets it found. A namespace
    with no attached check reads no head."""
    with own_write_reads():
        rows = await store.attached(org, ns, rules.MAX_CHECKS + 1)
    if len(rows) > rules.MAX_CHECKS:
        raise LoomServerError(f"{ns} holds more schema checks than one list reads")
    # A kind a newer build wrote is no target this build can read a head of.
    rows = [r for r in rows if r["target_kind"] in rules.TARGET_KINDS]
    heads = await _heads(org, ns, [_row_target(r) for r in rows])
    return [_summary(r, heads[_row_target(r)]) for r in rows]


def _row_target(row: dict[str, Any]) -> _Target:
    return (row["target_kind"], str(row["target_key"]), str(row["agent"]))


def _summary(row: dict[str, Any], head: Head) -> SchemaCheckSummary:
    """A list item from one row of the namespace statement, whose `d` is the target's
    newest definition: (event, event_id, at, target_sha256, target_version,
    source_name). A `define` row is its own event, so its `event_id` is the
    definition's id. `r` is the target's newest result: (event_id, at, definition_id,
    target_sha256, outcome, reason), the zero UUID first for a target with none."""
    _event, definition_id, at, target_sha256, _version, source = row["d"]
    result_id, checked_at, of_definition, of_sha256, outcome, reason = row["r"]
    last = None
    if str(result_id) != store.ZERO_UUID:
        last = {
            "event_id": result_id,
            "at": checked_at,
            "definition_id": of_definition,
            "target_sha256": of_sha256,
            "outcome": outcome,
            "reason": reason,
        }
    kind, key, agent = _row_target(row)
    state = rules.state_of(head, str(target_sha256), str(definition_id), last)
    return SchemaCheckSummary(
        target_kind=kind,
        target_key=key,
        agent=agent,
        source=str(source),
        definition_id=str(definition_id),
        defined_at=as_aware_utc(to_naive_utc(at)),
        of_current_content=state not in ("missing", "out_of_date"),
        state=state,
        last_result=_last_result(last, head, str(definition_id)),
    )


async def _newest_result(org: str, ns: str, target: _Target) -> dict[str, Any] | None:
    """The target's newest `result` row, or None for a target never run."""
    rows = await store.results(org, ns, *target, before=None, limit=1)
    return rows[0] if rows else None


def _declared(definition: Mapping[str, Any]) -> list[rules.DeclaredObject]:
    return [rules.DeclaredObject(**o) for o in json.loads(definition["objects"])]


def _of_current(result: Mapping[str, Any], head: Head, definition_id: str) -> tuple[bool, bool]:
    """Whether a result is of the content the target holds and of the attached
    definition. A result of other content or of another definition is history."""
    return (
        head.unavailable is None and result["target_sha256"] == head.content_sha256,
        str(result["definition_id"]) == definition_id,
    )


def _last_result(
    result: Mapping[str, Any] | None, head: Head, definition_id: str
) -> SchemaCheckLastResult | None:
    if result is None or not rules.known(result):
        return None
    of_content, of_definition = _of_current(result, head, definition_id)
    return SchemaCheckLastResult(
        result_id=str(result["event_id"]),
        outcome=result["outcome"],
        reason=result["reason"] or None,
        checked_at=as_aware_utc(to_naive_utc(result["at"])),
        of_current_content=of_content,
        of_current_definition=of_definition,
    )


def _result(result: Mapping[str, Any], head: Head, definition_id: str) -> SchemaCheckResult:
    """A stored result as an answer serves it. The registration's id is served as an
    opaque word, empty when the run found no live registration."""
    of_content, of_definition = _of_current(result, head, definition_id)
    source_id = str(result["source_id"])
    return SchemaCheckResult(
        result_id=str(result["event_id"]),
        definition_id=str(result["definition_id"]),
        source=str(result["source_name"]),
        source_id="" if source_id == store.ZERO_UUID else source_id,
        outcome=result["outcome"],
        reason=result["reason"] or None,
        checked_at=as_aware_utc(to_naive_utc(result["at"])),
        checked_by=str(result["actor"]),
        of_current_content=of_content,
        of_current_definition=of_definition,
        target_version=int(result["target_version"]),
        target_version_text=str(int(result["target_version"])),
        ok_count=int(result["ok_count"]),
        findings=[SchemaCheckFinding(**f) for f in json.loads(result["evidence"])],
    )


async def _heads(org: str, ns: str, targets: list[_Target]) -> dict[_Target, Head]:
    """The live head of each target: the memories in one read, the documents in
    another, and no read for a kind with no target. A memory revised while it is read,
    or one ClickHouse does not hold yet, raises the 503 of `stewardship_heads`."""
    memories = [(agent, key) for kind, key, agent in targets if kind == "memory"]
    uris = [key for kind, key, _ in targets if kind == "document"]
    by_key = await stewardship_heads(org, ns, memories) if memories else {}
    by_uri = await document_reads.document_heads(org, ns, uris) if uris else {}
    return {
        (kind, key, agent): (
            by_key[(agent, key)] if kind == "memory" else document_head_of(by_uri.get(key))
        )
        for kind, key, agent in targets
    }


async def _reviewable_head(org: str, ns: str, target: _Target) -> Head:
    """The target's live head, or the refusal of a target that has no hash to bind: the
    same heads and the same refusals as putting an item under stewardship."""
    kind, key, _ = target
    head = (await _heads(org, ns, [target]))[target]
    if head.unavailable == "absent":
        raise NotFoundError(f"no live {kind} {key} in {ns}")
    if head.unavailable == "unhashed":
        raise ValidationError(
            "a document stored without a content hash takes no check; write it again"
        )
    if head.unavailable == "high":
        raise ValidationError("a sensitive memory takes no check")
    if head.unavailable == "size":
        raise ValidationError(
            f"a memory over {REVIEWED_VALUE_MAX_BYTES} bytes takes no check; store it as a document"
        )
    return head


_CEILING = "{ns} has {cap} schema checks; detach one first"


async def _admit(org: str, ns: str) -> None:
    """A target that has no check fits under the namespace's ceiling. Read under the
    namespace's lease, so concurrent calls cannot pass it."""
    with own_write_reads():
        rows = await store.attached(org, ns, rules.MAX_CHECKS + 1)
    if len(rows) >= rules.MAX_CHECKS:
        raise ValidationError(_CEILING.format(ns=ns, cap=rules.MAX_CHECKS))


async def _write(
    row: dict[str, Any], started: int, *, wait_s: float = 0.0, retry: str = "the change"
) -> None:
    """Insert the row behind the erasure fence: the namespace's and the caller's
    erasures take the same lease, so a row is never written into a scope an erasure
    reached since the call began. A busy fence refuses at once unless `wait_s` is set.
    A failed or refused insert propagates."""
    org, ns = row["org"], row["namespace"]
    fence = lease_writes.fenced_many([rules.writer_lease_name(org)], wait_s=wait_s)
    async with fence as uncertain:
        if await erasure_since(org, ns, started, _callers()):
            raise ValidationError(f"an erasure reached this namespace or the caller; retry {retry}")
        uncertain(True)
        await store.insert_event(row)
        uncertain(False)


def _callers() -> set[str]:
    """The caller's subject, whose user erasure refuses the write too."""
    auth = current_auth()
    return {auth.subject} if auth is not None and auth.subject else set()


def _item(
    target: _Target,
    source: str,
    declared: list[rules.DeclaredObject],
    *,
    definition_id: str,
    defined_by: str,
    defined_at: datetime,
    head: Head,
    last: Mapping[str, Any] | None,
    definition_sha256: str | None = None,
) -> SchemaCheckItem:
    """The check as an answer serves it, its state from the head and the target's
    newest result `last`. A set and a run leave `definition_sha256` out: the definition
    was written for, or equals one written for, the content the call just read."""
    kind, key, agent = target
    state = rules.state_of(
        head,
        head.content_sha256 if definition_sha256 is None else definition_sha256,
        definition_id,
        last,
    )
    return SchemaCheckItem(
        target_kind=kind,
        target_key=key,
        agent=agent,
        source=source,
        objects=[
            SchemaCheckObject(database=o.database, table=o.table, column=o.column, type=o.type)
            for o in declared
        ],
        definition_id=definition_id,
        defined_by=defined_by,
        defined_at=as_aware_utc(defined_at),
        of_current_content=state not in ("missing", "out_of_date"),
        state=state,
        last_result=_last_result(last, head, definition_id),
    )


def _now_ms() -> datetime:
    """The clock at the precision the table stores, so a comparison with a stored `at`
    is the comparison ClickHouse makes."""
    now = naive_utc_now()
    return now.replace(microsecond=now.microsecond // 1000 * 1000)
