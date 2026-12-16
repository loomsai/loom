"""`namespace.findings_history`: a namespace's stored finding counts by day.

The comparison of a day with the stored day before it, the keys that did not run and
the keys a role is not shown live in the statement, so each test stores literal rows in
clickhouse-local and reads them through the handler and the statement the server runs.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from server.identity.api.models_findings_history import (
    NamespaceFindingsHistoryInput,
    NamespaceFindingsHistoryOutput,
)
from server.identity.app import namespace_audit, namespace_validate
from server.identity.app import namespace_findings_history as handler
from server.knowledge.app import document_checks
from server.knowledge.domain import check_rules
from server.memory.app import curator_gates
from server.memory.domain import worklist
from server.memory.domain.worklist import Caller, Kind
from server.memory.store import finding_counts as store
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS = "o", "team"
NOW = datetime(2031, 5, 20, 9, 0)
TODAY = NOW.date()
# A kind only an admin may list: a caller below admin is not told its count.
ADMIN_KIND = Kind("sealed_queue", "why it waits", "sealed.settle", "admin", False, "admin")
SEALED = f"worklist.{ADMIN_KIND.kind}"

# The columns of a stored row as the JSON of `_stored` is read: a JSON object is a map.
_SHAPE = (
    "org String, namespace String, day Date, computed_at DateTime64(3), "
    "counts Map(String, UInt64), severity Map(String, String), "
    "rule_versions Map(String, UInt32), rules_run Array(String), "
    "rules_skipped Array(String), complete UInt8, version UInt64"
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def _stored(
    ago: int,
    counts: dict[str, int],
    *,
    versions: dict[str, int] | None = None,
    severity: dict[str, str] | None = None,
    skipped: tuple[str, ...] = (),
) -> str:
    """The insert of one stored day, `ago` days before today. Left out, every key is
    stored at rule version 1 and every audit and validation key as a warning."""
    graded = {k: "warning" for k in counts if not k.startswith("worklist.")}
    row = {
        "org": ORG,
        "namespace": NS,
        "day": str(_ago(ago)),
        "computed_at": f"{_ago(ago)} 03:00:00.000",
        "counts": counts,
        "severity": graded if severity is None else severity,
        "rule_versions": dict.fromkeys(counts, 1) if versions is None else versions,
        "rules_run": sorted(counts),
        "rules_skipped": list(skipped),
        "complete": int(not skipped),
        "version": 1,
    }
    cols = ", ".join(row)
    return (
        f"INSERT INTO loom.namespace_finding_counts ({cols}) "
        f"SELECT {cols} FROM format(JSONEachRow, '{_SHAPE}', $${json.dumps(row)}$$)"
    )


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Today is fixed, and the curator's gates answer without a store."""

    async def off(org: str = "", namespace: str = "") -> bool:
        return False

    monkeypatch.setattr(handler, "_now", lambda: NOW)
    monkeypatch.setattr(curator_gates, "deployment_on", off)
    monkeypatch.setattr(curator_gates, "mode_on", off)


async def _read(
    monkeypatch: pytest.MonkeyPatch, rows: list[str], *, days: int = 10, role: str = "admin"
) -> NamespaceFindingsHistoryOutput:
    """What the handler answers a caller of `role` over the stored `rows`; with an empty
    role the caller is derived as the handler derives it."""

    async def caller(org: str, namespace: str) -> Caller:
        return Caller(role, "ann")

    if role:
        monkeypatch.setattr(handler, "caller_on", caller)
    local = LocalCH(ddl("namespace_finding_counts"), *rows)
    monkeypatch.setattr(store, "get_client", lambda: local)
    return await handler.handle_namespace_findings_history(
        NamespaceFindingsHistoryInput(org=ORG, namespace=NS, days=days)
    )


def _by_day(out: NamespaceFindingsHistoryOutput) -> dict[int, Any]:
    """The answered days by how many days ago each is."""
    return {(TODAY - d.day).days: d for d in out.days}


@needs_clickhouse
async def test_rose_names_only_codes_above_the_previous_stored_day_at_one_rule_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an equal or lower count is in `rose`, or when a day after a gap is
    compared with a row other than the stored day before it."""
    rows = [
        _stored(0, {"audit.a": 5, "audit.b": 2, "audit.c": 1, "audit.d": 9}),
        # No row one and two days ago: the day before today's is three days ago.
        _stored(3, {"audit.a": 3, "audit.b": 2, "audit.c": 4, "audit.d": 1}),
        _stored(4, {"audit.a": 9, "audit.b": 0, "audit.c": 0, "audit.d": 20}),
    ]
    days = _by_day(await _read(monkeypatch, rows))
    assert days[0].rose == ["audit.a", "audit.d"]
    assert days[3].rose == ["audit.b", "audit.c"]
    # The oldest stored day has no day before it.
    assert days[4].rose == [] and days[4].rule_changed == []


@needs_clickhouse
async def test_a_code_whose_rule_version_changed_is_under_rule_changed_and_not_in_rose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count under a new rule version is compared with the old rule's."""
    both = ("audit.a", "audit.b")
    rows = [
        _stored(0, dict.fromkeys(both, 5), versions={"audit.a": 2, "audit.b": 1}),
        _stored(1, dict.fromkeys(both, 1)),
    ]
    today = _by_day(await _read(monkeypatch, rows))[0]
    assert (today.rule_changed, today.rose) == (["audit.a"], ["audit.b"])


@needs_clickhouse
async def test_a_code_not_run_on_the_previous_day_is_not_in_rose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a code the previous stored day did not count is read as risen from
    zero, or as a changed rule."""
    rows = [_stored(0, {"audit.a": 5, "audit.b": 5}), _stored(1, {"audit.a": 1})]
    today = _by_day(await _read(monkeypatch, rows))[0]
    assert (today.rose, today.rule_changed) == (["audit.a"], [])


@needs_clickhouse
async def test_a_code_that_did_not_run_on_a_day_is_in_not_run_and_a_zero_is_in_neither(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a zero count is in `counts` or in `not_run`, or when a rule that did
    not run is in neither and so reads as zero."""
    rows = [
        _stored(0, {"audit.a": 0, "audit.b": 3}, skipped=("audit.c", "validate")),
        _stored(1, {"audit.a": 1, "audit.b": 1, "audit.c": 2, "validate.v": 4}),
    ]
    out = await _read(monkeypatch, rows)
    today = _by_day(out)[0]
    assert today.counts == {"audit.b": 3}
    assert today.not_run == ["audit.c", "validate.v"]
    # The failed report by its name and the skipped rule by its key, as stored.
    assert (today.rules_skipped, today.complete) == (["audit.c", "validate"], False)
    assert "audit.a" in [c.key for c in out.codes]
    yesterday = _by_day(out)[1]
    assert (yesterday.not_run, yesterday.complete) == ([], True)


@needs_clickhouse
async def test_a_missing_day_is_absent_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a day with no stored row is answered, as zeros or at all, or when the
    days are not newest first."""
    rows = [_stored(ago, {"audit.a": 1}) for ago in (7, 0, 4)]
    out = await _read(monkeypatch, rows, days=10)
    assert [d.day for d in out.days] == [_ago(0), _ago(4), _ago(7)]
    assert out.window_days == 10
    assert out.days[0].computed_at == datetime(2031, 5, 20, 3, 0)


@needs_clickhouse
async def test_no_stored_row_answers_empty_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a namespace with nothing stored in the window fails the call or
    answers a day; a row older than the window and its base day is not read."""
    out = await _read(monkeypatch, [_stored(40, {SEALED: 3})], days=30, role="viewer")
    assert (out.codes, out.days, out.not_shown) == ([], [], [])
    assert (out.scheduled, out.cadence_seconds) == (False, settings.curator_cadence_seconds)


@needs_clickhouse
async def test_the_day_before_the_window_is_compared_with_and_not_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row of the day before the window is in `days` or adds a code, or
    when the oldest answered day has an empty `rose` despite a higher count."""
    rows = [
        _stored(0, {"audit.a": 4}),
        _stored(1, {"audit.a": 4}),
        _stored(2, {"audit.a": 1, "audit.only_before": 6}),
        _stored(3, {"audit.a": 100}),
    ]
    out = await _read(monkeypatch, rows, days=2)
    assert [d.day for d in out.days] == [_ago(0), _ago(1)]
    assert out.days[1].rose == ["audit.a"]
    assert [c.key for c in out.codes] == ["audit.a"]
    assert all(d.not_run == [] for d in out.days)
    # A row older than the day before the window is no base: it is not read.
    older = await _read(monkeypatch, [rows[0], rows[1], rows[3]], days=2)
    assert older.days[1].rose == []


@needs_clickhouse
async def test_each_code_is_answered_once_with_its_severity_and_meaning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a code is answered once a day, when its severity or rule version is
    not that of the newest answered day that counted it, or when the order is not by
    source and code."""
    rows = [
        _stored(
            0,
            {"validate.orphan_vectors": 2, "audit.exact_key_store": 0, "elsewhere.x": 1},
            severity={"validate.orphan_vectors": "error", "audit.exact_key_store": "info"},
            versions={"validate.orphan_vectors": 1, "audit.exact_key_store": 2, "elsewhere.x": 1},
        ),
        _stored(
            1,
            {"worklist.proposal": 2, "audit.hash_keys": 1, "audit.exact_key_store": 3},
            severity={"audit.hash_keys": "warning", "audit.exact_key_store": "critical"},
        ),
    ]
    out = await _read(monkeypatch, rows)
    proposal = next(k for k in worklist.KINDS if k.kind == "proposal")
    assert [c.model_dump() for c in out.codes] == [
        {
            "key": "audit.exact_key_store",
            "source": "audit",
            "code": "exact_key_store",
            "severity": "info",
            "meaning": namespace_audit.meaning("exact_key_store"),
            "rule_version": 2,
        },
        {
            "key": "audit.hash_keys",
            "source": "audit",
            "code": "hash_keys",
            "severity": "warning",
            "meaning": namespace_audit.meaning("hash_keys"),
            "rule_version": 1,
        },
        {
            "key": "validate.orphan_vectors",
            "source": "validate",
            "code": "orphan_vectors",
            "severity": "error",
            "meaning": namespace_validate.meaning("orphan_vectors"),
            "rule_version": 1,
        },
        {
            "key": "worklist.proposal",
            "source": "worklist",
            "code": "proposal",
            "severity": "",
            "meaning": proposal.reason,
            "rule_version": 1,
        },
        # A source this build does not know comes last, with no meaning.
        {
            "key": "elsewhere.x",
            "source": "elsewhere",
            "code": "x",
            "severity": "",
            "meaning": "",
            "rule_version": 1,
        },
    ]
    assert all(c.meaning for c in out.codes[:4])


@needs_clickhouse
async def test_two_sources_with_one_code_name_are_two_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a validation check and a worklist kind of one name share a code, a
    count or a meaning."""
    keys = ("validate.stale_verification", "worklist.stale_verification")
    rows = [_stored(0, {keys[0]: 2, keys[1]: 7}), _stored(1, {keys[0]: 2, keys[1]: 1})]
    out = await _read(monkeypatch, rows)
    assert [c.key for c in out.codes] == list(keys)
    assert {c.code for c in out.codes} == {"stale_verification"}
    check, kind = out.codes
    assert check.meaning and kind.meaning and check.meaning != kind.meaning
    assert out.days[0].counts == {keys[0]: 2, keys[1]: 7}
    assert out.days[0].rose == [keys[1]]


def _sealed_rows() -> list[str]:
    """Three days that hold the admin kind in every place a key can be: counted and
    risen, counted under a changed rule, and skipped."""
    newer = {"audit.a": 1, SEALED: 2, "worklist.proposal": 1}
    return [
        _stored(0, {"audit.a": 1, SEALED: 7, "worklist.proposal": 2}, versions=newer),
        _stored(1, {"audit.a": 1, SEALED: 3, "worklist.proposal": 1}, versions=newer),
        _stored(2, {"audit.a": 1, SEALED: 9}),
        _stored(3, {"audit.a": 1}, skipped=(SEALED,)),
    ]


@needs_clickhouse
@pytest.mark.parametrize("role", ["viewer", "writer"])
async def test_a_viewer_gets_no_count_of_an_admin_kind_and_the_kind_is_named(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Fails when a caller below admin gets the admin kind's key in `codes`, `counts`,
    `not_run`, `rose`, `rule_changed` or `rules_skipped`, or when `not_shown` does not
    name it; and when an admin does not get the count."""
    monkeypatch.setattr(worklist, "KINDS", (*worklist.KINDS, ADMIN_KIND))
    out = await _read(monkeypatch, _sealed_rows(), role=role)
    assert out.not_shown == [SEALED]
    assert ADMIN_KIND.kind not in out.model_dump_json(exclude={"not_shown"})
    # What the caller may list is answered whole.
    assert out.days[0].counts == {"audit.a": 1, "worklist.proposal": 2}
    assert out.days[0].rose == ["worklist.proposal"]
    assert [d.day for d in out.days] == [_ago(n) for n in range(4)]

    admin = await _read(monkeypatch, _sealed_rows(), role="admin")
    days = _by_day(admin)
    assert admin.not_shown == []
    assert days[0].counts[SEALED] == 7 and SEALED in days[0].rose
    assert days[1].rule_changed == [SEALED]
    assert days[3].rules_skipped == [SEALED] and days[3].not_run == ["worklist.proposal", SEALED]
    assert next(c for c in admin.codes if c.key == SEALED).meaning == ADMIN_KIND.reason


@needs_clickhouse
async def test_a_writer_gets_no_stored_count_of_the_namespaces_waiting_corrections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a writer, whom the worklist counts only the corrections that writer
    opened, is answered the namespace's stored count of them in any field, or when
    `not_shown` does not name the key; and when an admin does not get the count."""
    key, drafts = "worklist.correction", "worklist.skill_draft"
    rows = [
        _stored(0, {key: 5, drafts: 2}),
        _stored(1, {key: 1, drafts: 1}),
        _stored(2, {drafts: 1}, skipped=(key,)),
    ]
    out = await _read(monkeypatch, rows, role="writer")
    assert out.not_shown == [key]
    assert key not in out.model_dump_json(exclude={"not_shown"})
    # A kind that counts every writer the same is answered whole.
    assert [d.counts for d in out.days] == [{drafts: 2}, {drafts: 1}, {drafts: 1}]
    assert out.days[0].rose == [drafts]
    # The day that skipped only the withheld kind does not say a kind was skipped.
    assert [(d.rules_skipped, d.complete) for d in out.days] == [([], True)] * 3

    admin = await _read(monkeypatch, rows, role="admin")
    assert admin.not_shown == []
    assert admin.days[0].counts == {key: 5, drafts: 2}
    assert admin.days[0].rose == [key, drafts]
    assert (admin.days[2].rules_skipped, admin.days[2].complete) == ([key], False)


@needs_clickhouse
async def test_a_day_whose_only_skipped_rule_is_not_shown_is_complete_for_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a day is answered incomplete with no skipped rule named, which tells a
    caller that a kind it is not shown was skipped that day; or when a day that skipped
    a rule the caller is shown is answered complete."""
    monkeypatch.setattr(worklist, "KINDS", (*worklist.KINDS, ADMIN_KIND))
    rows = [
        _stored(0, {"audit.a": 1}, skipped=(SEALED,)),
        _stored(1, {"audit.a": 1}, skipped=(SEALED, "audit.c")),
        _stored(2, {"audit.a": 1}),
    ]
    for role in ("viewer", "writer"):
        out = await _read(monkeypatch, rows, role=role)
        assert [(d.rules_skipped, d.complete) for d in out.days] == [
            ([], True),
            (["audit.c"], False),
            ([], True),
        ]
        assert out.not_shown == [SEALED]
    admin = await _read(monkeypatch, rows, role="admin")
    assert [(d.rules_skipped, d.complete) for d in admin.days] == [
        ([SEALED], False),
        ([SEALED, "audit.c"], False),
        ([], True),
    ]


@needs_clickhouse
async def test_the_stored_complete_is_answered_where_no_skipped_rule_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `complete` is derived from the skipped rules for a row that hides
    none: a row stored incomplete with no rule named stays incomplete for every role."""
    stored = _stored(0, {"audit.a": 1}).replace('"complete": 1', '"complete": 0')
    assert stored.count('"complete": 0') == 1
    for role in ("viewer", "admin"):
        out = await _read(monkeypatch, [stored], role=role)
        assert [(d.rules_skipped, d.complete) for d in out.days] == [([], False)]


@needs_clickhouse
async def test_a_worklist_kind_this_build_does_not_know_is_shown_to_an_admin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a kind a newer build stored, whose listing role this build cannot
    compare, reaches a caller below admin."""
    newer = "worklist.from_a_newer_build"
    rows = [_stored(0, {newer: 4, "worklist.conflict": 1}), _stored(1, {newer: 2})]
    for role in ("viewer", "writer"):
        out = await _read(monkeypatch, rows, role=role)
        assert out.not_shown == [newer]
        assert "from_a_newer_build" not in out.model_dump_json(exclude={"not_shown"})
        assert out.days[0].counts == {"worklist.conflict": 1}
    admin = await _read(monkeypatch, rows, role="admin")
    assert admin.not_shown == [] and admin.days[0].counts[newer] == 4
    assert admin.days[0].rose == [newer]
    assert next(c for c in admin.codes if c.key == newer).meaning == ""


@needs_clickhouse
@pytest.mark.parametrize("auth_required", [True, False])
async def test_a_call_with_no_principal_sees_admin_kinds_only_where_auth_is_off(
    monkeypatch: pytest.MonkeyPatch, auth_required: bool
) -> None:
    """Fails when a call whose role cannot be verified is shown an admin kind's count on
    a deployment that requires auth."""
    monkeypatch.setattr(worklist, "KINDS", (*worklist.KINDS, ADMIN_KIND))
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth_required)
    out = await _read(monkeypatch, _sealed_rows(), role="")
    assert out.not_shown == ([SEALED] if auth_required else [])
    assert (SEALED in out.days[0].counts) is (not auth_required)


def test_every_audit_and_validation_code_has_a_meaning() -> None:
    """Fails when a code a pass can store answers no sentence, or an unknown code
    answers one."""
    for code in namespace_audit.FINDING_CODES:
        assert handler.meaning("audit", code) == namespace_audit._TEXT[code][0] != "", code
    for check in namespace_validate._CONTRACT:
        assert handler.meaning("validate", check), check
    for kind in worklist.KINDS:
        assert handler.meaning("worklist", kind.kind) == kind.reason != ""
    for source in ("audit", "validate", "worklist", "knowledge", "elsewhere"):
        assert handler.meaning(source, "no_such_code") == ""


def test_knowledge_codes_read_their_meaning() -> None:
    """Fails when a document-check code a pass stores answers no sentence, or another
    sentence than the finding's detail."""
    for code in check_rules.CODES:
        assert handler.meaning("knowledge", code) == document_checks.CHECKS[code].detail != ""


@needs_clickhouse
async def test_a_row_whose_maps_disagree_is_answered_and_fails_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a counted key with no stored severity or rule version fails the call
    instead of reading as version 0 with no severity."""
    rows = [
        _stored(0, {"audit.a": 2, "audit.b": 5}, versions={}, severity={}),
        _stored(1, {"audit.a": 1, "audit.b": 1}, versions={"audit.a": 1}, severity={}),
    ]
    out = await _read(monkeypatch, rows)
    assert [(c.key, c.severity, c.rule_version) for c in out.codes] == [
        ("audit.a", "", 0),
        ("audit.b", "", 0),
    ]
    today = out.days[0]
    assert today.counts == {"audit.a": 2, "audit.b": 5}
    # Version 0 on both days compares; version 0 against 1 is a changed rule.
    assert (today.rose, today.rule_changed) == (["audit.b"], ["audit.a"])
