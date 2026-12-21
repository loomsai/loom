"""A copy's audit subject as a reader of the destination gets it: whole for a caller
who reads the copy's source namespace, and for every other caller, an unreadable
subject and a failed scope check included, without the source's name and, for a copy
rule run, without the counts of the source.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth import authz
from server.auth.fail_closed import answered_unverified
from server.core import request_work
from server.core.errors import BackendUnavailableError
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.app import restricted_access
from server.memory.api.models_copy_rules import MemoryCopyRuleRunInput, MemoryCopyRuleRunOutput
from server.memory.api.ops_copy_rules import memory_copy_rule_run
from server.memory.app import copy_rule_audit
from server.memory.app.copy_rules import run_audit_subject
from server.memory.domain.copy_rules import (
    RUN_EVENT,
    RUN_SUBJECT_KEPT,
    RUN_SUBJECT_WITHHELD,
    scoped_run_subject,
)
from server.operations.base import Role

APPLIED = [{"memory_key": "runbook/deploy", "target_memory_id": "m-1", "content_sha256": "ab" * 32}]
SUBJECT: dict[str, Any] = {
    "rule_id": "runbooks",
    "revision": 3,
    "conditions_sha256": "cd" * 32,
    "from_namespace": "notes",
    "dry_run": False,
    "matched": 41,
    "would_apply": 0,
    "applied": 1,
    "failed": 2,
    "noop": 5,
    "refused": 7,
    "already_copied": 26,
    "pending": 4,
    "truncated": False,
    "reasons": {"pending": 5, "sensitive": 7},
    "applied_rows": APPLIED,
}
# Stored as the audit log stores it: key order and spacing are the writer's.
STORED = json.dumps(SUBJECT)
DESTINATION_FIELDS = {
    "rule_id": "runbooks",
    "revision": 3,
    "conditions_sha256": "cd" * 32,
    "from_namespace": "",
    "dry_run": False,
    "applied": 1,
    "failed": 2,
    "pending": 4,
    "applied_rows": APPLIED,
    "source_counts": "withheld",
}


def test_a_non_reader_of_the_source_keeps_destination_fields_only() -> None:
    answered = caller_audit_subject(RUN_EVENT, STORED, readable_sources=frozenset({"other"}))
    assert json.loads(answered) == DESTINATION_FIELDS
    assert not set(RUN_SUBJECT_WITHHELD) & set(json.loads(answered))
    # The stored form a withheld answer falls back to keeps the name; the answer does not.
    assert scoped_run_subject(SUBJECT) == {**DESTINATION_FIELDS, "from_namespace": "notes"}
    # A field that names who and what made a run is kept where a row holds it, and one
    # in neither list is dropped.
    later = {**SUBJECT, "trigger": "schedule", "executed_as": "copy_rule:runbooks@3", "new": 9}
    kept = scoped_run_subject(later)
    assert (kept["trigger"], kept["executed_as"]) == ("schedule", "copy_rule:runbooks@3")
    assert "new" not in kept


def test_a_reader_of_the_source_gets_the_subject_whole() -> None:
    answered = caller_audit_subject(RUN_EVENT, STORED, readable_sources=frozenset({"notes"}))
    # Byte for byte: no key is added, sorted or spaced again.
    assert answered == STORED


def test_the_default_withholds() -> None:
    assert json.loads(caller_audit_subject(RUN_EVENT, STORED)) == DESTINATION_FIELDS


@pytest.mark.parametrize("stored", ["not json", "[1, 2]", '"notes"', "", "null"])
def test_a_subject_that_is_not_an_object_is_withheld_whole(stored: str) -> None:
    for readable in (frozenset(), frozenset({"notes"})):
        answered = caller_audit_subject(RUN_EVENT, stored, readable_sources=readable)
        assert json.loads(answered) == {"source_counts": "withheld"}
    # A source that is not a name is no source a caller reads.
    odd = json.dumps({**SUBJECT, "from_namespace": ["notes"]})
    answered = caller_audit_subject(RUN_EVENT, odd, readable_sources=frozenset({"notes"}))
    assert "matched" not in json.loads(answered)


@pytest.mark.parametrize(
    "event", ["memory.copy_rule.set", "memory.copy_to", "memory.cross_promote"]
)
def test_a_save_or_a_copy_names_its_source_only_to_a_reader_of_it(event: str) -> None:
    """Fails when a rule save's or a copy's audit row tells a caller who does not read
    the source its name or the id of the source row, or changes any other field."""
    fields = {"rule_id": "runbooks", "from_namespace": "notes", "to_namespace": "team"}
    for row in (fields, {**fields, "from_memory_id": "m-1", "to_memory_id": "m-2"}):
        stored = json.dumps(row)
        assert caller_audit_subject(event, stored, readable_sources=frozenset({"notes"})) == stored
        for readable in (frozenset(), frozenset({"other"})):
            answered = caller_audit_subject(event, stored, readable_sources=readable)
            assert json.loads(answered) == {
                **row,
                "from_namespace": "",
                **({"from_memory_id": ""} if "from_memory_id" in row else {}),
            }
    # A row that names no source, or is no JSON object, is answered as stored.
    for plain in (json.dumps({"rule_id": "runbooks"}), "not json", "[]"):
        assert caller_audit_subject(event, plain) == plain


def test_other_events_are_untouched() -> None:
    readable = frozenset({"notes"})
    failed = json.dumps({"saga_id": "s", "error": "memory.delete: Code: 60. DB::Exception: x"})
    cut = json.loads(caller_audit_subject("erasure.failed", failed, readable_sources=readable))
    assert cut == {"saga_id": "s", "error": "memory.delete"}
    written = json.dumps({"memory_key": "k", "matched": 3, "from_namespace": "elsewhere"})
    assert caller_audit_subject("memory.set", written) == written
    assert caller_audit_subject("memory.set", "not json") == "not json"


def test_every_field_a_run_records_is_kept_or_withheld() -> None:
    row = {"memory_key": "k", "agent": "a", "session_id": "-", "memory_id": "m"}
    answer = MemoryCopyRuleRunOutput(
        rule_id="runbooks",
        revision=1,
        from_namespace="notes",
        conditions_sha256="ab" * 32,
        matched=1,
        would_apply=0,
        noop=0,
        refused=0,
        already_copied=0,
        truncated=False,
        rows=[{**row, "content_sha256": "ab" * 32, "status": "applied", "target_memory_id": "t"}],
        dry_run=False,
        applied=1,
    )
    run = MemoryCopyRuleRunInput(org="acme", namespace="team", rule_id="runbooks")
    recorded = set(run_audit_subject(run, answer.model_dump()))
    kept, withheld = set(RUN_SUBJECT_KEPT), set(RUN_SUBJECT_WITHHELD)
    assert not kept & withheld
    assert recorded <= kept | withheld, f"unclassed: {sorted(recorded - kept - withheld)}"
    assert withheld <= recorded


def test_the_event_name_is_the_ops() -> None:
    assert RUN_EVENT == memory_copy_rule_run.name


class _Checks:
    """The scope check and the restricted-access note of `readable_sources`: the caller
    reads `reads`, a check of a namespace in `raises` fails, the grant of one in `unread`
    could not be read, and each call is kept."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        reads: set[str],
        raises: set[str],
        unread: frozenset[str] = frozenset(),
    ) -> None:
        self.asked: list[str] = []
        self.noted: list[tuple[str, str]] = []

        async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
            assert (org, role) == ("acme", Role.VIEWER)
            self.asked.append(namespace)
            if namespace in raises:
                raise BackendUnavailableError("the grant read failed")
            return None if namespace in unread else namespace in reads

        async def note(auth: Any, *, op: str, org: str, namespace: str, transport: str) -> bool:
            self.noted.append((op, namespace))
            return False

        monkeypatch.setattr(authz, "row_reach", row_reach)
        monkeypatch.setattr(restricted_access, "note_restricted_access", note)


def _run(source: Any) -> tuple[str, str]:
    return RUN_EVENT, json.dumps({**SUBJECT, "from_namespace": source})


async def test_rows_of_other_events_cost_no_scope_check(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = _Checks(monkeypatch, {"notes"}, set())
    others = [
        ("memory.set", json.dumps({"from_namespace": "notes"})),
        ("memory.copy_to", json.dumps({"to_namespace": "notes"})),
        (RUN_EVENT, "not json"),
        (RUN_EVENT, "[]"),
        _run(7),
        _run(""),
    ]
    assert await copy_rule_audit.readable_sources("acme", others, op="audit.list") == frozenset()
    assert await copy_rule_audit.readable_sources("acme", [], op="audit.list") == frozenset()
    assert (checks.asked, checks.noted) == ([], [])
    # A run, a save and a copy that name a source make one check for each source, and
    # a source the caller reads is noted for the op.
    saved = ("memory.copy_rule.set", json.dumps({"from_namespace": "notes"}))
    copied = ("memory.copy_to", json.dumps({"from_namespace": "kept"}))
    readable = await copy_rule_audit.readable_sources(
        "acme", [*others, _run("notes"), _run("hidden"), saved, copied], op="erasure.export"
    )
    assert readable == frozenset({"notes"})
    assert checks.asked == ["hidden", "kept", "notes"]
    assert checks.noted == [("erasure.export", "notes")]


async def test_a_scope_check_that_raises_withholds_that_source(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    checks = _Checks(monkeypatch, {"down", "notes"}, {"down"})
    rows = [_run("down"), _run("notes")]
    with caplog.at_level("WARNING"):
        readable = await copy_rule_audit.readable_sources("acme", rows, op="audit.list")
    assert readable == frozenset({"notes"}) and checks.asked == ["down", "notes"]
    assert "BackendUnavailableError" in caplog.text and "grant read failed" not in caplog.text
    down, notes = (
        json.loads(caller_audit_subject(event, subject, readable_sources=readable))
        for event, subject in rows
    )
    assert "matched" not in down and down["source_counts"] == "withheld"
    assert notes["matched"] == 41 and "source_counts" not in notes


async def test_a_source_whose_grant_could_not_be_read_is_withheld_and_marks_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks = _Checks(monkeypatch, {"notes"}, set(), frozenset({"unread"}))
    rows = [_run("notes"), _run("unread")]
    request_work.begin()
    readable = await copy_rule_audit.readable_sources("acme", rows, op="audit.list")
    assert readable == frozenset({"notes"}) and checks.asked == ["notes", "unread"]
    # Only the source the caller reads is noted, and the unread grant marks the request.
    assert checks.noted == [("audit.list", "notes")]
    assert answered_unverified()


async def test_a_page_of_500_run_rows_checks_each_source_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = [f"source-{n}" for n in range(10)]
    checks = _Checks(monkeypatch, set(sources[:5]), set())
    page = [_run(sources[n % 10]) for n in range(500)]
    readable = await copy_rule_audit.readable_sources("acme", page, op="audit.list")
    assert readable == frozenset(sources[:5])
    assert checks.asked == sorted(sources)
    assert len(checks.noted) == 5


async def test_a_copys_ledger_row_names_its_source_only_to_a_reader_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`erasure.export` answers agent_events rows with their arguments. Fails when the
    ledger row of a copy tells a caller who does not read the source its name, when a
    source in both sections is checked twice, or when another row or field changes."""
    checks = _Checks(monkeypatch, {"notes"}, set())
    copies = [
        {"operation": op, "args": {"from_namespace": source, "memory_key": "k"}}
        for op in ("memory.copy_to", "memory.cross_promote", "memory.copy_rule.set")
        for source in ("notes", "hidden")
    ]
    # A run's answer names the source in the ledger as `out_from_namespace`.
    runs = [
        {"operation": RUN_EVENT, "args": {"out_from_namespace": source, "rule_id": "r"}}
        for source in ("notes", "hidden")
    ]
    others = [
        {"operation": "memory.set", "args": {"from_namespace": "hidden"}},
        {"operation": "memory.set", "args": {"out_from_namespace": "hidden"}},
        {"operation": "memory.copy_to", "args": {"memory_key": "k"}},
        {"operation": "memory.copy_to", "args": {}},
    ]
    readable = await copy_rule_audit.readable_sources(
        "acme", [_run("hidden")], op="erasure.export", ledger_rows=[*copies, *runs, *others]
    )
    assert readable == frozenset({"notes"}) and checks.asked == ["hidden", "notes"]
    answered = [copy_rule_audit.scoped_ledger_row(row, readable) for row in [*copies, *runs]]
    assert [row["args"] for row in answered] == [
        {"from_namespace": "notes", "memory_key": "k"},
        {"from_namespace": "", "memory_key": "k"},
    ] * 3 + [
        {"out_from_namespace": "notes", "rule_id": "r"},
        {"out_from_namespace": "", "rule_id": "r"},
    ]
    assert [copy_rule_audit.scoped_ledger_row(row, readable) for row in others] == others
