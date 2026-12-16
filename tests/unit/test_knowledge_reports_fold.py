"""`knowledge.reports.list` with `group_by: ["target"]`: one row for each reported
revision with its counts, what one row is, whose reports are folded, the address a row
serves, the cut, and the revision filter that lists what a row counted. The handler runs
over the fake store's rows with the store's own statements on clickhouse-local, so a
count, a group key or a filter that is wrong in the statement fails here."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.knowledge.api.models_reports import (
    KnowledgeReportsListInput,
    KnowledgeReportsListOutput,
    KnowledgeReportTarget,
)
from server.knowledge.app import document_reads
from server.knowledge.app import reports as reports_app
from server.knowledge.store import reports as reports_store
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_knowledge_reports import (
    DOC_ID,
    NS,
    ORG,
    _as,
    _known,
    _Store,
    _submit,
    _target,
    store,  # noqa: F401
)

_STATEMENTS = (reports_store.list_reports, reports_store.fold_by_target, reports_store.copies_at)
MIRROR = "acl-0123456789abcdef01234567/11111111-1111-4111-8111-111111111111"
T0 = datetime(2026, 1, 5, 9, 30, 0, 123000)


class _Statements:
    """The queue's three statements as the store sends them, run on clickhouse-local over
    the fake store's rows. Counts each fold and list read."""

    def __init__(self, rows: _Store) -> None:
        self.rows = rows
        self.read: list[str] = []

    def _ch(self) -> LocalCH:
        setup = [ddl("knowledge_reports")]
        if self.rows.rows:
            columns = ", ".join(reports_store.COLUMNS)
            data = "\n".join(json.dumps(r, default=str) for r in self.rows.rows.values())
            setup.append(
                f"INSERT INTO {reports_store.TABLE} ({columns})"
                f" SELECT {columns} FROM format(JSONEachRow, $${data}$$)"
            )
        return LocalCH(*setup)

    def bound(self, statement: Any) -> Any:
        async def run(org: str, namespace: str, *args: Any, **kw: Any) -> Any:
            self.read.append(statement.__name__)
            return await statement(org, namespace, *args, ch=self._ch(), **kw)

        return run


@pytest.fixture
def queue(store: _Store, monkeypatch: pytest.MonkeyPatch) -> _Statements:  # noqa: F811
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    statements = _Statements(store)
    for statement in _STATEMENTS:
        monkeypatch.setattr(reports_store, statement.__name__, statements.bound(statement))
    return statements


def _list(**kw: Any) -> KnowledgeReportsListOutput:
    return asyncio.run(
        reports_app.handle_knowledge_reports_list(
            KnowledgeReportsListInput(org=ORG, namespace=NS, **kw)
        )
    )


def _fold(**kw: Any) -> KnowledgeReportsListOutput:
    out = _list(group_by=["target"], **kw)
    # A fold answers no report beside its rows.
    assert out.reports == []
    return out


def _counts(row: KnowledgeReportTarget) -> tuple[int, int, int]:
    return row.report_count, row.reporter_count, row.run_count


def _file(
    monkeypatch: pytest.MonkeyPatch, reporter: str, problem: str, version: int = 3, **kw: Any
) -> str:
    """One report by `reporter` in the words `problem`, about `version` of its target."""
    _target(monkeypatch, (version, "a" * 64))
    _as(monkeypatch, reporter)
    if kw.get("target_kind") == "document":
        kw.setdefault("target_doc_id", DOC_ID)
    return str(_submit(problem=problem, **kw).report_id)


def _filed_at(rows: _Store, report_id: str, minutes: int) -> None:
    """The report was filed `minutes` after `T0`: two filings of one test are a
    millisecond apart otherwise, and the fold orders by the newest."""
    rows.rows[report_id]["created_at"] = T0 + timedelta(minutes=minutes)


def test_the_fold_counts_reports_reporters_and_runs(
    store: _Store,  # noqa: F811
    queue: _Statements,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three reports by two reporters in two runs on one revision, one report on the
    next, and two reporters in one run on a document: a count of the wrong thing, such
    as reports where reporters belong, fails."""
    first = [
        _file(monkeypatch, "alice", "The price changed.", run_id="r1"),
        _file(monkeypatch, "alice", "The plan was renamed.", run_id="r2"),
        _file(monkeypatch, "bob", "The price changed.", run_id="r1"),
    ]
    later = _file(monkeypatch, "bob", "Still wrong.", version=4, run_id="r3")
    document = {"target_kind": "document", "target_key": "docs/pricing.md"}
    pages = [
        _file(monkeypatch, "alice", "The page is old.", version=7, run_id="r9", **document),
        _file(monkeypatch, "bob", "The page is old.", version=7, run_id="r9", **document),
    ]
    for minutes, ids in enumerate((first, [later], pages)):
        for report_id in ids:
            _filed_at(store, report_id, minutes)
    _known(monkeypatch, {"docs/pricing.md"})
    _as(monkeypatch, "maria", Role.ADMIN)
    out = _fold()
    assert [(t.target_kind, t.target_key, t.target_version) for t in out.targets] == [
        ("document", "docs/pricing.md", 7),
        ("memory", "pricing/plan", 4),
        ("memory", "pricing/plan", 3),
    ]
    assert [_counts(t) for t in out.targets] == [(2, 2, 1), (1, 1, 1), (3, 2, 2)]
    assert [t.last_reported_at for t in out.targets] == [
        T0 + timedelta(minutes=minutes) for minutes in (2, 1, 0)
    ]
    assert out.targets[1].target_version_text == "4"
    assert out.truncated is False
    # One statement on the reports for the fold, and no flat list beside it.
    assert queue.read == ["fold_by_target"]


def test_a_report_that_names_no_run_adds_no_run(
    queue: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    _file(monkeypatch, "alice", "The price changed.")
    _file(monkeypatch, "bob", "The price changed.", run_id="r1")
    _as(monkeypatch, "maria", Role.ADMIN)
    [row] = _fold().targets
    assert _counts(row) == (2, 2, 1)


def test_two_copies_of_a_document_fold_apart(
    store: _Store,  # noqa: F811
    queue: _Statements,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace's own document and a mirrored copy at one address, at one revision:
    a group key without the copy would count the two as one revision's reports."""
    document = {"target_kind": "document", "target_key": "docs/pricing.md"}
    _file(monkeypatch, "alice", "The page is old.", **document)
    mirrored = _file(monkeypatch, "bob", "The page is old.", **document)
    store.rows[mirrored]["target_copy"] = MIRROR
    _known(monkeypatch, {"docs/pricing.md"})
    _as(monkeypatch, "maria", Role.ADMIN)
    rows = _fold().targets
    assert [(t.target_key, t.target_version, _counts(t)) for t in rows] == [
        ("docs/pricing.md", 3, (1, 1, 0))
    ] * 2
    # The copy is not served, as the flat list does not serve it.
    assert "target_copy" not in KnowledgeReportTarget.model_fields


def test_two_rows_at_one_key_fold_apart(
    queue: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two users' rows at one key and one version are two targets, each served with the
    identity tuple its reports store; a document row names none."""
    _file(monkeypatch, "alice", "The price changed.", user_id="alice", session_id="s1")
    _file(monkeypatch, "bob", "The price changed.", user_id="bob")
    _file(monkeypatch, "bob", "Also the name.", user_id="bob")
    _file(monkeypatch, "bob", "Old.", target_kind="document", target_key="docs/pricing.md")
    _known(monkeypatch, {"docs/pricing.md"})
    _as(monkeypatch, "maria", Role.ADMIN)
    rows = {
        (t.target_kind, t.target_agent, t.target_user_id, t.target_session_id): _counts(t)
        for t in _fold().targets
    }
    assert rows == {
        ("memory", "claude-code", "alice", "s1"): (1, 1, 0),
        ("memory", "claude-code", "bob", "-"): (2, 1, 0),
        ("document", "", "", ""): (1, 1, 0),
    }


def test_a_copy_the_caller_may_not_know_folds_with_no_address(
    store: _Store,  # noqa: F811
    queue: _Statements,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row about a document the caller may not know of is kept, as the flat list keeps
    such a report, with its counts and without its address or revision. A filter on the
    address finds no such row."""
    hidden = {"target_kind": "document", "target_key": "gdrive:plan"}
    for reporter in ("alice", "bob"):
        _file(monkeypatch, reporter, "The plan is old.", version=5, **hidden)
    known = _file(
        monkeypatch, "alice", "Old.", target_kind="document", target_key="docs/pricing.md"
    )
    for report_id, row in store.rows.items():
        if report_id != known:
            row["target_copy"] = MIRROR
        _filed_at(store, report_id, int(report_id == known))
    _known(monkeypatch, {"docs/pricing.md"})
    _as(monkeypatch, "maria", Role.ADMIN)
    shown, withheld = _fold().targets
    assert (shown.target_key, shown.target_version) == ("docs/pricing.md", 3)
    assert (withheld.target_kind, withheld.target_key) == ("document", "")
    assert (withheld.target_version, withheld.target_version_text) == (0, "0")
    assert _counts(withheld) == (2, 2, 0)
    assert "gdrive" not in withheld.model_dump_json()
    # The flat list keeps the two reports the same way.
    assert sorted(r.target_key for r in _list().reports) == ["", "", "docs/pricing.md"]
    out = _fold(target_key="gdrive:plan")
    assert (out.targets, out.truncated) == ([], False)
    assert _list(target_key="gdrive:plan").reports == []


def test_reports_with_no_target_are_left_out_of_the_fold(
    queue: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    _file(monkeypatch, "alice", "No refund policy.", kind="missing", target_kind="", target_key="")
    _as(monkeypatch, "maria", Role.ADMIN)
    out = _fold()
    assert (out.targets, out.truncated) == ([], False)
    assert len(_list().reports) == 1
    _file(monkeypatch, "alice", "The price changed.")
    _as(monkeypatch, "maria", Role.ADMIN)
    assert [t.target_key for t in _fold().targets] == ["pricing/plan"]


def test_a_fold_row_holds_no_text_field() -> None:
    """A fold row is counts, a time and what its reports are about: no one's words and
    no one's name."""
    assert set(KnowledgeReportTarget.model_fields) == {
        "target_kind",
        "target_key",
        "target_version",
        "target_version_text",
        "target_agent",
        "target_user_id",
        "target_session_id",
        "report_count",
        "reporter_count",
        "run_count",
        "last_reported_at",
    }


def test_a_filled_fold_says_it_is_truncated(
    store: _Store,  # noqa: F811
    queue: _Statements,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`limit + 1` reported revisions answer `limit` rows and say so; `limit` of them do
    not. The cut keeps the revisions reported last, and two that were reported at one
    time are cut in the order of their keys."""
    for n in range(3):
        report_id = _file(monkeypatch, "alice", "Old.", target_key=f"plan/{n}")
        _filed_at(store, report_id, 0 if n < 2 else 5)
    _as(monkeypatch, "maria", Role.ADMIN)
    out = _fold(limit=2)
    assert [t.target_key for t in out.targets] == ["plan/2", "plan/0"]
    assert out.truncated is True
    whole = _fold(limit=3)
    assert [t.target_key for t in whole.targets] == ["plan/2", "plan/0", "plan/1"]
    assert whole.truncated is False


def test_the_revision_filter_lists_what_the_fold_row_counted(
    queue: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list a fold row opens: under the row's kind, key and revision the flat list
    holds as many reports as the row counted, and no report of another revision."""
    version = 1765432109876543211  # above 2^53: decimal text keeps it exact
    for reporter in ("alice", "bob"):
        _file(monkeypatch, reporter, "The price changed.", version=version)
    _file(monkeypatch, "alice", "Still wrong.", version=version + 1)
    _file(monkeypatch, "alice", "Another fact.", version=version, target_key="pricing/tiers")
    _as(monkeypatch, "maria", Role.ADMIN)
    rows = _fold().targets
    assert len(rows) == 3
    for row in rows:
        opened = _list(
            target_kind=row.target_kind,
            target_key=row.target_key,
            target_version=row.target_version_text,
        )
        assert len(opened.reports) == row.report_count, row
        assert {r.target_version_text for r in opened.reports} == {row.target_version_text}
        # The fold takes the same filter, and then holds that row alone.
        assert _fold(target_key=row.target_key, target_version=row.target_version).targets == [row]


def test_a_revision_filter_of_zero_is_a_filter(
    store: _Store,  # noqa: F811
    queue: _Statements,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document that was never numbered is reported at revision 0: `0` lists those
    reports alone, and no filter lists every revision."""
    document = {"target_kind": "document", "target_key": "docs/pricing.md"}
    unnumbered = _file(monkeypatch, "alice", "The page is old.", **document)
    store.rows[unnumbered]["target_version"] = 0
    numbered = _file(monkeypatch, "bob", "The page is old.", version=2, **document)
    _known(monkeypatch, {"docs/pricing.md"})
    _as(monkeypatch, "maria", Role.ADMIN)
    key = {"target_key": "docs/pricing.md"}
    for zero in (0, "0"):
        assert [r.report_id for r in _list(**key, target_version=zero).reports] == [unnumbered]
        assert [t.target_version for t in _fold(**key, target_version=zero).targets] == [0]
    assert {r.report_id for r in _list(**key).reports} == {unnumbered, numbered}
    assert {t.target_version for t in _fold(**key).targets} == {0, 2}


def test_a_revision_filter_names_its_item() -> None:
    """A revision with no key would match a report about a document whose revision the
    caller is not served, and so say it: refused before anything is read."""
    for group_by in ([], ["target"]):
        with pytest.raises(PydanticValidationError, match="target_key"):
            KnowledgeReportsListInput(org=ORG, namespace=NS, target_version=3, group_by=group_by)
    for version in (-1, 2**64, "three", "3.0"):
        with pytest.raises(PydanticValidationError):
            KnowledgeReportsListInput(
                org=ORG, namespace=NS, target_key="pricing/plan", target_version=version
            )
    kept = KnowledgeReportsListInput(
        org=ORG, namespace=NS, target_key="pricing/plan", target_version="18446744073709551615"
    )
    assert kept.target_version == 2**64 - 1
    assert KnowledgeReportsListInput(org=ORG, namespace=NS).target_version is None


def test_a_caller_below_administrator_folds_only_their_own_reports(
    queue: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reporter predicate is in the fold's statement: another person's report adds
    to no count and makes no row, and naming another reporter answers nothing."""
    _file(monkeypatch, "alice", "The price changed.")
    _file(monkeypatch, "alice", "Another fact.", target_key="pricing/tiers")
    _file(monkeypatch, "bob", "The price changed.")
    _file(monkeypatch, "bob", "The plan was renamed.", run_id="r1")
    for role in (Role.WRITER, Role.VIEWER):
        _as(monkeypatch, "bob", role)
        for filters in ({}, {"filed_by_me": True}, {"reporter": "bob"}):
            out = _fold(**filters)
            assert [(t.target_key, _counts(t)) for t in out.targets] == [
                ("pricing/plan", (2, 1, 1))
            ], (role, filters)
        queue.read.clear()
        out = _fold(reporter="alice")
        assert (out.targets, out.truncated, queue.read) == ([], False, [])
    _as(monkeypatch, "maria", Role.ADMIN)
    assert {t.target_key: _counts(t) for t in _fold().targets} == {
        "pricing/plan": (3, 2, 1),
        "pricing/tiers": (1, 1, 0),
    }


def test_an_unknown_group_by_is_refused() -> None:
    for group_by in (["reporter"], ["kind"], ["target", "target"], "target"):
        with pytest.raises(PydanticValidationError):
            KnowledgeReportsListInput(org=ORG, namespace=NS, group_by=group_by)
    assert KnowledgeReportsListInput(org=ORG, namespace=NS).group_by == []


def test_a_failed_known_documents_read_fails_the_fold(
    queue: _Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chaos: the read of which documents the caller may know of fails. The fold fails
    with it: an answer would serve addresses nobody checked, or leave rows out."""
    _file(monkeypatch, "alice", "Old.", target_kind="document", target_key="docs/pricing.md")

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the document store is away")

    monkeypatch.setattr(document_reads, "known_documents", unread)
    _as(monkeypatch, "maria", Role.ADMIN)
    with pytest.raises(RuntimeError, match="the document store is away"):
        _fold()
    with pytest.raises(RuntimeError, match="the document store is away"):
        _fold(target_key="docs/pricing.md")
