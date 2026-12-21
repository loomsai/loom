"""knowledge.suites.publish / get / list.

A regression suite is a record of one namespace: a name, the memory keys, key prefixes
and document addresses it covers, and the cases a change to those must not break. An
evaluation job outside Loom fetches a suite, runs its cases and grades the answers;
Loom stores the suite and serves it to the namespace's administrators only.

Each publish writes one frozen revision and names the revision it was made from; of
two publishes made from one revision the second is refused with the current revision.
A memory key is covered by at most one suite of its namespace, and so is a document
address. The check and the insert run under a deployment-wide claim on the namespace's
suites, and under the Postgres authority in the namespace's suite transaction instead,
its lock taken exclusive (`server/knowledge/app/suite_stores.py`).

A publish that omits `source_uris` and `source_uri_prefixes` keeps the document
selection in force, and its revision states none: the row a build without the columns
writes. A publish that sends either states the selection, and the reads serve the
selection of the newest revision that states one.

A suite also holds drafts a writer filed (`server/knowledge/app/suite_drafts.py`). A
read of the current revision serves the pending ones, and a publish takes one by
holding a case under its id, with the origin its drafter stored.

A revision also states whether the suite is required: whether accepting a proposal on
a key it covers needs satisfied checks (`server/memory/app/proposals.py`), and whether
a write of new text under a document address it covers does
(`server/knowledge/app/document_gate.py`). A publish that omits `required` keeps the
requirement in force.

A case may pin the evidence it rests on (`server/knowledge/app/suite_pins.py`): a
publish stores each pin with its item's current revision and digest, and a read serves
the ids of the cases whose pinned evidence changed since (`drifted`).

A publish's audit row records counts, the document's length and a keyed hash of it
(`publish_audit_subject`): the audit log is read by every reader of the namespace and
outlives an erasure, so no case text or id reaches it. A publish that changes the
requirement, or takes a key, a document address, a prefix of either or a case out of a
required suite, writes one more row first, `knowledge.suites.requirement`, and fails
when that row is not written.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from server.auth import machines
from server.auth.authz import CachedGate
from server.auth.context import current_auth
from server.auth.sharing import is_personal
from server.core import leases, pg, shielded
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import (
    BackendUnavailableError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_suites import (
    KnowledgeSuitesGetInput,
    KnowledgeSuitesGetOutput,
    KnowledgeSuitesListInput,
    KnowledgeSuitesListOutput,
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesPublishOutput,
    SuiteCase,
    SuiteDraft,
    _SuiteHead,
)
from server.knowledge.app import suite_pins, suite_stores
from server.knowledge.app.reports import readable_by_caller
from server.knowledge.domain import suite_pins as pin_rules
from server.knowledge.domain import suites
from server.knowledge.store import suites as repo
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from server.tasks.app.run import existing_run_ids

# 130_knowledge_suites.sql made the table: a build below it serves no suite op and its
# namespace erasure leaves the rows.
SUITES_MIGRATION = 130  # tests/unit/test_knowledge_suites.py ties it to the file
# 138_knowledge_suite_required.sql added the requirement: a build below it accepts a
# proposal without reading a suite, so no suite is required while one serves.
REQUIRED_MIGRATION = 138  # tests/unit/test_proposal_requirement.py ties it to the file
# 189_knowledge_suite_documents.sql added the document selection: a build below it
# writes revisions that state none and serves a suite without its documents.
DOCUMENTS_MIGRATION = 189  # tests/unit/test_knowledge_suites.py ties it to the file
# 288_suite_case_pins_gate.sql marks the first build that stores a case's evidence pins: a
# build below it drops them when it copies a case.
PINS_MIGRATION = 288  # tests/unit/test_knowledge_suites.py ties it to the file
REQUIREMENT_EVENT = "knowledge.suites.requirement"
# The TTL of a publish's claim on its namespace's suites, which bounds the work under it.
_CLAIM_TTL_S = 30  # not a setting: the statement bound under the claim is derived from it


async def handle_knowledge_suites_publish(
    input: KnowledgeSuitesPublishInput,
) -> KnowledgeSuitesPublishOutput:
    """Write the suite's next revision when `expected_revision` is the current one and
    no other suite covers a key of the selection. A publish of the current document
    writes nothing, so a retry of one that landed answers without a second revision."""
    if is_personal(input.namespace):
        # Only its user's erasure removes a personal collection, and that erasure does
        # not reach a suite.
        raise ValidationError("a personal collection (col-me-…) has no regression suite")
    keys = suites.selection(input.memory_keys)
    prefixes = suites.selection(input.memory_key_prefixes)
    cases = [case.model_dump() for case in input.cases]
    suites.check_cases(cases)
    # Before any read: a pin of another namespace is refused whatever that one holds.
    pin_rules.check_pins(cases, input.namespace)
    gate, serves = _fleet_gate(input)
    if not await machines.fleet_at(get_client(), gate):
        raise OverloadedError(
            f"not every replica {serves} yet; retry once the rollout is done",
            retry_after_s=30,
        )
    cases = await _with_pins(input, cases)
    publish = _publish(input, keys, prefixes, cases)
    if pg.enabled():
        # A cancelled request still runs its transaction to its commit.
        return await shielded.to_its_end(publish, name="knowledge.suites.publish")
    return await publish


async def _publish(
    input: KnowledgeSuitesPublishInput,
    keys: list[str],
    prefixes: list[str],
    cases: list[suites.Case],
) -> KnowledgeSuitesPublishOutput:
    if pg.enabled():
        # Exclusive: no other publish reads the head before this one's revision commits.
        async with suite_stores.writing(input.org, input.namespace, exclusive=True) as write:
            return await _publish_held(input, keys, prefixes, cases, write)
    name = "knowledge-suites:" + json.dumps([input.org, input.namespace])
    # A lease has no fencing: `settle_writes` keeps the claim until an insert whose reply
    # was lost can no longer land, so the next publish never reads a head that an older
    # insert then follows with the same revision number.
    async with leases.holding(name, ttl_s=_CLAIM_TTL_S, wait_s=5.0, settle_writes=True) as held:
        if not held:
            raise OverloadedError(
                "another publish to this namespace's suites is being saved; retry shortly"
            )
        write = suite_stores.Writing(input.org, input.namespace, None)
        return await _publish_held(input, keys, prefixes, cases, write)


async def _publish_held(
    input: KnowledgeSuitesPublishInput,
    keys: list[str],
    prefixes: list[str],
    cases: list[suites.Case],
    write: suite_stores.Writing,
) -> KnowledgeSuitesPublishOutput:
    """The checks and the insert of a publish, under its claim or its lock."""
    conn = write.conn
    with own_write_reads():
        heads = await suite_stores.heads(input.org, input.namespace, conn=conn)
        head = await suite_stores.head(input.org, input.namespace, input.suite, conn=conn)
        head_cases = suites.parse_cases(head["cases"]) if head else []
        drafts = await _taken_drafts(input, cases, head_cases, conn)
    current = int(head["revision"]) if head else 0
    had = (list(head["source_uris"]), list(head["source_uri_prefixes"])) if head else ([], [])
    documents = _documents_after(input, had)
    suites.check_coverage(input.expected_revision, bool(keys or prefixes or any(documents)), cases)
    cases = suites.with_stored_origins(cases, head_cases, drafts)
    suites.check_origin_namespaces(cases)
    document = suites.canonical(cases)
    was = bool(head["required"]) if head else False
    required = was if input.required is None else input.required
    if head is not None and (keys, prefixes, documents, document, required) == (
        list(head["memory_keys"]),
        list(head["memory_key_prefixes"]),
        had,
        head["cases"],
        was,
    ):
        return KnowledgeSuitesPublishOutput(written=False, revision=current, required=was)
    if input.expected_revision != current:
        return KnowledgeSuitesPublishOutput(
            written=False, conflict=True, revision=current, required=was
        )
    _check_namespace(input.suite, heads, (keys, prefixes), documents)
    revision = current + 1
    states = input.source_uris is not None or input.source_uri_prefixes is not None
    change = suites.requirement_change(
        was,
        required,
        (head["memory_keys"] if head else (), keys),
        (head["memory_key_prefixes"] if head else (), prefixes),
        ([c["case_id"] for c in head_cases], [c["case_id"] for c in cases]),
        addresses=(had[0], documents[0]),
        address_prefixes=(had[1], documents[1]),
    )
    if change is not None:
        await _record_requirement(input, current, revision, change)
    await write.insert(
        "loom.knowledge_suites",
        [
            {
                "org": input.org,
                "namespace": input.namespace,
                "suite": input.suite,
                "revision": revision,
                "memory_keys": keys,
                "memory_key_prefixes": prefixes,
                "case_ids": [case["case_id"] for case in cases],
                "case_kinds": [case["kind"] for case in cases],
                "cases": document,
                "required": int(required),
                # A revision that states no selection is the row a build without the
                # columns writes: the reads keep the selection of an earlier one.
                "source_uris": documents[0] if states else [],
                "source_uri_prefixes": documents[1] if states else [],
                "documents_stated": 1 if states else -1,
                "written_by": writer_actor(),
                "written_at": naive_utc_now_ms(),
            }
        ],
        repo.insert_rows,
    )
    return KnowledgeSuitesPublishOutput(written=True, revision=revision, required=required)


async def _with_pins(
    input: KnowledgeSuitesPublishInput, cases: list[suites.Case]
) -> list[suites.Case]:
    """`cases` as the revision stores them. With a pin, each is kept as the revision the
    publish edits (`expected_revision`) stores it or resolved to its item's current
    revision and digest, read before the claim: a head that moved meanwhile answers
    `conflict` under it, and nothing resolved here is stored. Every read is sequentially
    consistent, so an item written just before the publish is pinned at that write."""
    if not any(case["pins"] for case in cases):
        return [pin_rules.stored(case) for case in cases]
    with own_write_reads():
        head = None
        if input.expected_revision:
            head = await suite_stores.head(
                input.org, input.namespace, input.suite, input.expected_revision
            )
        head_cases = suites.parse_cases(head["cases"]) if head else []
        return await suite_pins.resolve(input.org, input.namespace, cases, head_cases)


def _fleet_gate(input: KnowledgeSuitesPublishInput) -> tuple[int, str]:
    """The migration every live replica must run before this publish is taken, and what
    a replica at it does: the highest gate the request needs. A document selection that
    is not empty waits for the replicas that store one, and a case's pin for those that
    keep pins; an omitted or an empty selection and a case without pins do not, so a
    suite without them publishes during a rollout from the file `get` served."""
    gates = [(SUITES_MIGRATION, "serves regression suites")]
    if input.required:
        # A build below the requirement's migration accepts a proposal without its checks.
        gates.append((REQUIRED_MIGRATION, "checks a required suite before an accept"))
    if input.source_uris or input.source_uri_prefixes:
        gates.append((DOCUMENTS_MIGRATION, "stores a suite's document selection"))
    if any(case.pins for case in input.cases):
        gates.append((PINS_MIGRATION, "stores a case's evidence pins"))
    return max(gates)


def _documents_after(
    input: KnowledgeSuitesPublishInput, had: tuple[list[str], list[str]]
) -> tuple[list[str], list[str]]:
    """The document addresses and address prefixes in force after this publish. `had`
    is the pair in force before it: a list the request sends replaces its part, and a
    part it leaves out stays."""
    addresses, prefixes = (
        kept if sent is None else suites.selection(sent)
        for kept, sent in zip(had, (input.source_uris, input.source_uri_prefixes), strict=True)
    )
    return addresses, prefixes


async def _record_requirement(
    input: KnowledgeSuitesPublishInput, current: int, revision: int, change: dict[str, Any]
) -> None:
    """The audit row of a publish that turns the requirement on or off, or takes a key, a
    document address, a prefix of either or a case out of a required suite. Written
    under the claim or the lock, before the revision, and waited for: a requirement is
    never lowered without its record."""
    try:
        await audit.emit_strict(
            REQUIREMENT_EVENT,
            org=input.org,
            namespace=input.namespace,
            actor=writer_actor() or "-",
            subject={
                "suite": input.suite,
                "revision_before": current,
                "revision": revision,
                **change,
            },
        )
    except Exception as e:  # a requirement must not change without its record
        raise BackendUnavailableError(
            "the change to the suite's requirement could not be recorded; nothing was "
            "published, retry",
            operation="knowledge.suites.publish",
        ) from e


async def _taken_drafts(
    input: KnowledgeSuitesPublishInput,
    cases: list[suites.Case],
    head_cases: list[suites.Case],
    conn: Any | None,
) -> list[suites.Case]:
    """The pending drafts of the suite that `cases` takes: those whose id a case holds
    and the head does not. No read when no new case carries the draft prefix."""
    held = {case["case_id"] for case in head_cases}
    asked = sorted(
        {
            case["case_id"]
            for case in cases
            if case["case_id"].startswith(suites.DRAFT_PREFIX) and case["case_id"] not in held
        }
    )
    if not asked:
        return []
    rows = await suite_stores.pending(input.org, input.namespace, input.suite, asked, conn=conn)
    return [suites.parse_case(row["content"]) for row in rows]


def _check_namespace(
    suite: str,
    heads: list[dict[str, Any]],
    keys: tuple[list[str], list[str]],
    documents: tuple[list[str], list[str]],
) -> None:
    """Refuse a revision that would put a 201st suite in the namespace, or that covers
    a key or a document address another suite covers. `keys` and `documents` are each
    the exact entries and the prefixes. The two are separate spaces: a memory key equal
    to an address overlaps nothing."""
    others = [h for h in heads if h["suite"] != suite]
    if len(others) == len(heads) and len(heads) >= suites.MAX_SUITES:
        raise PreconditionFailedError(
            f"the namespace holds {suites.MAX_SUITES} suites, retired ones included, "
            "which is the most it can hold"
        )
    hit = suites.overlap(
        suites.coverage((h["suite"], h["memory_keys"], h["memory_key_prefixes"]) for h in others),
        *keys,
    )
    if hit is not None:
        raise PreconditionFailedError(
            f"{hit[0]!r} overlaps suite {hit[1]!r}: a memory key is covered by one suite"
        )
    hit = suites.overlap(
        suites.coverage((h["suite"], h["source_uris"], h["source_uri_prefixes"]) for h in others),
        *documents,
    )
    if hit is not None:
        raise PreconditionFailedError(
            f"{hit[0]!r} overlaps suite {hit[1]!r}: a document address is covered by one suite"
        )


async def handle_knowledge_suites_get(input: KnowledgeSuitesGetInput) -> KnowledgeSuitesGetOutput:
    """One revision of a suite with its cases; the current one by default, and with it
    the suite's pending drafts, and the ids of its cases whose pinned evidence drifted.
    An origin of a case or a draft is served only when the caller can read its run or
    its report and that still exists; any other is left out with no marker."""
    with own_write_reads():  # a job reads right after a publish, on any replica
        row = await suite_stores.head(input.org, input.namespace, input.suite, input.revision)
        if row is None:
            return KnowledgeSuitesGetOutput(found=False)
        cases = suites.parse_cases(row["cases"])
        # A read that names a revision is a read of what a result set ran: no draft.
        pending = (
            []
            if input.revision
            else await suite_stores.pending(input.org, input.namespace, input.suite)
        )
        drafted = [suites.parse_case(draft["content"]) for draft in pending]
        served = await _served_origins(input.org, [*cases, *drafted])
        drifted = await suite_pins.drifted_ids(input.org, input.namespace, cases)
    for case in (*cases, *drafted):
        stored = [(str(o["namespace"]), str(o["run_id"])) for o in case["origin"]]
        case["origin"] = [suites.served_entry(pair) for pair in stored if pair in served]
    return KnowledgeSuitesGetOutput(
        found=True,
        revision=int(row["revision"]),
        memory_keys=list(row["memory_keys"]),
        memory_key_prefixes=list(row["memory_key_prefixes"]),
        source_uris=list(row["source_uris"]),
        source_uri_prefixes=list(row["source_uri_prefixes"]),
        cases=[SuiteCase.model_validate(case) for case in cases],
        written_by=str(row["written_by"]),
        written_at=row["written_at"],
        drafts=[
            SuiteDraft(
                case_id=str(draft["case_id"]),
                case=SuiteCase.model_validate(case),
                drafted_by=str(draft["drafted_by"]),
                drafted_at=draft["drafted_at"],
            )
            for draft, case in zip(pending, drafted, strict=True)
        ],
        required=bool(row["required"]),
        drifted=drifted,
    )


async def _served_origins(org: str, cases: list[suites.Case]) -> set[tuple[str, str]]:
    """The stored `(namespace, run_id)` origins of `cases` the caller is served: those
    of a namespace the caller holds `viewer` on (every namespace with no auth context,
    as `authz.row_in_scope`) whose run the ledger still holds, or whose report
    `knowledge.reports.get` would answer this caller. A report is read by its own rule
    and never asked of the run ledger."""
    pairs = {(str(o["namespace"]), str(o["run_id"])) for case in cases for o in case["origin"]}
    auth = current_auth()
    if auth is not None:
        gate = CachedGate(auth, org)
        readable = {
            namespace
            for namespace in sorted({namespace for namespace, _ in pairs})
            if await gate.admits(namespace, Role.VIEWER)
        }
        pairs = {pair for pair in pairs if pair[0] in readable}
    runs = {pair for pair in pairs if not pair[1].startswith(suites.REPORT_PREFIX)}
    reports = {
        (namespace, stored.removeprefix(suites.REPORT_PREFIX)) for namespace, stored in pairs - runs
    }
    served = set(await existing_run_ids(org, runs))
    if reports:
        found = await readable_by_caller(org, reports)
        served |= {(namespace, suites.REPORT_PREFIX + report_id) for namespace, report_id in found}
    return served


async def handle_knowledge_suites_list(
    input: KnowledgeSuitesListInput,
) -> KnowledgeSuitesListOutput:
    """The current revision of every suite of the namespace and how many drafts of it
    are pending, with no case text or id."""
    with own_write_reads():
        rows = await suite_stores.heads(input.org, input.namespace)
        pending = await suite_stores.pending_counts(input.org, input.namespace) if rows else {}
    return KnowledgeSuitesListOutput(
        suites=[
            _SuiteHead(
                suite=str(r["suite"]),
                revision=int(r["revision"]),
                memory_keys=list(r["memory_keys"]),
                memory_key_prefixes=list(r["memory_key_prefixes"]),
                source_uris=list(r["source_uris"]),
                source_uri_prefixes=list(r["source_uri_prefixes"]),
                case_counts=suites.kind_counts(r["case_kinds"]),
                written_by=str(r["written_by"]),
                written_at=r["written_at"],
                pending_drafts=pending.get(str(r["suite"]), 0),
                required=bool(r["required"]),
            )
            for r in rows
        ]
    )


def publish_audit_subject(
    input: KnowledgeSuitesPublishInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What a publish's audit row records, never a case's text or id: the suite, what
    the publish was made from and what it answered, counts of what the document covers
    and holds, and the length and keyed hash of its cases as a revision stores them
    before pin resolution (`pin_rules.stored`: no `pins` on a case that holds none, each
    pin's namespace emptied, the pins sorted). A document list the request stated is
    counted; one it left out is absent, and so are the pins when no case holds one. No
    pin's key or path is recorded: only how many there are."""
    document = suites.canonical([pin_rules.stored(case.model_dump()) for case in input.cases])
    pins = sum(len(case.pins) for case in input.cases)
    stated = {
        name: len(set(sent))
        for name, sent in (
            ("source_uris", input.source_uris),
            ("source_uri_prefixes", input.source_uri_prefixes),
        )
        if sent is not None
    }
    return {
        "org": input.org,
        "namespace": input.namespace,
        "suite": input.suite,
        "expected_revision": input.expected_revision,
        "revision": int(response["revision"]),
        "written": bool(response["written"]),
        "conflict": bool(response["conflict"]),
        "memory_keys": len(set(input.memory_keys)),
        "memory_key_prefixes": len(set(input.memory_key_prefixes)),
        **stated,
        "cases": suites.kind_counts(case.kind for case in input.cases),
        **({"pins": pins} if pins else {}),
        "chars": len(document),
        "content_hmac": keyed_hash(document),
    }


def keyed_hash(document: str) -> str:
    """A hash of case text keyed with the root secret, cut to 16 hex characters. Two
    writes of one text record the same value, and a reader of the audit log, who holds
    no key, cannot test a guessed case against it as against a plain hash."""
    key = hashlib.sha256(b"loom.suite-audit:" + str(settings.jwt_secret).encode()).digest()
    return hmac.new(key, document.encode(), hashlib.sha256).hexdigest()[:16]
