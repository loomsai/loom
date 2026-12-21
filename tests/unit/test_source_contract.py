"""The source contract: its capability words, the stored qualification report, each word's
proof state, the terms and the lag bounds."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import pytest

from server.knowledge.api import models_worker_setup
from server.knowledge.app.mcp_worker_read import WorkerCapabilityWords
from server.knowledge.domain import source_contract as sc
from server.knowledge.domain.sources import KINDS

ROOT = Path(__file__).resolve().parents[2]
DIGEST = "a" * 64
RAN_AT = datetime.fromtimestamp(1_800_000_000, UTC)


def _report_raw(**changes: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "spec_digest": DIGEST,
        "stage": "offline",
        "api_version": "2024-01",
        "results": [
            {"word": "listing", "outcome": "proven", "reason": "", "fixture": "pages"},
            {"word": "list_changes", "outcome": "failed", "reason": "cursor", "fixture": "d"},
        ],
        "ran_at": RAN_AT.isoformat(),
    }
    return raw | changes


def _report(
    *results: tuple[sc.Word, sc.Outcome, str], digest: str = DIGEST
) -> sc.QualificationReport:
    return sc.QualificationReport(
        spec_digest=digest,
        stage="live",
        api_version="v1",
        results=tuple(sc.WordResult(w, o, r, "fixture") for w, o, r in results),
        ran_at=RAN_AT,
    )


def _class_fields(path: str, name: str) -> tuple[str, ...]:
    """The annotated fields of one class, read from its source without importing it."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    return tuple(
        s.target.id
        for s in cls.body
        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
    )


# Words


def test_thirteen_distinct_words_with_the_worker_words_first() -> None:
    assert len(sc.WORDS) == 13 and len(set(sc.WORDS)) == 13
    assert sc.WORKER_WORDS == sc.WORDS[:8]


def test_the_worker_words_are_the_capability_fields_in_order() -> None:
    """Fails when `Word` is reordered, or when a capability model gains, loses or moves a
    field without the words following."""
    support = models_worker_setup._Support | None
    output = tuple(
        name
        for name, field in models_worker_setup.WorkerCapabilitiesOutput.model_fields.items()
        if field.annotation == support
    )
    assert output == sc.WORKER_WORDS
    assert tuple(WorkerCapabilityWords.model_fields) == sc.WORKER_WORDS
    # The worker package is not installed beside the server's unit tests: read its source.
    report = _class_fields("source_worker/loom_source_worker/protocol.py", "CapabilityReport")
    assert report == sc.WORKER_WORDS


def test_native_words_name_known_kinds_and_partial_words_are_declared() -> None:
    assert set(sc.NATIVE_WORDS) <= set(KINDS) | {"repository"}
    for kind, words in sc.PARTIAL_WORDS.items():
        assert words <= sc.NATIVE_WORDS[kind], kind
    assert set(sc.FRESHNESS_TARGET_S) <= set(sc.NATIVE_WORDS)
    assert sc.NATIVE_WORDS["recording"] == frozenset()


def test_the_native_tables_are_read_only() -> None:
    with pytest.raises(TypeError):
        sc.NATIVE_WORDS["slack"] = frozenset()  # type: ignore[index]
    with pytest.raises(TypeError):
        sc.PARTIAL_WORDS["notion"] = frozenset()  # type: ignore[index]


# Parsing


def test_a_valid_report_parses() -> None:
    report = sc.parse_report(_report_raw(extra="a key a later build writes"))
    assert report == sc.QualificationReport(
        spec_digest=DIGEST,
        stage="offline",
        api_version="2024-01",
        results=(
            sc.WordResult("listing", "proven", "", "pages"),
            sc.WordResult("list_changes", "failed", "cursor", "d"),
        ),
        ran_at=RAN_AT,
    )


def test_an_aware_datetime_and_an_empty_result_list_parse() -> None:
    report = sc.parse_report(_report_raw(ran_at=RAN_AT, results=[]))
    assert report is not None and report.ran_at == RAN_AT and report.results == ()


def _result(**changes: Any) -> dict[str, Any]:
    return {"word": "listing", "outcome": "proven", "reason": "", "fixture": "f"} | changes


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "a report",
        [],
        {k: v for k, v in _report_raw().items() if k != "spec_digest"},
        {k: v for k, v in _report_raw().items() if k != "stage"},
        {k: v for k, v in _report_raw().items() if k != "api_version"},
        {k: v for k, v in _report_raw().items() if k != "results"},
        {k: v for k, v in _report_raw().items() if k != "ran_at"},
        _report_raw(spec_digest="A" * 64),
        _report_raw(spec_digest="a" * 63),
        _report_raw(spec_digest="g" * 64),
        _report_raw(spec_digest=None),
        _report_raw(stage="nightly"),
        _report_raw(stage=1),
        _report_raw(api_version=2024),
        _report_raw(api_version="v" * (sc.REPORT_TEXT_MAX + 1)),
        _report_raw(results={"word": "listing"}),
        _report_raw(results="listing"),
        _report_raw(results=[_result()] * (sc.REPORT_RESULTS_MAX + 1)),
        _report_raw(results=["listing"]),
        _report_raw(results=[_result(word="teleport")]),
        _report_raw(results=[_result(outcome="maybe")]),
        _report_raw(results=[_result(reason=None)]),
        _report_raw(results=[_result(fixture=7)]),
        _report_raw(results=[_result(reason="r" * (sc.REPORT_TEXT_MAX + 1))]),
        _report_raw(results=[{"word": "listing", "outcome": "proven", "reason": ""}]),
        _report_raw(ran_at=RAN_AT.replace(tzinfo=None).isoformat()),
        _report_raw(ran_at=RAN_AT.replace(tzinfo=None)),
        _report_raw(ran_at="yesterday"),
        _report_raw(ran_at=1_800_000_000),
    ],
)
def test_anything_else_is_unreadable(raw: object) -> None:
    assert sc.parse_report(raw) is None


def test_results_at_the_bound_parse() -> None:
    raw = _report_raw(results=[_result()] * sc.REPORT_RESULTS_MAX)
    report = sc.parse_report(raw)
    assert report is not None and len(report.results) == sc.REPORT_RESULTS_MAX


# Proof states


def _state(caps: sc.Capabilities, word: sc.Word) -> sc.WordState:
    return caps.words[word]


def _unproven(reason: str) -> sc.WordState:
    return sc.WordState(declared=True, proven=False, proven_at=None, reason=reason)


def _proven(reason: str = "") -> sc.WordState:
    return sc.WordState(declared=True, proven=True, proven_at=RAN_AT, reason=reason)


def test_no_report_and_an_unreadable_one_prove_nothing() -> None:
    caps = sc.capabilities_from(["listing"], None, DIGEST)
    assert _state(caps, "listing") == _unproven("no_report")
    caps = sc.capabilities_from(["listing"], None, DIGEST, unreadable=True)
    assert _state(caps, "listing") == _unproven("unreadable")
    assert not caps.proven("listing")


def test_another_digest_or_none_proves_nothing() -> None:
    report = _report(("listing", "proven", ""))
    caps = sc.capabilities_from(["listing"], report, "b" * 64)
    assert _state(caps, "listing") == _unproven("other_digest")
    empty = sc.capabilities_from(["listing"], _report(("listing", "proven", ""), digest=""), "")
    assert _state(empty, "listing").reason == "other_digest" and not empty.proven("listing")


def test_each_result_gives_its_state() -> None:
    report = _report(
        ("listing", "proven", ""),
        ("list_changes", "failed", "cursor_resume"),
        ("search", "not_claimed", ""),
        ("revisions", "proven", ""),
    )
    caps = sc.capabilities_from(
        ["listing", "list_changes", "search", "removal_evidence", "revisions"],
        report,
        DIGEST,
        partial=["revisions", "search"],
    )
    assert _state(caps, "listing") == _proven()
    assert _state(caps, "list_changes") == _unproven("failed:cursor_resume")
    assert _state(caps, "search") == _unproven("not_claimed")
    # Declared with no result in the report: nothing claims it.
    assert _state(caps, "removal_evidence") == _unproven("not_claimed")
    assert _state(caps, "revisions") == _proven("partial")
    assert [w for w in sc.WORDS if caps.proven(w)] == ["listing", "revisions"]


def test_an_undeclared_word_is_never_proven() -> None:
    caps = sc.capabilities_from([], _report(("listing", "proven", "")), DIGEST)
    assert _state(caps, "listing") == sc.WordState(declared=False, proven=False, proven_at=None)


def test_any_failed_result_fails_a_word_and_all_must_prove_it() -> None:
    failed = _report(("listing", "proven", ""), ("listing", "failed", "last_page"))
    caps = sc.capabilities_from(["listing"], failed, DIGEST)
    assert _state(caps, "listing").reason == "failed:last_page"
    mixed = _report(("listing", "proven", ""), ("listing", "not_claimed", ""))
    assert sc.capabilities_from(["listing"], mixed, DIGEST).words["listing"].reason == "not_claimed"


def test_a_failed_reason_is_cut_to_the_card_bound() -> None:
    report = _report(("listing", "failed", "r" * sc.REPORT_TEXT_MAX))
    reason = sc.capabilities_from(["listing"], report, DIGEST).words["listing"].reason
    assert reason.startswith("failed:r") and len(reason) == sc.REASON_MAX


def test_every_word_has_a_read_only_state() -> None:
    caps = sc.capabilities_from(["listing"], None, DIGEST)
    assert tuple(caps.words) == sc.WORDS
    with pytest.raises(TypeError):
        caps.words["listing"] = _proven()  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        caps.spec_digest = "b" * 64  # type: ignore[misc]


# Terms and bounds


@pytest.mark.parametrize(
    ("spec", "admin", "expected"),
    [
        (sc.Terms("allowed"), None, sc.Terms("allowed")),
        (sc.Terms("allowed"), sc.Terms("bounded", 30), sc.Terms("bounded", 30)),
        (sc.Terms("allowed"), sc.Terms("forbidden"), sc.Terms("forbidden")),
        (sc.Terms("bounded", 30), sc.Terms("allowed"), sc.Terms("bounded", 30)),
        (sc.Terms("bounded", 30), sc.Terms("bounded", 7), sc.Terms("bounded", 7)),
        (sc.Terms("bounded", 7), sc.Terms("bounded", 30), sc.Terms("bounded", 7)),
        (sc.Terms("bounded", 30), sc.Terms("forbidden"), sc.Terms("forbidden")),
        (
            sc.Terms("forbidden", note="spec"),
            sc.Terms("allowed"),
            sc.Terms("forbidden", note="spec"),
        ),
        (
            sc.Terms("forbidden", note="spec"),
            sc.Terms("bounded", 1),
            sc.Terms("forbidden", note="spec"),
        ),
    ],
)
def test_an_admin_only_tightens_terms(
    spec: sc.Terms, admin: sc.Terms | None, expected: sc.Terms
) -> None:
    assert sc.tighter_terms(spec, admin) == expected


SPEC_BOUNDS = sc.LagBounds(
    content_s=2700, permissions_s=3600, discoverability_s=3600, deletion_s=86400
)


def test_an_admin_bound_tightens_and_never_loosens() -> None:
    admin: dict[sc.ClockName, int] = {"content": 600, "permissions": 7200, "deletion": 0}
    assert sc.tighter_bounds(SPEC_BOUNDS, admin) == sc.LagBounds(
        content_s=600, permissions_s=3600, discoverability_s=3600, deletion_s=86400
    )


def test_zero_or_negative_admin_bounds_are_ignored() -> None:
    admin: dict[sc.ClockName, int] = dict.fromkeys(get_args(sc.ClockName), 0) | {"deletion": -5}
    assert sc.tighter_bounds(SPEC_BOUNDS, admin) == SPEC_BOUNDS
    assert sc.tighter_bounds(SPEC_BOUNDS, {}) == SPEC_BOUNDS


def test_the_deletion_bound_is_clamped_to_the_deployment_maximum() -> None:
    assert sc.clamp_deletion(SPEC_BOUNDS, 3600).deletion_s == 3600
    assert sc.clamp_deletion(SPEC_BOUNDS, 172800) == SPEC_BOUNDS


@pytest.mark.parametrize(("worker", "deletion_s"), [(False, 259200), (True, 129600)])
def test_default_bounds(worker: bool, deletion_s: int) -> None:
    bounds = sc.default_bounds(
        sync_interval_s=900,
        content_factor=3.0,
        acl_stale_s=3600,
        deletion_max_s=259200,
        worker_withhold_s=129600,
        worker=worker,
    )
    assert bounds == sc.LagBounds(
        content_s=2700, permissions_s=3600, discoverability_s=3600, deletion_s=deletion_s
    )


def test_the_content_bound_is_the_interval_times_the_factor_rounded_up() -> None:
    assert sc.content_bound_s(301, 1.5) == 452
    assert sc.content_bound_s(900, 3.0) == 2700
    # Float noise does not add a second: 900 x 1.1 is 990, not 991.
    assert sc.content_bound_s(900, 1.1) == 990
