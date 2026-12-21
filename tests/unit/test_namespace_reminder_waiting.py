"""What the weekly reminder counts beyond stewardship: the pending proposals with the
days the oldest has waited, the open problem reports, the pending drafts, from the
newest stored finding counts the critical audit findings, the validation errors and
whether the counts stopped being stored, the schema checks that failed or went out
of date, derived as `knowledge.schema_checks.list` derives them over the in-memory
table of test_schema_check_run, and the assigned sources whose copies are withheld,
with the earliest time a deletion is due. The pass of test_namespace_reminder_worker runs
with the real `waiting` over reads that answer from lists, so a test sets what a
namespace holds and reads the task the pass posts. The statements run on the server's
store in tests/integration/test_namespace_reminder.py,
tests/integration/test_scheduled_findings.py and
tests/integration/test_schema_check_runs.py."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import OverloadedError
from server.knowledge.api.models_schema_checks import SchemaCheckListInput
from server.knowledge.app import copy_freshness, marks_read, schema_checks
from server.knowledge.app.report_counts import OpenReportCounts
from server.knowledge.domain.drafts import OpenCounts
from server.knowledge.store.sources import AssignedStamp
from server.memory.app import finding_counts
from server.memory.app import reminders as app
from server.memory.domain import reminders as rules
from server.memory.domain.definitions import PRIVATE_CANDIDATE_KINDS
from server.memory.domain.finding_counts import Counts
from server.memory.domain.stewardship import DUE_WINDOW_DAYS, Head
from server.settings import settings
from tests.unit.principals import acting_as, principal
from tests.unit.schema_check_source_fake import ScriptedSource
from tests.unit.test_finding_counts import audit_answer, validate_answer
from tests.unit.test_namespace_reminder_worker import (  # noqa: F401 — fixtures
    NOW,
    SETTLED,
    Field,
    _outcome,
    land,
)
from tests.unit.test_schema_check_run import OTHER_SHA, SHA, T0
from tests.unit.test_schema_check_run import _World as Checks
from tests.unit.test_task_inbox import ORG, fake  # noqa: F401 — fixture
from tests.unit.test_task_reminder_post import desk  # noqa: F401 — fixture

# The function the pass calls on a server; the `land` fixture replaces it with a stand-in.
_WAITING = app.waiting
ZEROS = {
    "proposals_pending": 0,
    "proposals_oldest_days": 0,
    "reports_open": 0,
    "drafts_pending": 0,
    "schema_checks_failing": 0,
    "stale_sections": 0,
    "stale_sections_oldest_days": 0,
    "document_drafts_pending": 0,
}
# What a draft row holds beside its status: none of it may reach a task.
TERM, DRAFT_KEY = "net revenue retention", "definition/net-revenue-retention"
# The pass's moment as the stamps hold a time, and what a source's rows hold beside its
# stamp: none of it may reach a task.
AT = NOW.replace(tzinfo=UTC)
SOURCE_NAME, COPY_TITLE = "payroll-handbook", "Salary bands of the platform group"


@dataclass
class Counted:
    """What each namespace holds, by read, and the read that fails for one of them."""

    land: Field
    # (pending, days the oldest has waited)
    proposals: dict[str, tuple[int, int]] = field(default_factory=dict)
    # (missing, incorrect, outdated)
    reports: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    drafts: dict[str, int] = field(default_factory=dict)
    # (read, namespace) whose read raises.
    broken: tuple[str, str] = ("", "")
    # The arguments of each drafts read.
    asked: list[tuple[str, dict[str, Any], Any]] = field(default_factory=list)
    # The newest stored finding counts of a namespace, as the store's read answers a day.
    findings: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The curator worker is among the enabled workers.
    worker_on: bool = False
    # The namespaces whose curator mode is `off`.
    mode_off: set[str] = field(default_factory=set)
    # The schema-check table and the heads of its targets; every row is of `team`.
    checks: Checks = field(default_factory=lambda: Checks(ScriptedSource()))
    # The assigned sources of a namespace: (name, how long ago its connection was verified).
    sources: dict[str, list[tuple[str, timedelta]]] = field(default_factory=dict)
    # The open marks of a namespace's documents: (count, the oldest alarm, None for none).
    stale: dict[str, tuple[int, datetime | None]] = field(default_factory=dict)
    # The agents' document drafts waiting in a namespace: (count, the oldest's time).
    document_drafts: dict[str, tuple[int, datetime]] = field(default_factory=dict)

    def _read(self, read: str, org: str, namespace: str) -> None:
        assert org == ORG
        self.land.log.append(f"{read}:{namespace}")
        if (read, namespace) == self.broken:
            raise RuntimeError(f"the {read} of {namespace} could not be read")

    async def proposal_queue(self, org: str, namespace: str) -> dict[str, int]:
        self._read("proposals", org, namespace)
        pending, oldest_days = self.proposals.get(namespace, (0, 0))
        return {"pending": pending, "oldest_days": oldest_days}

    async def open_report_counts(self, org: str, namespace: str) -> OpenReportCounts:
        self._read("reports", org, namespace)
        missing, incorrect, outdated = self.reports.get(namespace, (0, 0, 0))
        return OpenReportCounts(missing, incorrect, outdated, 0, None)

    async def quality_by_namespace(
        self, where: str, params: dict[str, Any], private_namespaces: list[str] | None
    ) -> list[dict[str, Any]]:
        self._read("drafts", params["org"], params["ns"])
        self.asked.append((where, params, private_namespaces))
        pending = self.drafts.get(params["ns"])
        if pending is None:
            return []
        return [
            {
                "namespace": params["ns"],
                "pending": pending,
                "promoted": 7,
                "rejected": 1,
                "approve_ratio": 0.875,
                # Columns the statement does not select: a row that held them must not
                # carry them into the brief.
                "memory_key": DRAFT_KEY,
                "proposed_value": f"{TERM} is the revenue kept from a cohort.",
            }
        ]

    async def open_summary(self, org: str, namespace: str) -> tuple[int, datetime | None]:
        self._read("stale", org, namespace)
        return self.stale.get(namespace, (0, None))

    async def drafts_waiting(
        self, org: str, namespaces: list[str], **_: Any
    ) -> dict[str, OpenCounts]:
        (namespace,) = namespaces
        self._read("document_drafts", org, namespace)
        held = self.document_drafts.get(namespace)
        return {namespace: OpenCounts(held[0], 0, held[1])} if held else {}

    async def deployment_on(self, org: str = "", namespace: str = "") -> bool:
        return self.worker_on

    async def mode_on(self, org: str, namespace: str) -> bool:
        self._read("mode", org, namespace)
        return namespace not in self.mode_off

    async def stored_days(
        self, org: str, namespace: str, *, since: Any, limit: int, shown_worklist: Any = None
    ) -> list[dict[str, Any]]:
        self._read("findings", org, namespace)
        # The newest row, however old, with no key hidden.
        assert (since, limit, shown_worklist) == (NOW.date() - timedelta(days=400), 1, None)
        row = self.findings.get(namespace)
        return [row] if row else []

    async def attached(self, org: str, namespace: str, cap: int) -> list[dict[str, Any]]:
        self._read("checks", org, namespace)
        return await self.checks.attached(org, namespace, cap)

    async def fleet_at(self, _ch: object, migration: int) -> bool:
        return self.checks.fleet >= migration

    async def assigned_in(
        self, org: str, namespaces: list[str], *, limit: int, ch: Any = None
    ) -> list[AssignedStamp]:
        found = []
        for namespace in namespaces:
            self._read("sources", org, namespace)
            for name, _verified in self.sources.get(namespace, []):
                source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{name}"))
                found.append(AssignedStamp(namespace, name, source_id, AT - timedelta(days=30)))
        return found[:limit]

    async def read_states_of(
        self, org: str, sources: dict[tuple[str, str], str], *, ch: Any = None
    ) -> dict[tuple[str, str], dict[str, str]]:
        assert org == ORG
        verified = {(ns, name): ago for ns, held in self.sources.items() for name, ago in held}
        return {
            key: {
                "state_value": "",
                # A field the stamp read does not take: it must not reach the brief.
                "detail": json.dumps(
                    {"verified_at": (AT - verified[key]).isoformat(), "title": COPY_TITLE}
                ),
            }
            for key in sources
        }

    def check(self, key: str, outcome: str = "", *, edited: bool = False, **columns: Any) -> None:
        """An attached check of the shared memory `key` of `team`: its newest result
        when `outcome` is given, and the memory rewritten since when `edited`."""
        definition = self.checks.define(key)
        if outcome:
            self.checks.result(definition, at=T0, outcome=outcome, **columns)
        sha = OTHER_SHA if edited else SHA
        self.checks.memory[("-", key)] = Head(content_sha256=sha, version=7)

    def brief(self, namespace: str) -> dict[str, Any]:
        (task,) = self.land.tasks(namespace)
        brief: dict[str, Any] = json.loads(task["brief"])
        return brief


@pytest.fixture
def counted(land: Field, monkeypatch: pytest.MonkeyPatch) -> Iterator[Counted]:  # noqa: F811
    held = Counted(land)
    monkeypatch.setattr(app, "waiting", _WAITING)
    monkeypatch.setattr(app.curator_store, "proposal_queue", held.proposal_queue)
    monkeypatch.setattr(app, "open_report_counts", held.open_report_counts)
    monkeypatch.setattr(app.learnings, "quality_by_namespace", held.quality_by_namespace)
    monkeypatch.setattr(marks_read.document_marks, "open_summary", held.open_summary)
    monkeypatch.setattr(app.draft_reads.store, "open_counts", held.drafts_waiting)
    monkeypatch.setattr(finding_counts.curator_gates, "deployment_on", held.deployment_on)
    monkeypatch.setattr(finding_counts.curator_gates, "mode_on", held.mode_on)
    monkeypatch.setattr(finding_counts.store, "stored_days", held.stored_days)
    # The table starts empty: a test attaches the checks it reads.
    held.checks.rows.clear()
    monkeypatch.setattr(schema_checks.store, "attached", held.attached)
    monkeypatch.setattr(schema_checks, "stewardship_heads", held.checks.stewardship_heads)
    monkeypatch.setattr(schema_checks.document_reads, "document_heads", held.checks.document_heads)
    monkeypatch.setattr(schema_checks, "get_client", lambda: object())
    monkeypatch.setattr("server.auth.machines.fleet_at", held.fleet_at)
    # The stamp read answers from `sources`, and no test reads another's kept stamps.
    monkeypatch.setattr(copy_freshness.store, "assigned_in", held.assigned_in)
    monkeypatch.setattr(copy_freshness.store, "read_states_of", held.read_states_of)
    copy_freshness.reset()
    yield held
    copy_freshness.reset()


def _stored(
    counts: dict[str, int], severity: dict[str, str], computed_at: datetime = NOW
) -> dict[str, Any]:
    """A stored day as `store.finding_counts.stored_days` answers it: `counts` holds the
    keys counted above zero and `ran` every key counted."""
    return {
        "day": computed_at.date(),
        "computed_at": computed_at,
        "complete": 1,
        "counts": {key: n for key, n in counts.items() if n > 0},
        "ran": sorted(counts),
        "severity": severity,
        "rule_versions": dict.fromkeys(counts, 1),
        "rules_skipped": [],
        "rose": [],
        "rule_changed": [],
        "not_run": [],
        "not_shown": [],
    }


def _folded(found: Counts) -> dict[str, Any]:
    """The stored day of a pass's fold."""
    return _stored(found.counts, found.severity)


async def test_a_proposal_waiting_15_days_alone_posts(counted: Counted) -> None:
    """Fails when the oldest pending proposal's days cause no post, or the brief lacks
    the count or the days."""
    await counted.land.add("team", SETTLED)
    counted.proposals["team"] = (4, 15)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "proposals_pending": 4, "proposals_oldest_days": 15}
    assert brief["objective"] == "Waiting in team: 4 pending proposals (oldest 15 days)."
    assert (brief["accounts"], brief["responsible"]) == ([], [])


async def test_a_proposal_waiting_3_days_alone_posts_nothing(counted: Counted) -> None:
    """Fails when a pending proposal posts by its count, or before the oldest has
    waited the days a review is due in."""
    assert rules.TRIGGERS["proposals_oldest_days"] == DUE_WINDOW_DAYS == 14
    assert "proposals_pending" not in rules.TRIGGERS
    await counted.land.add("team", SETTLED)
    for days in (3, 13):
        counted.proposals["team"] = (40, days)
        assert (await counted.land.run())[0] == _outcome(namespaces=1)
    assert counted.land.tasks() == []
    counted.proposals["team"] = (40, 14)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)


async def test_an_open_report_alone_posts(counted: Counted) -> None:
    """Fails when open reports are not counted, or one of them causes no post."""
    await counted.land.add("quiet", SETTLED)
    await counted.land.add("team", SETTLED)
    counted.reports["team"] = (0, 1, 0)
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1)
    assert [t["namespace"] for t in counted.land.tasks()] == ["team"]
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "reports_open": 1}
    assert brief["objective"] == "Waiting in team: 1 open report."


async def test_reports_open_sums_the_three_kinds(counted: Counted) -> None:
    """Fails when a kind of report is left out of the count."""
    counted.reports["team"] = (1, 2, 4)
    assert (await app.waiting(ORG, "team", NOW))["reports_open"] == 7


async def test_a_pending_draft_alone_posts_and_only_its_count_is_sent(counted: Counted) -> None:
    """Fails when a draft's term or key reaches the task, when the read counts no
    private kind or leaves the namespace's scope, or when a draft causes no post."""
    await counted.land.add("team", SETTLED)
    counted.drafts["team"] = 2
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    (task,) = counted.land.tasks("team")
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "drafts_pending": 2}
    assert brief["objective"] == "Waiting in team: 2 drafts to review."
    stored = json.dumps(task, default=str)
    assert TERM not in stored and DRAFT_KEY not in stored
    # Every private kind, of this namespace alone, with no kind withheld: the pass
    # reads as the namespace's admin lists.
    ((where, params, private_namespaces),) = counted.asked
    assert "org = {org:String} AND namespace = {ns:String}" in where
    assert "source_kind IN {kinds:Array(String)}" in where
    # A draft a redaction blanked is not open for review.
    assert "proposed_value != ''" in where
    assert params == {"org": ORG, "ns": "team", "kinds": list(PRIVATE_CANDIDATE_KINDS)}
    assert private_namespaces is None
    assert {"knowledge_gap", "query_history", "curator_draft"} == set(PRIVATE_CANDIDATE_KINDS)


@pytest.mark.parametrize("read", ["proposals", "reports", "drafts", "checks", "sources", "stale"])
async def test_a_count_that_cannot_be_read_skips_the_namespace(counted: Counted, read: str) -> None:
    """Fails when a task is posted from the counts that were read, or when one
    namespace's failed read stops the namespaces after it."""
    for namespace in ("broken", "team"):
        await counted.land.add(namespace, SETTLED)
        counted.reports[namespace] = (1, 0, 0)
        counted.drafts[namespace] = 3
        counted.proposals[namespace] = (2, 20)
    counted.broken = (read, "broken")
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1, failed=1)
    assert [t["namespace"] for t in counted.land.tasks()] == ["team"]
    # A later pass reads the namespace again, and posts once the read answers.
    counted.broken = ("", "")
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1)
    assert sorted(t["namespace"] for t in counted.land.tasks()) == ["broken", "team"]


async def test_a_restricted_namespace_reads_the_counts_after_the_audit_row(
    counted: Counted,
) -> None:
    """Fails when a count of a restricted namespace is read before the worker-access
    audit row is written, or is read at all when the row is not."""
    await counted.land.add("vault", SETTLED)
    counted.land.served["vault"] = "restricted"
    counted.reports["vault"] = (1, 0, 0)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    reads = counted.land.reads()
    assert reads[:2] == ["audit:vault", "attention:vault"]
    assert sorted(reads[2:]) == [
        "checks:vault",
        "document_drafts:vault",
        "drafts:vault",
        "proposals:vault",
        "reports:vault",
        "sources:vault",
        "stale:vault",
    ]

    await counted.land.add("vault-2", SETTLED)
    counted.land.served["vault-2"] = "restricted"
    counted.land.audit_fails = True
    counted.land.log.clear()
    assert (await counted.land.run())[0] == _outcome(namespaces=2, failed=2)
    assert counted.land.reads() == []


async def test_an_empty_namespace_counts_five_zeros_and_posts_by_the_reviews_alone(
    counted: Counted,
) -> None:
    """Fails when a namespace with no proposal, report, draft or schema check posts by
    its counts, or its brief leaves a zero out."""
    await counted.land.add("quiet", SETTLED)
    await counted.land.add("team")
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1)
    brief = counted.brief("team")
    assert brief["waiting"] == ZEROS
    assert brief["objective"] == "Waiting in team: 2 overdue."


def test_the_objective_names_each_count_above_zero() -> None:
    """Fails when a count above zero has no clause, a zero has one, the clauses come
    before the review clauses, or the oldest proposal's days get a clause of their own."""
    waiting = {
        "proposals_pending": 4,
        "proposals_oldest_days": 15,
        "reports_open": 1,
        "drafts_pending": 2,
    }
    assert rules.objective("team", {"overdue": 3, "current": 9}, 1, waiting) == (
        "Waiting in team: 3 overdue, 1 with nobody to act, "
        "4 pending proposals (oldest 15 days), 1 open report, 2 drafts to review."
    )
    one = {"proposals_pending": 1, "proposals_oldest_days": 1, "reports_open": 2}
    assert rules.objective("team", {}, 0, {**ZEROS, **one}) == (
        "Waiting in team: 1 pending proposal (oldest 1 day), 2 open reports."
    )
    # A proposal filed today has waited no whole day.
    today = {**ZEROS, "proposals_pending": 2, "drafts_pending": 1}
    assert rules.objective("team", {"due": 1}, 0, today) == (
        "Waiting in team: 1 due soon, 2 pending proposals, 1 draft to review."
    )
    counted = set(ZEROS) | {"audit_critical", "validate_errors", "document_drafts_oldest_days"}
    assert set(rules.WAITING_WORDS) | set(rules.OLDEST.values()) == counted


def test_an_unknown_key_is_written_by_its_name() -> None:
    """Fails when a key the module has no clause for is dropped from the objective or
    needs an edit there to be read."""
    waiting = {**ZEROS, "reports_open": 1, "checks_failed": 3, "sources_unreachable": 0}
    assert rules.objective("team", {}, 0, waiting) == (
        "Waiting in team: 1 open report, 3 checks failed."
    )
    brief = rules.brief(
        "team",
        "2026-W11",
        by_state={},
        nobody_to_act=0,
        should_act={},
        waiting=waiting,
        public_base_url="https://loom.example.com",
    )
    assert brief["waiting"] == dict(sorted(waiting.items()))


# ---- the newest stored finding counts -------------------------------------------------

FINDING_KEYS = ("audit_critical", "validate_errors", "findings_not_stored")


async def test_a_critical_audit_finding_joins_the_weekly_task_and_causes_a_post(
    counted: Counted,
) -> None:
    """Fails when a critical audit finding has no trigger, is not counted, or has no
    clause in the objective."""
    assert rules.TRIGGERS["audit_critical"] == 1
    await counted.land.add("team", SETTLED)
    counted.worker_on = True
    counted.findings["team"] = _stored(
        {"audit.exact_key_store": 9000, "audit.hash_keys": 4},
        {"audit.exact_key_store": "critical", "audit.hash_keys": "warning"},
    )
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "audit_critical": 1, "findings_not_stored": 0}
    assert brief["objective"] == "Waiting in team: 1 critical audit finding."


async def test_a_validation_error_joins_the_weekly_task(counted: Counted) -> None:
    """Fails when the rows flagged by error checks are not summed, or cause no post."""
    assert rules.TRIGGERS["validate_errors"] == 1
    await counted.land.add("team", SETTLED)
    counted.worker_on = True
    counted.findings["team"] = _stored(
        {"validate.orphan_vectors": 2, "validate.divergent_status": 3, "validate.aged": 8},
        {
            "validate.orphan_vectors": "error",
            "validate.divergent_status": "error",
            "validate.aged": "warning",
        },
    )
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "validate_errors": 5, "findings_not_stored": 0}
    assert brief["objective"] == "Waiting in team: 5 validation errors."


async def test_a_row_older_than_two_cadences_is_not_read_and_the_task_says_findings_are_not_stored(
    counted: Counted,
) -> None:
    """Fails when an old row's counts are sent as today's, or when counts that stopped
    being stored cause no post."""
    assert rules.TRIGGERS["findings_not_stored"] == 1
    cadence = timedelta(seconds=settings.curator_cadence_seconds)
    await counted.land.add("team", SETTLED)
    counted.worker_on = True
    critical = ({"audit.exact_key_store": 9000}, {"audit.exact_key_store": "critical"})
    counted.findings["team"] = _stored(*critical, computed_at=NOW - 3 * cadence)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "findings_not_stored": 1}
    assert brief["objective"] == "Waiting in team: daily findings are no longer stored."
    # A row just inside two cadences is today's.
    counted.findings["team"] = _stored(*critical, computed_at=NOW - 2 * cadence)
    fresh = await app.waiting(ORG, "team", NOW)
    assert (fresh["findings_not_stored"], fresh["audit_critical"]) == (0, 1)


async def test_a_namespace_that_stores_no_findings_gets_no_findings_key(counted: Counted) -> None:
    """Fails when a namespace whose counts are not meant to be stored is told that they
    stopped, or when its stored row is read at all."""
    await counted.land.add("team", SETTLED)
    old = NOW - timedelta(days=30)
    counted.findings["team"] = _stored({"audit.a": 1}, {"audit.a": "critical"}, computed_at=old)
    # The worker off, then the worker on and the namespace's mode off.
    for worker_on, mode_off in ((False, set[str]()), (True, {"team"})):
        counted.worker_on, counted.mode_off = worker_on, mode_off
        assert await app.waiting(ORG, "team", NOW) == ZEROS
        assert (await counted.land.run())[0] == _outcome(namespaces=1)
    assert "findings:team" not in counted.land.log
    assert counted.land.tasks() == []


async def test_a_namespace_that_never_stored_a_count_gets_no_findings_key(
    counted: Counted,
) -> None:
    """Fails when a namespace is told its counts stopped before the first pass stored
    one."""
    await counted.land.add("team", SETTLED)
    counted.worker_on = True
    assert await app.waiting(ORG, "team", NOW) == ZEROS
    assert (await counted.land.run())[0] == _outcome(namespaces=1)
    assert "findings:team" in counted.land.log
    assert counted.land.tasks() == []


async def test_a_warning_or_a_worklist_kind_causes_no_post(counted: Counted) -> None:
    """Fails when a warning, an info finding or a worklist kind's count is read into
    either number."""
    await counted.land.add("team", SETTLED)
    counted.worker_on = True
    counted.findings["team"] = _stored(
        {"audit.hash_keys": 700, "validate.aged": 900, "worklist.proposal": 5000},
        {"audit.hash_keys": "warning", "validate.aged": "warning"},
    )
    zeros = {"audit_critical": 0, "validate_errors": 0, "findings_not_stored": 0}
    assert await app.waiting(ORG, "team", NOW) == {**ZEROS, **zeros}
    assert (await counted.land.run())[0] == _outcome(namespaces=1)
    assert counted.land.tasks() == []


async def test_a_report_that_did_not_run_leaves_its_key_out(counted: Counted) -> None:
    """Fails when a report that did not run in the pass is sent as a zero."""
    counted.worker_on = True
    counted.findings["team"] = _stored({"validate.orphan_vectors": 0}, {})
    found = await app.waiting(ORG, "team", NOW)
    assert "audit_critical" not in found
    assert (found["validate_errors"], found["findings_not_stored"]) == (0, 0)
    counted.findings["team"] = _stored({"audit.hash_keys": 0}, {"audit.hash_keys": "info"})
    found = await app.waiting(ORG, "team", NOW)
    assert "validate_errors" not in found and found["audit_critical"] == 0


async def test_the_counts_equal_the_reports_own_summary_numbers(counted: Counted) -> None:
    """Fails when the alert counts by a rule of its own: the numbers are the `criticals`
    of the usage report and the `errors` of the integrity report the pass folded."""
    audit = audit_answer(counts={"exact_key_store": 9, "hash_keys": 3, "index_backlog": 0})
    for finding in audit.findings[:2]:
        finding.severity = "critical"
    audit.criticals = sum(1 for f in audit.findings if f.severity == "critical")
    validate = validate_answer(counts={"orphan_vectors": 2, "divergent_status": 3, "aged": 0})
    assert (audit.criticals, validate.errors) == (2, 5)
    counted.worker_on = True
    counted.findings["team"] = _folded(finding_counts.fold(audit, validate, None, None))
    found = await app.waiting(ORG, "team", NOW)
    assert found["audit_critical"] == audit.criticals
    assert found["validate_errors"] == validate.errors


def test_the_objective_words_one_and_many_and_keeps_the_order() -> None:
    """Fails when a finding clause is worded by its key's name, comes before the clauses
    of the other counts, or a zero has one."""
    many = {
        **ZEROS,
        "findings_not_stored": 1,
        "validate_errors": 4,
        "audit_critical": 2,
        "reports_open": 1,
        "checks_failed": 3,
    }
    assert rules.objective("team", {"overdue": 1}, 0, many) == (
        "Waiting in team: 1 overdue, 1 open report, 2 critical audit findings, "
        "4 validation errors, daily findings are no longer stored, 3 checks failed."
    )
    one = {**ZEROS, "audit_critical": 1, "validate_errors": 1, "findings_not_stored": 0}
    assert rules.objective("team", {}, 0, one) == (
        "Waiting in team: 1 critical audit finding, 1 validation error."
    )
    assert not rules.anything_waits({}, 0, {**ZEROS, **dict.fromkeys(FINDING_KEYS, 0)})
    for key in FINDING_KEYS:
        assert rules.anything_waits({}, 0, {**ZEROS, key: 1}), key


@pytest.mark.parametrize("read", ["mode", "findings"])
async def test_a_failed_read_of_the_stored_counts_skips_the_namespace_for_the_pass(
    counted: Counted, read: str
) -> None:
    """Fails when a mode or a stored row that cannot be read is swallowed into a zero,
    or stops the namespaces after it."""
    counted.worker_on = True
    for namespace in ("broken", "team"):
        await counted.land.add(namespace, SETTLED)
        counted.findings[namespace] = _stored({"audit.a": 1}, {"audit.a": "critical"})
    counted.broken = (read, "broken")
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1, failed=1)
    assert [t["namespace"] for t in counted.land.tasks()] == ["team"]


# ---- the schema checks that failed or went out of date --------------------------------

CLAUSE = "schema check failed or went out of date"


async def _listed(namespace: str = "team") -> dict[str, int]:
    """The `counts.by_state` of `knowledge.schema_checks.list` for a reader."""
    with acting_as(principal("viewer", namespaces=(namespace,))):
        out = await schema_checks.handle_schema_checks_list(
            SchemaCheckListInput(org=ORG, namespace=namespace)
        )
    return out.counts.by_state


async def test_a_drifted_check_alone_posts(counted: Counted) -> None:
    """Fails when the key has no trigger, the count is not read, or the objective has
    no clause for it."""
    assert rules.TRIGGERS["schema_checks_failing"] == 1
    await counted.land.add("team", SETTLED)
    counted.check("recipes/orders", "drift")
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "schema_checks_failing": 1}
    assert brief["objective"] == f"Waiting in team: 1 {CLAUSE}."
    # The task holds the number alone: no key of a checked item and no source name.
    stored = json.dumps(counted.land.tasks("team"), default=str)
    assert "recipes/orders" not in stored and "warehouse" not in stored


async def test_a_passed_check_posts_nothing(counted: Counted) -> None:
    """Fails when a check that passed, or one never run, is counted or causes a post."""
    await counted.land.add("team", SETTLED)
    counted.check("recipes/orders", "passed")
    counted.check("recipes/never")
    assert await _listed() == {"passed": 1, "never_run": 1}
    assert await app.waiting(ORG, "team", NOW) == ZEROS
    assert (await counted.land.run())[0] == _outcome(namespaces=1)
    assert counted.land.tasks() == []


async def test_the_count_equals_the_lists_three_states(counted: Counted) -> None:
    """Fails when the count is derived apart from the list, or counts another set of
    states than `drift`, `unable` and `out_of_date`."""
    counted.check("recipes/passed", "passed")
    counted.check("recipes/never")
    counted.check("recipes/drift", "drift")
    counted.check("recipes/unable", "unable", reason="access_refused")
    counted.check("recipes/edited", "passed", edited=True)
    counted.checks.define("recipes/gone")
    by_state = await _listed()
    states = ("passed", "never_run", "drift", "unable", "out_of_date", "missing")
    assert by_state == dict.fromkeys(states, 1)
    assert schema_checks.FAILING_STATES == {"drift", "unable", "out_of_date"}
    failing = await schema_checks.failing_count(ORG, "team")
    assert failing == 3 == sum(by_state[state] for state in schema_checks.FAILING_STATES)
    assert (await app.waiting(ORG, "team", NOW))["schema_checks_failing"] == 3


async def test_a_missing_target_is_not_counted(counted: Counted) -> None:
    """Fails when a check whose target is gone is counted, or causes a post."""
    await counted.land.add("team", SETTLED)
    counted.checks.define("recipes/gone")
    assert await _listed() == {"missing": 1}
    assert await schema_checks.failing_count(ORG, "team") == 0
    assert (await counted.land.run())[0] == _outcome(namespaces=1)
    assert counted.land.tasks() == []


async def test_an_older_replica_leaves_the_key_out(counted: Counted) -> None:
    """Fails when an unfinished rollout of the check table raises, reads the table, or
    is sent as a zero; the other counts still decide the post."""
    await counted.land.add("team", SETTLED)
    counted.check("recipes/orders", "drift")
    counted.checks.fleet = schema_checks.SCHEMA_CHECKS_MIGRATION - 1
    assert await schema_checks.failing_count(ORG, "team") is None
    known = {key: n for key, n in ZEROS.items() if key != "schema_checks_failing"}
    assert await app.waiting(ORG, "team", NOW) == known
    assert "checks:team" not in counted.land.log
    assert (await counted.land.run())[0] == _outcome(namespaces=1)
    counted.reports["team"] = (1, 0, 0)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    assert counted.brief("team")["waiting"] == {**known, "reports_open": 1}


async def test_a_namespace_with_no_check_reads_no_head(counted: Counted) -> None:
    """Fails when a namespace with no attached check reads a head, or its map lacks
    the zero."""
    counted.check("recipes/orders", "drift")
    assert (await app.waiting(ORG, "quiet", NOW))["schema_checks_failing"] == 0
    assert "checks:quiet" in counted.land.log and "head" not in counted.checks.calls
    # The namespace that holds a check reads its target's head.
    assert (await app.waiting(ORG, "team", NOW))["schema_checks_failing"] == 1
    assert counted.checks.calls.count("head") == 1


async def test_an_unread_check_count_skips_only_that_namespace(counted: Counted) -> None:
    """Fails when a derivation that raises is swallowed into a zero, so the namespace
    is posted from its other counts, or stops the namespaces after it."""
    for namespace in ("broken", "team"):
        await counted.land.add(namespace, SETTLED)
        counted.reports[namespace] = (1, 0, 0)
    counted.check("recipes/orders", "drift")
    counted.broken = ("checks", "broken")
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1, failed=1)
    assert [t["namespace"] for t in counted.land.tasks()] == ["team"]
    assert counted.brief("team")["waiting"]["schema_checks_failing"] == 1
    # A head ClickHouse trails raises as well. `broken`, read again, is posted; the
    # turn of `team`, whose open reminder has it derived again, ends at the head.
    counted.broken = ("", "")
    counted.checks.trailing = True
    with pytest.raises(OverloadedError):
        await app.waiting(ORG, "team", NOW)
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1, failed=1)
    assert sorted(t["namespace"] for t in counted.land.tasks()) == ["broken", "team"]


async def test_two_failing_checks_read_in_the_plural(counted: Counted) -> None:
    """Fails when two failing checks are worded as one, the clause comes before the
    clauses of the other counts, or a zero has one."""
    await counted.land.add("team", SETTLED)
    counted.check("recipes/orders", "drift")
    counted.check("recipes/users", "unable", reason="access_refused")
    counted.reports["team"] = (1, 0, 0)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    assert counted.brief("team")["objective"] == (
        "Waiting in team: 1 open report, 2 schema checks failed or went out of date."
    )
    quiet = {**ZEROS, "reports_open": 1}
    assert rules.objective("team", {}, 0, quiet) == "Waiting in team: 1 open report."


# ---- the assigned sources whose copies are withheld -----------------------------------

MAX_AGE = timedelta(seconds=settings.knowledge_source_worker_copy_max_age_seconds)


def _delete_at(verified: timedelta) -> int:
    """The epoch second at which the copies of a source verified `verified` ago are due
    for deletion."""
    return int((AT - verified + MAX_AGE).timestamp())


async def test_one_withheld_source_alone_posts(counted: Counted) -> None:
    """Fails when the key has no trigger, the count or the deletion time is not read,
    or the brief lacks either."""
    assert rules.TRIGGERS["sources_withheld"] == 1
    await counted.land.add("quiet", SETTLED)
    await counted.land.add("team", SETTLED)
    counted.sources["quiet"] = [("wiki", timedelta(hours=1))]
    counted.sources["team"] = [("wiki", timedelta(hours=1)), ("handbook", timedelta(days=2))]
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1)
    assert [t["namespace"] for t in counted.land.tasks()] == ["team"]
    brief = counted.brief("team")
    due = _delete_at(timedelta(days=2))
    assert brief["waiting"] == {**ZEROS, "sources_withheld": 1, "sources_delete_at": due}
    assert brief["objective"] == (
        "Waiting in team: 1 source with withheld copies (first deletion due 2026-03-16)."
    )
    # A namespace with no withheld source holds neither key.
    assert await app.waiting(ORG, "quiet", NOW) == ZEROS


async def test_the_deletion_date_alone_causes_nothing(land: Field) -> None:  # noqa: F811
    """Fails when a deletion time with no count posts a task: the time has no trigger,
    and an epoch second is far above any count's."""
    assert "sources_delete_at" not in rules.TRIGGERS
    await land.add("team", SETTLED)
    land.waiting = {"sources_delete_at": _delete_at(timedelta(days=2))}
    assert not rules.anything_waits({}, 0, land.waiting)
    assert (await land.run())[0] == _outcome(namespaces=1)
    assert land.tasks() == []
    land.waiting = {**land.waiting, "sources_withheld": 1}
    assert (await land.run())[0] == _outcome(namespaces=1, posted=1)


def test_the_objective_folds_the_date_into_the_sources_clause() -> None:
    """Fails when the deletion time is written as a count, gets a clause of its own, is
    not a UTC calendar date, or when two sources are worded as one."""
    due = int(datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC).timestamp())
    one = rules.objective("team", {}, 0, {"sources_withheld": 1, "sources_delete_at": due})
    assert one == "Waiting in team: 1 source with withheld copies (first deletion due 2026-12-14)."
    assert str(due) not in one and "sources delete at" not in one
    many = {
        **ZEROS,
        "reports_open": 1,
        "findings_not_stored": 1,
        "sources_withheld": 2,
        "sources_delete_at": due + 1,
        "checks_failed": 3,
    }
    # After the clauses of the other counts and the flag, before a key with no words.
    assert rules.objective("team", {"overdue": 1}, 0, many) == (
        "Waiting in team: 1 overdue, 1 open report, daily findings are no longer stored, "
        "2 sources with withheld copies (first deletion due 2026-12-15), 3 checks failed."
    )
    # A count without its time has no brackets, and a time without a count no clause.
    assert rules.objective("team", {"due": 1}, 0, {"sources_withheld": 3}) == (
        "Waiting in team: 1 due soon, 3 sources with withheld copies."
    )
    alone = {"reports_open": 1, "sources_withheld": 0, "sources_delete_at": due}
    assert rules.objective("team", {}, 0, alone) == "Waiting in team: 1 open report."


async def test_the_brief_holds_no_source_name(counted: Counted) -> None:
    """Fails when a source's name, or a text its sync state holds, reaches the task:
    the task holds a count and a time."""
    await counted.land.add("team", SETTLED)
    counted.sources["team"] = [
        (SOURCE_NAME, timedelta(days=3)),
        ("handbook", timedelta(days=2)),
    ]
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    due = _delete_at(timedelta(days=3))
    withheld = {"sources_withheld": 2, "sources_delete_at": due}
    assert counted.brief("team")["waiting"] == {**ZEROS, **withheld}
    stored = json.dumps(counted.land.tasks("team"), default=str)
    for held in (SOURCE_NAME, COPY_TITLE, "handbook", "source-doc:"):
        assert held not in stored, held
    # The source's id is not in the row either.
    source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"team/{SOURCE_NAME}"))
    assert source_id not in stored


async def test_stale_sections_counted_with_oldest_days(counted: Counted) -> None:
    """Fails when the open marks are not counted, or the oldest alarm's whole days are
    read off another clock than the pass's."""
    counted.stale["team"] = (3, NOW - timedelta(days=5, hours=23))
    counted.stale["quiet"] = (2, None)  # every open part back to the text: no alarm
    assert await app.waiting(ORG, "team", NOW) == {
        **ZEROS,
        "stale_sections": 3,
        "stale_sections_oldest_days": 5,
    }
    assert await app.waiting(ORG, "quiet", NOW) == {**ZEROS, "stale_sections": 2}


async def test_document_drafts_pending_posts_with_the_oldest_age(counted: Counted) -> None:
    """Fails when the agents' document drafts waiting for a person are not counted, one
    alone does not post, their oldest's whole days are read off another clock than the
    pass's, or the objective does not word them with that age."""
    counted.document_drafts["team"] = (2, NOW - timedelta(days=3, hours=23))
    counted.document_drafts["fresh"] = (1, NOW - timedelta(hours=5))
    waiting = await app.waiting(ORG, "team", NOW)
    assert waiting == {
        **ZEROS,
        "document_drafts_pending": 2,
        "document_drafts_oldest_days": 3,
    }
    assert rules.anything_waits({}, 0, waiting)
    assert rules.objective("team", {}, 0, waiting) == (
        "Waiting in team: 2 document drafts to review (oldest 3 days)."
    )
    # Under a day old: no age key, and the count alone posts.
    fresh = await app.waiting(ORG, "fresh", NOW)
    assert fresh == {**ZEROS, "document_drafts_pending": 1}
    assert rules.anything_waits({}, 0, fresh)
    assert rules.objective("team", {}, 0, fresh) == ("Waiting in team: 1 document draft to review.")
    assert await app.waiting(ORG, "quiet", NOW) == ZEROS


async def test_oldest_mark_of_14_days_triggers(counted: Counted) -> None:
    """Fails when an open mark that has alarmed for 14 days does not post alone, or one of
    13 days does."""
    counted.stale["team"] = (1, NOW - timedelta(days=13, hours=23))
    assert not rules.anything_waits({}, 0, await app.waiting(ORG, "team", NOW))
    counted.stale["team"] = (1, NOW - timedelta(days=14))
    assert rules.anything_waits({}, 0, await app.waiting(ORG, "team", NOW))


def test_objective_words_stale_sections() -> None:
    """Fails when the open marks are worded as possibly stale (moved code and labelled
    body changes are counted too), or their oldest days get a clause of their own."""
    waiting = {**ZEROS, "stale_sections": 4, "stale_sections_oldest_days": 15}
    assert rules.objective("team", {}, 0, waiting) == (
        "Waiting in team: 4 document sections to recheck (oldest 15 days)."
    )
    one = {**ZEROS, "drafts_pending": 1, "stale_sections": 1, "stale_sections_oldest_days": 0}
    assert rules.objective("team", {}, 0, one) == (
        "Waiting in team: 1 draft to review, 1 document section to recheck."
    )
