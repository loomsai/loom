"""The finding counts a curator pass stores: what the fold keeps of the four reports'
answers, and the row it becomes.

The fold is pure, so each test gives it answers built here: a usage report and an
integrity report with samples and evidence, a worklist read with rows and entries, and a
document check with sections.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from server.identity.api.models_findings import FindingEvidence, ReportCoverage
from server.identity.api.models_namespace_catalog import (
    NamespaceAuditFinding,
    NamespaceAuditOutput,
    NamespaceAuditSummary,
    NamespaceValidateOutput,
    _NamespaceValidateFinding,
)
from server.knowledge.api.models_inspect import DocumentFinding, FindingSection
from server.knowledge.app.document_checks import DocumentChecks
from server.memory.app.finding_counts import fold
from server.memory.domain import curator as codes
from server.memory.domain.worklist import Counted, Entry, Kind, Listed, NotListed, Waiting
from server.memory.store import finding_counts as store

ORG = "o"
AT = datetime(2031, 5, 4, 3, 2, 1)
# What no stored row may hold: a key, a sample's text, a user, an agent, a reason.
SECRETS = ("customer-key-1", "alice@example.com", "agent-seven", "why this row waits")
_KEY, _USER, _AGENT, _REASON = SECRETS

_CONTRACT: dict[str, Any] = {
    "kind": "usage_heuristic",
    "sample_limit": 5,
    "samples_complete": True,
    "exceptions": _REASON,
    "uncertainty": _REASON,
}
_EVIDENCE = FindingEvidence(
    memory_key=_KEY,
    memory_id="00000000-0000-0000-0000-000000000001",
    version=3,
    content_sha256="ab" * 32,
    agent=_AGENT,
    user_id=_USER,
    session_id="s1",
    memory_type="fact",
    source_class="user",
    updated_at=AT,
)

# An admin kind: a caller below admin is not told its count.
ADMIN_KIND = Kind("open_report", _REASON, "knowledge.reports.resolve", "admin", False, "admin", 4)
ROW_KIND = Kind("conflict", _REASON, "conflicts.resolve", "admin", rule_version=2)


def audit_answer(
    namespace: str = "team",
    *,
    counts: dict[str, int] | None = None,
    skipped: tuple[str, ...] = (),
) -> NamespaceAuditOutput:
    """A usage report whose findings carry samples and evidence. `counts`: each code
    that ran with its count; `skipped`: the rules that did not run."""
    counts = {"object_store": 7, "index_backlog": 0} if counts is None else counts
    findings = [
        NamespaceAuditFinding(
            code=code,
            severity="warning" if count else "info",
            count=count,
            share=0.5,
            samples=[{"memory_key": _KEY, "user_id": _USER}],
            detail=_REASON,
            remedy=_REASON,
            rule_version=2,
            source_op="namespace.audit",
            evidence=[_EVIDENCE],
            **_CONTRACT,
        )
        for code, count in counts.items()
    ]
    return NamespaceAuditOutput(
        org=ORG,
        namespace=namespace,
        computed_at=AT,
        window_seconds=7 * 86400,
        summary=NamespaceAuditSummary(live_rows=10),
        findings=findings,
        skipped=[f"{name}: RuntimeError" for name in skipped],
        coverage=ReportCoverage(
            rules_run=["summary", *counts], rules_skipped=list(skipped), complete=not skipped
        ),
        healthy=True,
        criticals=0,
        warnings=sum(1 for c in counts.values() if c),
        infos=sum(1 for c in counts.values() if not c),
    )


def validate_answer(
    namespace: str = "team",
    *,
    counts: dict[str, int] | None = None,
    skipped: tuple[str, ...] = (),
) -> NamespaceValidateOutput:
    """An integrity report, as `audit_answer`."""
    counts = {"orphan_vectors": 2, "expired_live": 0} if counts is None else counts
    findings = [
        _NamespaceValidateFinding(
            check=check,
            severity="error" if count else "info",
            count=count,
            samples=[{"memory_key": _KEY, "agent": _AGENT}],
            detail=_REASON,
            rule_version=3,
            source_op="namespace.validate",
            evidence=[_EVIDENCE],
            **_CONTRACT,
        )
        for check, count in counts.items()
    ]
    return NamespaceValidateOutput(
        org=ORG,
        namespace=namespace,
        healthy=not any(counts.values()),
        errors=sum(counts.values()),
        warnings=0,
        infos=0,
        findings=findings,
        skipped=[f"{name}: RuntimeError" for name in skipped],
        coverage=ReportCoverage(
            rules_run=[*counts, "evidence"], rules_skipped=list(skipped), complete=not skipped
        ),
        checked_at=AT,
    )


def waiting_answer(*, unavailable: tuple[str, ...] = (), listed: bool = False) -> Waiting:
    """A worklist read as an admin: a row kind and an admin kind counted, the second at
    its scan cap, and each kind of `unavailable` not read. `listed`: the read also
    lists a row and an entry, as one that names kinds does."""
    row = Listed(
        ROW_KIND.kind,
        _KEY,
        "id-1",
        3,
        _AGENT,
        _USER,
        "s1",
        "user",
        "low",
        AT,
        _USER,
        AT,
        9,
        2,
        AT,
        1,
        0,
    )
    entry = Entry(ADMIN_KIND.kind, "report", _KEY, _AGENT, "ref-1", None, "open", _REASON, AT)
    return Waiting(
        kinds=[Counted(ROW_KIND, 5, False), Counted(ADMIN_KIND, 1000, True)],
        items=[row] if listed else [],
        entries=[entry] if listed else [],
        not_listed=[NotListed(kind, "unavailable", "admin", "UPSTREAM") for kind in unavailable],
        unknown_kinds=[],
        served_total=12,
        runs_evidence="recorded",
        fallback_steward="",
        fallback_problem="",
    )


def knowledge_answer(
    *, counts: dict[str, int] | None = None, skipped: tuple[str, ...] = ()
) -> DocumentChecks:
    """A document check, as `audit_answer`: each finding names a document and a section."""
    counts = {"anchor_broken": 3, "section_over_budget": 0} if counts is None else counts
    findings = [
        DocumentFinding(
            code=code,
            severity="warning" if count else "info",
            count=count,
            share=0.5 if count else 0.0,
            samples=[_KEY],
            sections=[FindingSection(source_uri=_KEY, section=_REASON, detail=_REASON)],
            detail=_REASON,
            remedy=_REASON,
            rule_version=1,
            source_op="knowledge.inspect",
            **_CONTRACT,
        )
        for code, count in counts.items()
    ]
    ran = [code for code in counts if code not in skipped]
    return DocumentChecks(
        findings=findings,
        rules_run=ran,
        rules_skipped={code: "RuntimeError" for code in skipped},
    )


def test_a_code_whose_rule_ran_with_no_finding_is_stored_as_zero() -> None:
    """A row without the clean codes cannot tell a namespace with nothing to find from
    one whose rules did not run."""
    found = fold(audit_answer(), validate_answer(), waiting_answer(), knowledge_answer())
    assert found.counts == {
        "audit.object_store": 7,
        "audit.index_backlog": 0,
        "validate.orphan_vectors": 2,
        "validate.expired_live": 0,
        "worklist.conflict": 5,
        # A capped kind stores its floor.
        "worklist.open_report": 1000,
        "knowledge.anchor_broken": 3,
        "knowledge.section_over_budget": 0,
    }
    assert found.severity == {
        "audit.object_store": "warning",
        "audit.index_backlog": "info",
        "validate.orphan_vectors": "error",
        "validate.expired_live": "info",
        "knowledge.anchor_broken": "warning",
        "knowledge.section_over_budget": "info",
    }
    assert found.rule_versions == {
        "audit.object_store": 2,
        "audit.index_backlog": 2,
        "validate.orphan_vectors": 3,
        "validate.expired_live": 3,
        "worklist.conflict": 2,
        "worklist.open_report": 4,
        "knowledge.anchor_broken": 1,
        "knowledge.section_over_budget": 1,
    }
    assert found.rules_run == [
        "audit.summary",
        "audit.object_store",
        "audit.index_backlog",
        "validate.orphan_vectors",
        "validate.expired_live",
        "validate.evidence",
        "worklist.conflict",
        "worklist.open_report",
        "knowledge.anchor_broken",
        "knowledge.section_over_budget",
    ]
    assert (found.rules_skipped, found.complete) == ([], True)


def test_a_rule_that_did_not_run_has_no_count() -> None:
    """A skipped rule stored as 0 reads as a clean check: the day would look better
    than the one before for a rule nobody ran."""
    # The second report still carries a finding of the rule it names as skipped.
    found = fold(
        audit_answer(counts={"object_store": 7}, skipped=("hot_keys",)),
        validate_answer(counts={"orphan_vectors": 0, "expired_live": 0}, skipped=("expired_live",)),
        waiting_answer(),
        knowledge_answer(skipped=("anchor_broken",)),
    )
    not_run = {"audit.hot_keys", "validate.expired_live", "knowledge.anchor_broken"}
    assert found.rules_skipped == [
        "audit.hot_keys",
        "validate.expired_live",
        "knowledge.anchor_broken",
    ]
    assert not found.complete
    assert not not_run & set(found.counts)
    assert not not_run & set(found.severity)
    assert not not_run & set(found.rule_versions)
    # The rules that ran keep their counts, zero included.
    assert found.counts["audit.object_store"] == 7 and found.counts["validate.orphan_vectors"] == 0


def test_a_report_that_did_not_answer_is_skipped_by_its_source_name() -> None:
    """A report that failed leaves no rule name to skip by: without its source name the
    row would read as complete with a third of its counts absent."""
    found = fold(None, validate_answer(), None, None)
    assert found.rules_skipped == ["audit", "worklist", "knowledge"]
    assert set(found.counts) == {"validate.orphan_vectors", "validate.expired_live"}
    assert not found.complete

    none = fold(None, None, None, None)
    assert none.rules_skipped == ["audit", "validate", "worklist", "knowledge"]
    assert (none.counts, none.severity, none.rule_versions, none.rules_run) == ({}, {}, {}, [])
    assert not none.complete


def test_an_unavailable_worklist_kind_is_skipped_by_name() -> None:
    """A kind whose read failed has no total: counted as 0 it would say nothing of the
    kind waits."""
    found = fold(
        audit_answer(),
        validate_answer(),
        waiting_answer(unavailable=("skill_review",)),
        knowledge_answer(),
    )
    assert found.rules_skipped == ["worklist.skill_review"]
    assert "worklist.skill_review" not in found.counts
    assert "worklist.skill_review" not in found.rules_run
    assert found.counts["worklist.conflict"] == 5 and not found.complete


def test_the_row_holds_no_key_sample_user_or_agent() -> None:
    """The table is kept 400 days and no erasure removes its rows: a key, a sample or a
    user in it would outlive the memory it came from."""
    found = fold(audit_answer(), validate_answer(), waiting_answer(listed=True), knowledge_answer())
    row = store.row(ORG, "team", 1_800_000_000, AT, found)
    text = json.dumps({**asdict(found), **row}, default=str)
    for secret in SECRETS:
        assert secret not in text
    assert "id-1" not in text and "ref-1" not in text and "ab" * 32 not in text
    # Codes, kind names, numbers and severities only.
    assert all(isinstance(v, int) for v in found.counts.values())
    assert set(found.severity.values()) <= {"info", "warning", "critical", "error"}


def test_the_day_and_version_come_from_the_pass_start() -> None:
    """Two replicas whose clocks disagree store one day's row under one key, and the
    newer pass wins: a day or a version read from the wall clock at the insert would
    file a pass that started before midnight under the next day."""
    before_midnight = int(datetime(2031, 5, 4, 23, 59, 59, tzinfo=UTC).timestamp())
    closed = datetime(2031, 5, 5, 0, 0, 30)
    found = fold(audit_answer(), None, None, None)
    row = store.row(ORG, "team", before_midnight, closed, found)
    assert (row["day"].isoformat(), row["version"]) == ("2031-05-04", before_midnight)
    assert (row["org"], row["namespace"], row["computed_at"]) == (ORG, "team", closed)
    assert (row["complete"], row["rules_skipped"]) == (0, ["validate", "worklist", "knowledge"])
    assert row["counts"] == found.counts and row["severity"] == found.severity
    assert row["rule_versions"] == found.rule_versions and row["rules_run"] == found.rules_run
    # Every column of the table, so a rewrite of the day's row leaves none at its default.
    assert tuple(row) == store.COLUMNS

    later = store.row(ORG, "team", before_midnight + 1, closed, fold(None, None, None, None))
    assert later["day"].isoformat() == "2031-05-05" and later["version"] > row["version"]


def test_the_fleet_constant_names_the_tables_migration_file() -> None:
    """The gate compares the constant with each replica's schema version: one below the
    file's number would let a pass write a table some replica does not have."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    adds = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.namespace_finding_counts\b")
    files = [f.name for f in sorted(migrations.glob("*.sql")) if adds.search(f.read_text())]
    assert files == [f"{codes.FINDING_COUNTS_MIGRATION:03d}_namespace_finding_counts.sql"]
    assert f"migration {codes.FINDING_COUNTS_MIGRATION})" in (store.__doc__ or "")
