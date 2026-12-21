"""knowledge.suites.submit_results / results.

A runner outside Loom runs every case of a regression suite's current revision for one
exact content of a memory key or of a document the suite covers, with the candidate
and, in the same run, on the published state. `submit_results` stores those outcomes as
one result set; `results` reads the state of that content and the comparison of its
newest set.

A request names a memory key (`memory_key`) or a document by its address
(`source_uri`). The two are separate spaces: a set stores its kind (`target_kind`) and
every read names it, so a key whose text equals an address reads only its own sets.

A set is evidence about a proposal or a document revision and changes no fact: nothing
here reads or writes a memory row or a document, so a set for a hash no proposal and no
stored revision holds is stored. The state is derived on each read
(`server/knowledge/domain/suite_state.py`) and never stored. The runner is the actor of
the token, never a body field. A case whose pinned evidence drifted since the revision
was published is no evidence: a submit's answer and `results` leave it out of the
counts (`server/knowledge/app/suite_pins.py`).

A submit's audit row records counts and the `config` keys (`submit_audit_subject`):
the audit log is read by every reader of the namespace and outlives an erasure, so no
case id and no `config` value reaches it.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, get_args

from server.auth import authz, machines
from server.core import pg, shielded
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_suites import (
    CaseKind,
    KnowledgeSuitesResultsInput,
    KnowledgeSuitesResultsOutput,
    KnowledgeSuitesSubmitResultsInput,
    KnowledgeSuitesSubmitResultsOutput,
    SuiteCaseResult,
)
from server.knowledge.app import suite_pins, suite_stores
from server.knowledge.app.suites import DOCUMENTS_MIGRATION
from server.knowledge.domain import suite_state, suites
from server.knowledge.store import suite_results as repo
from server.memory.app.provenance import writer_actor
from server.operations.base import Role

# 133_knowledge_suite_results.sql made the table: a build below it serves neither op
# and its namespace erasure leaves the rows.
RESULTS_MIGRATION = 133  # tests/unit/test_suite_results.py ties it to the file
# What a refusal calls the target of each kind.
_NOUN = {"memory": "memory key", "document": "document"}


def _target(
    input: KnowledgeSuitesSubmitResultsInput | KnowledgeSuitesResultsInput,
) -> tuple[str, str]:
    """What a request is about: its kind as a set stores it in `target_kind`, and the
    memory key or the document's address. The wire model names exactly one of the two."""
    if input.source_uri is not None:
        return "document", input.source_uri
    return "memory", str(input.memory_key)


def _fleet_gate(kind: str) -> tuple[int, str]:
    """The migration every live replica must run before a set of `kind` is stored, and
    what a replica at it does. A replica below the document columns stores every set as
    one about a memory key, so a document's set waits for the migration that added
    them."""
    if kind == "document":
        return DOCUMENTS_MIGRATION, "stores a document's suite results"
    return RESULTS_MIGRATION, "serves suite results"


async def handle_knowledge_suites_submit_results(
    input: KnowledgeSuitesSubmitResultsInput,
) -> KnowledgeSuitesSubmitResultsOutput:
    """Store one result set when it is for the suite's current revision, the suite
    covers the key or the document and the outcomes name every case of the revision
    once. The answer is the state and counts of the set as `results` reads them, a case
    whose pinned evidence drifted counted in `drifted` alone. The drift is read before
    the write, so a read that fails stores nothing."""
    case_ids = [outcome.case_id for outcome in input.outcomes]
    suite_state.check_case_ids(case_ids)
    suite_state.check_config(input.config)
    kind, name = _target(input)
    gate, serves = _fleet_gate(kind)
    if not await machines.fleet_at(get_client(), gate):
        raise OverloadedError(
            f"not every replica {serves} yet; retry once the rollout is done",
            retry_after_s=30,
        )
    with own_write_reads():  # a runner submits right after a publish, on any replica
        drift = await suite_pins.drift_by_suite(
            input.org, input.namespace, {input.suite: input.revision}
        )
    submit = _submit(input, case_ids, kind, name, drift.get(input.suite, frozenset()))
    if pg.enabled():
        # A cancelled request still runs its transaction to its commit.
        return await shielded.to_its_end(submit, name="knowledge.suites.submit_results")
    return await submit


async def _submit(
    input: KnowledgeSuitesSubmitResultsInput,
    case_ids: list[str],
    kind: str,
    name: str,
    drifted: frozenset[str],
) -> KnowledgeSuitesSubmitResultsOutput:
    async with suite_stores.writing(input.org, input.namespace) as write:
        return await _submit_in(input, case_ids, kind, name, drifted, write)


async def _submit_in(
    input: KnowledgeSuitesSubmitResultsInput,
    case_ids: list[str],
    kind: str,
    name: str,
    drifted: frozenset[str],
    write: suite_stores.Writing,
) -> KnowledgeSuitesSubmitResultsOutput:
    with own_write_reads():  # a runner submits right after a publish, on any replica
        heads = await suite_stores.heads_with_ids(
            input.org, input.namespace, input.suite, conn=write.conn
        )
    if not heads:
        raise NotFoundError(f"suite {input.suite!r} has no revision in this namespace")
    head = heads[0]
    current = int(head["revision"])
    if input.revision != current:
        raise PreconditionFailedError(
            f"suite {input.suite} is at revision {current}; these results are for "
            f"revision {input.revision}"
        )
    if suites.coverage_of(heads, kind).suite_for(name) != input.suite:
        raise ValidationError(f"suite {input.suite!r} does not cover {_NOUN[kind]} {name!r}")
    suite_state.check_complete(current, head["case_ids"], case_ids)
    outcomes = sorted(input.outcomes, key=lambda outcome: outcome.case_id)
    ids = [outcome.case_id for outcome in outcomes]
    candidate = [outcome.candidate for outcome in outcomes]
    await write.insert(
        "loom.knowledge_suite_results",
        [
            {
                "org": input.org,
                "namespace": input.namespace,
                "suite": input.suite,
                # A document's address is stored where a memory key is, told apart by
                # the kind.
                "memory_key": name,
                "target_kind": kind,
                "content_sha256": input.content_sha256,
                "suite_revision": current,
                "case_ids": ids,
                "candidate": candidate,
                "baseline": [outcome.baseline or "" for outcome in outcomes],
                "config": dict(input.config),
                "runner": writer_actor(),
                "recorded_at": naive_utc_now_ms(),
            }
        ],
        repo.insert_rows,
    )
    counts = suite_state.counts_excluding(ids, candidate, drifted)
    return KnowledgeSuitesSubmitResultsOutput(
        state=suite_state.set_state(counts),
        passed=counts.passed,
        failed=counts.failed,
        unavailable=counts.unavailable,
        drifted=counts.drifted,
    )


async def handle_knowledge_suites_results(
    input: KnowledgeSuitesResultsInput,
) -> KnowledgeSuitesResultsOutput:
    """The state of one content of a memory key or of a document under the suite that
    covers it, with the newest result set for that content at the suite's current
    revision. No case text: `knowledge.suites.get` serves it. A case of the revision
    whose pinned evidence drifted is marked and left out of the counts."""
    kind, name = _target(input)
    with own_write_reads():  # a reviewer reads right after a runner's submit
        heads = await suite_stores.heads_with_ids(input.org, input.namespace)
        suite = suites.coverage_of(heads, kind).suite_for(name)
        if suite is None:
            return KnowledgeSuitesResultsOutput(covered=False)
        head = next(h for h in heads if h["suite"] == suite)
        revision = int(head["revision"])
        deciding, other_set = await suite_stores.sets_for(
            input.org,
            input.namespace,
            name,
            suite,
            input.content_sha256,
            revision,
            target_kind=kind,
        )
        drift = await suite_pins.drift_by_suite(input.org, input.namespace, {suite: revision})
        drifted = drift.get(suite, frozenset())
    counts: suite_state.Counts | None = None
    fields: dict[str, Any] = {}
    if deciding is not None:
        counts = suite_state.deciding_counts(deciding, drifted)
        fields = _deciding_fields(deciding, head, counts, drifted)
    return KnowledgeSuitesResultsOutput(
        covered=True,
        suite=suite,
        revision=revision,
        required=bool(head["required"]),
        state=suite_state.state(counts, other_set=other_set),
        drifted=len(drifted),
        kinds={case_kind: 0 for case_kind in get_args(CaseKind)}
        | suites.kind_counts(head["case_kinds"]),
        **fields,
    )


async def sets_for_contents(
    org: str, namespace: str, key: str, hashes: Collection[str], *, ch: Any = None
) -> list[dict[str, Any]] | None:
    """The result-set groups of memory key `key` recorded for a content whose hash is
    one of `hashes`, as `newest_counts` returns them; None unless the caller is an
    administrator of the namespace, the role `knowledge.suites.results` requires. A
    caller that reads the key under a lower role is told nothing of its result sets. A
    role that could not be verified is answered as a lower one, and the request is
    marked as the server's: the refusal decides this part of the answer."""
    if not await authz.row_in_scope(org, namespace, Role.ADMIN):
        return None
    if not hashes:
        return []
    rows = await suite_stores.newest_counts(org, namespace, [key], target_kind="memory", ch=ch)
    return [row for row in rows if row["content_sha256"] in hashes]


def _deciding_fields(
    deciding: dict[str, Any],
    head: dict[str, Any],
    counts: suite_state.Counts,
    drifted: frozenset[str],
) -> dict[str, Any]:
    """The answer's fields that come from the deciding set: its `counts`, who recorded
    it with what, the older sets behind it, and one row per case with its kind in
    `head`. A set stored at a revision names that revision's cases, and a revision is
    frozen. `earlier_failed` counts the stored sets that hold a failed case, a drifted
    one included: only the deciding set is counted again."""
    kind_of = dict(zip(head["case_ids"], head["case_kinds"], strict=True))
    has_fail = 1 if int(deciding["failed"]) else 0
    return {
        "passed": counts.passed,
        "failed": counts.failed,
        "unavailable": counts.unavailable,
        "runner": str(deciding["runner"]),
        "config": dict(deciding["config"]),
        "recorded_at": deciding["recorded_at"],
        "earlier": int(deciding["sets"]) - 1,
        "earlier_failed": int(deciding["failed_sets"]) - has_fail,
        "cases": [
            SuiteCaseResult(
                case_id=case_id,
                kind=kind_of[case_id],
                baseline=baseline,
                candidate=candidate,
                change=suite_state.change(baseline, candidate),
                drifted=case_id in drifted,
            )
            for case_id, baseline, candidate in zip(
                deciding["case_ids"], deciding["baseline"], deciding["candidate"], strict=True
            )
        ],
    }


def submit_audit_subject(
    input: KnowledgeSuitesSubmitResultsInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What a submit's audit row records, never a case's id or a `config` value: the
    suite and revision, the content hash the set is about with its memory key
    (`memory_key`) or its document's address (`source_uri`), its cases by outcome as
    the answer counts them, and the names of the `config` pairs."""
    kind, name = _target(input)
    return {
        "org": input.org,
        "namespace": input.namespace,
        "suite": input.suite,
        "revision": input.revision,
        "source_uri" if kind == "document" else "memory_key": name,
        "content_sha256": input.content_sha256,
        "passed": int(response["passed"]),
        "failed": int(response["failed"]),
        "unavailable": int(response["unavailable"]),
        "drifted": int(response["drifted"]),
        "config_keys": sorted(input.config),
    }
