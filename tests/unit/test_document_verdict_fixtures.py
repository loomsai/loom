"""tests/fixtures/document_verdicts.json holds audit rows in the subject shapes their
writers emit, and both document checks (the dashboard's and `loom audit document`) build
their sentences from it. Each writer is called here and its subject's key set compared
with every fixture row of its kind: a writer that renames or drops a key fails here,
not in a check that silently reads it as empty."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import pytest

from server.knowledge.api.models_sources import KnowledgeSourceExcludeInput
from server.knowledge.app import hold_release, removal_audit, speaker_documents
from server.knowledge.app.source_exclusions import exclude_audit_subject
from server.knowledge.domain.removals import Removal
from server.knowledge.store.document_purge import PurgeResult

FIXTURES = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "document_verdicts.json").read_text()
)
ADDRESS = "https://api.zoom.us/v2/meetings/kJ8xQ2==/recordings"


def _rows() -> Iterator[dict[str, Any]]:
    for case in FIXTURES["cases"]:
        yield from case["rows"]
    yield from FIXTURES["day"]["rows"]


def _key_sets(event_type: str, **matching: Any) -> set[frozenset[str]]:
    """The key sets of every fixture row of `event_type` whose subject holds `matching`, a
    key matched to None being absent (a preview row aside: no writer of these types emits
    one yet)."""
    return {
        frozenset(r["subject"])
        for r in _rows()
        if r["event_type"] == event_type
        and all(r["subject"].get(k) == v for k, v in matching.items())
        and r["subject"].get("dry_run") is not True
        and r["subject"].get("action") != "preview"
    }


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every subject `audit.emit` and `audit.emit_many` were given, with its type."""
    out: list[tuple[str, dict[str, Any]]] = []

    async def emit_many(event_type: str, *, subjects: list[dict[str, Any]], **_: Any) -> None:
        out.extend((event_type, s) for s in subjects)

    async def emit(event_type: str, *, subject: dict[str, Any], **_: Any) -> None:
        out.append((event_type, subject))

    monkeypatch.setattr(removal_audit.audit, "emit_many", emit_many)
    monkeypatch.setattr(hold_release.audit, "emit", emit)
    monkeypatch.setattr(speaker_documents.audit, "emit_many", emit_many)
    return out


@pytest.mark.parametrize(
    "event_type", [removal_audit.REMOVED, removal_audit.DEFERRED, removal_audit.PURGED]
)
async def test_removal_rows_carry_the_fixture_keys(
    emitted: list[tuple[str, dict[str, Any]]], event_type: str
) -> None:
    """A record that names no mechanism, as one written before records named one."""
    row = removal_audit.RemovedRow(
        "acme", "legal", ADDRESS, "transcript", datetime(2026, 11, 4, 15), "retention", "a"
    )
    await removal_audit.audit_removed([row], event_type=event_type, pass_id="p_1", actor="w")
    ((emitted_type, subject),) = emitted
    assert emitted_type == event_type
    assert _key_sets(event_type, mechanism=None) == {frozenset(subject)}


@pytest.mark.parametrize("cause", get_args(speaker_documents.PurgeCause))
async def test_older_version_purge_rows_carry_the_fixture_keys(
    emitted: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    cause: speaker_documents.PurgeCause,
) -> None:
    async def purge_documents(*_: Any, **__: Any) -> PurgeResult:
        return PurgeResult(done=[ADDRESS], left=[], statements=1)

    monkeypatch.setattr(speaker_documents.document_purge, "purge_documents", purge_documents)
    await speaker_documents.purge_older_versions(
        "acme", "legal", {ADDRESS: 3}, pass_id="p_1", actor="w", cause=cause
    )
    ((event_type, subject),) = emitted
    assert event_type == removal_audit.PURGED
    assert (subject["purge_cause"], subject["mechanism"]) == (cause, cause)
    assert subject["older_versions"] is True
    assert _key_sets(event_type, older_versions=True) == {frozenset(subject)}


async def test_whole_purge_rows_carry_the_fixture_keys(
    emitted: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`speaker_documents.purge_deleted`'s row names no older versions: the document goes."""
    record = Removal(
        removal_id="r1",
        kind="privacy",
        cause="erasure",
        state="removed",
        source_name="",
        item_type="transcript",
        item_time=None,
        hold_ids=(),
        pass_id="p_1",
        source_uri=ADDRESS,
        doc_id="d1",
    )

    async def removed_records_of(*_: Any) -> dict[str, list[Removal]]:
        return {ADDRESS: [record]}

    async def purge_documents(*_: Any, **__: Any) -> PurgeResult:
        return PurgeResult(done=[ADDRESS], left=[], statements=1)

    async def set_state(*_: Any, **__: Any) -> None:
        return None

    removals = speaker_documents.document_removals
    monkeypatch.setattr(removals, "removed_records_of", removed_records_of)
    monkeypatch.setattr(removals, "set_state", set_state)
    monkeypatch.setattr(speaker_documents.document_purge, "purge_documents", purge_documents)
    await speaker_documents.purge_deleted(
        "acme", "legal", {ADDRESS: "d1"}, erasure_id="p_1", actor="w"
    )
    ((event_type, subject),) = emitted
    assert event_type == removal_audit.PURGED
    assert "older_versions" not in subject
    assert _key_sets(event_type, mechanism="erasure", older_versions=None) == {frozenset(subject)}


def test_exclusion_rows_carry_the_fixture_keys() -> None:
    link = "https://drive.google.com/file/d/1AbC/view"
    input = KnowledgeSourceExcludeInput(org="acme", namespace="legal", name="a", add=[link])
    subject = exclude_audit_subject(input, {"name": "a", "excluded": 1, "retired": [link]})
    assert _key_sets("knowledge.source.exclude") == {frozenset(subject)}


async def test_release_leg_rows_carry_the_fixture_keys(
    emitted: list[tuple[str, dict[str, Any]]],
) -> None:
    record = Removal(
        removal_id="r1",
        kind="removal",
        cause="retention",
        state="deferred",
        source_name="board-calls",
        item_type="transcript",
        item_time=None,
        hold_ids=(7,),
        pass_id="p_1",
        source_uri=ADDRESS,
        address_sha256=removal_audit.address_sha256(ADDRESS),
    )
    await hold_release._audit_retired("acme", "legal", [record], "p_2")
    ((event_type, subject),) = emitted
    assert event_type == "knowledge.delete"
    assert _key_sets(event_type, reason="legal_hold_released") == {frozenset(subject)}


@pytest.mark.parametrize("cause", get_args(speaker_documents.RewriteCause))
async def test_rewritten_rows_carry_the_fixture_keys(
    emitted: list[tuple[str, dict[str, Any]]], cause: speaker_documents.RewriteCause
) -> None:
    d = SimpleNamespace(source_uri=ADDRESS)
    r = SimpleNamespace(turns_removed=2, participants_removed=0, retitled=False)
    await speaker_documents.audit_rewritten(
        "acme",
        "legal",
        d,  # type: ignore[arg-type]
        r,  # type: ignore[arg-type]
        cause=cause,
        run_id="p_1",
        actor="w",
    )
    ((event_type, subject),) = emitted
    assert event_type == speaker_documents.REWRITTEN_EVENT
    assert _key_sets(event_type, cause=cause) == {frozenset(subject)}
