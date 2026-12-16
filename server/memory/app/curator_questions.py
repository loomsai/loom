"""The question walk of an `assist` pass: which of the questions people keep asking,
and of the namespace's open missing-knowledge reports, a shared document could answer.

After the model step, the pass takes up to `REPORT_QUESTIONS_A_PASS` open
missing-knowledge reports, oldest filed first, then the most asked gaps of the
namespace's latest gap build for the places left of `QUESTIONS_A_PASS`, and decides
each by code alone. A gap's steps run in one order, and the first that ends a question
gives it its code:

1. the gap may still be drafted from, by the check `knowledge.gaps.draft` makes
   (`gap_drafts.eligibility`);
2. no definition draft claims it;
3. no drafted answer claims it, under this wording or another of the gap, and no fact
   is stored under its draft key;
4. the namespace's shared documents hold a passage that answers it, by the rule that
   keeps a search from being recorded as a gap, and one that does not read as `high`.

A question no step ended is `draftable`. With knowledge gaps off or a namespace that
keeps no query text, no step runs for a gap and every gap is counted under that reason.
A prerequisite that cannot be read is not met.

A report is a question its writer filed on purpose, so neither of those two reasons
stops it and no asker is counted. Its steps: the whole text must not read as `high`
(`sensitive_report`, and nothing of it is sent anywhere); no drafted answer claims the
report and no fact is stored under its draft key; then step 4, searched with the text
cut to `REPORT_QUESTION_CHARS`. A report read that fails is noted and gives no report
question: the pass keeps its gaps.

In a namespace with an active mirrored source, step 1 counts a person only through a
miss recorded under the rule that a search of a mirror records none
(`gap_drafts.eligibility` with `marked_only`): a question that reaches the asker floor
only with its other misses is `older_misses`, and a later pass decides it once enough
marked askers exist. The registration is read once, before the first question; one
that cannot be read counts as mirrored, since a marked miss is safe to count in any
namespace. The passages of step 4 are the namespace's own documents written for no one
user, never a mirrored copy.

The walk writes no fact and asks no chat model. Its search embeds the question, as the
gap build did: a call made for the org and recorded as the namespace's spend, one cost
event a search. The walk therefore reads the org's model switch and the curator's share
of the namespace's daily cost cap once, before its first question, and decides none
while the calls are off or the share is spent.

The pass row holds a count per code and, of each question, a keyed hash and its code:
no question, no key, no report id and no passage (docs/architecture/curator.md).
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import server.memory.store as memory_repo
from server.core.ch import set_query_tag
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import gap_drafts, knowledge_search, report_questions
from server.knowledge.app.gap_drafts import BuiltGap
from server.knowledge.domain.gaps import gap_id as gap_id_of
from server.llm import customer
from server.memory.app import curator_gates as gates
from server.memory.app import definition_drafts
from server.memory.domain import curator as codes
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.domain.sensitivity import reads_high, without_high
from server.memory.store import curator as store
from server.observability import cost_accumulator
from server.settings import settings
from server.tasks.domain.session_runs import PASS_AGENT
from server.workers import pass_context
from server.workers.cost_event import emit_worker_cost_event_for

# The source kind of the candidate `knowledge.gaps.draft` claims a gap with.
_DEFINITION_KIND = "knowledge_gap"


@dataclass(frozen=True, slots=True)
class Question:
    """One question of a pass: a gap people keep asking, or an open missing-knowledge
    report."""

    # What the draft's candidate names as its source: the gap's id, or `report:` and
    # the report's id (`codes.report_source`).
    source_id: str
    # What the search and the model are asked: the gap's head, or the report's text cut
    # to `REPORT_QUESTION_CHARS`.
    text: str
    # The key a drafted answer is stored under.
    key: str
    # What the pass row holds of the question.
    hash: str
    # The report the question is; '' for a gap.
    report_id: str = ""
    # The gap the question is; None for a report.
    gap: BuiltGap | None = None


@dataclass(slots=True)
class Walk:
    """What the walk of one pass decided, as the pass row stores it."""

    # Each question as (the keyed hash the row holds of it, its code): the reports,
    # oldest filed first, then the gaps, most asked first.
    decided: list[tuple[str, str]] = field(default_factory=list)
    # How a walk that did not reach its last question ended: `time_bound` or
    # `mode_changed`; '' for one that decided every question.
    ended: str = ""
    # When the gap build the questions come from was written, in epoch seconds.
    built_s: int = 0
    # Each `draftable` question, in the order of `decided`, with the passages it was
    # decided on: what the draft step works from. The row stores neither.
    draftable: list[tuple[Question, list[Any]]] = field(default_factory=list)
    # By question hash, the keyed hash of the material the draft step decided the
    # question on (`curator_drafts.material_hash`).
    shown: dict[str, str] = field(default_factory=dict)
    # Whether the pass counts a person only through a miss recorded under the mirror
    # rule: the namespace has an active mirrored source. The row does not store it.
    marked_only: bool = False

    def record(self, question: str, code: str, material: str = "") -> None:
        """Give the question with the hash `question` the code the draft step found,
        in place of `draftable`, with the hash of the material it was decided on when
        the code is one that is remembered."""
        self.decided = [(q, code if q == question else c) for q, c in self.decided]
        if material:
            self.shown[question] = material

    def metadata(self) -> dict[str, Any]:
        """The key the walk adds to its pass row's metadata: a count per code that
        holds a question, `draftable` always, each question's code by its hash, and
        the material hash of each question the draft step decided."""
        counts = {codes.QUESTION_DRAFTABLE: 0}
        for _, code in self.decided:
            counts[code] = counts.get(code, 0) + 1
        questions: dict[str, Any] = {"counts": counts, "by_hash": dict(self.decided)}
        if self.shown:
            questions["shown"] = dict(self.shown)
        return {"questions": questions}


def keyed(label: bytes, value: str) -> str:
    """A hash of `value` keyed with the root secret under `label`: a reader without
    the key cannot test a guessed question against it, as against an unkeyed one."""
    key = hmac.new(settings.jwt_secret.encode(), label, hashlib.sha256).digest()
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()


def draft_key(gap_id: str) -> str:
    """The gap's draft key. A gap's id is derived from its question, and a key must
    not reveal the question: the key holds 12 hex digits of a hash of the id, keyed
    under its own label."""
    return codes.DRAFT_KEY_PREFIX + keyed(b"curator-draft-key", gap_id)[:12]


def question_hash(gap_id: str) -> str:
    """What a pass row holds of a question: 12 hex digits of a hash of its gap's id,
    keyed under a label of its own, so the row names neither the question nor its
    draft key."""
    return keyed(b"curator-question", gap_id)[:12]


def report_draft_key(report_id: str) -> str:
    """The report's draft key: 12 hex digits of a hash of its id, keyed under a label
    no gap's key uses, so a report and a gap never share a key."""
    return codes.REPORT_DRAFT_KEY_PREFIX + keyed(b"curator-report-draft-key", report_id)[:12]


def report_question_hash(report_id: str) -> str:
    """What a pass row holds of a report: 12 hex digits of a hash of its id, keyed under
    a label of its own, so the row names neither the report nor its draft key."""
    return keyed(b"curator-report-question", report_id)[:12]


def of_gap(gap: BuiltGap) -> Question:
    """The question a gap is."""
    return Question(gap.gap_id, gap.head, draft_key(gap.gap_id), question_hash(gap.gap_id), gap=gap)


def of_report(report: report_questions.ReportQuestion) -> Question:
    """The question a report is: its text cut to `REPORT_QUESTION_CHARS`."""
    return Question(
        codes.report_source(report.report_id),
        report.problem[: codes.REPORT_QUESTION_CHARS],
        report_draft_key(report.report_id),
        report_question_hash(report.report_id),
        report_id=report.report_id,
    )


async def _holds(read: Awaitable[object]) -> bool:
    """Whether a prerequisite's read answers that it is met; one that raises is not."""
    try:
        return bool(await read)
    except Exception as e:  # noqa: BLE001 — a prerequisite that cannot be read is not met
        pass_context.note_failure(e, "prerequisite")
        return False


async def _stopped(org: str, namespace: str) -> str:
    """The reason no repeated question of the namespace is decided, the first that
    holds; '' when the walk may decide them. A report is stopped by neither."""
    if not await _holds(gates.gaps_on(org, namespace)):
        return codes.QUESTION_GAPS_OFF
    if not await _holds(gates.capture_on(org, namespace)):
        return codes.QUESTION_CAPTURE_OFF
    return ""


async def _mirrored(org: str, namespace: str) -> bool:
    """Whether the pass counts marked askers alone: the namespace has an active
    mirrored source. A registration that cannot be read counts as one."""
    try:
        return bool(await gates.mirrored_source(org, namespace))
    except Exception as e:  # noqa: BLE001 — an unread registration counts as mirrored
        pass_context.note_failure(e, "mirrored_source")
        return True


# The question code of each reason `gap_drafts.eligibility` gives; any other reason is
# `gap_ineligible`.
_ELIGIBILITY = {
    gap_drafts.ERASURE: codes.QUESTION_ERASURE,
    gap_drafts.OLDER_MISSES: codes.QUESTION_OLDER_MISSES,
}


async def eligibility(
    org: str, namespace: str, gap: BuiltGap, built_s: int, *, marked_only: bool = False
) -> str:
    """Step 1: '' for a gap a draft may rest on, else its code. With `marked_only`, the
    pass's `Walk.marked_only`, a person counts only through a miss recorded under the
    mirror rule. A consent that cannot be read ends the question as ineligible, as an
    unreadable erasure ledger ends it as erased."""
    minimum = int(settings.knowledge_gaps_min_askers)
    try:
        code, _ = await gap_drafts.eligibility(
            org, namespace, gap.gap_id, built_s, minimum, marked_only=marked_only
        )
    except Exception as e:  # noqa: BLE001 — a rule that cannot be read is not met
        pass_context.note_failure(e, "eligibility")
        return codes.QUESTION_GAP_INELIGIBLE
    if not code:
        return ""
    return _ELIGIBILITY.get(code, codes.QUESTION_GAP_INELIGIBLE)


async def _drafted(org: str, namespace: str, source_id: str, key: str) -> bool:
    """Whether a drafted answer claims the gap or the report `source_id` names, or a
    fact is stored under its draft key. A drafted answer claims its question in any
    status, since a decided candidate is the record of the decision, and so does a fact
    under the draft key, deleted or not: an accepted draft whose candidate was erased is
    not drafted again."""
    if await definition_drafts.already_claimed(org, namespace, CURATOR_DRAFT_KIND, source_id):
        return True
    # The identity a promotion writes the fact under (`curator_draft_review.fact`).
    stored = await memory_repo.get_by_key(
        memory_repo.Identity(org=org, namespace=namespace, agent=PASS_AGENT),
        key,
        scope=WHOLE_NAMESPACE,
        fresh=True,
        strong=True,
        include_tombstoned=True,
    )
    return stored is not None


async def _claimed(org: str, namespace: str, gap: BuiltGap) -> str:
    """Steps 2 and 3: the code of the claim that keeps the question from a draft, ''
    for none: a definition draft of the gap, a drafted answer to it or a fact under its
    draft key (`_drafted`), or a drafted answer to another wording of the gap."""
    if await definition_drafts.already_claimed(org, namespace, _DEFINITION_KIND, gap.gap_id):
        return codes.QUESTION_DEFINITION_DRAFT_EXISTS
    if await _drafted(org, namespace, gap.gap_id, draft_key(gap.gap_id)):
        return codes.QUESTION_ALREADY_DRAFTED
    for sample in gap.samples:
        other = gap_id_of(org, namespace, sample)
        if await definition_drafts.already_claimed(org, namespace, CURATOR_DRAFT_KIND, other):
            return codes.QUESTION_DRAFTED_OTHER_WORDING
    return ""


async def evidence(org: str, namespace: str, text: str) -> tuple[str, list[Any]]:
    """Step 4: the code of a question the namespace's shared documents do not answer,
    or '' and the passages that answer it and do not read as `high`. The search is a
    call made for the org: its model-call switch applies to the embedding, and the
    spend lands in the namespace's cost events under the curator's operation."""
    started = time.monotonic()
    cost_accumulator.begin_op()
    try:
        with customer.for_org(org, namespace=namespace):
            passages = await knowledge_search.shared_passages(
                org, namespace, text, codes.PASSAGES_A_QUESTION
            )
    finally:
        emit_worker_cost_event_for(
            org=org,
            namespace=namespace,
            operation=gates.OPERATION,
            started=started,
            agent=PASS_AGENT,
        )
    if not passages:
        return codes.QUESTION_NO_EVIDENCE, []
    screened = without_high(passages, lambda hit: f"{hit.context}\n{hit.content}")
    if not screened:
        return codes.QUESTION_SENSITIVE_PASSAGE, []
    return "", screened


async def _question(
    org: str, namespace: str, question: Question, walked: Walk, shared: bool
) -> tuple[str, list[Any]]:
    """One question's code: that of the first step that ends it, else `draftable`
    with the passages that answer it. `shared` is whether the namespace holds a shared
    document at all; without one no search is made. A report is claimed only by a
    drafted answer to it or a fact under its key: no asker is counted for it."""
    if question.gap is None:
        code = (
            codes.QUESTION_ALREADY_DRAFTED
            if await _drafted(org, namespace, question.source_id, question.key)
            else ""
        )
    else:
        code = await eligibility(
            org, namespace, question.gap, walked.built_s, marked_only=walked.marked_only
        ) or await _claimed(org, namespace, question.gap)
    if code:
        return code, []
    if not shared:
        return codes.QUESTION_NO_EVIDENCE, []
    code, passages = await evidence(org, namespace, question.text)
    return code or codes.QUESTION_DRAFTABLE, passages


async def _reports(org: str, namespace: str, day: date) -> list[report_questions.ReportQuestion]:
    """The pass's report questions; none when the read fails, so the pass keeps its
    gaps."""
    try:
        return await report_questions.open_missing_questions(
            org, namespace, day, codes.REPORT_QUESTIONS_A_PASS
        )
    except Exception as e:  # noqa: BLE001 — a failed report read must not lose the gap questions
        pass_context.note_failure(e, "reports")
        return []


async def walk(org: str, namespace: str, began: float, day: date | None = None) -> Walk | None:
    """The walk of the pass that began at `began` (monotonic): the namespace's open
    missing-knowledge reports of `day`'s window, oldest filed first, then its most
    asked gaps, each decided in turn. `day` is the UTC date of the call unless given.
    None when no question can be decided: the org's model calls are off or the
    curator's share of the cap is spent, so none could be searched for. A walk that
    reaches the pass's time bound, or finds the namespace's mode no longer `assist`,
    keeps the questions it decided and says how it ended."""
    set_query_tag(gates.OPERATION)
    reports = await _reports(org, namespace, day or datetime.now(UTC).date())
    built_s, built = await gap_drafts.most_asked(
        org, namespace, codes.QUESTIONS_A_PASS - len(reports)
    )
    walked = Walk(built_s=built_s)
    stopped = await _stopped(org, namespace) if built else ""
    # A stopped gap is decided without a read, after the reports.
    left = [(question_hash(gap.gap_id), stopped) for gap in built] if stopped else []
    gaps = [] if stopped else built
    if not reports and not gaps:
        walked.decided = left
        return walked
    if not await _holds(gates.model_on(org, namespace)):
        return None
    if not await _holds(gates.under_cap(org, namespace)):
        return None
    shared = await _holds(gates.shared_documents(org, namespace))
    walked.marked_only = bool(gaps) and await _mirrored(org, namespace)
    # Each report with whether its whole text reads as `high`, read before the cut.
    todo = [(of_report(report), reads_high(report.problem)) for report in reports]
    todo += [(of_gap(gap), False) for gap in gaps]
    for question, sensitive in todo:
        pass_context.check_stop()
        if time.monotonic() - began >= codes.PASS_SECONDS:
            walked.ended = codes.OUTCOME_TIME_BOUND
            break
        if await store.pass_mode(org, namespace) != codes.MODE_ASSIST:
            walked.ended = codes.OUTCOME_MODE_CHANGED
            break
        code, passages = (
            (codes.QUESTION_SENSITIVE_REPORT, [])
            if sensitive
            else await _question(org, namespace, question, walked, shared)
        )
        walked.decided.append((question.hash, code))
        if code == codes.QUESTION_DRAFTABLE:
            walked.draftable.append((question, passages))
    walked.decided += left
    return walked
