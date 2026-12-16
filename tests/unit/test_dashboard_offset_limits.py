"""The dashboard keeps within each op's input bounds: its pagers offer no page that starts
past the largest `offset` an op serves, its Runs search is cut to the longest `q`, its quote
check refuses a quote outside the lengths a citation takes, its Agent use windows are days
code.agent_use reports, its session list, timeline pages, timeline window and session
ids are what code.agent_sessions and code.session_timeline take, its worklist card lists a
kind in full at the largest `limit` namespace.worklist takes, its audit card's Over time
windows are days namespace.findings_history answers, its bulk label takes as many tags as
memory.apply, a report's reason and a report id are cut to what knowledge.reports.update
and knowledge.corrections.list take, a request id is cut to what run.reliance takes, its
Active board and Runs badge keep to run.active's bounds, a
served key is one run.list takes, its Served revisions panel asks for no more revisions
than run.revision_runs lists, a hit it names in a report's search reference has a key
knowledge.reports.submit takes, its passage search's folder is one `uri_prefix` entry
knowledge.search takes, its add dialog sends a document date only inside the range a write
stores, its Curator tab asks for the most findings curator.status lists a section, its
confirms keep to the note and entry bounds of knowledge.update_metadata, a skill's note
and cited entries are within what skill.save takes, its Fetches windows are days
skill.usage reports, a question's own answer and note are what question.answer takes, its
Catch up tab asks for the most PRs code.catch_up lists, and its Why panel asks about no more
lines than code.why reads.
Each constant in frontend/src/api, the fleet's limit in frontend/src/lib/fleet.ts,
the session id pattern in frontend/src/lib/sessionId.ts,
the folder's length in frontend/src/views/LibraryPassageFilters.tsx and the date range in
frontend/src/flows/AddDocumentDialog.tsx must equal the server's bound, or the request is
a 422."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.code.api.models_agent_use import (
    CodeAgentSessionsInput,
    CodeAgentUseInput,
    CodeSessionTimelineInput,
)
from server.code.api.models_history import CodeCatchUpInput
from server.code.domain.clients import ID_RE
from server.code.domain.index.blame_range import MAX_LINES as BLAME_MAX_LINES
from server.identity.api.models_findings_history import NamespaceFindingsHistoryInput
from server.identity.api.models_skills import SkillEvidence, SkillSaveInput, SkillUsageInput
from server.identity.api.models_worklist import NamespaceWorklistInput
from server.identity.domain.skill_drafts import NOTE_CHARS_MAX
from server.knowledge.api.models_citations import MAX_QUOTE_CHARS, MIN_QUOTE_CHARS
from server.knowledge.api.models_conversations import ConversationThreadsInput
from server.knowledge.api.models_corrections import KnowledgeCorrectionsListInput
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeUpdateMetadataInput
from server.knowledge.api.models_reports import (
    KnowledgeReportSearchHit,
    KnowledgeReportsUpdateInput,
)
from server.knowledge.domain.source_fields import stored_date
from server.memory.api.models_apply import ApplyLabel
from server.memory.api.models_curator import CuratorStatusInput
from server.tasks.api.models_question import QuestionAnswerInput
from server.tasks.api.models_revision import RunRevisionRunsInput
from server.tasks.api.models_run import RunActiveInput, RunListInput, RunRelianceInput

FRONTEND_API = Path(__file__).resolve().parents[2] / "frontend/src/api"


def _bound(model: type, field: str, bound: str) -> int:
    for meta in model.model_fields[field].metadata:
        if hasattr(meta, bound):
            return int(getattr(meta, bound))
    raise AssertionError(f"{model.__name__}.{field} has no {bound} bound")


def _constant(file: str | Path, name: str) -> int:
    """`name`'s value in `file`: a module of frontend/src/api, or the path given."""
    path = file if isinstance(file, Path) else FRONTEND_API / file
    src = path.read_text()
    m = re.search(rf"export const {name} = ([0-9_]+);", src)
    assert m, f"{name} not found in {path}"
    return int(m.group(1).replace("_", ""))


@pytest.mark.parametrize(
    ("model", "file", "name"),
    [
        (RunListInput, "runs.ts", "RUN_LIST_MAX_OFFSET"),
        (ConversationThreadsInput, "conversations.ts", "THREADS_MAX_OFFSET"),
    ],
)
def test_the_pager_limit_is_the_ops_offset_bound(model: type, file: str, name: str) -> None:
    assert _constant(file, name) == _bound(model, "offset", "le")


def test_the_runs_search_limit_is_run_list_q_max_length() -> None:
    assert _constant("runs.ts", "RUN_LIST_MAX_Q") == _bound(RunListInput, "q", "max_length")


def test_a_request_id_and_a_served_key_are_within_the_ops_bounds() -> None:
    assert _constant("runs.ts", "REQUEST_ID_MAX") == _bound(
        RunRelianceInput, "request_id", "max_length"
    )
    assert _constant("runs.ts", "RUN_LIST_MAX_SERVED_KEY") == _bound(
        RunListInput, "served_key", "max_length"
    )


def test_the_active_runs_reads_are_within_run_active_bounds() -> None:
    # Pydantic applies every max_length a field carries: the smallest is the bound.
    names = min(
        int(m.max_length)
        for m in RunActiveInput.model_fields["namespaces"].metadata
        if hasattr(m, "max_length")
    )
    assert _constant(FRONTEND_API.parent / "lib/fleet.ts", "FLEET_LIMIT") == names
    assert _constant("runsNeedYou.ts", "RUN_ACTIVE_MAX_LIMIT") == _bound(
        RunActiveInput, "limit", "le"
    )
    assert _constant("runs.ts", "RUN_ACTIVE_MAX_CLOSED_WITHIN") == _bound(
        RunActiveInput, "closed_within_seconds", "le"
    )
    assert _constant("runs.ts", "PR_NUMBER_MAX") == _bound(RunActiveInput, "pr_number", "le")


def test_the_served_revisions_limit_is_run_revision_runs_limit_le() -> None:
    assert _constant("runs.ts", "REVISION_RUNS_MAX_LIMIT") == _bound(
        RunRevisionRunsInput, "limit", "le"
    )


def test_an_answers_words_and_note_are_question_answer_bounds() -> None:
    assert _constant("tasks.ts", "QUESTION_TEXT_MAX") == _bound(
        QuestionAnswerInput, "text", "max_length"
    )
    assert _constant("tasks.ts", "QUESTION_NOTE_MAX") == _bound(
        QuestionAnswerInput, "note", "max_length"
    )


def test_the_quote_bounds_are_the_citation_checks() -> None:
    assert _constant("knowledge.ts", "QUOTE_MIN") == MIN_QUOTE_CHARS
    assert _constant("knowledge.ts", "QUOTE_MAX") == MAX_QUOTE_CHARS


def test_the_confirm_bounds_are_update_metadata_bounds() -> None:
    model = KnowledgeUpdateMetadataInput
    assert _constant("livingDocs.ts", "CONFIRM_NOTE_MAX") == _bound(model, "note", "max_length")
    assert _constant("livingDocs.ts", "CONFIRM_MAX") == _bound(model, "confirm", "max_length")


def test_the_agent_use_windows_are_since_days_bounds() -> None:
    src = (FRONTEND_API / "agentUse.ts").read_text()
    m = re.search(r"export const AGENT_USE_WINDOWS = \[([0-9, ]+)\] as const;", src)
    assert m, "AGENT_USE_WINDOWS not found in frontend/src/api/agentUse.ts"
    windows = [int(w) for w in m.group(1).split(",")]
    ge, le = (_bound(CodeAgentUseInput, "since_days", b) for b in ("ge", "le"))
    assert all(ge <= w <= le for w in windows)
    assert max(windows) == le
    default = CodeAgentUseInput.model_fields["since_days"].default
    assert _constant("agentUse.ts", "AGENT_USE_DEFAULT_DAYS") == default


def test_a_skill_note_and_its_evidence_are_within_the_wire_bounds() -> None:
    assert _constant("skills.ts", "SKILL_NOTE_MAX") == NOTE_CHARS_MAX
    assert _constant("skills.ts", "SKILL_EVIDENCE_MAX") == _bound(
        SkillSaveInput, "evidence", "max_length"
    )
    assert _constant("skills.ts", "SKILL_EVIDENCE_ID_MAX") == _bound(
        SkillEvidence, "id", "max_length"
    )


def test_the_skill_usage_windows_are_days_bounds() -> None:
    src = (FRONTEND_API / "skills.ts").read_text()
    m = re.search(r"export const SKILL_USAGE_WINDOWS = \[([0-9, ]+)\] as const;", src)
    assert m, "SKILL_USAGE_WINDOWS not found in frontend/src/api/skills.ts"
    windows = [int(w) for w in m.group(1).split(",")]
    ge, le = (_bound(SkillUsageInput, "days", b) for b in ("ge", "le"))
    assert all(ge <= w <= le for w in windows)
    assert max(windows) == le
    default = SkillUsageInput.model_fields["days"].default
    assert _constant("skills.ts", "SKILL_USAGE_DEFAULT_DAYS") == default
    assert default in windows


@pytest.mark.parametrize(
    ("model", "name"),
    [(CodeAgentSessionsInput, "AGENT_SESSIONS_PAGE"), (CodeSessionTimelineInput, "TIMELINE_PAGE")],
)
def test_a_page_of_sessions_or_steps_is_within_the_ops_limit(model: type, name: str) -> None:
    ge, le = (_bound(model, "limit", b) for b in ("ge", "le"))
    assert ge <= _constant("agentUse.ts", name) <= le


def test_the_timeline_window_is_since_hours_bounds() -> None:
    assert _constant("agentUse.ts", "TIMELINE_MAX_HOURS") == _bound(
        CodeSessionTimelineInput, "since_hours", "le"
    )
    default = CodeSessionTimelineInput.model_fields["since_hours"].default
    assert _constant("agentUse.ts", "TIMELINE_DEFAULT_HOURS") == default


def test_a_session_id_the_dashboard_sends_is_one_the_timeline_takes() -> None:
    src = (FRONTEND_API.parent / "lib/sessionId.ts").read_text()
    m = re.search(r"const SESSION_ID_PATTERN = /(.+)/;", src)
    assert m, "SESSION_ID_PATTERN not found in frontend/src/lib/sessionId.ts"
    assert m.group(1) == ID_RE


def test_list_all_asks_for_the_worklists_largest_limit() -> None:
    assert _constant("assistant.ts", "WORKLIST_MAX_LIMIT") == _bound(
        NamespaceWorklistInput, "limit", "le"
    )


def test_the_over_time_windows_are_days_bounds() -> None:
    src = (FRONTEND_API / "assistant.ts").read_text()
    m = re.search(r"export const FINDINGS_HISTORY_WINDOWS = \[([0-9, ]+)\] as const;", src)
    assert m, "FINDINGS_HISTORY_WINDOWS not found in frontend/src/api/assistant.ts"
    windows = [int(w) for w in m.group(1).split(",")]
    ge, le = (_bound(NamespaceFindingsHistoryInput, "days", b) for b in ("ge", "le"))
    assert all(ge <= w <= le for w in windows)
    assert max(windows) == le
    default = NamespaceFindingsHistoryInput.model_fields["days"].default
    assert _constant("assistant.ts", "FINDINGS_HISTORY_DEFAULT_DAYS") == default
    assert default in windows


def test_a_bulk_label_takes_as_many_tags_as_memory_apply() -> None:
    assert _constant("memory.ts", "APPLY_MAX_TAGS") == _bound(ApplyLabel, "tags", "max_length")


def test_a_report_reason_and_id_are_within_the_wire_bounds() -> None:
    assert _constant("reports.ts", "REASON_MAX") == _bound(
        KnowledgeReportsUpdateInput, "reason", "max_length"
    )
    # The link form's field and the Corrections tab's report filter are both cut to it.
    report_id_max = _constant("reports.ts", "REPORT_ID_MAX")
    assert report_id_max == _bound(KnowledgeReportsUpdateInput, "report_id", "max_length")
    assert report_id_max == _bound(KnowledgeCorrectionsListInput, "report_id", "max_length")


def test_a_reported_hit_key_is_within_the_wire_bound() -> None:
    assert _constant("reports.ts", "HIT_KEY_MAX") == _bound(
        KnowledgeReportSearchHit, "key", "max_length"
    )


def test_the_folder_filter_is_one_uri_prefix_entry() -> None:
    src = (FRONTEND_API.parent / "views/LibraryPassageFilters.tsx").read_text()
    m = re.search(r"const FOLDER_MAX = ([0-9_]+);", src)
    assert m, "FOLDER_MAX not found in frontend/src/views/LibraryPassageFilters.tsx"
    longest = int(m.group(1).replace("_", ""))
    # The bound is in a validator, not on the field: the model decides.
    took = KnowledgeSearchInput(org="o", namespace="n", query="q", uri_prefix=["x" * longest])
    assert took.uri_prefix == ["x" * longest]
    with pytest.raises(ValidationError):
        KnowledgeSearchInput(org="o", namespace="n", query="q", uri_prefix=["x" * (longest + 1)])


def test_the_document_date_range_is_what_a_write_stores() -> None:
    src = (FRONTEND_API.parent / "flows/AddDocumentDialog.tsx").read_text()
    bounds = {}
    for name in ("SOURCE_DATE_FIRST", "SOURCE_DATE_END"):
        m = re.search(rf'export const {name} = "([^"]+)";', src)
        assert m, f"{name} not found in frontend/src/flows/AddDocumentDialog.tsx"
        bounds[name] = datetime.fromisoformat(m.group(1))
    first, end = bounds["SOURCE_DATE_FIRST"], bounds["SOURCE_DATE_END"]
    millisecond = timedelta(milliseconds=1)
    # The dialog sends a day whose start is at or after the first and before the end.
    assert stored_date(first.isoformat()) is not None
    assert stored_date((first - millisecond).isoformat()) is None
    assert stored_date(end.isoformat()) is None
    assert stored_date((end - millisecond).isoformat()) is not None


def test_the_curator_tab_asks_for_the_most_findings_curator_status_lists() -> None:
    assert _constant("curator.ts", "CURATOR_FINDINGS_MAX") == _bound(
        CuratorStatusInput, "limit", "le"
    )


def test_catch_up_and_why_ask_within_their_ops_bounds() -> None:
    assert _constant("code.ts", "CATCH_UP_MAX_LIMIT") == _bound(CodeCatchUpInput, "limit", "le")
    # code.why cuts a longer range to these lines from its first: asking for more would
    # show a range the answer does not cover.
    assert _constant("code.ts", "CODE_WHY_MAX_LINES") == BLAME_MAX_LINES
