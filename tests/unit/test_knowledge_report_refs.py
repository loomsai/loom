"""A report reference is readable when what it points at exists for the caller: a run of
the namespace, the reflection memory at that key under the report's identity tuple, and a
gap of the latest build, for an admin only and while `knowledge.gaps.list` shows it. A
schema check's result is readable when it is a result of the report's own target, read
in the report's namespace. A correction's inputs add a report, a memory by its id and the
namespace's own document, each read with its revision, its hash and the person it belongs
to."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import gaps as gaps_app
from server.knowledge.app import report_refs
from server.knowledge.app.report_refs import RefRead
from server.knowledge.domain.reports import ReportRefused, check_evidence
from server.memory.app.handlers import ReadableRow
from server.settings import settings

ROW = {"org": "o", "namespace": "ns", "agent": "a", "user_id": "bob", "session_id": "s1"}
RESULT_ID = "0b5d1c1e-58a4-4a9e-8d57-6c1f0e2a9b33"
RESULT = f"schema_check:{RESULT_ID}"
# The target whose check stored RESULT_ID: a shared memory, and a document at the same key.
CHECKED_KEY = "recipes/daily-users"


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """What exists: runs, reflection keys, gaps and one check result; returns each lookup made."""
    asked: list[tuple[str, ...]] = []

    async def run_exists(org: str, namespace: str, run_id: str) -> bool:
        asked.append(("run", org, namespace, run_id))
        return run_id == "r1"

    async def readable_version(input: Any) -> ReadableRow | None:
        asked.append(("memory", input.user_id, input.session_id, input.memory_key))
        if input.memory_key != "reflection:r1":
            return None
        return ReadableRow(1, "a" * 64, "a", input.user_id, input.session_id, "active", False, "")

    async def gap_for_draft(org: str, namespace: str, gap_id: str) -> dict[str, Any] | None:
        asked.append(("gap", gap_id))
        return {"head": "x"} if gap_id == "g1" else None

    async def result_exists(
        org: str, namespace: str, target_kind: str, target_key: str, agent: str, result_id: str
    ) -> bool:
        asked.append(("result", org, namespace, target_kind, target_key, agent, result_id))
        return (org, namespace, target_key, result_id) == ("o", "ns", CHECKED_KEY, RESULT_ID)

    monkeypatch.setattr("server.tasks.app.run.run_exists", run_exists)
    monkeypatch.setattr("server.memory.app.handlers.readable_version", readable_version)
    monkeypatch.setattr(report_refs.gaps_store, "gap_for_draft", gap_for_draft)
    monkeypatch.setattr(report_refs.schema_checks_store, "result_exists", result_exists)
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(gaps_app, "every_replica_erases_gaps", lambda: True)
    monkeypatch.setattr(gaps_app, "current_capture_level", lambda: "query")
    return asked


def _report(target_kind: str = "memory", **fields: Any) -> dict[str, Any]:
    """A report's row about the checked target: the shared memory row unless `fields`
    say otherwise."""
    shared = {"user_id": "-", "session_id": "-", "target_key": CHECKED_KEY, "target_copy": ""}
    return {**ROW, **shared, "target_kind": target_kind, **fields}


def test_each_kind_is_read_as_its_own_op_reads_it(held: list[tuple[str, ...]]) -> None:
    refs = ["run:r1", "run:r2", "reflection:r1", "reflection:r2", "gap:g1", "gap:g2", "x:1"]
    other = "schema_check:11111111-2222-4333-8444-555555555555"
    got = asyncio.run(report_refs.readable(_report(), [*refs, RESULT, other], admin=True))
    assert got == ["run:r1", "reflection:r1", "gap:g1", RESULT]
    assert ("run", "o", "ns", "r1") in held
    # The reflection is read under the report's identity tuple, at the reference as its key.
    assert ("memory", "-", "-", "reflection:r1") in held
    of_bob = asyncio.run(report_refs.readable(ROW, ["reflection:r1"], admin=True))
    assert of_bob == ["reflection:r1"] and ("memory", "bob", "s1", "reflection:r1") in held


def test_a_check_result_of_the_reports_target_is_readable(held: list[tuple[str, ...]]) -> None:
    """Fails when the result is looked up outside the report's namespace and target; a
    document's check is stored under agent '-' whatever agent the report holds."""
    assert asyncio.run(report_refs.readable(_report(), [RESULT], admin=False)) == [RESULT]
    assert held == [("result", "o", "ns", "memory", CHECKED_KEY, "a", RESULT_ID)]
    held.clear()
    document = _report("document")
    assert asyncio.run(report_refs.readable(document, [RESULT], admin=False)) == [RESULT]
    assert held == [("result", "o", "ns", "document", CHECKED_KEY, "-", RESULT_ID)]


def test_a_result_of_another_target_is_not_readable(held: list[tuple[str, ...]]) -> None:
    """The result is stored under another key of the namespace: fails when it resolves."""
    report = _report(target_key="recipes/weekly-users")
    assert asyncio.run(report_refs.readable(report, [RESULT, "run:r1"], admin=True)) == ["run:r1"]
    assert ("result", "o", "ns", "memory", "recipes/weekly-users", "a", RESULT_ID) in held


@pytest.mark.parametrize("scope", [{"user_id": "bob"}, {"session_id": "s1"}])
def test_a_result_cited_by_one_users_memory_report_is_not_readable(
    held: list[tuple[str, ...]], scope: dict[str, str]
) -> None:
    """A check is attached to the shared row: fails when a lookup is made at all."""
    assert asyncio.run(report_refs.readable(_report(**scope), [RESULT], admin=True)) == []
    assert held == []


def test_a_mirrored_copys_report_reads_no_check_result(held: list[tuple[str, ...]]) -> None:
    """A copy at the same address is another item than the namespace's own document."""
    copy = _report("document", target_copy="c" * 32)
    assert asyncio.run(report_refs.readable(copy, [RESULT], admin=True)) == []
    assert held == []


def test_a_missing_knowledge_report_cites_no_check_result(held: list[tuple[str, ...]]) -> None:
    """A report with no target names no item a check is attached to."""
    missing = _report("", target_key="")
    assert asyncio.run(report_refs.readable(missing, [RESULT], admin=True)) == []
    assert held == []


@pytest.mark.parametrize(
    "ref",
    [
        "schema_check:",
        f"schema_check:{RESULT_ID.upper()}",
        f"schema_check:{RESULT_ID.replace('-', '')}",
        f"{RESULT} ",
        f"{RESULT}\n",
        "schema_check:" + "a" * 129,
    ],
    ids=["no id", "upper case", "no hyphens", "trailing space", "newline", "129 characters"],
)
def test_a_malformed_schema_check_reference_is_refused(
    held: list[tuple[str, ...]], ref: str
) -> None:
    """The id is bound as a UUID in the lookup: any other text is refused before a
    statement, in the words that name the four kinds."""
    with pytest.raises(ReportRefused) as refused:
        check_evidence([ref])
    assert str(refused.value) == (
        f"evidence reference {ref[:40]!r} is not gap:<id>, reflection:<id>, run:<id> or"
        " schema_check:<result id>"
    )
    assert held == []


def test_read_each_holds_at_most_the_reads_one_request_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the references of a whole plan are read at once."""
    open_now = peak = 0

    async def read(scope: Any, ref: str, **who: Any) -> RefRead:
        nonlocal open_now, peak
        open_now += 1
        peak = max(peak, open_now)
        await asyncio.sleep(0)
        open_now -= 1
        return RefRead(0, "", ref)

    monkeypatch.setattr(report_refs, "_read", read)
    refs = [f"run:r{n}" for n in range(5 * report_refs.READS_AT_ONCE)]
    got = asyncio.run(report_refs.read_each(ROW, refs, admin=True, person=None))
    assert [read.person for read in got if read is not None] == refs
    assert peak == report_refs.READS_AT_ONCE


def test_a_gap_is_read_only_by_an_admin(held: list[tuple[str, ...]]) -> None:
    assert asyncio.run(report_refs.readable(ROW, ["gap:g1", "run:r1"], admin=False)) == ["run:r1"]
    # Not even looked up for a caller who may not read it.
    assert not [a for a in held if a[0] == "gap"]


@pytest.mark.parametrize(
    "switch",
    [
        ("settings", "knowledge_gaps_enabled", False),
        ("gaps", "current_capture_level", lambda: "off"),
        ("gaps", "every_replica_erases_gaps", lambda: False),
    ],
    ids=["gaps off", "capture off", "older replica"],
)
def test_a_stored_gap_is_not_read_while_the_gap_list_shows_none(
    held: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch, switch: tuple[str, str, Any]
) -> None:
    # The build that holds g1 is still stored: it expires by its TTL, never shown meanwhile.
    owner, name, value = switch
    monkeypatch.setattr(settings if owner == "settings" else gaps_app, name, value)
    assert asyncio.run(report_refs.readable(ROW, ["gap:g1", "run:r1"], admin=True)) == ["run:r1"]
    assert not [a for a in held if a[0] == "gap"]


MEMORY_ID = "5f0c8b52-7d4e-4c55-9a51-0d1c2b3a4f5e"


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """A report bob filed, a shared memory row and the namespace's own document; returns
    each lookup made."""
    asked: list[tuple[str, ...]] = []

    async def latest(org: str, namespace: str, report_id: str) -> dict[str, Any] | None:
        asked.append(("report", org, namespace, report_id))
        return {"version": 4, "reporter": "bob"} if report_id == "rep1" else None

    async def readable_by_id(org: str, namespace: str, memory_id: str) -> ReadableRow | None:
        asked.append(("memory", org, namespace, memory_id))
        if memory_id != MEMORY_ID:
            return None
        return ReadableRow(9, "b" * 64, "a", "carol", "-", "active", False, "")

    async def document_copy(
        org: str, namespace: str, source_uri: str, copy: str | None = None, *, publish: bool
    ) -> Any:
        asked.append(("document", source_uri, repr(copy), str(publish)))
        if source_uri != "docs/a:b.md":
            return None
        return SimpleNamespace(revision=2, content_sha256="c" * 64), ""

    monkeypatch.setattr(report_refs.reports_store, "latest", latest)
    monkeypatch.setattr("server.memory.app.handlers.readable_by_id", readable_by_id)
    monkeypatch.setattr("server.knowledge.app.document_reads.document_copy", document_copy)
    return asked


def test_a_report_a_memory_and_a_document_are_read_with_revision_hash_and_owner(
    held: list[tuple[str, ...]], records: list[tuple[str, ...]]
) -> None:
    refs = [
        "report:rep1",
        f"memory:{MEMORY_ID}",
        "document:docs/a:b.md",
        "reflection:r1",
        "run:r1",
        "report:rep2",
        "memory:none",
        "document:docs/other.md",
    ]
    got = asyncio.run(report_refs.read_each(ROW, refs, admin=False, person="bob"))
    assert got == [
        RefRead(4, "", "bob"),
        # The row is stored for carol: her erasure reaches what keeps its hash.
        RefRead(9, "b" * 64, "carol"),
        RefRead(2, "c" * 64, ""),
        RefRead(1, "a" * 64, "bob"),
        RefRead(0, "", ""),
        None,
        None,
        None,
    ]
    # The address after the kind is the key whole, read in the namespace's own copy only.
    assert ("document", "docs/a:b.md", "''", "False") in records
    assert ("memory", "o", "ns", MEMORY_ID) in records


@pytest.mark.parametrize(
    ("person", "admin", "read"),
    [
        ("bob", False, True),
        ("erin", False, False),
        ("erin", True, True),
        (None, False, False),
        ("", False, False),
    ],
    ids=["filer", "another person", "admin", "unresolved person", "no person"],
)
def test_a_report_is_read_by_its_filer_and_an_admin_only(
    records: list[tuple[str, ...]], person: str | None, admin: bool, read: bool
) -> None:
    got = asyncio.run(report_refs.read_each(ROW, ["report:rep1"], admin=admin, person=person))
    assert (got[0] is not None) is read
    # The same answer as a report that does not exist.
    if not read:
        assert got == asyncio.run(
            report_refs.read_each(ROW, ["report:rep2"], admin=admin, person=person)
        )
