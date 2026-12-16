"""The correction step of an `assist` pass: which reported facts it takes up, what the
newest correction on a fact decides, what each stage stores, and that a plan is
submitted only when every check passed.

The step runs over the functions behind the correction ops, with the correction table,
its leases and its reference reads replaced (`tests/unit/test_corrections.py`), and over
seams the test answers: the reported targets, the reports' words, the rows, the search
of the shared documents, a scripted model, the citation check and the plan's checks.
Each write and each call is recorded, so a test asserts both the code and that nothing
else happened.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import PreconditionFailedError
from server.core.hashing import served_content_sha256
from server.identity.api.models import NamespaceRegisterInput
from server.knowledge.api.models_corrections import KnowledgeCorrectionsOpenInput
from server.knowledge.app import correction_plan as plans
from server.knowledge.app import corrections
from server.knowledge.app.report_counts import ReportedTarget, ReportedTargets
from server.knowledge.app.report_questions import ReportWords
from server.knowledge.domain import correction_plan as plan_rules
from server.memory.app import curator_corrections as step
from server.memory.app import curator_drafts, curator_opinions
from server.memory.app import curator_gates as gates
from server.memory.domain import curator as codes
from server.memory.domain import curator_prompts as prompts
from server.memory.domain.context_layout import tokens_of
from server.memory.domain.provenance import CURATOR_ACTOR, pipeline_actor
from server.observability import cost_accumulator
from server.observability.budget import BudgetSnapshot
from server.settings import settings
from server.settings.catalog import LLM_MAX_TOKENS
from server.tasks.domain.session_runs import PASS_AGENT, pass_run_id
from tests.unit.test_corrections import _Store, store  # noqa: F401 — the correction table's fake

ORG, NS = "acme", "team"
STARTED = 1_800_000_000
DOC = "kb://limits.md"
PASSAGE = (
    "The upload limit is 20 files a request. Larger batches are split by the client, "
    "as https://limits.example/batches describes."
)
QUOTE = "The upload limit is 20 files a request."
FACT = "The upload limit is 10 files a request."
VALUE = "The upload limit is 20 files a request, and larger batches are split."
PROBLEM = "The handbook says 20, not 10."


def _hit(content: str = PASSAGE, *, revision: int = 4, idx: int = 0) -> Any:
    return SimpleNamespace(
        source_uri=DOC, revision=revision, chunk_idx=idx, content=content, context="Handbook"
    )


def _answer(value: str = VALUE, quotes: Any = None, answer: str = "revise") -> str:
    listed = [{"passage": 1, "text": QUOTE}] if quotes is None else quotes
    return json.dumps({"answer": answer, "value": value, "quotes": listed})


NONE = json.dumps({"answer": "none", "value": "", "quotes": []})


class _World:
    """What the step reads and writes, set by the test."""

    def __init__(self, table: _Store) -> None:
        self.table = table
        self.fleet = True
        self.mode = "assist"
        self.under_cap = True
        # What the curator's cap share leaves: None for no cap, an exception for a
        # spend that cannot be read.
        self.cap_left: float | None | Exception = None
        self.targets: list[ReportedTarget] = []
        self.reports: dict[str, ReportWords] = {}
        self.rows: dict[str, Any] = {}
        self.listing_raises: Exception | None = None
        # The rows read by id, the queries searched with and what each search finds.
        self.read: list[str] = []
        self.searches: list[str] = []
        self.passages: list[Any] = [_hit()]
        # Whether the namespace holds a shared document, an exception for a read that
        # fails, and how often a step asked.
        self.shared: bool | Exception = True
        self.shared_reads = 0
        # The model's answers in order, the last repeated; an exception is raised.
        self.answers: list[Any] = [_answer()]
        self.prompts: list[tuple[str, str, dict[str, Any]]] = []
        self.cost_usd = 0.0
        self.found = True
        self.cited: list[Any] = []
        # The plans the close checked, and what that check raises.
        self.plans: list[Any] = []
        self.plan_refusal: Exception | None = None
        self.clock = 0.0
        # Seconds each search takes of the pass.
        self.search_seconds = 0.0

    def fact(
        self,
        n: int,
        *,
        text: Any = FACT,
        problem: str = PROBLEM,
        user_id: str = "-",
        memory_type: str = "semantic",
        sensitivity: str = "",
    ) -> tuple[str, str]:
        """A served row with one open report about it, the `n`-th filed. Returns the
        report's id and the row's id."""
        report_id, memory_id = f"rep-{n:04d}", str(uuid.UUID(int=n))
        key = f"limits/{n}"
        self.targets.append(
            ReportedTarget("memory", key, "desk", user_id, "-", 1, report_id, mirrored=False)
        )
        self.reports[report_id] = ReportWords(
            report_id, "incorrect", problem, 3, datetime(2030, 3, n, tzinfo=UTC)
        )
        self.rows[memory_id] = SimpleNamespace(
            memory_id=memory_id,
            memory_key=key,
            agent="desk",
            user_id=user_id,
            session_id="-",
            memory_type=memory_type,
            value=text,
            version=3,
            sensitivity=sensitivity,
            status="active",
            requires_review=False,
        )
        return report_id, memory_id

    async def step(self, work: curator_opinions.ModelWork | None = None) -> dict[str, int]:
        """One pass's correction step: the count of facts by code."""
        done = await step.run_step(ORG, NS, 0.0, STARTED, work or curator_opinions.ModelWork())
        return done.counts

    def corrections(self) -> list[dict[str, Any]]:
        """Every correction stored, by id."""
        return [self.table.rows[cid] for cid in sorted(self.table.rows)]


@pytest.fixture
def world(store: _Store, monkeypatch: pytest.MonkeyPatch) -> _World:  # noqa: F811 — the fixture
    w = _World(store)

    async def fleet() -> bool:
        return w.fleet

    async def provider(org: str = "", namespace: str = "") -> bool:
        return True

    async def pass_mode(org: str, namespace: str) -> str:
        return w.mode

    async def model_on(org: str, namespace: str) -> bool:
        return True

    async def under_cap(org: str, namespace: str) -> bool:
        return w.under_cap

    async def cap_left(org: str, namespace: str) -> float | None:
        if isinstance(w.cap_left, Exception):
            raise w.cap_left
        return w.cap_left

    async def reported_targets(org: str, namespace: str, cap: int) -> ReportedTargets:
        assert (org, namespace, cap) == (ORG, NS, 20)
        if w.listing_raises is not None:
            raise w.listing_raises
        return ReportedTargets(tuple(w.targets), filled=False)

    async def report_words(org: str, namespace: str, ids: list[str]) -> dict[str, ReportWords]:
        assert (org, namespace) == (ORG, NS)
        return {i: w.reports[i] for i in ids if i in w.reports}

    async def rows_by_identity(org: str, namespace: str, at: Any, *, statuses: Any) -> Any:
        assert tuple(statuses) == ("active", "conflicted")
        return [
            {
                "id": r.memory_id,
                "memory_key": r.memory_key,
                "agent": r.agent,
                "user_id": r.user_id,
                "session_id": r.session_id,
            }
            for r in w.rows.values()
            if (r.agent, r.user_id, r.session_id, r.memory_key) in set(at)
        ]

    async def live_row_by_id(org: str, namespace: str, memory_id: str) -> Any:
        w.read.append(memory_id)
        return w.rows.get(memory_id)

    async def shared_documents(org: str, namespace: str) -> bool:
        w.shared_reads += 1
        if isinstance(w.shared, Exception):
            raise w.shared
        return w.shared

    async def evidence(org: str, namespace: str, text: str) -> tuple[str, list[Any]]:
        w.searches.append(text)
        w.clock += w.search_seconds
        return ("" if w.passages else "no_evidence"), list(w.passages)

    async def resolve_or_off(org: str, namespace: str) -> str:
        return "off"

    class Model:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            w.prompts.append((system, user, kw))
            if w.cost_usd:
                cost_accumulator.report_charge("scripted-1", w.cost_usd)
            answer = w.answers[min(len(w.prompts), len(w.answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(text=answer)

    async def check_citations(org: str, namespace: str, citations: Any) -> Any:
        assert (org, namespace) == (ORG, NS)
        w.cited.extend(citations)
        verdict = "found" if w.found else "not_in_cited_revision"
        return SimpleNamespace(citations=[SimpleNamespace(verdict=verdict) for _ in citations])

    async def checked(row: Any, plan: Any, *, admin: bool, person: Any) -> plans.Submitted:
        assert (admin, person) == (True, "")
        w.plans.append(plan)
        if w.plan_refusal is not None:
            raise w.plan_refusal
        stored = [plan_rules.stored_item(i, dict(i["target"]), []) for i in plan.items]
        resolved = [ident for i in plan.items for ident in i["resolves"]]
        return plans.Submitted(plan_rules.canonical(stored), len(stored), set(), resolved, [[]])

    async def served(*_: Any, **__: Any) -> list[Any]:
        return []

    async def accept_refusal(row: Any, caller: Any) -> str:
        return "service_account"

    monkeypatch.setattr(corrections, "every_replica_stores_corrections", fleet)
    monkeypatch.setattr(gates, "provider", provider)
    monkeypatch.setattr(curator_opinions.store, "pass_mode", pass_mode)
    monkeypatch.setattr(gates, "model_on", model_on)
    monkeypatch.setattr(curator_opinions, "_under_cap", under_cap)
    monkeypatch.setattr(gates, "cap_left", cap_left)
    monkeypatch.setattr(gates, "shared_documents", shared_documents)
    monkeypatch.setattr(step.report_counts, "reported_targets", reported_targets)
    monkeypatch.setattr(step.report_questions, "report_words", report_words)
    monkeypatch.setattr(step.store, "rows_by_identity", rows_by_identity)
    monkeypatch.setattr(step, "live_row_by_id", live_row_by_id)
    monkeypatch.setattr(step.questions, "evidence", evidence)
    monkeypatch.setattr(step.capture_consent, "resolve_or_off", resolve_or_off)
    monkeypatch.setattr(step.llm_client, "get_llm_client", lambda: Model())
    monkeypatch.setattr(curator_drafts, "check_citations", check_citations)
    monkeypatch.setattr(plans, "checked", checked)
    monkeypatch.setattr(plans, "served", served)
    monkeypatch.setattr(corrections, "accept_refusal", accept_refusal)
    monkeypatch.setattr(step, "emit_worker_cost_event_for", lambda **kw: None)
    monkeypatch.setattr(step.pass_context, "check_stop", lambda: None)
    monkeypatch.setattr(step.time, "monotonic", lambda: w.clock)
    return w


def _stages(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["stage"]: s for s in json.loads(row["stages"])}


async def test_a_prepared_plan_names_the_fact_the_document_and_the_report(world: _World) -> None:
    """Fails when the correction is not the curator's, closed `awaiting_review` with one
    `revise` item on the row as read, citing the document's revision and resolving the
    report, or when the pass row would hold anything but codes and counts."""
    report_id, memory_id = world.fact(1)
    work = curator_opinions.ModelWork()
    assert await world.step(work) == {"prepared": 1}

    (row,) = world.corrections()
    assert (row["opened_by"], row["actor"], row["agent"]) == (
        CURATOR_ACTOR,
        CURATOR_ACTOR,
        PASS_AGENT,
    )
    assert (row["user_id"], row["session_id"]) == ("-", "-")
    assert (row["state"], row["result"], row["plan_state"]) == (
        "closed",
        "awaiting_review",
        "awaiting_review",
    )
    assert [i["ref"] for i in json.loads(row["inputs"])] == [
        f"report:{report_id}",
        f"memory:{memory_id}",
    ]
    assert (row["max_idle_s"], json.loads(row["limits"])["max_usd"]) == (900, 1.0)
    assert row["run_id"] == pass_run_id(STARTED)
    (plan,) = world.plans
    (item,) = plan.items
    assert (item["item"], item["action"], item["value"]) == ("revise-1", "revise", VALUE)
    assert item["target"]["memory_id"] == memory_id
    assert item["target"]["version"] == 3
    assert item["target"]["content_sha256"] == served_content_sha256(FACT)
    assert (item["supports"], item["resolves"]) == ([f"report:{report_id}"], [report_id])
    ((cited,),) = plan.citations
    assert (cited.ref.kind, cited.ref.key, cited.ref.version) == ("document", DOC, 4)
    assert cited.quote == QUOTE
    # The quote was checked against the cited revision before the close.
    assert [(c.ref.key, c.ref.version, c.quote) for c in world.cited] == [(DOC, 4, QUOTE)]

    stages = _stages(row)
    assert list(stages) == ["evidence", "draft"]
    assert [i["ref"] for i in stages["evidence"]["inspected"]] == [f"document:{DOC}@4"]
    assert all(s["cost"]["source"] == "metered" for s in stages.values())
    # One search, with the report's words and the fact; one call, each piece in a fence.
    assert world.searches == [f"{PROBLEM}\n{FACT}"]
    ((system, user, kw),) = world.prompts
    assert system == prompts.CORRECTION_SYSTEM
    assert kw["max_tokens"] == LLM_MAX_TOKENS["curator_correction"] == 1500
    assert user.count("<<memory ") == 3
    for shown in (FACT, PROBLEM, PASSAGE):
        assert shown in user
    assert (work.code, work.llm_calls) == ("ok", 1)
    # The pass row holds codes and counts, and nothing of the fact or the report.
    stored = step.CorrectionWork({"prepared": 1}).metadata()
    assert stored == {"corrections": {"counts": {"prepared": 1}}}
    assert step.CorrectionWork().metadata() == {}


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ("the limit is twenty", "invalid_output"),
        (_answer(answer="rewrite"), "invalid_output"),
        (_answer(value="x" * 2001), "invalid_output"),
        (_answer(quotes=[]), "invalid_output"),
        (
            _answer(quotes=[{"passage": 1, "text": "The upload limit is 50 files a request."}]),
            "quote_not_found",
        ),
        (_answer(value=f"{VALUE} See https://other.example/x."), "unquoted_link"),
        (_answer(value="The limit is 20 files and my pin is 4471."), "sensitive_value"),
    ],
    ids=["not-json", "answer-word", "value-bound", "no-quote", "quote", "link", "sensitive"],
)
async def test_each_bad_output_prepares_no_plan_and_records_its_code(
    world: _World, answer: str, code: str
) -> None:
    """Fails when an answer outside the required form, with a quote no passage holds,
    a link no quote holds or a value that reads as sensitive reaches the plan's check,
    or leaves a correction that is not cancelled with the check's code."""
    world.fact(1)
    world.answers = [answer]
    assert await world.step() == {code: 1}

    (row,) = world.corrections()
    assert (row["state"], row["reason"], row["plan"], row["plan_state"]) == (
        "cancelled",
        code,
        "",
        "",
    )
    assert world.plans == []
    draft = _stages(row)["draft"]
    # A quote that is not in its passage is found by the check after the stage.
    stored = ("completed", "") if code == "quote_not_found" else ("failed", code)
    assert (draft["outcome"], draft["reason"]) == stored
    assert draft["cost"]["source"] == "metered"
    assert len(world.prompts) == 1


async def test_a_quote_the_cited_revision_does_not_hold_prepares_no_plan(world: _World) -> None:
    """Fails when a quote the citation check does not read as `found` is submitted."""
    world.fact(1)
    world.found = False
    assert await world.step() == {"quote_not_found": 1}
    (row,) = world.corrections()
    assert (row["state"], row["reason"]) == ("cancelled", "quote_not_found")
    assert world.plans == [] and len(world.cited) == 1


async def test_an_unchanged_report_and_fact_are_not_tried_again(world: _World) -> None:
    """Fails when a second pass opens a correction, searches or calls for a fact whose
    decided correction read the same revisions of the report and the row."""
    world.fact(1)
    world.answers = [NONE]
    assert await world.step() == {"no_correction_needed": 1}
    (row,) = world.corrections()
    assert (row["state"], row["result"]) == ("closed", "no_correction_needed")

    assert await world.step() == {"unchanged": 1}
    assert len(world.corrections()) == 1
    assert (len(world.searches), len(world.prompts)) == (1, 1)


async def test_a_changed_report_or_fact_is_tried_again(world: _World) -> None:
    """Fails when a decided fact is not taken up again once its report or its row has
    another version than the correction recorded at its open."""
    report_id, memory_id = world.fact(1)
    world.answers = [NONE]
    assert await world.step() == {"no_correction_needed": 1}

    words = world.reports[report_id]
    world.reports[report_id] = ReportWords(
        report_id, words.kind, words.problem, 4, words.created_at
    )
    assert await world.step() == {"no_correction_needed": 1}
    assert [r["attempt"] for r in world.corrections()] == [1, 2]

    # The open reads revision 3 of each input, so the report at 3 and the row at 4.
    world.reports[report_id] = words
    world.rows[memory_id].version = 4
    assert await world.step() == {"no_correction_needed": 1}
    assert [r["attempt"] for r in world.corrections()] == [1, 2, 3]
    assert len(world.prompts) == 3


async def test_evidence_unavailable_is_tried_again_when_a_passage_appears(world: _World) -> None:
    """Fails when a correction is opened while the search finds nothing, or when no
    plan is prepared once a shared document covers the fact."""
    world.fact(1)
    world.passages = []
    assert await world.step() == {"evidence_unavailable": 1}
    (row,) = world.corrections()
    assert (row["state"], row["result"]) == ("closed", "evidence_unavailable")
    assert world.prompts == []

    # Still no passage: the search runs, and no second correction is opened.
    assert await world.step() == {"evidence_unavailable": 1}
    assert len(world.corrections()) == 1 and len(world.searches) == 2

    world.passages = [_hit()]
    assert await world.step() == {"prepared": 1}
    first, second = world.corrections()
    assert (second["attempt"], second["result"]) == (2, "awaiting_review")
    # The passage found before the open is the one the stage records: no second search.
    assert len(world.searches) == 3 and len(world.prompts) == 1


async def test_a_namespace_with_no_shared_document_is_not_searched(world: _World) -> None:
    """Fails when a search, and the embedding it starts with, is made for a namespace
    that holds no shared document, when the step asks whether it holds one more than
    once a pass, when a namespace with no reported fact is asked at all, or when a
    read that fails opens or closes a correction."""
    assert await world.step() == {} and world.shared_reads == 0
    world.fact(1)
    world.fact(2)
    world.shared = False
    assert await world.step() == {"evidence_unavailable": 2}
    assert [r["result"] for r in world.corrections()] == ["evidence_unavailable"] * 2
    # The next pass opens nothing for either fact, and searches for neither.
    assert await world.step() == {"evidence_unavailable": 2}
    assert len(world.corrections()) == 2
    assert (world.searches, world.prompts, world.shared_reads) == ([], [], 2)

    # A read that fails ends the step: a fact with no earlier correction gets none.
    world.fact(3)
    before = [dict(r) for r in world.corrections()]
    world.shared = RuntimeError("store down")
    with pytest.raises(RuntimeError, match="store down"):
        await world.step()
    assert world.corrections() == before
    assert (world.searches, world.prompts, world.shared_reads) == ([], [], 3)

    world.shared = True
    assert await world.step() == {"prepared": 2, "waiting": 1}
    assert (len(world.searches), len(world.prompts), world.shared_reads) == (2, 2, 4)


async def test_a_plan_awaiting_review_is_left_alone(world: _World) -> None:
    """Fails when a pass opens, searches or calls for a fact whose plan waits for a
    person."""
    world.fact(1)
    assert await world.step() == {"prepared": 1}
    assert await world.step() == {"awaiting_review": 1}
    (row,) = world.corrections()
    row["plan_state"] = "partly_applied"
    assert await world.step() == {"awaiting_review": 1}
    assert len(world.corrections()) == 1
    assert (len(world.searches), len(world.prompts), len(world.plans)) == (1, 1, 1)


async def test_a_stale_plan_is_followed_by_a_new_attempt(world: _World) -> None:
    """Fails when a fact whose plan went stale is not taken up again."""
    world.fact(1)
    assert await world.step() == {"prepared": 1}
    (row,) = world.corrections()
    row["plan_state"] = "stale"
    assert await world.step() == {"prepared": 1}
    assert [r["attempt"] for r in world.corrections()] == [1, 2]


async def _left_open(world: _World, report_id: str, memory_id: str) -> str:
    """A correction the curator opened on the fact and never finished: its id."""
    body = KnowledgeCorrectionsOpenInput(
        org=ORG,
        namespace=NS,
        agent=PASS_AGENT,
        inputs=[f"report:{report_id}", f"memory:{memory_id}"],
    )
    with pipeline_actor(CURATOR_ACTOR):
        out = await corrections.open_correction(body, step.CALLER)
    return str(out.correction.correction_id)


async def test_an_idle_open_correction_is_cancelled_as_interrupted_and_tried_again(
    world: _World,
) -> None:
    """Fails when an open correction that still has time is touched, or when one idle
    past its limit is not cancelled as `interrupted` and followed by a new attempt."""
    left = await _left_open(world, *world.fact(1))
    assert await world.step() == {"in_progress": 1}
    assert world.table.rows[left]["state"] == "open"
    assert world.searches == [] and world.prompts == []

    world.table.rows[left]["updated_at"] = datetime(2000, 1, 1)
    assert await world.step() == {"prepared": 1}
    first, second = world.corrections()
    assert (first["state"], first["reason"]) == ("cancelled", "interrupted")
    assert (second["attempt"], second["result"]) == (2, "awaiting_review")


async def test_a_transient_cancel_is_tried_again(world: _World) -> None:
    """Fails when a call that ran out of time or raised leaves no coded correction, or
    when the next pass does not try the fact again."""
    world.fact(1)
    world.answers = [TimeoutError(), RuntimeError("provider down"), _answer()]
    assert await world.step() == {"timeout": 1}
    assert await world.step() == {"model_error": 1}
    assert await world.step() == {"prepared": 1}
    assert [(r["state"], r["reason"]) for r in world.corrections()[:2]] == [
        ("cancelled", "timeout"),
        ("cancelled", "model_error"),
    ]
    assert world.corrections()[2]["result"] == "awaiting_review"
    assert len(world.plans) == 1


async def test_a_high_fact_or_report_is_not_sent(world: _World) -> None:
    """Fails when the embedder or the model is called for a row marked `high`, a row
    whose text reads as `high` or a report whose words do."""
    world.fact(1, sensitivity="high")
    world.fact(2, text="The door code: my pin is 4471.")
    world.fact(3, problem="Wrong: my pin is 4471, not 4470.")
    assert await world.step() == {"sensitive": 3}
    assert world.searches == [] and world.prompts == []
    assert world.corrections() == []


async def test_a_private_row_a_definition_and_a_long_fact_are_passed_over_without_an_open(
    world: _World,
) -> None:
    """Fails when a correction is opened for a row of one user, a definition, a
    procedure or a fact over the length bound, or when the row of one user is read."""
    _, private = world.fact(1, user_id="carol")
    world.fact(2, memory_type="definition")
    world.fact(3, memory_type="procedural")
    world.fact(4, text="x" * 2001)
    _, gone = world.fact(5)
    del world.rows[gone]
    assert await world.step() == {
        "private_scope": 1,
        "type_not_supported": 2,
        "too_long": 1,
        "report_closed": 1,
    }
    assert private not in world.read
    assert world.corrections() == [] and world.searches == [] and world.prompts == []


async def test_a_report_closed_since_the_listing_is_counted(world: _World) -> None:
    """Fails when a fact whose report is no longer open is taken up."""
    report_id, _ = world.fact(1)
    del world.reports[report_id]
    assert await world.step() == {"report_closed": 1}
    assert world.read == [] and world.corrections() == []


async def test_passed_over_facts_do_not_use_the_two_opens(world: _World) -> None:
    """Fails when fewer than two corrections are opened behind three facts the step
    passes over, or when a third is opened in one pass."""
    world.fact(1, sensitivity="high")
    world.fact(2, memory_type="definition")
    world.fact(3, text="x" * 2001)
    for n in (4, 5, 6, 7):
        world.fact(n)
    assert await world.step() == {
        "sensitive": 1,
        "type_not_supported": 1,
        "too_long": 1,
        "prepared": 2,
        "waiting": 2,
    }
    assert len(world.corrections()) == 2 and len(world.prompts) == 2
    # The oldest reports first: the facts of the fourth and the fifth report.
    opened = {json.loads(r["inputs"])[0]["ref"] for r in world.corrections()}
    assert opened == {"report:rep-0004", "report:rep-0005"}


async def test_no_call_starts_in_the_last_thirty_seconds(world: _World) -> None:
    """Fails when a correction is opened with less than a call's time left of the
    pass, or when a call starts for one whose search used that time up."""
    world.fact(1)
    world.fact(2)
    world.clock = float(codes.DRAFT_START_SECONDS)
    assert codes.PASS_SECONDS - codes.DRAFT_START_SECONDS == 30
    assert await world.step() == {"time_bound": 1, "waiting": 1}
    assert world.corrections() == [] and world.prompts == []

    world.clock, world.search_seconds = 0.0, float(codes.DRAFT_START_SECONDS)
    assert await world.step() == {"time_bound": 2}
    assert world.prompts == []
    # The second fact was reached past the bound: nothing was opened for it.
    (row,) = world.corrections()
    assert (row["state"], row["reason"]) == ("cancelled", "time_bound")
    assert json.loads(row["inputs"])[0]["ref"] == "report:rep-0001"
    assert list(_stages(row)) == ["evidence"]


async def test_the_curator_opens_with_a_limit_from_its_cap_share(world: _World) -> None:
    """Fails when the open carries a limit of 0 or more than the share leaves, when the
    stage does not store the metered cost, or when a call inside the limit closes the
    correction `budget_exhausted`."""
    world.fact(1)
    world.cap_left, world.cost_usd = 0.4, 0.05
    work = curator_opinions.ModelWork()
    assert await world.step(work) == {"prepared": 1}
    (row,) = world.corrections()
    assert json.loads(row["limits"])["max_usd"] == 0.4
    assert (row["result"], row["cost_usd"]) == ("awaiting_review", 0.05)
    cost = _stages(row)["draft"]["cost"]
    assert (cost["usd"], cost["model"], cost["source"]) == (0.05, "scripted-1", "metered")
    assert work.spend_usd == 0.05

    # A call that costs more than the limit closes the correction where it is stored.
    world.fact(2)
    world.cap_left, world.cost_usd = 0.01, 0.05
    assert await world.step() == {"awaiting_review": 1, "budget_exhausted": 1}
    assert sorted(r["result"] for r in world.corrections()) == [
        "awaiting_review",
        "budget_exhausted",
    ]
    assert len(world.plans) == 1


@pytest.mark.parametrize("left", [0.0, RuntimeError("spend unread")], ids=["spent", "unread"])
async def test_a_spent_or_unread_share_opens_nothing(world: _World, left: Any) -> None:
    """Fails when a correction is opened while the curator's share of the cap is spent
    or its spend cannot be read."""
    world.fact(1)
    world.fact(2)
    world.cap_left = left
    assert await world.step() == {"over_cap": 1, "waiting": 1}
    assert world.corrections() == [] and world.prompts == []


async def test_the_cap_share_leaves_what_neither_the_curator_nor_the_namespace_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the limit is more than the share less the curator's own spend, more
    than the whole cap leaves, or a number for a namespace with no cap."""
    spent = {"cap": 10.0, "spent": 1.0, "own": 1.0}

    async def snapshot(org: str, namespace: str, *, operation: str, serve: str) -> BudgetSnapshot:
        assert serve == "uncached"
        assert operation == "worker.curator"
        return BudgetSnapshot(
            cap=spent["cap"],
            cap_source="namespace",
            user_cap=0.0,
            user_cap_source="uncapped",
            spent=spent["spent"],
            own=spent["own"],
        )

    monkeypatch.setattr(gates, "budget_snapshot", snapshot)
    monkeypatch.setattr(settings, "curator_cap_share", 0.25)
    assert await gates.cap_left(ORG, NS) == 1.5
    spent["spent"] = 9.75
    assert await gates.cap_left(ORG, NS) == 0.25
    spent.update(spent=10.5, own=3.0)
    assert await gates.cap_left(ORG, NS) == 0.0
    spent["cap"] = 0.0
    assert await gates.cap_left(ORG, NS) is None


async def test_the_refused_twenty_first_attempt_is_counted(world: _World) -> None:
    """Fails when the open's refusal of a twenty-first attempt is not counted under
    its own code, or stops the facts behind it."""
    world.fact(1)
    world.fact(2)
    world.answers = [TimeoutError(), _answer()]
    assert await world.step() == {"timeout": 1, "prepared": 1}
    first = next(r for r in world.corrections() if r["reason"] == "timeout")
    del world.table.rows[first["correction_id"]]
    last = first["correction_id"][:-2] + "20"
    world.table.rows[last] = {**first, "correction_id": last, "attempt": 20}

    assert await world.step() == {"attempts_exhausted": 1, "awaiting_review": 1}
    assert len(world.corrections()) == 2 and len(world.prompts) == 2


async def test_a_value_equal_to_the_fact_closes_no_correction_needed(world: _World) -> None:
    """Fails when a proposed text that is the fact's own reaches the plan's check."""
    world.fact(1)
    world.answers = [_answer(value=FACT)]
    assert await world.step() == {"no_correction_needed": 1}
    (row,) = world.corrections()
    assert (row["state"], row["result"]) == ("closed", "no_correction_needed")
    assert world.plans == [] and world.cited == []


async def test_a_refused_plan_cancels_the_correction_with_the_refusals_reason(
    world: _World,
) -> None:
    """Fails when a plan the close refuses leaves an open correction or a stored plan,
    or when the refusal's text reaches the pass row."""
    world.fact(1)
    world.plan_refusal = PreconditionFailedError(
        "item 'revise-1': the row is at another version; read it again",
        reason="target_changed",
        item="revise-1",
    )
    assert await world.step() == {"target_changed": 1}
    (row,) = world.corrections()
    assert (row["state"], row["reason"], row["plan"]) == ("cancelled", "target_changed", "")
    assert step._code("the row is at another version") == "plan_refused"


async def test_nothing_runs_on_a_fleet_that_stores_no_correction_or_outside_assist(
    world: _World,
) -> None:
    """Fails when the step lists a report on a fleet with a replica that stores no
    correction, after the model work was stopped by a gate, or once the mode left
    `assist`."""
    world.fact(1)
    world.listing_raises = AssertionError("the reports were listed")
    world.fleet = False
    assert await world.step() == {}
    world.fleet = True
    assert await world.step(curator_opinions.ModelWork(code=codes.MODEL_OVER_CAP)) == {}
    assert await world.step(curator_opinions.ModelWork(mode_changed=True)) == {}

    # A listing that fails is counted, and prepares nothing.
    world.listing_raises = RuntimeError("store down")
    assert await world.step() == {"unreadable": 1}
    # A mode that left `assist` since the pass began ends the step before an open.
    world.listing_raises = None
    world.mode = "findings"
    work = curator_opinions.ModelWork()
    assert await world.step(work) == {"waiting": 1}
    assert work.mode_changed and world.corrections() == [] and world.prompts == []


def test_the_largest_valid_answer_fits_the_calls_output_budget() -> None:
    """Fails when the call's output budget is smaller than the largest answer the parse
    accepts: the answer would be cut, read as `invalid_output`, and the fact not tried
    again until its report or its text changed."""
    quote = "q" * codes.DRAFT_QUOTE_MAX_CHARS
    largest = json.dumps(
        {
            "answer": "revise",
            "value": "v" * codes.CORRECTION_VALUE_MAX_CHARS,
            "quotes": [{"passage": 1, "text": quote}] * codes.DRAFT_QUOTES_MAX,
        }
    )
    parsed = prompts.parse_correction(largest, 1)
    assert isinstance(parsed, prompts.Draft), parsed
    assert len(parsed.value) == codes.CORRECTION_VALUE_MAX_CHARS
    assert tokens_of(len(largest)) <= LLM_MAX_TOKENS["curator_correction"]


def test_the_newest_correction_decides_by_its_state_and_its_inputs() -> None:
    """Fails when a cell of the table of what the newest correction decides answers
    another way: a final state is retried only on other revisions."""
    words = ReportWords("rep-1", "incorrect", PROBLEM, 3, datetime(2030, 3, 1, tzinfo=UTC))
    fact = step._Fact(words, str(uuid.UUID(int=1)), 3, "a" * 64, FACT)
    inputs = json.dumps([{"ref": ref, "revision": 3} for ref in fact.inputs])
    base = {"inputs": inputs, "plan_state": "", "result": "", "reason": ""}

    def decided(**row: Any) -> str:
        return step._decision({**base, **row}, fact)

    assert step._decision(None, fact) == ""
    assert decided(state="closed", result="awaiting_review", plan_state="rejected") == "unchanged"
    assert decided(state="closed", result="awaiting_review", plan_state="applied") == "unchanged"
    assert decided(state="closed", result="budget_exhausted") == "unchanged"
    assert decided(state="cancelled", reason="invalid_output") == "unchanged"
    for transient in sorted(codes.CORRECTION_TRANSIENT):
        assert decided(state="cancelled", reason=transient) == ""
    assert decided(state="closed", result="evidence_unavailable") == "evidence_first"
    moved = json.dumps([{"ref": ref, "revision": 2} for ref in fact.inputs])
    assert decided(state="cancelled", reason="invalid_output", inputs=moved) == ""


def test_the_status_serves_each_code_with_its_title() -> None:
    """Fails when `last_pass.corrections` drops a counted code, serves one with no
    title, or reads a value that is no count or a code that is no short word."""
    stored = {
        "corrections": {
            "counts": {"timeout": 1, "prepared": 2, "waiting": True, "x" * 41: 3, "unchanged": 4}
        }
    }
    assert codes.correction_facts(stored) == {"prepared": 2, "unchanged": 4, "timeout": 1}
    assert codes.correction_facts({"corrections": {"counts": []}}) == {}
    assert codes.correction_facts({}) == {}
    assert set(codes.CORRECTION_TITLES) >= {"prepared", "awaiting_review", "waiting", "unreadable"}


def test_what_assist_sends_names_the_reported_fact_in_every_python_place() -> None:
    """Fails when the constant, the field's description or the command's help leaves
    out the reported fact, the report's words or the passages on its subject: an admin
    who sets the mode would consent to less than the pass sends."""
    from loom import cli_curator

    clause = (
        "each reported fact of its shared scope that is not marked `high`, with the words "
        "of the report about it and the passages of its shared documents on the subject"
    )
    assert clause in codes.ASSIST_SENDS
    described = NamespaceRegisterInput.model_fields["curator_mode"].description or ""
    assert f"{codes.MODEL_SCOPE}: {codes.ASSIST_SENDS}." in described
    assert clause in " ".join(cli_curator._MODE_DOC.split()).replace("- ", "")
    control = Path(__file__).resolve().parents[2] / "frontend/src/flows/NamespaceCuratorControl.tsx"
    shown = " ".join(control.read_text(encoding="utf-8").split())
    assert clause.replace("`", "") in shown
