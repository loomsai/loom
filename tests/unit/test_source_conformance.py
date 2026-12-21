"""A source's qualification on the server: when a turn is asked to qualify, how the report
a turn's last commit carries is stored, and the words a card reads from it, fail closed
and with the reasons for admins alone."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.api.models_source_worker import (
    REPORT_CHECKS_MAX,
    REPORT_FIXTURE_MAX,
    REPORT_REASON_MAX,
    REPORT_VERSION_MAX,
    KnowledgeSourceWorkerQualification,
)
from server.knowledge.app import conformance
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.native_proof import NATIVE_PROVEN, native_digest
from server.knowledge.domain.source_contract import NATIVE_WORDS, WORDS
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
RAN = datetime(2026, 3, 10, 11, 58, tzinfo=UTC)
DIGEST, OTHER = "ab" * 32, "cd" * 32


def _assigned(digest: str = DIGEST) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="sitemap",
        ref="docs-1",
        generation=1,
        profile_digest=digest,
        selection="listed",
        changed_since=False,
        max_documents=100,
        paused=False,
    )
    return encode_assigned_source(
        org="acme",
        namespace="team",
        name="docs",
        source_id="22222222-2222-4333-8444-555555555555",
        worker_subject="sa:worker",
        registrant="sa:control",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id="site"),),
    )


def _native(kind: str) -> KnowledgeSource:
    return KnowledgeSource(org="acme", namespace="team", name=kind, kind=kind, source_id="s-1")


def _report(
    digest: str = DIGEST, stage: str = "live", **outcomes: tuple[str, str]
) -> KnowledgeSourceWorkerQualification:
    results = [
        {"word": word, "outcome": outcomes.get(word, ("not_claimed", ""))[0]}
        | {"reason": outcomes.get(word, ("", ""))[1], "fixture": "fixtures"}
        for word in WORDS
    ]
    return KnowledgeSourceWorkerQualification.model_validate(
        {"spec_digest": digest, "stage": stage, "results": results, "ran_at": RAN.isoformat()}
    )


_LIVE = {
    "listing": ("proven", ""),
    "removal_evidence": ("proven", ""),
    "document_permissions": ("proven", ""),
    "search": ("failed", "no_criterion"),
}


def _stored(report: KnowledgeSourceWorkerQualification, digest: str = DIGEST) -> dict[str, Any]:
    detail, status = conformance.recorded(
        {"status": "ok"}, report, profile_digest=digest, done=True, now=NOW
    )
    assert status == "stored"
    return detail


def test_a_last_commit_stores_the_report_of_the_assigned_digest() -> None:
    before = {"status": "ok", "kept": 1}
    after, status = conformance.recorded(
        before, _report(**_LIVE), profile_digest=DIGEST, done=True, now=NOW
    )
    assert status == "stored"
    assert after["kept"] == 1
    assert after[conformance.TRIED_KEY] == {"digest": DIGEST, "at": NOW.isoformat()}
    stored = after[conformance.REPORT_KEY]
    assert (stored["spec_digest"], stored["stage"], stored["stored_at"]) == (
        DIGEST,
        "live",
        NOW.isoformat(),
    )
    words = {r["word"]: (r["outcome"], r["reason"]) for r in stored["results"]}
    assert words["listing"] == ("proven", "")
    # The worker alone never proves who may read a document: the leak probe decides.
    assert words["document_permissions"] == ("failed", conformance.LEAK_PROBE_PENDING)
    assert before == {"status": "ok", "kept": 1}  # the detail read is left as it was


def test_another_digests_report_is_not_stored_but_counts_as_the_try() -> None:
    after, status = conformance.recorded(
        {"status": "ok"}, _report(OTHER, **_LIVE), profile_digest=DIGEST, done=True, now=NOW
    )
    assert status == "other_digest"
    assert conformance.REPORT_KEY not in after
    assert after[conformance.TRIED_KEY]["digest"] == DIGEST


def test_a_report_on_a_commit_that_does_not_end_the_turn_changes_nothing() -> None:
    before = {"status": "ok"}
    after, status = conformance.recorded(
        before, _report(**_LIVE), profile_digest=DIGEST, done=False, now=NOW
    )
    assert (after, status) == (before, "not_last_commit")


def test_a_report_at_every_bound_fits_the_stored_bound() -> None:
    reason = "a" * REPORT_REASON_MAX
    results = [
        {"word": word, "outcome": "not_claimed", "reason": reason}
        | {"fixture": "f" * REPORT_FIXTURE_MAX}
        for word in WORDS
    ]
    checks = [{"name": "mcp_conformance", "outcome": "not_run", "reason": reason}]
    report = KnowledgeSourceWorkerQualification.model_validate(
        {
            "spec_digest": DIGEST,
            "stage": "offline",
            "api_version": "v" * REPORT_VERSION_MAX,
            "results": results,
            "checks": checks * REPORT_CHECKS_MAX,
            "ran_at": "2026-03-10T11:58:00.123456+00:00",
        }
    )
    stored = _stored(report)[conformance.REPORT_KEY]
    assert len(json.dumps(stored, separators=(",", ":")).encode()) <= conformance.MAX_REPORT_BYTES


def _words(src: KnowledgeSource, detail: dict[str, Any], *, admin: bool = True) -> dict[str, Any]:
    caps = conformance.capabilities_for(src, detail, admin=admin)
    return {
        word: (state.declared, state.proven, state.proven_at, state.reason)
        for word, state in caps.words.items()
    }


def test_a_native_kind_reads_the_words_its_release_proves() -> None:
    words = _words(_native("linear"), {})
    for word in WORDS:
        declared = word in NATIVE_WORDS["linear"]
        if word in NATIVE_PROVEN["linear"]:
            assert words[word] == (True, True, None, "")
        elif declared:
            assert words[word] == (True, False, None, "no_release_proof")
        else:
            assert words[word] == (False, False, None, "")
    caps = conformance.capabilities_for(_native("linear"), {}, admin=True)
    assert caps.spec_digest == native_digest("linear") == conformance.spec_digest(_native("linear"))
    # A report in a native source's state proves nothing more.
    assert _words(_native("notion"), _stored(_report(**_LIVE))) == _words(_native("notion"), {})


def test_a_worker_source_without_a_readable_report_proves_nothing() -> None:
    nothing = {word: (False, False, None, "") for word in WORDS}
    assert _words(_assigned(), {}) == nothing
    unreadable = {conformance.REPORT_KEY: {"spec_digest": DIGEST, "results": "all"}}
    assert _words(_assigned(), unreadable) == nothing
    assert _words(_native("web"), _stored(_report(**_LIVE))) == nothing


def test_a_live_report_for_the_digest_proves_its_words() -> None:
    words = _words(_assigned(), _stored(_report(**_LIVE)))
    assert words["listing"] == (True, True, RAN, "")
    assert words["removal_evidence"] == (True, True, RAN, "")
    assert words["document_permissions"] == (True, False, None, "failed:leak_probe_pending")
    assert words["search"] == (True, False, None, "failed:no_criterion")
    assert words["relations"] == (False, False, None, "")


def test_a_report_for_another_digest_proves_none_of_its_words() -> None:
    # The source was assigned again on another profile after the report was stored.
    words = _words(_assigned(OTHER), _stored(_report(**_LIVE)))
    assert words["listing"] == (True, False, None, "other_digest")
    assert words["relations"] == (False, False, None, "")


def test_an_offline_report_waits_for_its_live_stage() -> None:
    words = _words(_assigned(), _stored(_report(stage="offline", **_LIVE)))
    assert words["listing"] == (True, False, None, "live_pending")
    assert words["search"] == (True, False, None, "live_pending")


def test_a_reader_who_is_no_admin_reads_no_reason() -> None:
    detail = _stored(_report(**_LIVE))
    for src in (_assigned(), _assigned(OTHER), _native("linear")):
        admin, viewer = _words(src, detail), _words(src, detail, admin=False)
        assert {w: s[:3] for w, s in admin.items()} == {w: s[:3] for w, s in viewer.items()}
        assert all(state[3] == "" for state in viewer.values())


@pytest.mark.parametrize(
    ("detail", "due"),
    [
        ({}, "first"),
        (
            {
                conformance.TRIED_KEY: {
                    "digest": DIGEST,
                    "at": (NOW - timedelta(hours=1)).isoformat(),
                }
            },
            None,
        ),
        (
            {
                conformance.TRIED_KEY: {
                    "digest": DIGEST,
                    "at": (NOW - timedelta(days=2)).isoformat(),
                }
            },
            "first",
        ),
        ({conformance.TRIED_KEY: {"digest": OTHER, "at": NOW.isoformat()}}, "first"),
        ({conformance.TRIED_KEY: "garbled"}, "first"),
    ],
)
def test_a_turn_qualifies_first_while_no_report_holds_for_the_digest(
    detail: dict[str, Any], due: str | None
) -> None:
    assert conformance.qualify_due(detail, DIGEST, now=NOW) == due


def test_a_stored_report_asks_again_only_for_another_digest() -> None:
    detail = _stored(_report(**_LIVE))
    later = NOW + timedelta(days=3)
    assert conformance.qualify_due(detail, DIGEST, now=later) is None
    assert conformance.qualify_due(detail, OTHER, now=later) == "first"


@pytest.mark.parametrize(
    ("reason", "due"),
    [
        ("live:reader:rate_limited", "retry"),
        ("live:duplicate_id", "retry"),
        ("live:deadline:lookup", "retry"),
        ("reader:timeout", "retry"),
        ("deadline", "retry"),
        ("fixtures_missing", "retry"),
        ("harness_error", "retry"),
        # A criterion's verdict on the recording stands until the spec changes.
        ("duplicate_id", None),
        ("transient_gone:timeout", None),
        ("no_criterion", None),
        ("deadline:lookup", None),
    ],
)
def test_a_stored_report_that_failed_on_what_a_later_run_may_not_meet_asks_again(
    reason: str, due: str | None
) -> None:
    """Fails when a report whose word failed on the upstream's answer at the time, such as
    a rate limit during the live listing, leaves the word unproven until the spec changes,
    or when a retry is asked for before RETRY_AFTER_S."""
    detail = _stored(_report(listing=("proven", ""), removal_evidence=("failed", reason)))
    assert conformance.qualify_due(detail, DIGEST, now=NOW + timedelta(hours=1)) is None
    later = NOW + timedelta(seconds=conformance.RETRY_AFTER_S)
    assert conformance.qualify_due(detail, DIGEST, now=later) == due
    # The proven words stay proven until the retry's report replaces the report.
    assert _words(_assigned(), detail)["listing"] == (True, True, RAN, "")


def _tried(
    detail: dict[str, Any], report: KnowledgeSourceWorkerQualification, at: datetime
) -> dict[str, Any]:
    after, status = conformance.recorded(detail, report, profile_digest=DIGEST, done=True, now=at)
    assert status == "stored"
    return after


@pytest.mark.parametrize(
    "reason", ["deadline", "reader:timeout", "live:deadline", "live:reader:timeout"]
)
def test_a_digest_whose_runs_ran_out_of_time_twice_in_a_row_is_not_asked_again(
    reason: str,
) -> None:
    """Fails when a spec whose reader waits longer between requests than a run's bound
    allows is qualified again every day, each run spending that bound of a turn."""
    timed_out = _report(listing=("proven", ""), removal_evidence=("failed", reason))
    day = timedelta(seconds=conformance.RETRY_AFTER_S)
    detail = _tried({"status": "ok"}, timed_out, NOW)
    assert conformance.qualify_due(detail, DIGEST, now=NOW + day) == "retry"
    detail = _tried(detail, timed_out, NOW + day)
    assert detail[conformance.TRIED_KEY]["timed_out"] == conformance.TIMED_OUT_RUNS
    assert conformance.qualify_due(detail, DIGEST, now=NOW + 5 * day) is None
    # Another digest is another spec, qualified from the start.
    assert conformance.qualify_due(detail, OTHER, now=NOW + 5 * day) == "first"


def test_a_report_whose_run_kept_its_time_ends_the_run_of_those_that_did_not() -> None:
    timed_out = _report(listing=("failed", "live:deadline"))
    limited = _report(listing=("failed", "live:reader:rate_limited"))
    day = timedelta(seconds=conformance.RETRY_AFTER_S)
    detail = _tried(_tried({"status": "ok"}, timed_out, NOW), limited, NOW + day)
    assert "timed_out" not in detail[conformance.TRIED_KEY]
    detail = _tried(detail, timed_out, NOW + 2 * day)
    assert detail[conformance.TRIED_KEY]["timed_out"] == 1
    assert conformance.qualify_due(detail, DIGEST, now=NOW + 3 * day) == "retry"
