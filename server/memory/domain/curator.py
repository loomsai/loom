"""The codes of `curator.status` and the words the server sends for each: the sections a
caller may ask for, the code of each finding with its `title`, the code a section
answers when it cannot be computed, the thresholds of the pin findings and the startup
budgets the primer is measured against. A surface prints the title it is sent, so every
surface says the same words. The modes, the bounds and outcomes of the scheduled pass,
the codes and bounds of its model step, of its question walk and of its draft step, the
states and bounds of a request for opinions on chosen proposals, and the state that says
whether the curator runs in a namespace follow, then what the curator needs before it
runs."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, get_args

from server.memory.domain.context_layout import _DEFAULT_SECTION_TOKENS

Section = Literal["proposals", "flagged", "stale", "primer", "pin", "unpin"]
SECTIONS: tuple[Section, ...] = get_args(Section)
# What `curator.status` computes: the sections a pass counts, the model's opinions on the
# pending proposals, which a pass stores and never counts, the namespace's daily cost
# cap with the curator's share of it, and the items under stewardship by state with the
# inbox of the weekly reminder, which no pass counts, and the drafted answers that wait
# for review, each beside the question it answers and the passage it quotes.
OPINIONS = "opinions"
BUDGET = "budget"
STEWARDSHIP = "stewardship"
DRAFTS = "drafts"
StatusSection = Literal[
    "proposals",
    "flagged",
    "stale",
    "primer",
    "pin",
    "unpin",
    "opinions",
    "budget",
    "stewardship",
    "drafts",
]
STATUS_SECTIONS: tuple[StatusSection, ...] = get_args(StatusSection)

# flagged: an accepted fact with an open report that it is incorrect or outdated, one
# reported harmful, or one relied on by runs graded fail
PROBLEM_REPORTED = "problem_reported"
HARM_REPORTED = "harm_reported"
GRADED_FAILS = "graded_fails"
# stale: a fact whose linked code changed, whose source document changed, or whose
# source document has no live head
STALE_LINK = "stale_link"
SOURCE_CHANGED = "source_changed"
SOURCE_GONE = "source_gone"
# pin: a fact that is not pinned and is served day after day, or to several readers
SERVED_OFTEN = "served_often"
# unpin: a pinned fact with no `used` label, or one of the least used while the pinned
# facts are over their startup budget
UNUSED_PIN = "unused_pin"
OVER_BUDGET_PIN = "over_budget_pin"

# The rules of the pin findings, the same for every namespace.
# A pin candidate was served on this many of the last PIN_WINDOW_DAYS days.
PIN_MIN_DAYS = 3  # not a setting: the finding's title and the op's reference state it
PIN_WINDOW_DAYS = 7  # not a setting: the finding's title and the op's reference state it
# A pin candidate was served to this many readers in the last PIN_WINDOW_DAYS days.
PIN_MIN_READERS = 3  # not a setting: the finding's title and the op's reference state it
# A pinned fact with no `used` event in this many days is an unpin candidate.
UNPIN_UNUSED_DAYS = 30  # not a setting: the finding's title and the op's reference state it

# What every session starts with: the tokens the startup context gives the namespace's
# guide and its memories section, which the pinned facts lead.
GUIDE_BUDGET_TOKENS = _DEFAULT_SECTION_TOKENS["startup"]["namespace_guide"]
PINNED_BUDGET_TOKENS = _DEFAULT_SECTION_TOKENS["startup"]["memories"]

FINDING_TITLES: dict[str, str] = {
    PROBLEM_REPORTED: "Reported incorrect or outdated",
    HARM_REPORTED: "Reported harmful",
    GRADED_FAILS: "Relied on by runs graded fail",
    STALE_LINK: "Linked code changed",
    SOURCE_CHANGED: "Source document changed",
    SOURCE_GONE: "Source document gone",
    SERVED_OFTEN: (
        f"Served on {PIN_MIN_DAYS} or more of the last {PIN_WINDOW_DAYS} days, or to "
        f"{PIN_MIN_READERS} or more readers in them; "
        "a pin stamps the fact with the person who pins it"
    ),
    UNUSED_PIN: f"Pinned, with no use labelled in {UNPIN_UNUSED_DAYS} days",
    OVER_BUDGET_PIN: "Among the least used pins while the pinned facts are over budget",
}

# A section whose read reached its scan cap: its list would be cut, so it lists nothing.
TOO_LARGE = "too_large"
# The budget of a namespace whose cap or spend could not be read, and the open reports
# of one whose report reads failed: no figure is shown, since a spend of 0 would read
# as nothing spent and a count of 0 as no open report.
UNREADABLE = "unreadable"
# The unpin section of a namespace where no fact has a `used` event: nobody labels usage
# there, so a pin without one is not known to be unused.
NO_USAGE_LABELS = "no_usage_labels"
# The pin section when the readers of the read record could not be counted: it lists the
# facts served on enough days and says that the ones read by many readers are missing.
BREADTH_UNREAD = "breadth_unread"
BREADTH_UNREAD_TITLE = (
    "Facts read by many readers are not listed: the read record could not be counted"
)

# The `stale` section when the facts that cite a document could not be judged: the read
# failed. The section then lists its other kinds and none of these, as it does at the
# scan cap, where the code is `too_large`.
CITING_UNAVAILABLE = "unavailable"

# The one write that fixes a flagged or stale fact, and what keeps it from overwriting a
# change made since the report.
APPLY_OP = "memory.update_by_id"
APPLY_GUARD = (
    "if_match_sha256: the write is refused with PRECONDITION_FAILED when the fact "
    "changed after this report."
)
# The writes of the pin findings. A pin writes a whole new version of the fact, as
# `memory.set` does, so the person sends the fact's value and fields back with it.
PIN_OP = "memory.pin"
UNPIN_OP = "memory.unpin"
UNPIN_GUARD = (
    "None: the unpin changes no content, and answers `not_pinned` for a fact that is no "
    "longer pinned."
)


def link_ref(path: str, qualified_name: str) -> str:
    """Where a stale link points: the file, then the definition when the link names one."""
    return f"{path}::{qualified_name}" if qualified_name else path


def document_ref(key: str) -> str:
    """Where a fact with a changed or missing source document points: the document."""
    return f"document:{key}"


def cited_document_ref(namespace: str, key: str) -> str:
    """Where a fact points whose source document is in another namespace than the one
    read: the document in the form a citation names it."""
    return f"knowledge:{namespace}/{key}"


def citation_state(doc_sha256: str, head_sha256: str | None) -> str:
    """What a stored citation reads as against the cited document's live head: '' when
    the document holds the title and text that were cited, `SOURCE_GONE` when it has no
    live head (`head_sha256` is None) and `SOURCE_CHANGED` when the head holds another
    hash. `doc_sha256` is the document row's hash the citation stored, over the title
    and the text: a citation without one is not judged, and a head stored without a
    hash differs from every citation. The revision number is no part of the rule: a
    rechunk and a reindex move it and leave the title and the text."""
    if not doc_sha256 or doc_sha256 == head_sha256:
        return ""
    return SOURCE_GONE if head_sha256 is None else SOURCE_CHANGED


def over_budget(used_pins: Sequence[tuple[str, int, int]]) -> list[str]:
    """The ids of the pins to lift, least used first, until the pins left fit the pinned
    facts' startup budget. `used_pins` holds each pin with a `used` event as
    (id, tokens, uses): a pin without one is listed as unused, so it counts as lifted.
    Pins of equal use keep the order given."""
    left = sum(tokens for _, tokens, _ in used_pins)
    lifted: list[str] = []
    for memory_id, tokens, _ in sorted(used_pins, key=lambda pin: pin[2]):
        if left <= PINNED_BUDGET_TOKENS:
            break
        lifted.append(memory_id)
        left -= tokens
    return lifted


# A namespace's curator mode (`loom.namespaces.curator_mode`): whether a scheduled pass
# reads the namespace. `findings` reports what `curator.status` reports and calls no model.
# `assist` does the same, then asks the deployment's model whether each pending proposal
# fits the namespace's guide, to draft an answer to a repeated question or to an open
# missing-knowledge report from a shared document that answers it, and to prepare a
# correction plan for a reported fact that a shared document contradicts.
# The modes this build accepts on a write; a read serves the stored word as it is, so a
# mode a newer build stored is neither refused nor rewritten.
Mode = Literal["off", "findings", "assist"]
MODE_OFF = "off"

# What a namespace's admin is told wherever the mode is set: the field's description, the
# command's help and the namespace page. A later mode's list of what is sent follows the
# sentence and never changes it.
MODEL_SCOPE = (
    "In this mode the curator sends content of this namespace to the deployment's model provider"
)
# The most characters of a missing-knowledge report's text a pass reads as a question.
# not a setting: the prompt's share of the report; the scope sentence states it
REPORT_QUESTION_CHARS = 600
# What `assist` sends: what the model's opinions read, then what a drafted answer reads.
ASSIST_SENDS = (
    "the namespace's guide, the text of each pending proposal of its shared scope "
    "that is not marked `high`, cut to 2,000 characters, the questions people keep "
    "asking that no search answered, the text of open missing-knowledge reports, cut "
    f"to {REPORT_QUESTION_CHARS} characters, the passages of its shared documents "
    "that answer them, and each reported fact of its shared scope that is not marked "
    "`high`, with the words of the report about it and the passages of its shared "
    "documents on the subject"
)

# The number of the migration that adds the column, which a fleet gate compares with
# every replica's schema version. tests/unit/test_namespace_curator_mode.py ties it to
# the file.
CURATOR_MODE_MIGRATION = 123


def stored_mode(raw: object) -> str:
    """The mode a registry row holds: a row that never set one stores '' and reads off."""
    return str(raw or "") or MODE_OFF


# ---- the scheduled pass (`server/memory/workers/curator.py`) --------------------------

# The modes a pass runs in. A stored mode this build does not know runs as `findings`.
MODE_FINDINGS = "findings"
MODE_ASSIST = "assist"

# The reads of a `findings` pass, one after the other: each step is the sections it
# counts together. `primer` and `unpin` share one read of the pinned facts.
PASS_STEPS: tuple[tuple[Section, ...], ...] = (
    ("proposals",),
    ("flagged",),
    ("stale",),
    ("pin",),
    ("primer", "unpin"),
)

# How a pass ended (`outcome` in its row's metadata).
OUTCOME_OK = "ok"
# The pass reached its time bound: the row holds what it counted until then.
OUTCOME_TIME_BOUND = "time_bound"
# An erasure reaching the namespace was open during the pass: the row holds no count.
OUTCOME_ERASURE = "erasure"
# The namespace's mode was set to `off` during the pass, or left `assist` before a model
# call. The row of the first holds the sections counted until then, that of the second
# every count.
OUTCOME_MODE_CHANGED = "mode_changed"
# The pass never closed its row; a later tick closed it.
OUTCOME_ABANDONED = "abandoned"
# A read of the pass failed.
OUTCOME_ERROR = "error"

# The bounds of a pass, the same for every namespace.
# not a setting: the lease, the abandon rule and the tick's bound are derived from it
PASS_SECONDS = 120
# not a setting: twice PASS_SECONDS, so a pass that still holds its lease is never closed
PASS_ABANDONED_SECONDS = 2 * PASS_SECONDS
# The supervisor cuts a tick at 900 s: the last pass has its PASS_SECONDS, and a minute
# more to end the step it is in and close its row.
# not a setting: derived from the supervisor's deadline and PASS_SECONDS
TICK_START_SECONDS = 900 - PASS_SECONDS - 60
# not a setting: `curator.status` lists this many findings a section by default
PASS_SECTION_LIMIT = 20
# The most characters a pass row's metadata holds. Every viewer of the namespace reads
# the row, so it stays small and holds counts and codes only.
# not a setting: bounds what a row stores, checked by a test at the largest pass
PASS_METADATA_MAX = 6000


# ---- the finding counts of a pass (`server/memory/app/finding_counts.py`) --------------

# The number of the migration that adds `loom.namespace_finding_counts`, which a fleet
# gate compares with every replica's schema version. tests/unit/test_finding_counts.py
# ties it to the file.
FINDING_COUNTS_MIGRATION = 159
# No report starts in a pass older than this, and each has REPORT_SECONDS.
# not a setting: with REPORT_SECONDS it ends the reports before OPINION_START_SECONDS
FINDINGS_START_SECONDS = 30
REPORT_SECONDS = 10  # not a setting: above three times the slowest report's latency budget


# ---- the model step of an `assist` pass (`server/memory/app/curator_opinions.py`) ------

# How the model work of a pass ended (`model` in its row's metadata), the first that holds:
# the deployment has no model provider; the org's model calls are switched off, or the
# switch cannot be read; the curator's share of the namespace's daily cost cap is spent,
# or the spend cannot be read; three calls in a row raised or ran out of time. Else `ok`,
# or `not_called` for a pass that made no call.
MODEL_NO_PROVIDER = "no_provider"
MODEL_OFF = "off"
MODEL_OVER_CAP = "over_cap"
MODEL_UNAVAILABLE = "unavailable"
MODEL_OK = "ok"
MODEL_NOT_CALLED = "not_called"

# The bounds of the model step, the same for every namespace.
# not a setting: the rest of PASS_SECONDS belongs to the pass's later steps
OPINION_START_SECONDS = 60
# not a setting: with PASS_METADATA_MAX it bounds the row; a test checks the largest
OPINIONS_A_PASS = 20
# The pass rows a namespace's opinions are read back from: a proposal with an opinion in
# them, on its content and the guide's revision, is not asked about again, and one a pass
# of them took up without an opinion is taken up after the others.
# not a setting: bounds one read of the ledger, about 600 KB at PASS_METADATA_MAX a row
OPINION_LOOKBACK_ROWS = 100
# not a setting: the prompt's share of the proposal; the scope sentence states it
OPINION_TEXT_MAX = 2000
# not a setting: with OPINION_START_SECONDS it keeps the step inside PASS_SECONDS
OPINION_CALL_SECONDS = 15
# Calls in a row that raised or ran out of time and so end the model work of a pass: the
# provider is down, and the proposals wait for the next pass. An answer outside the
# closed sets comes from a provider that is up, and starts the count again.
OPINION_FAILURES_STOP = 3  # not a setting: the rule of the `unavailable` code
# The verdict a person's decision overrides, by the decision's audit event: accepting
# what the model said does not fit, rejecting what it said fits. `unclear` is on
# neither side.
OVERRIDDEN_BY: dict[str, str] = {
    "memory.proposal_accept": "does_not_fit",
    "memory.proposal_reject": "fits",
}
# The audit event of a rejection's Undo: the proposal waits again.
PROPOSAL_REOPEN = "memory.proposal_reopen"


def standing_decisions(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The acceptances and rejections among `rows` (audit decision rows with `id`,
    `event_type` and `decided_ms`) that no reopen undid: a rejection whose next row on
    the same proposal is a reopen counts as none, and a reopen is no decision."""
    by_proposal: dict[str, list[Mapping[str, Any]]] = {}
    for row in sorted(rows, key=lambda r: int(r["decided_ms"])):
        by_proposal.setdefault(str(row["id"]), []).append(row)
    return [
        row
        for decided in by_proposal.values()
        for row, after in zip(decided, [*decided[1:], None], strict=True)
        if row["event_type"] in OVERRIDDEN_BY
        and not (
            row["event_type"] == "memory.proposal_reject"
            and after is not None
            and after["event_type"] == PROPOSAL_REOPEN
        )
    ]


# The decision rows one count of overridden opinions reads; with more the count is
# withheld.
# not a setting: bounds one read of the audit log; the docs state it
OVERRIDE_DECISION_ROWS = 5000


# ---- the question walk of an `assist` pass (`server/memory/app/curator_questions.py`) --

# What the walk found of one question: a repeated question, or an open missing-knowledge
# report. `draftable` is what is left when no other holds; of the others the first that
# holds, in this order. The first two hold for every repeated question of the pass, and
# for no report.
QUESTION_DRAFTABLE = "draftable"
QUESTION_GAPS_OFF = "gaps_off"
QUESTION_CAPTURE_OFF = "capture_off"
# The gap is no longer one a draft may rest on, as `knowledge.gaps.draft` decides it,
# or an erasure reached the namespace's questions after they were grouped.
QUESTION_GAP_INELIGIBLE = "gap_ineligible"
# In a namespace with a mirrored source: enough people asked the question, and too few
# of them through a search recorded under the mirror rule. A later pass decides it once
# enough marked askers exist.
QUESTION_OLDER_MISSES = "older_misses"
QUESTION_ERASURE = "erasure"
QUESTION_DEFINITION_DRAFT_EXISTS = "definition_draft_exists"
QUESTION_ALREADY_DRAFTED = "already_drafted"
QUESTION_DRAFTED_OTHER_WORDING = "drafted_other_wording"
QUESTION_NO_EVIDENCE = "no_evidence"
QUESTION_SENSITIVE_PASSAGE = "sensitive_passage"
# A report whose text reads as `high`: nothing of it is sent to the embedder or the model.
QUESTION_SENSITIVE_REPORT = "sensitive_report"
# What the draft step found of a `draftable` question it took up
# (`server/memory/app/curator_drafts.py`); a question it did not take up stays
# `draftable`. A code of the first group ends the question for the material it was
# decided on: the pass row keeps a keyed hash of that material, and a later pass that
# would show a model the same material answers `unchanged` and makes no call.
QUESTION_DRAFTED = "drafted"
QUESTION_UNCHANGED = "unchanged"
QUESTION_ANSWER_NONE = "answer_none"
QUESTION_INVALID_OUTPUT = "invalid_output"
QUESTION_SENSITIVE_VALUE = "sensitive_value"
QUESTION_UNQUOTED_LINK = "unquoted_link"
QUESTION_QUOTE_NOT_FOUND = "quote_not_found"
QUESTION_DUPLICATE_OF_FACT = "duplicate_of_fact"
QUESTION_BLACKLISTED = "blacklisted"
QUESTION_KEY_HOLDS_FACT = "key_holds_fact"
QUESTION_PINNED_CONFLICT = "pinned_conflict"
QUESTION_WRITE_REFUSED = "write_refused"
# A code of the second group says why the step did not finish with the question in this
# pass. No hash is kept with one, so the next pass takes the question up again.
# `erasure`, `gap_ineligible` and `older_misses` are of this group when the draft step
# records them.
QUESTION_MODEL_ERROR = "model_error"
QUESTION_TIMEOUT = "timeout"
QUESTION_OVER_CAP = "over_cap"
QUESTION_TIME_BOUND = "time_bound"
QUESTION_STORE_BUSY = "store_busy"
QUESTION_DRAFT_CAP = "draft_cap"
# The report was resolved, dismissed, given a target or sent back for evidence between
# the walk and the draft's write: no draft is stored, and no later pass reads it.
QUESTION_REPORT_CLOSED = "report_closed"

QUESTION_TITLES: dict[str, str] = {
    QUESTION_DRAFTABLE: "A shared document could answer it",
    QUESTION_GAPS_OFF: "Knowledge gaps are off for this deployment",
    QUESTION_CAPTURE_OFF: "The namespace keeps no query text",
    QUESTION_GAP_INELIGIBLE: "No longer asked by enough people",
    QUESTION_OLDER_MISSES: (
        "Asked by enough people only through searches recorded before the mirror rule"
    ),
    QUESTION_ERASURE: "An erasure reached the questions after they were grouped",
    QUESTION_DEFINITION_DRAFT_EXISTS: "A definition draft answers it",
    QUESTION_ALREADY_DRAFTED: "Drafted before",
    QUESTION_DRAFTED_OTHER_WORDING: "Drafted before under another wording",
    QUESTION_NO_EVIDENCE: "No shared document answers it",
    QUESTION_SENSITIVE_PASSAGE: "Every passage that answers it reads as sensitive",
    QUESTION_SENSITIVE_REPORT: "The report's text reads as sensitive",
    QUESTION_DRAFTED: "An answer was drafted for review",
    QUESTION_UNCHANGED: "Decided before on the same passages",
    QUESTION_ANSWER_NONE: "The model found no answer in the passages",
    QUESTION_INVALID_OUTPUT: "The model's answer was not in the required form",
    QUESTION_SENSITIVE_VALUE: "The drafted answer reads as sensitive",
    QUESTION_UNQUOTED_LINK: "The drafted answer holds a link no quote holds",
    QUESTION_QUOTE_NOT_FOUND: "A quote is not in the cited document",
    QUESTION_DUPLICATE_OF_FACT: "A stored fact already says it",
    QUESTION_BLACKLISTED: "The blacklist refuses the drafted answer",
    QUESTION_KEY_HOLDS_FACT: "A fact is stored under the draft's key",
    QUESTION_PINNED_CONFLICT: "The drafted answer conflicts with a pinned fact",
    QUESTION_WRITE_REFUSED: "The write path refuses the drafted answer",
    QUESTION_MODEL_ERROR: "The model call failed",
    QUESTION_TIMEOUT: "The model call ran out of time",
    QUESTION_OVER_CAP: "The curator's share of the daily cost cap is spent",
    QUESTION_TIME_BOUND: "The pass ran out of time before it",
    QUESTION_STORE_BUSY: "The store was busy or did not answer",
    QUESTION_DRAFT_CAP: "The most drafted answers a namespace may hold wait for review",
    QUESTION_REPORT_CLOSED: "The report is no longer open",
}
# The codes the draft step records with a hash of the material the question was decided
# on. Any other code it records is not remembered.
DRAFT_DECIDED: frozenset[str] = frozenset(
    {
        QUESTION_DRAFTED,
        QUESTION_UNCHANGED,
        QUESTION_ANSWER_NONE,
        QUESTION_INVALID_OUTPUT,
        QUESTION_SENSITIVE_VALUE,
        QUESTION_UNQUOTED_LINK,
        QUESTION_QUOTE_NOT_FOUND,
        QUESTION_DUPLICATE_OF_FACT,
        QUESTION_BLACKLISTED,
        QUESTION_KEY_HOLDS_FACT,
        QUESTION_PINNED_CONFLICT,
        QUESTION_WRITE_REFUSED,
        QUESTION_ALREADY_DRAFTED,
    }
)

# The bounds of the walk, the same for every namespace.
# not a setting: with PASS_METADATA_MAX it bounds the row; a test checks the largest
QUESTIONS_A_PASS = 20
# The most of them that are missing-knowledge reports: the repeated questions keep the
# other places.
# not a setting: a share of QUESTIONS_A_PASS; the docs state it
REPORT_QUESTIONS_A_PASS = 10
# not a setting: the passages one question is decided on
PASSAGES_A_QUESTION = 4
# A gap's draft key: this prefix, then a keyed hash of the gap's id
# (`curator_questions.draft_key`).
DRAFT_KEY_PREFIX = "curator/gap/"
# A report's draft key: this prefix, then a keyed hash of the report's id
# (`curator_questions.report_draft_key`).
REPORT_DRAFT_KEY_PREFIX = "curator/report/"
# What a draft's candidate names as its source: a gap's id for a repeated question, and
# this prefix with the report's id for a report. A gap's id is 32 hex digits and never
# starts with the prefix.
REPORT_SOURCE_PREFIX = "report:"


def report_source(report_id: str) -> str:
    """The source id of the draft that answers the report `report_id`."""
    return REPORT_SOURCE_PREFIX + report_id


def report_of(source_id: str) -> str:
    """The id of the report a draft with the source id `source_id` answers; '' for a
    draft that answers a repeated question."""
    if not source_id.startswith(REPORT_SOURCE_PREFIX):
        return ""
    return source_id.removeprefix(REPORT_SOURCE_PREFIX)


# What `curator.status` says of a namespace with a mirrored source: which searches the
# walk counts there. Served in the answer, so every surface prints the same words. The
# dashboard prints them as a sentence, so they name no operation.
MIRRORED_SOURCE_NOTE = (
    "Questions asked through the MCP search tool, a document search or the assistant "
    "read the mirrored source and are not counted. Drafts come from memory searches "
    "made over HTTP, an SDK or the CLI."
)


# ---- the draft step of an `assist` pass (`server/memory/app/curator_drafts.py`) --------

# The bounds of the draft step, the same for every namespace.
# not a setting: with DRAFT_CALL_SECONDS it bounds what one pass sends and spends
DRAFT_CALLS_A_PASS = 5
# The drafted answers a namespace may have waiting for review. A decided one is not
# counted, so a reviewer who rejects drafts never stops the drafting.
# not a setting: the prerequisite's title and the docs state it
DRAFT_OPEN_MAX = 20
# not a setting: with DRAFT_START_SECONDS it keeps a call inside PASS_SECONDS
DRAFT_CALL_SECONDS = 30
# No call starts with less than DRAFT_CALL_SECONDS of the pass left.
# not a setting: derived from PASS_SECONDS and DRAFT_CALL_SECONDS
DRAFT_START_SECONDS = PASS_SECONDS - DRAFT_CALL_SECONDS
# How long the write waits for the review queue's writer fence, which an erasure of the
# org holds while it runs.
# not a setting: a wait inside the pass's time bound; a busy fence is tried next pass
DRAFT_FENCE_WAIT_SECONDS = 2.0
# The pass rows a question's earlier outcomes are read back from.
# not a setting: bounds one read of the ledger, about 180 KB at PASS_METADATA_MAX a row
DRAFT_LOOKBACK_ROWS = 30
# The shape of a drafted answer: the quotes it rests on, the characters of each and the
# characters of its value.
DRAFT_QUOTES_MAX = 5  # not a setting: the prompt and the docs state it
DRAFT_QUOTE_MIN_CHARS = 20  # not a setting: the prompt and the docs state it
DRAFT_QUOTE_MAX_CHARS = 300  # not a setting: the prompt and the docs state it
DRAFT_VALUE_MAX_CHARS = 600  # not a setting: the prompt and the docs state it
# What a reviewer reads beside a draft: the same sentence on every one.
DRAFT_RATIONALE = "Drafted from a shared document; requires admin review."
# Whether the question a draft answers is still one `knowledge.gaps.list` shows: the
# question's text is served only while it is.
DRAFT_QUESTION_CURRENT = "current"
DRAFT_QUESTION_EXPIRED = "expired"
# What the `decision_reason` of a draft its reviewer rewrote begins with; the id of the
# fact the rewrite wrote follows. The row's status is `rejected`: the draft's text is not
# served. Only the review writes it: a caller's reason that begins with it is refused.
REWRITTEN_PREFIX = "rewritten:"


def rewritten_reason(memory_id: str) -> str:
    """The `decision_reason` of a draft rewritten as the fact `memory_id`."""
    return REWRITTEN_PREFIX + memory_id


def rewritten_fact(status: str, decision_reason: str) -> str:
    """The id of the fact a rewritten draft left; '' for a draft that is not rewritten.
    Only a `rejected` row whose reason is the prefix and an id reads as rewritten."""
    if status != "rejected" or not decision_reason.startswith(REWRITTEN_PREFIX):
        return ""
    try:
        return str(uuid.UUID(decision_reason.removeprefix(REWRITTEN_PREFIX)))
    except ValueError:
        return ""


def question_facts(metadata: Mapping[str, object]) -> dict[str, int]:
    """The repeated questions a pass row's metadata counts, by code, in the order of
    `QUESTION_TITLES`. A row without them counted none: a `findings` pass's, and an
    `assist` pass's whose walk did not run. A code this build does not know and a value
    that is no count read as not there."""
    questions = metadata.get("questions")
    counts = questions.get("counts") if isinstance(questions, Mapping) else None
    if not isinstance(counts, Mapping):
        return {}
    # A bool is an int to isinstance, and no count.
    return {code: counts[code] for code in QUESTION_TITLES if type(counts.get(code)) is int}


# ---- the correction step of an `assist` pass (`server/memory/app/curator_corrections.py`)

# The bounds of the correction step, the same for every namespace.
# not a setting: the reported targets one pass lists; the docs state it
CORRECTION_SCAN = 20
# not a setting: with DRAFT_CALL_SECONDS it bounds what one pass sends and spends
CORRECTIONS_A_PASS = 2
# The longest fact the step takes up, and the longest value it proposes in its place.
CORRECTION_FACT_MAX_CHARS = 2000  # not a setting: the prompt and the docs state it
CORRECTION_VALUE_MAX_CHARS = 2000  # not a setting: the prompt and the docs state it
# The spend limit of one prepared correction where the namespace has no daily cost cap.
# not a setting: a ceiling far above one call's cost; the cap share bounds it below
CORRECTION_MAX_USD = 1.0
# How long a correction the step opened may stay without a write before a later pass
# cancels it as interrupted.
# not a setting: several passes long, so a pass that still runs is never interrupted
CORRECTION_IDLE_SECONDS = 900

# What the step found of one reported fact. The first group is counted without an open.
CORRECTION_PREPARED = "prepared"
CORRECTION_AWAITING_REVIEW = "awaiting_review"
CORRECTION_IN_PROGRESS = "in_progress"
CORRECTION_UNCHANGED = "unchanged"
CORRECTION_NOT_NEEDED = "no_correction_needed"
CORRECTION_NO_EVIDENCE = "evidence_unavailable"
CORRECTION_SENSITIVE = "sensitive"
CORRECTION_PRIVATE_SCOPE = "private_scope"
CORRECTION_TYPE_NOT_SUPPORTED = "type_not_supported"
CORRECTION_TOO_LONG = "too_long"
CORRECTION_REPORT_CLOSED = "report_closed"
CORRECTION_ATTEMPTS_EXHAUSTED = "attempts_exhausted"
CORRECTION_WAITING = "waiting"
CORRECTION_UNREADABLE = "unreadable"
# The reason a correction is cancelled with when its host stopped: a later pass found it
# open and idle past its limit.
CORRECTION_INTERRUPTED = "interrupted"
CORRECTION_SENSITIVE_VALUE = "sensitive_value"
CORRECTION_BUDGET_EXHAUSTED = "budget_exhausted"
# The reason of a plan refusal that names none.
CORRECTION_PLAN_REFUSED = "plan_refused"

CORRECTION_TITLES: dict[str, str] = {
    CORRECTION_PREPARED: "A correction was prepared",
    CORRECTION_AWAITING_REVIEW: "A prepared correction awaits review",
    CORRECTION_IN_PROGRESS: "Another run is preparing it",
    CORRECTION_UNCHANGED: "Nothing changed since the last try",
    CORRECTION_NOT_NEEDED: "No shared document contradicts the fact",
    CORRECTION_NO_EVIDENCE: "No shared document covers it",
    CORRECTION_SENSITIVE: "The fact or the report reads as sensitive",
    CORRECTION_PRIVATE_SCOPE: "The fact belongs to one user or session",
    CORRECTION_TYPE_NOT_SUPPORTED: "Definitions and procedures are not corrected here",
    CORRECTION_TOO_LONG: "The fact is longer than the curator rewrites",
    CORRECTION_REPORT_CLOSED: "The report or the fact is gone",
    CORRECTION_ATTEMPTS_EXHAUSTED: "Twenty tries were used",
    CORRECTION_WAITING: "Not reached in this pass",
    CORRECTION_UNREADABLE: "The reports could not be read",
}
# The reasons of a cancelled correction the next pass tries again, whatever the report
# and the fact hold: the try did not finish.
CORRECTION_TRANSIENT: frozenset[str] = frozenset(
    {
        QUESTION_TIMEOUT,
        QUESTION_MODEL_ERROR,
        QUESTION_OVER_CAP,
        QUESTION_TIME_BOUND,
        QUESTION_STORE_BUSY,
        CORRECTION_INTERRUPTED,
    }
)
# The most codes a pass row keeps of the step, and the longest of them: a code is a word
# of a closed set, or the reason of a cancel or of a plan refusal.
CORRECTION_CODES_MAX = 30  # not a setting: with PASS_METADATA_MAX it bounds the row
CORRECTION_CODE_MAX_CHARS = 40  # not a setting: the longest reason code a refusal names


def correction_facts(metadata: Mapping[str, object]) -> dict[str, int]:
    """The reported facts a pass row's metadata counts, by code: those of
    `CORRECTION_TITLES` in its order, then any other in the row's order. A row without
    them counted none. A code that is no short word and a value that is no count read as
    not there."""
    stored = metadata.get("corrections")
    counts = stored.get("counts") if isinstance(stored, Mapping) else None
    if not isinstance(counts, Mapping):
        return {}
    # A bool is an int to isinstance, and no count.
    kept = {
        code: count
        for code, count in counts.items()
        if isinstance(code, str)
        and 0 < len(code) <= CORRECTION_CODE_MAX_CHARS
        and type(count) is int
    }
    ordered = [code for code in CORRECTION_TITLES if code in kept]
    ordered += [code for code in kept if code not in CORRECTION_TITLES]
    return {code: kept[code] for code in ordered[:CORRECTION_CODES_MAX]}


# ---- a request for opinions on chosen proposals (`server/memory/workers/curator.py`) ---

# The state of a request, derived on every read from its row's status and two times.
# `queued`: filed, and no worker took it yet. `running`: a worker took it. `done`: the
# worker closed it after its model step. `mode_changed`: the namespace's mode was no
# longer `assist` when the worker took it, or before a call. `expired`: no worker took
# it within REQUEST_QUEUED_SECONDS. `abandoned`: its worker stopped, or its model step
# raised. Only `queued` and `running` are open.
REQUEST_QUEUED = "queued"
REQUEST_RUNNING = "running"
REQUEST_DONE = "done"
REQUEST_MODE_CHANGED = "mode_changed"
REQUEST_EXPIRED = "expired"
REQUEST_ABANDONED = "abandoned"
# The outcomes a closed request's row may hold.
_REQUEST_CLOSED = frozenset(
    {REQUEST_DONE, REQUEST_MODE_CHANGED, REQUEST_EXPIRED, REQUEST_ABANDONED}
)

# How long a request waits for a worker before it reads `expired`: the worker's tick
# plus the supervisor's bound on a tick, so one filed just after a tick started is still
# `queued` when the next tick reaches it.
# not a setting: derived from the worker's registry row, which a test compares it with
REQUEST_QUEUED_SECONDS = 300 + 900
# The request rows a namespace's opinions are read back from, beside the pass rows of
# OPINION_LOOKBACK_ROWS: a range of its own, so requests push no pass out of the read.
# not a setting: bounds one read of the ledger, about 600 KB at PASS_METADATA_MAX a row
REQUEST_LOOKBACK_ROWS = 100
# The newest request rows of a namespace a tick reads. A namespace has one open request
# at a time, and the rows before it are closed.
# not a setting: a read bound; a row past it reads `expired` or `abandoned` unclosed
REQUEST_ROWS_A_TICK = 5
# How far back a tick reads request rows, so its read does not grow with the requests
# the ledger keeps. A request older than REQUEST_QUEUED_SECONDS is no longer served.
# not a setting: a read bound; an open row before it reads `expired` or `abandoned` unclosed
REQUEST_TICK_BACK_SECONDS = 86_400

# Why the model work of a request stopped before its last proposal, in words: the
# `MODEL_` codes that end the work early.
REQUEST_MODEL_TITLES: dict[str, str] = {
    MODEL_NO_PROVIDER: "The deployment has no model provider",
    MODEL_OFF: "The org's model calls are switched off, or the switch could not be read",
    MODEL_OVER_CAP: "The curator's share of the namespace's daily cost cap is spent",
    MODEL_UNAVAILABLE: "Three calls in a row failed",
}


# How long a filed request waits for the worker at the most before a tick reads it.
REQUEST_STARTS_WITHIN_SECONDS = 300  # not a setting: the worker's tick

# Why `curator.opinions_request` passes over a chosen id, which then costs nothing and is
# not asked about: the first that holds, in this order.
PASSED_NOT_PENDING = "not_pending"
PASSED_SENSITIVE = "sensitive"
PASSED_SCOPED = "scoped"
PASSED_NO_TEXT = "no_text"
PASSED_HAS_OPINION = "has_opinion"
PASSED_OVER_TITLES: dict[str, str] = {
    PASSED_NOT_PENDING: "Not a pending proposal of this namespace",
    PASSED_SENSITIVE: "Marked or read as sensitive",
    PASSED_SCOPED: "Filed under a user or a session",
    PASSED_NO_TEXT: "Holds no text to ask about",
    PASSED_HAS_OPINION: "Has an opinion on this text and guide",
}
# What an applied request answers when every id was passed over: it files nothing.
REQUEST_NOTHING_TO_ASK = "nothing_to_ask"


def is_memory_id(raw: str) -> bool:
    """Whether `raw` is an id as `memory.proposals` lists one: a UUID in its canonical
    text, which a statement can bind and compare with a row's id as text."""
    try:
        return str(uuid.UUID(raw)) == raw
    except ValueError:
        return False


def request_state(*, status: str, outcome: str, filed_s: int, taken_s: int, now_s: int) -> str:
    """The state of a request whose row holds `status` and, in its metadata, `outcome`
    and `taken_s` (0 for a row no worker took), filed at `filed_s`; every time in epoch
    seconds. A closed row reads the outcome it holds, and without one of the four
    `abandoned` when it failed and `done` when it completed. An open row reads `queued`
    or `running` by its age, and past it `expired` or `abandoned`, whether or not a
    worker closed it since."""
    if status != "active":
        if outcome in _REQUEST_CLOSED:
            return outcome
        return REQUEST_ABANDONED if status == "failed" else REQUEST_DONE
    if not taken_s:
        return REQUEST_QUEUED if now_s - filed_s <= REQUEST_QUEUED_SECONDS else REQUEST_EXPIRED
    return REQUEST_RUNNING if now_s - taken_s <= PASS_ABANDONED_SECONDS else REQUEST_ABANDONED


def request_open_metadata(chosen: Sequence[tuple[str, str]]) -> dict[str, object]:
    """What the row of a request holds while it is open: the proposals it names, each
    as its id and the keyed prefix of its content hash, and no key or value."""
    return {
        "asked": len(chosen),
        "ids": [{"memory_id": memory_id, "hash_prefix": prefix} for memory_id, prefix in chosen],
        "taken_s": 0,
        "outcome": "",
    }


@dataclass(frozen=True, slots=True)
class RequestFacts:
    """What a request row's metadata says of its request."""

    # The proposals the request names.
    asked: int = 0
    # The epoch second a worker took it; 0 for one no worker took.
    taken_s: int = 0
    # How it was closed; '' while it is open.
    outcome: str = ""
    # Whether every model call it made has a price.
    priced: bool = True
    # The proposals an open row names, each as (id, hash prefix); a closed row names none.
    ids: tuple[tuple[str, str], ...] = ()


def request_facts(metadata: Mapping[str, object]) -> RequestFacts:
    """What a request row's metadata holds. A value of another type reads as not there:
    0 for a count or a time, '' for a word, priced for the mark, no entry for an id."""
    asked, taken_s, outcome, priced, ids = (
        metadata.get(k) for k in ("asked", "taken_s", "outcome", "priced", "ids")
    )
    pairs = [
        (entry.get("memory_id"), entry.get("hash_prefix"))
        for entry in (ids if isinstance(ids, list) else ())
        if isinstance(entry, Mapping)
    ]
    return RequestFacts(
        # A bool is an int to isinstance, and no count.
        asked=asked if type(asked) is int else 0,
        taken_s=taken_s if type(taken_s) is int else 0,
        outcome=outcome if isinstance(outcome, str) else "",
        priced=priced if isinstance(priced, bool) else True,
        ids=tuple((i, p) for i, p in pairs if isinstance(i, str) and isinstance(p, str)),
    )


# ---- whether the curator runs in a namespace (`curator.status`) -----------------------

# What `curator.status` answers in `state`, the first that holds:
# `off`: the namespace's mode is `off`.
# `deployment_off`: the mode is on, and the deployment's switch is off or a replica is
# below the mode's migration.
# `waiting`: on, and the namespace has no pass yet.
# `overdue`: the next pass is more than OVERDUE_SECONDS late.
# `failed`: the newest pass failed.
# `ok`: none of the above.
State = Literal["off", "deployment_off", "waiting", "ok", "failed", "overdue"]

# How late a pass is before the state says so: two ticks of the worker, so one slow tick
# is no alarm.
# not a setting: twice the worker's tick, which tests/unit/test_curator_status.py checks
OVERDUE_SECONDS = 600


def run_state(
    *, mode: str, deployment_on: bool, newest: tuple[int, str] | None, now_s: int, cadence_s: int
) -> tuple[State, int | None]:
    """Whether the curator runs in a namespace, and the epoch second its next pass is
    due: the newest pass's start plus the cadence, `now_s` for a namespace with no pass,
    None where no pass will run. `mode` is the word the registry row holds, and any word
    but `off` is on, as the pass reads it. `newest` is the start, in epoch seconds, and
    the status of the newest pass; None for no pass."""
    if mode == MODE_OFF:
        return "off", None
    if not deployment_on:
        return "deployment_off", None
    if newest is None:
        return "waiting", now_s
    started_s, status = newest
    due_s = started_s + cadence_s
    if now_s - due_s > OVERDUE_SECONDS:
        return "overdue", due_s
    return ("failed" if status == "failed" else "ok"), due_s


def model_facts(metadata: Mapping[str, object]) -> tuple[str, int, float]:
    """How the model work of a pass ended, the calls it made and what they cost in USD,
    as its row's metadata holds them. A row without them, a `findings` pass's, made no
    call."""
    code, calls, spend = (metadata.get(k) for k in ("model", "llm_calls", "spend_usd"))
    return (
        code if isinstance(code, str) and code else MODEL_NOT_CALLED,
        calls if type(calls) is int else 0,
        float(spend) if isinstance(spend, (int, float)) and not isinstance(spend, bool) else 0.0,
    )


def pass_facts(metadata: Mapping[str, object]) -> tuple[str, str, dict[str, int]]:
    """The mode, the outcome and the counts by section a pass row's metadata holds. A
    value of another type reads as not there: '' for a word, no entry for a count."""
    mode, outcome, counts = (metadata.get(k) for k in ("mode", "outcome", "counts"))
    return (
        mode if isinstance(mode, str) else "",
        outcome if isinstance(outcome, str) else "",
        {
            str(section): count
            for section, count in (counts.items() if isinstance(counts, Mapping) else ())
            # A bool is an int to isinstance, and no count.
            if type(count) is int
        },
    )


# ---- what the curator needs before it runs (`setup` of `curator.status`) ---------------

# What a prerequisite is needed for: a scheduled pass; the model's opinions of a pass in
# `assist` mode, which need those of a pass as well; a question such a pass counts as
# `draftable`, from either source; or a repeated question alone, which a draft from a
# missing-knowledge report does not need.
NEEDED_PASS = "pass"
NEEDED_OPINIONS = "opinions"
NEEDED_DRAFTS = "drafts"
NEEDED_REPEATED_QUESTIONS = "repeated_questions"
# Who can change a prerequisite: a role, never a person.
BY_OPERATOR = "operator"
BY_ORG_ADMIN = "org_admin"
BY_NAMESPACE_ADMIN = "namespace_admin"


@dataclass(frozen=True, slots=True)
class Prerequisite:
    """One thing the curator needs, and who can change it."""

    code: str
    # What holds when the prerequisite is met, the same words on every surface.
    title: str
    needed_for: str
    changed_by: str


# Every prerequisite, in the order the worker reads them. `curator_gates` holds the read
# of each, which the worker and the model step call, and tests/unit/test_curator_status.py
# fails when one of the two has an entry the other lacks.
SETUP: tuple[Prerequisite, ...] = (
    Prerequisite(
        "deployment_on", "The curator is turned on for this deployment", NEEDED_PASS, BY_OPERATOR
    ),
    Prerequisite(
        "fleet_ready",
        "Every replica of the deployment runs a build that has the curator",
        NEEDED_PASS,
        BY_OPERATOR,
    ),
    Prerequisite("mode", "The namespace's curator mode is on", NEEDED_PASS, BY_NAMESPACE_ADMIN),
    Prerequisite(
        "restricted_serve",
        "The deployment's workers may read a namespace of this classification",
        NEEDED_PASS,
        BY_OPERATOR,
    ),
    Prerequisite("provider", "The deployment has a model provider", NEEDED_OPINIONS, BY_OPERATOR),
    Prerequisite(
        "model_on", "The org's model calls are switched on", NEEDED_OPINIONS, BY_ORG_ADMIN
    ),
    Prerequisite(
        "under_cap",
        "The curator's share of the namespace's daily cost cap is unspent",
        NEEDED_OPINIONS,
        BY_NAMESPACE_ADMIN,
    ),
    Prerequisite("guide", "The namespace has a guide", NEEDED_OPINIONS, BY_NAMESPACE_ADMIN),
    Prerequisite(
        "gaps_on",
        "Knowledge gaps are turned on for this deployment",
        NEEDED_REPEATED_QUESTIONS,
        BY_OPERATOR,
    ),
    Prerequisite(
        "capture_on",
        "The namespace keeps the text of its queries",
        NEEDED_REPEATED_QUESTIONS,
        BY_NAMESPACE_ADMIN,
    ),
    Prerequisite(
        "shared_documents",
        "The namespace holds a document written for no one user",
        NEEDED_DRAFTS,
        BY_NAMESPACE_ADMIN,
    ),
    Prerequisite(
        "under_draft_cap",
        f"Fewer than {DRAFT_OPEN_MAX} drafted answers wait for review in the namespace",
        NEEDED_DRAFTS,
        BY_NAMESPACE_ADMIN,
    ),
)


def curator_cap(cap_usd: float, share: float) -> float:
    """The most the curator's model calls may spend in 24 hours: its share of the
    namespace's daily cost cap. 0 for a namespace with no cap, whose spend is not capped."""
    return round(share * cap_usd, 6)
