"""The correction step of an `assist` pass: a correction plan for a reported fact that a
shared document contradicts, prepared for a person's review.

After the draft step, the pass lists the namespace's reported targets once and takes the
memory rows among them, each with its newest open `incorrect` or `outdated` report, the
oldest report first. It opens at most `CORRECTIONS_A_PASS` corrections; a fact it passes
over opens none and uses none of them. For each fact, in order, and the first stop gives
the fact its code:

1. the row is read: gone or not served (`report_closed`), one user's or one session's
   (`private_scope`), a definition or a procedure (`type_not_supported`), longer than
   `CORRECTION_FACT_MAX_CHARS` (`too_long`);
2. the row is marked `high`, or its text or the report's reads as `high` (`sensitive`):
   nothing of either is sent anywhere;
3. the newest correction the curator opened on the report and the row decides
   (`_decision`): one that is still worked on, one whose plan awaits review and one
   decided on the same revisions are left alone;
4. the gates of a model call are read again, and the pass has time left;
5. a correction is opened on the report and the row, with a spend limit from the
   curator's share of the namespace's daily cost cap;
6. stage `evidence`: the passages of one revision of one shared document that answer
   the report's words and the fact; none closes the correction `evidence_unavailable`;
7. stage `draft`: one call, answered with one JSON object of an answer, a value and
   the quotes the value rests on (`curator_prompts.parse_correction`); the call's
   metered cost is the stage's;
8. each quote stands in the passage it names and in the cited revision of the document;
9. the correction is closed `awaiting_review` with a plan of one `revise` item on the
   row, citing the document and resolving the report.

The step writes correction rows only, through the functions behind the correction ops,
as the opener `process:curator`. It changes no memory row, no report and no document: a
person accepts or rejects the plan where every plan is reviewed. The pass row holds a
count per code and nothing else of the step (docs/architecture/curator.md).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException

from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import LoomServerError
from server.core.hashing import served_content_sha256
from server.core.naming import is_reserved_name
from server.knowledge.api.models_citations import Citation
from server.knowledge.api.models_corrections import (
    CorrectionLimits,
    CorrectionPlanItem,
    CorrectionPlanTarget,
    CorrectionStageCost,
    KnowledgeCorrectionsCheckpointInput,
    KnowledgeCorrectionsOpenInput,
)
from server.knowledge.app import correction_plan, corrections, report_counts, report_questions
from server.knowledge.domain import correction_plan as plan_rules
from server.knowledge.domain import corrections as correction_rules
from server.llm import client as llm_client
from server.llm import customer
from server.llm.json_text import strip_code_fence
from server.memory.app import curator_drafts, curator_opinions
from server.memory.app import curator_gates as gates
from server.memory.app import curator_questions as questions
from server.memory.app.handlers import live_row_by_id
from server.memory.domain import curator as codes
from server.memory.domain.curator_prompts import (
    CORRECTION_SYSTEM,
    Draft,
    correction_user,
    parse_correction,
)
from server.memory.domain.prompt_fence import new_nonce
from server.memory.domain.proposal_review import pending_review
from server.memory.domain.provenance import CURATOR_ACTOR, pipeline_actor
from server.memory.domain.sensitivity import HIGH, detect_sensitivity, reads_high
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import curator as store
from server.observability import capture_consent, cost_accumulator, genai
from server.settings.budgets import llm_max_tokens
from server.tasks.domain.session_runs import PASS_AGENT, pass_run_id
from server.workers import pass_context
from server.workers.cost_event import emit_worker_cost_event_for

# What the step's calls are recorded under: the spend the cap share is read against.
OPERATION = gates.OPERATION
# Who opens and reads the step's corrections: the curator's own actor, reading the
# namespace's reports as its administrators do. No person stands behind it, so it is no
# report's filer.
CALLER = corrections.Caller(CURATOR_ACTOR, "", True)

# The stages a prepared correction records.
STAGE_EVIDENCE = "evidence"
STAGE_DRAFT = "draft"
# The name of the plan's one item.
ITEM = "revise-1"
# What a closed correction stores as its reason: the same sentence for each result.
_REASONS = {
    codes.CORRECTION_NO_EVIDENCE: "No shared document of the namespace covers the reported fact.",
    codes.CORRECTION_NOT_NEEDED: "No passage of the shared document contradicts the fact.",
    plan_rules.RESULT: "A shared document contradicts the reported fact.",
}
# The types a plan of this step revises no row of.
_NOT_CORRECTED = (plan_rules.DEFINITION_TYPE, plan_rules.PROCEDURE_TYPE)
# What `_decision` answers beside a code: take the fact up, cancel the idle correction
# first, or search for a passage before the open.
_GO = ""
_CANCEL_FIRST = "cancel_first"
_EVIDENCE_FIRST = "evidence_first"
# A code a pass row keeps: a short word, never a sentence.
_CODE = re.compile(rf"[a-z0-9_]{{1,{codes.CORRECTION_CODE_MAX_CHARS}}}")


@dataclass(slots=True)
class CorrectionWork:
    """What the correction step of one pass did, as the pass row stores it."""

    # The reported facts of the pass by the code each ended with.
    counts: dict[str, int] = field(default_factory=dict)

    def count(self, code: str, n: int = 1) -> None:
        if n > 0:
            self.counts[code] = self.counts.get(code, 0) + n

    def metadata(self) -> dict[str, Any]:
        """The key the step adds to its pass row's metadata: a count per code, and no
        key for a pass that took up no reported fact. Codes and numbers only."""
        return {"corrections": {"counts": dict(self.counts)}} if self.counts else {}


@dataclass(frozen=True, slots=True)
class _Pass:
    """The pass a fact is taken up in."""

    org: str
    namespace: str
    # Its monotonic start and its row's id.
    began: float
    run_id: str
    # The namespace's capture level.
    capture: str
    # Whether the namespace holds a shared document at all; without one no search is made.
    shared: bool


@dataclass(frozen=True, slots=True)
class _Fact:
    """A reported fact the step may take up, as read in step 1."""

    report: report_questions.ReportWords
    memory_id: str
    version: int
    content_sha256: str
    text: str

    @property
    def inputs(self) -> list[str]:
        """What a correction of the fact is opened on."""
        return [f"report:{self.report.report_id}", f"memory:{self.memory_id}"]


@dataclass(frozen=True, slots=True)
class _End:
    """How one fact ended: its code, whether a correction was opened for it, and
    whether the step ends with it."""

    code: str
    opened: bool = False
    stop: bool = False


def _code(raw: object) -> str:
    """`raw` as a code a pass row keeps; `plan_refused` for anything that is no short
    word, so no text of a refusal reaches the row."""
    word = str(raw or "")
    return word if _CODE.fullmatch(word) else codes.CORRECTION_PLAN_REFUSED


def _refusal(e: LoomServerError | HTTPException) -> str:
    """The code of a refused open, stage or close: the refusal's `reason`, else its
    error code in lower case; `store_busy` for one that says to retry."""
    if isinstance(e, HTTPException):
        detail: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
        raw = detail.get("reason") or str(detail.get("code") or "").lower()
    else:
        raw = e.extra.get("reason") or e.code.lower()
    if e.status_code >= 500 or e.status_code == 429:
        return codes.QUESTION_STORE_BUSY
    return _code(raw)


def _changed(newest: dict[str, Any], fact: _Fact) -> bool:
    """Whether the report or the fact has another revision than the one the correction
    `newest` recorded of it at its open."""
    read = {str(i["ref"]): int(i["revision"]) for i in json.loads(newest["inputs"])}
    now = zip(fact.inputs, (fact.report.version, fact.version), strict=True)
    return any(read.get(ref) != revision for ref, revision in now)


def _decision(newest: dict[str, Any] | None, fact: _Fact) -> str:
    """Step 3: what the newest correction the curator opened on the fact's inputs
    decides. `_GO` to take the fact up, `_CANCEL_FIRST` for an open correction idle past
    its limit, `_EVIDENCE_FIRST` for one closed for want of a passage, else the code the
    fact is passed over with."""
    if newest is None:
        return _GO
    state, plan_state = str(newest["state"]), str(newest["plan_state"])
    if state == "open":
        idle = correction_rules.interrupted(
            state, to_naive_utc(newest["updated_at"]), int(newest["max_idle_s"]), naive_utc_now()
        )
        return _CANCEL_FIRST if idle else codes.CORRECTION_IN_PROGRESS
    if plan_state in correction_rules.RESUMED_PLAN_STATES:
        return codes.CORRECTION_AWAITING_REVIEW
    if plan_state == plan_rules.STALE:
        return _GO
    if state == "closed" and newest["result"] == codes.CORRECTION_NO_EVIDENCE:
        return _EVIDENCE_FIRST
    if state == "cancelled" and newest["reason"] in codes.CORRECTION_TRANSIENT:
        return _GO
    # A decided result is tried again only once the report or the fact changed.
    return _GO if _changed(newest, fact) else codes.CORRECTION_UNCHANGED


async def _fact(
    at: _Pass,
    target: report_counts.ReportedTarget,
    report: report_questions.ReportWords,
    memory_id: str,
) -> _Fact | str:
    """Steps 1 and 2: the fact the report is about as the step may take it up, else the
    code it is passed over with. `memory_id` is the id of the served row at the
    target's identity, '' for none. A row of one user or one session is never read."""
    if not memory_id:
        return codes.CORRECTION_REPORT_CLOSED
    if (target.user_id, target.session_id) != ("-", "-"):
        return codes.CORRECTION_PRIVATE_SCOPE
    row = await live_row_by_id(at.org, at.namespace, memory_id)
    if row is None or pending_review(row):
        return codes.CORRECTION_REPORT_CLOSED
    if row.memory_type in _NOT_CORRECTED:
        return codes.CORRECTION_TYPE_NOT_SUPPORTED
    text = row.value if isinstance(row.value, str) else json.dumps(row.value, ensure_ascii=False)
    if len(text) > codes.CORRECTION_FACT_MAX_CHARS:
        return codes.CORRECTION_TOO_LONG
    if row.sensitivity == HIGH or reads_high(text) or reads_high(report.problem):
        return codes.CORRECTION_SENSITIVE
    return _Fact(report, memory_id, int(row.version or 0), served_content_sha256(row.value), text)


async def _material(at: _Pass, fact: _Fact) -> curator_drafts.Material | None:
    """Stage `evidence`'s read: the passages of one revision of one shared document
    that answer the report's words and the fact, less those that read as `high`; None
    when the namespace's shared documents hold none. A namespace with no shared document
    is not searched, so nothing of the report or the fact is sent to the embedder."""
    if not at.shared:
        return None
    cut = codes.REPORT_QUESTION_CHARS
    query = f"{fact.report.problem[:cut]}\n{fact.text[:cut]}"
    _, passages = await questions.evidence(at.org, at.namespace, query)
    return curator_drafts.material_of(passages)


async def _gate(at: _Pass, work: curator_opinions.ModelWork) -> _End | None:
    """Step 4: None when a correction may be opened, else how the step ends: a gate of
    the model work is shut, or less than a call's time is left of the pass. What stops
    the model work is left on `work`."""
    if not await curator_opinions.gate(at.org, at.namespace, work):
        return _End(codes.CORRECTION_WAITING, stop=True)
    if time.monotonic() - at.began >= codes.DRAFT_START_SECONDS:
        return _End(codes.QUESTION_TIME_BOUND, stop=True)
    return None


async def _limit(at: _Pass) -> float | None:
    """The spend limit of a correction opened now: `CORRECTION_MAX_USD`, or what the
    curator's share of the namespace's daily cost cap leaves when that is less. None
    when the share is spent or cannot be read: the step then opens nothing."""
    try:
        left = await gates.cap_left(at.org, at.namespace)
    except Exception as e:  # noqa: BLE001 — a spend that cannot be read prepares nothing
        pass_context.note_failure(e, "corrections")
        return None
    if left is None:
        return codes.CORRECTION_MAX_USD
    return round(min(codes.CORRECTION_MAX_USD, left), 6) or None


async def _opened(at: _Pass, fact: _Fact) -> str | _End:
    """Step 5: the id of the correction opened on the fact, or how the fact ends
    without one. A correction another run opened in the meantime is left to it."""
    limit = await _limit(at)
    if limit is None:
        return _End(codes.QUESTION_OVER_CAP, stop=True)
    body = KnowledgeCorrectionsOpenInput(
        org=at.org,
        namespace=at.namespace,
        agent=PASS_AGENT,
        inputs=fact.inputs,
        limits=CorrectionLimits(max_idle_s=codes.CORRECTION_IDLE_SECONDS, max_usd=limit),
        run_id=at.run_id,
    )
    try:
        out = await corrections.open_correction(body, CALLER)
    except LoomServerError as e:
        reason = e.extra.get("reason")
        if reason == codes.CORRECTION_ATTEMPTS_EXHAUSTED:
            return _End(codes.CORRECTION_ATTEMPTS_EXHAUSTED)
        if reason == "input_not_found":
            return _End(codes.CORRECTION_REPORT_CLOSED)
        pass_context.note_failure(e, "corrections")
        return _End(codes.QUESTION_STORE_BUSY)
    if out.resumed:
        return _End(codes.CORRECTION_IN_PROGRESS)
    return out.correction.correction_id


async def _stage(
    at: _Pass,
    correction_id: str,
    stage: str,
    *,
    failed: str = "",
    inspected: list[str] | None = None,
    cost: CorrectionStageCost | None = None,
) -> str:
    """Record one stage with the cost this process metered, and answer the state the
    correction is left in: `open`, or `closed` when the spend passed its limit.
    `failed` is the code of a stage that did not complete."""
    body = KnowledgeCorrectionsCheckpointInput(
        org=at.org,
        namespace=at.namespace,
        correction_id=correction_id,
        stage=stage,
        outcome="failed" if failed else "completed",
        reason=failed,
        inspected=inspected or [],
        cost=cost or CorrectionStageCost(),
    )
    out = await corrections.checkpoint_correction(
        body, CALLER, cost_source=correction_rules.COST_METERED
    )
    return str(out.correction.state)


async def _cancelled(at: _Pass, correction_id: str, code: str) -> str:
    """Cancel the step's own open correction with `code` as its reason; answers
    `code`."""
    await corrections.cancel_correction(at.org, at.namespace, correction_id, code, CALLER)
    return code


async def _ask(
    at: _Pass, fact: _Fact, material: curator_drafts.Material, work: curator_opinions.ModelWork
) -> tuple[str, str, CorrectionStageCost]:
    """One call: (the model's answer, the code of a call that failed or ran out of
    time, what the call cost as this process metered it). The call is the namespace's:
    made for `(org, namespace, loom-curator, -, -)` and recorded under `OPERATION`,
    whether it answers or fails. A hold on the org's model calls is raised."""
    genai.set_identity(
        org=at.org,
        namespace=at.namespace,
        agent=PASS_AGENT,
        user_id="-",
        session_id="-",
        operation=OPERATION,
        capture_level=at.capture,
    )
    texts = [str(p.content) for p in material.passages]
    words = fact.report.problem
    started = time.monotonic()
    spend = cost_accumulator.begin_op()
    work.llm_calls += 1
    text, failed = "", ""
    try:
        with (
            genai.llm_stage("curator_correction"),
            customer.for_org(at.org, namespace=at.namespace),
        ):
            out = await asyncio.wait_for(
                llm_client.get_llm_client().complete(
                    CORRECTION_SYSTEM,
                    correction_user(fact.text, words, texts, new_nonce(fact.text, words, *texts)),
                    max_tokens=llm_max_tokens("curator_correction"),
                    response_format={"type": "json_object"},
                ),
                timeout=codes.DRAFT_CALL_SECONDS,
            )
        text = strip_code_fence(getattr(out, "text", "") or "")
    except customer.HOLDS:
        raise
    except TimeoutError as e:
        pass_context.note_failure(e, "timeout")
        failed = codes.QUESTION_TIMEOUT
    except Exception as e:  # noqa: BLE001 — a failed call is the correction's code, not the pass's failure
        pass_context.note_failure(e, "model_error")
        failed = codes.QUESTION_MODEL_ERROR
    finally:
        work.spend_usd += spend.cost_usd
        cost = CorrectionStageCost(
            usd=min(round(spend.cost_usd, 6), correction_rules.MAX_STAGE_USD),
            input_tokens=spend.llm_input_tokens,
            output_tokens=spend.llm_output_tokens,
            model=spend.dominant_model()[: correction_rules.MAX_MODEL_CHARS],
        )
        emit_worker_cost_event_for(
            org=at.org,
            namespace=at.namespace,
            operation=OPERATION,
            started=started,
            agent=PASS_AGENT,
        )
    return text, failed, cost


async def _planned(
    at: _Pass, fact: _Fact, correction_id: str, value: str, cited: list[Citation]
) -> str:
    """Step 9: close the correction `awaiting_review` with its plan of one item, and
    answer `prepared`; a plan the close refuses cancels the correction with the
    refusal's reason. The close runs the plan's checks, the dry run of the write among
    them, whose embedding is a call made for the org and recorded as the namespace's
    spend."""
    report_id = fact.report.report_id
    item = CorrectionPlanItem(
        item=ITEM,
        action="revise",
        target=CorrectionPlanTarget(
            memory_id=fact.memory_id, version=fact.version, content_sha256=fact.content_sha256
        ),
        value=value,
        citations=cited,
        supports=[f"report:{report_id}"],
        resolves=[report_id],
    )
    started = time.monotonic()
    cost_accumulator.begin_op()
    try:
        plan = correction_plan.asked(at.org, at.namespace, [item])
        with customer.for_org(at.org, namespace=at.namespace):
            await corrections.close_correction(
                at.org,
                at.namespace,
                correction_id,
                plan_rules.RESULT,
                _REASONS[plan_rules.RESULT],
                CALLER,
                plan,
            )
    except customer.HOLDS:
        raise
    except (LoomServerError, HTTPException) as e:
        return await _cancelled(at, correction_id, _refusal(e))
    finally:
        emit_worker_cost_event_for(
            org=at.org,
            namespace=at.namespace,
            operation=OPERATION,
            started=started,
            agent=PASS_AGENT,
        )
    return codes.CORRECTION_PREPARED


async def _drafted(
    at: _Pass,
    fact: _Fact,
    correction_id: str,
    material: curator_drafts.Material,
    work: curator_opinions.ModelWork,
) -> str:
    """Steps 7 to 9 for an open correction with its material: the code the fact ends
    with. The stage's checkpoint stores the call's metered cost whatever the answer
    was, and a spend past the correction's limit closes it there."""
    if time.monotonic() - at.began >= codes.DRAFT_START_SECONDS:
        return await _cancelled(at, correction_id, codes.QUESTION_TIME_BOUND)
    text, failed, cost = await _ask(at, fact, material, work)
    answer: Draft | str = failed or parse_correction(text, len(material.passages))
    if isinstance(answer, Draft) and detect_sensitivity(answer.value) == HIGH:
        answer = codes.CORRECTION_SENSITIVE_VALUE
    same = isinstance(answer, Draft) and served_content_sha256(answer.value) == fact.content_sha256
    unneeded = same or answer == codes.QUESTION_ANSWER_NONE
    refused = answer if isinstance(answer, str) and not unneeded else ""
    if await _stage(at, correction_id, STAGE_DRAFT, failed=refused, cost=cost) != "open":
        return codes.CORRECTION_BUDGET_EXHAUSTED
    if unneeded:
        result = codes.CORRECTION_NOT_NEEDED
        await corrections.close_correction(
            at.org, at.namespace, correction_id, result, _REASONS[result], CALLER
        )
        return result
    if isinstance(answer, str):
        return await _cancelled(at, correction_id, answer)
    # Step 8: a plan with a missed quote is never submitted.
    found = await curator_drafts.found_quotes(at.org, at.namespace, material, answer)
    if found is None:
        return await _cancelled(at, correction_id, codes.QUESTION_QUOTE_NOT_FOUND)
    return await _planned(at, fact, correction_id, answer.value, found[0])


async def _prepared(
    at: _Pass,
    fact: _Fact,
    correction_id: str,
    material: curator_drafts.Material | None,
    work: curator_opinions.ModelWork,
) -> str:
    """Steps 6 to 9 for an open correction: the code the fact ends with. `material` is
    what a search made before the open found, None when none was made."""
    material = material or await _material(at, fact)
    if material is None:
        result = codes.CORRECTION_NO_EVIDENCE
        await corrections.close_correction(
            at.org, at.namespace, correction_id, result, _REASONS[result], CALLER
        )
        return result
    read = [f"document:{material.key}@{material.revision}"]
    await _stage(at, correction_id, STAGE_EVIDENCE, inspected=read)
    return await _drafted(at, fact, correction_id, material, work)


async def _abandoned(at: _Pass, correction_id: str, code: str) -> None:
    """Cancel a correction whose stage failed, so the next pass tries the fact again.
    A cancel that fails too leaves the correction open: a later pass cancels it as
    interrupted once it is idle past its limit."""
    try:
        await _cancelled(at, correction_id, code)
    except Exception as e:  # noqa: BLE001 — a failed cancel must not fail the pass
        pass_context.note_failure(e, "corrections")


async def _taken(at: _Pass, fact: _Fact, decided: str, work: curator_opinions.ModelWork) -> _End:
    """Steps 4 to 9 for a fact the step takes up. `decided` is `_GO` or
    `_EVIDENCE_FIRST`: after a correction closed for want of a passage, the search is
    made before the open, and none is opened while it still finds nothing."""
    stopped = await _gate(at, work)
    if stopped is not None:
        return stopped
    material = None
    if decided == _EVIDENCE_FIRST:
        material = await _material(at, fact)
        if material is None:
            return _End(codes.CORRECTION_NO_EVIDENCE)
    opened = await _opened(at, fact)
    if isinstance(opened, _End):
        return opened
    try:
        return _End(await _prepared(at, fact, opened, material, work), opened=True)
    except customer.HOLDS:
        # Switched off, or no longer read, since the gate read the switch.
        work.code = codes.MODEL_OFF
        await _abandoned(at, opened, codes.QUESTION_MODEL_ERROR)
        return _End(codes.QUESTION_MODEL_ERROR, opened=True, stop=True)
    except Exception as e:  # noqa: BLE001 — one fact's failed stage must not fail the pass
        pass_context.note_failure(e, "corrections")
        await _abandoned(at, opened, codes.QUESTION_STORE_BUSY)
        return _End(codes.QUESTION_STORE_BUSY, opened=True)


async def _one(
    at: _Pass,
    target: report_counts.ReportedTarget,
    report: report_questions.ReportWords,
    memory_id: str,
    work: curator_opinions.ModelWork,
) -> _End:
    """One reported fact, steps 1 to 9: how it ended. A read or a write that fails
    before a correction is open ends the fact as `store_busy` for this pass only."""
    try:
        fact = await _fact(at, target, report, memory_id)
        if isinstance(fact, str):
            return _End(fact)
        newest = await corrections.newest_attempt(at.org, at.namespace, CURATOR_ACTOR, fact.inputs)
        decided = _decision(newest, fact)
        if decided == _CANCEL_FIRST and newest is not None:
            await _cancelled(at, str(newest["correction_id"]), codes.CORRECTION_INTERRUPTED)
            decided = _GO
        if decided not in (_GO, _EVIDENCE_FIRST):
            return _End(decided)
        return await _taken(at, fact, decided, work)
    except customer.HOLDS:
        work.code = codes.MODEL_OFF
        return _End(codes.CORRECTION_WAITING, stop=True)
    except Exception as e:  # noqa: BLE001 — one fact's failed read must not fail the pass
        pass_context.note_failure(e, "corrections")
        return _End(codes.QUESTION_STORE_BUSY)


async def _reported(
    org: str, namespace: str, done: CorrectionWork
) -> list[tuple[report_counts.ReportedTarget, report_questions.ReportWords, str]]:
    """The reported facts the step walks, the oldest report first: each memory target
    of the namespace's `CORRECTION_SCAN` most reported targets with the words of its
    newest open report and the id of the served row at its identity, '' for none. A
    report closed since the listing is counted `report_closed`. A read that fails is
    counted `unreadable` and gives no fact."""
    try:
        listed = await report_counts.reported_targets(org, namespace, codes.CORRECTION_SCAN)
        targets = [t for t in listed.targets if t.kind == "memory"]
        if not targets:
            return []
        words = await report_questions.report_words(
            org, namespace, [t.newest_report_id for t in targets]
        )
        at = [(t.agent, t.user_id, t.session_id, t.key) for t in targets]
        rows = await store.rows_by_identity(org, namespace, at, statuses=SERVED_STATUSES)
    except Exception as e:  # noqa: BLE001 — an unread report table prepares nothing and must not fail the pass
        pass_context.note_failure(e, "corrections")
        done.count(codes.CORRECTION_UNREADABLE)
        return []
    ids = {
        (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"])): str(
            r["id"]
        )
        for r in rows
    }
    done.count(
        codes.CORRECTION_REPORT_CLOSED, sum(t.newest_report_id not in words for t in targets)
    )
    facts = [
        (t, words[t.newest_report_id], ids.get(identity, ""))
        for t, identity in zip(targets, at, strict=True)
        if t.newest_report_id in words
    ]
    return sorted(facts, key=lambda f: (f[1].created_at, f[1].report_id))


async def _ready(org: str, namespace: str, work: curator_opinions.ModelWork) -> bool:
    """Whether the step may run at all: the model work was not stopped by a gate, the
    namespace is one a model may be sent content of, the deployment has a provider and
    every replica stores corrections. One that cannot be read is not met."""
    if work.code not in (codes.MODEL_OK, codes.MODEL_NOT_CALLED) or work.mode_changed:
        return False
    if is_reserved_name(namespace) or not await gates.provider():
        return False
    return await corrections.every_replica_stores_corrections()


async def run_step(
    org: str,
    namespace: str,
    began: float,
    started_s: int,
    work: curator_opinions.ModelWork,
) -> CorrectionWork:
    """The correction step of the pass that began at `began` (monotonic) and
    `started_s` (epoch seconds): take up the namespace's reported facts, the oldest
    report first, open at most `CORRECTIONS_A_PASS` corrections, and answer the count
    of facts by the code each ended with; the calls made are left on `work`. A fact the
    step did not reach is counted `waiting`. Nothing is read past the gates on a fleet
    with a replica that stores no correction."""
    done = CorrectionWork()
    if not await _ready(org, namespace, work):
        return done
    with pipeline_actor(CURATOR_ACTOR):
        facts = await _reported(org, namespace, done)
        if not facts:
            return done
        capture = await capture_consent.resolve_or_off(org, namespace)
        # Read once a pass; a read that fails raises, and the pass prepares nothing.
        shared = bool(await gates.shared_documents(org, namespace))
        at = _Pass(org, namespace, began, pass_run_id(started_s), capture, shared)
        opened = 0
        for n, (target, report, memory_id) in enumerate(facts):
            pass_context.check_stop()
            if opened >= codes.CORRECTIONS_A_PASS:
                done.count(codes.CORRECTION_WAITING, len(facts) - n)
                break
            end = await _one(at, target, report, memory_id, work)
            done.count(end.code)
            opened += end.opened
            if end.stop:
                done.count(codes.CORRECTION_WAITING, len(facts) - n - 1)
                break
    if work.code == codes.MODEL_NOT_CALLED and work.llm_calls:
        work.code = codes.MODEL_OK
    return done
