"""A namespace's open problem reports, counted and listed by what they are about: the two
statements over loom.knowledge_reports and the functions other planes call for them. The
statements run against ClickHouse in tests/integration/test_knowledge_report_counts.py."""

from __future__ import annotations

import asyncio
import dataclasses
import re
from datetime import datetime
from typing import Any, get_args
from unittest.mock import AsyncMock

import pytest

from server.knowledge.app import report_counts
from server.knowledge.app.report_counts import (
    OpenReportCounts,
    ReportedTarget,
    ReportedTargets,
)
from server.knowledge.domain.reports import (
    FINAL_STATES,
    OPEN_STATES,
    ReportKind,
    ReportPage,
    ReportState,
)
from server.knowledge.store import reports as reports_store

FILED = datetime(2026, 1, 5, 9, 30, 0, 123000)
_SEQUENTIAL = "SETTINGS select_sequential_consistency = 1"


class _CH:
    """Records each statement with its parameters and answers the scripted rows."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return self.rows


def _count_statement() -> tuple[str, dict[str, Any]]:
    ch = _CH([{"missing": 0, "incorrect": 0, "outdated": 0, "remove": 0, "oldest_at": None}])
    asyncio.run(reports_store.open_counts("o", "ns", ch=ch))
    [call] = ch.calls
    return call


def _target_statement(limit: int = 5) -> tuple[str, dict[str, Any]]:
    ch = _CH([])
    asyncio.run(reports_store.open_on_targets("o", "ns", limit, ch=ch))
    [call] = ch.calls
    return call


def _target_row(n: int, **kw: Any) -> dict[str, Any]:
    return {
        "target_kind": "memory",
        "shown_key": f"policy/{n}",
        "mirrored": 0,
        "at_agent": "docs-bot",
        "at_user": "-",
        "at_session": "-",
        "reports": 9 - n,
        "newest": f"r-{n}",
        **kw,
    }


def test_the_count_reads_one_namespace() -> None:
    sql, params = _count_statement()
    assert f"FROM {reports_store.TABLE} FINAL" in sql
    assert "WHERE org = {org:String} AND namespace = {ns:String}" in sql
    assert "AND state IN {states:Array(String)}" in sql
    # The states are bound from the one constant, never written into the statement.
    assert not any(f"'{state}'" in sql for state in get_args(ReportState))
    assert params == {"org": "o", "ns": "ns", "states": list(OPEN_STATES)}
    assert sql.endswith(_SEQUENTIAL)


def test_the_statement_counts_each_kind_and_the_oldest_open_report() -> None:
    sql, _ = _count_statement()
    for kind in get_args(ReportKind):
        assert f"countIf(kind = '{kind}') AS {kind}" in sql
    assert "minOrNull(created_at) AS oldest_at" in sql
    # One aggregate row: a grouped read would leave out a kind with no open report.
    assert "GROUP BY" not in sql


def test_open_states_are_every_state_that_is_not_final() -> None:
    assert set(OPEN_STATES) == set(get_args(ReportState)) - FINAL_STATES
    assert len(OPEN_STATES) == len(set(OPEN_STATES))


def test_the_counts_name_every_report_kind() -> None:
    counted = [f.name for f in dataclasses.fields(OpenReportCounts) if f.type == "int"]
    assert counted == list(get_args(ReportKind))


def test_the_answer_maps_the_row_and_sums_the_total(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"missing": 2, "incorrect": 0, "outdated": 1, "remove": 4, "oldest_at": FILED}
    read = AsyncMock(return_value=row)
    monkeypatch.setattr(reports_store, "open_counts", read)
    got = asyncio.run(report_counts.open_report_counts("o", "ns"))
    assert got == OpenReportCounts(missing=2, incorrect=0, outdated=1, remove=4, oldest_at=FILED)
    # A removal request waits on an admin as the other kinds do.
    assert got.total == 7
    read.assert_awaited_once_with("o", "ns")


def test_no_open_report_is_zeros_and_no_time(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"missing": 0, "incorrect": 0, "outdated": 0, "remove": 0, "oldest_at": None}
    monkeypatch.setattr(reports_store, "open_counts", AsyncMock(return_value=row))
    got = asyncio.run(report_counts.open_report_counts("o", "ns"))
    assert (got.missing, got.incorrect, got.outdated, got.remove, got.total) == (0, 0, 0, 0, 0)
    assert got.oldest_at is None


def test_the_target_read_stays_in_one_namespace_and_folds_a_document_once() -> None:
    sql, params = _target_statement(limit=7)
    assert f"FROM {reports_store.TABLE} FINAL" in sql
    assert "WHERE org = {org:String} AND namespace = {ns:String}" in sql
    assert "AND state IN {states:Array(String)}" in sql
    assert not any(f"'{state}'" in sql for state in get_args(ReportState))
    assert "AND kind IN ('incorrect', 'outdated') AND target_kind != ''" in sql
    # The stored identity is a memory's row and a document's reporter: it is projected,
    # and so grouped, for a memory only.
    for column, alias in (
        ("agent", "at_agent"),
        ("user_id", "at_user"),
        ("session_id", "at_session"),
    ):
        assert f"if(target_kind = 'memory', {column}, '') AS {alias}" in sql
    grouped = sql.split(" GROUP BY ")[1].split(" ORDER BY ")[0]
    assert grouped == "target_kind, target_key, target_copy, at_agent, at_user, at_session"
    assert "LIMIT {n:UInt32}" in sql
    assert params == {"org": "o", "ns": "ns", "states": list(OPEN_STATES), "n": 7}
    assert sql.endswith(_SEQUENTIAL)


def test_no_alias_shadows_a_column() -> None:
    for sql, _ in (_count_statement(), _target_statement()):
        aliases = re.findall(r"\bAS (\w+)", sql)
        assert aliases
        assert not set(aliases) & set(reports_store.COLUMNS)


def test_a_mirrored_copy_is_answered_without_its_address() -> None:
    sql, _ = _target_statement()
    assert "if(target_copy = '', target_key, '') AS shown_key" in sql
    assert "target_copy != '' AS mirrored" in sql
    # Neither the address nor the copy is selected as stored.
    selected = sql.split(" FROM ")[0]
    assert selected.count("target_key") == 1 and selected.count("target_copy") == 2
    ordered = sql.split(" ORDER BY ")[1].split(" LIMIT ")[0]
    assert "target_key" not in ordered and "target_copy" not in ordered
    assert ordered.startswith("reports DESC, ") and ordered.endswith(", newest")
    assert {f.name for f in dataclasses.fields(ReportedTarget)} == {
        "kind",
        "key",
        "agent",
        "user_id",
        "session_id",
        "reports",
        "newest_report_id",
        "mirrored",
        "held",
    }


def _document_row(n: int, address: str, *, mirrored: bool = False) -> dict[str, Any]:
    """A reported document as the statement answers it: a mirrored copy has no address."""
    return _target_row(
        n,
        target_kind="document",
        shown_key="" if mirrored else address,
        mirrored=int(mirrored),
        at_agent="",
        at_user="",
        at_session="",
    )


def test_reported_targets_mark_only_a_held_own_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a mirrored copy, an address the namespace holds no document at or a
    memory is `held`, when a document the namespace holds, deleted or not, is not, when
    an address is looked up outside the caller's namespace, or when a namespace with no
    reported own document reads the document store."""
    rows = [
        _target_row(0, shown_key="kb://held.md"),
        _document_row(1, "kb://held.md"),
        _document_row(2, "kb://deleted.md"),
        _document_row(3, "kb://gone.md"),
        _document_row(4, "kb://held.md", mirrored=True),
    ]
    monkeypatch.setattr(reports_store, "open_on_targets", AsyncMock(return_value=ReportPage(rows)))
    # The store answers the addresses that have a document, deleted ones included.
    known = AsyncMock(return_value={"kb://held.md", "kb://deleted.md"})
    monkeypatch.setattr(report_counts.documents_store, "known_uris", known)
    got = asyncio.run(report_counts.reported_targets("o", "ns", 5))
    assert [(t.kind, t.key, t.mirrored, t.held) for t in got.targets] == [
        ("memory", "kb://held.md", False, False),
        ("document", "kb://held.md", False, True),
        ("document", "kb://deleted.md", False, True),
        ("document", "kb://gone.md", False, False),
        ("document", "", True, False),
    ]
    # One lookup, of the own documents alone, in the namespace asked.
    known.assert_awaited_once_with("o", "ns", ["kb://held.md", "kb://deleted.md", "kb://gone.md"])

    # A row over the cap is not looked up, and no own document sends no lookup.
    known.reset_mock()
    assert asyncio.run(report_counts.reported_targets("o", "ns", 1)).targets[0].held is False
    known.assert_not_awaited()


def test_the_held_documents_are_looked_up_a_slice_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the addresses of many reported documents are bound in one parameter,
    which a form field of the client cannot carry."""
    from server.core.ch_params import FIELD_BYTES

    address = "kb://" + "a" * 4000
    rows = [_document_row(n % 9, f"{address}/{n}") for n in range(600)]
    assert sum(len(r["shown_key"]) for r in rows) > FIELD_BYTES
    monkeypatch.setattr(reports_store, "open_on_targets", AsyncMock(return_value=ReportPage(rows)))
    asked: list[list[str]] = []

    async def known_uris(org: str, namespace: str, source_uris: list[str]) -> set[str]:
        asked.append(source_uris)
        return set(source_uris[:1])

    monkeypatch.setattr(report_counts.documents_store, "known_uris", known_uris)
    got = asyncio.run(report_counts.reported_targets("o", "ns", 600))
    assert len(asked) > 1 and [u for part in asked for u in part] == [r["shown_key"] for r in rows]
    assert sum(t.held for t in got.targets) == len(asked)


def test_a_failed_held_document_read_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a document store that did not answer reads as "the namespace holds
    none of them": the caller would count each reported document as not listed."""
    rows = [_document_row(1, "kb://held.md")]
    monkeypatch.setattr(reports_store, "open_on_targets", AsyncMock(return_value=ReportPage(rows)))
    failed = AsyncMock(side_effect=ConnectionError("no replica answered"))
    monkeypatch.setattr(report_counts.documents_store, "known_uris", failed)
    with pytest.raises(ConnectionError):
        asyncio.run(report_counts.reported_targets("o", "ns", 5))


def test_a_read_that_filled_says_so_and_answers_cap_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = 2
    mirrored = _target_row(
        2, target_kind="document", shown_key="", mirrored=1, at_agent="", at_user="", at_session=""
    )
    read = AsyncMock(return_value=ReportPage([_target_row(0), _target_row(1), mirrored]))
    monkeypatch.setattr(reports_store, "open_on_targets", read)
    got = asyncio.run(report_counts.reported_targets("o", "ns", cap))
    # One row over the cap is read, which is how a full read is seen, and not answered.
    read.assert_awaited_once_with("o", "ns", cap + 1)
    assert got.filled
    assert got.targets == (
        ReportedTarget("memory", "policy/0", "docs-bot", "-", "-", 9, "r-0", False),
        ReportedTarget("memory", "policy/1", "docs-bot", "-", "-", 8, "r-1", False),
    )

    read.return_value = ReportPage([_target_row(0), mirrored])
    got = asyncio.run(report_counts.reported_targets("o", "ns", cap))
    assert not got.filled
    assert got.targets[1] == ReportedTarget("document", "", "", "", "", 7, "r-2", True)

    read.return_value = ReportPage([])
    assert asyncio.run(report_counts.reported_targets("o", "ns", cap)) == ReportedTargets((), False)

    # A read that stopped at the reports' scan cap leaves targets out, however few it holds.
    read.return_value = ReportPage([_target_row(0)], capped=True)
    got = asyncio.run(report_counts.reported_targets("o", "ns", cap))
    assert got.filled and len(got.targets) == 1


@pytest.mark.parametrize("cap", [0, -1])
def test_a_cap_below_one_is_refused(monkeypatch: pytest.MonkeyPatch, cap: int) -> None:
    """A cap of -1 would read `LIMIT 0` and answer "no target" for a namespace with some."""
    read = AsyncMock(return_value=ReportPage([]))
    monkeypatch.setattr(reports_store, "open_on_targets", read)
    with pytest.raises(ValueError, match="cap"):
        asyncio.run(report_counts.reported_targets("o", "ns", cap))
    read.assert_not_awaited()


def test_a_failed_read_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zeros or an empty list for a table that was not read would show as "no report"."""
    # An aggregate with no GROUP BY answers one row: an empty answer is not a count.
    with pytest.raises(ValueError):
        asyncio.run(reports_store.open_counts("o", "ns", ch=_CH([])))

    failed = AsyncMock(side_effect=ConnectionError("no replica answered"))
    monkeypatch.setattr(reports_store, "open_counts", failed)
    monkeypatch.setattr(reports_store, "open_on_targets", failed)
    with pytest.raises(ConnectionError):
        asyncio.run(report_counts.open_report_counts("o", "ns"))
    with pytest.raises(ConnectionError):
        asyncio.run(report_counts.reported_targets("o", "ns", 5))
