"""Who `knowledge.reports.list` serves: every report to an admin, a caller's own to anyone
else, the two person filters, the page that says it was cut, and the refusals decided
before any report is read. And what `knowledge.reports.get` says of the caller and of a
memory target's row."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.knowledge.api.models_reports import (
    KnowledgeReportsListInput,
    KnowledgeReportsListOutput,
)
from server.knowledge.app import record_writes
from server.knowledge.app import reports as reports_app
from server.knowledge.app.people import PersonUnresolved
from server.knowledge.domain.reports import ReportPage
from server.knowledge.store import reports as reports_store
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.test_knowledge_reports import (
    DOC_ID,
    NS,
    ORG,
    _as,
    _get,
    _known,
    _Store,
    _submit,
    _target,
    _update,
    store,  # noqa: F401
)


class _Listed:
    """The statement's person predicates over the fake store: `reporter` and `assignee`
    apply before the `limit`, as in the statement. Records what each read was asked."""

    def __init__(self, rows: _Store) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []
        self.copies: list[str] = []

    async def list_reports(
        self, org: str, namespace: str, *, reporter: str, assignee: str, limit: int, **kw: Any
    ) -> ReportPage:
        self.calls.append({"reporter": reporter, "assignee": assignee, "limit": limit})
        every = await self.rows.list_reports(org, namespace, limit=len(self.rows.rows), **kw)
        mine = [r for r in every.rows if not reporter or r["reporter"] == reporter]
        return ReportPage([r for r in mine if not assignee or r["assignee"] == assignee][:limit])

    async def copies_at(self, org: str, namespace: str, target_key: str, **kw: Any) -> list[str]:
        self.copies.append(target_key)
        return list(await self.rows.copies_at(org, namespace, target_key))


@pytest.fixture
def listed(store: _Store, monkeypatch: pytest.MonkeyPatch) -> _Listed:  # noqa: F811
    seen = _Listed(store)
    monkeypatch.setattr(reports_store, "list_reports", seen.list_reports)
    monkeypatch.setattr(reports_store, "copies_at", seen.copies_at)
    return seen


def _list(**kw: Any) -> KnowledgeReportsListOutput:
    return asyncio.run(
        reports_app.handle_knowledge_reports_list(
            KnowledgeReportsListInput(org=ORG, namespace=NS, **kw)
        )
    )


def _ids(out: KnowledgeReportsListOutput) -> set[str]:
    return {r.report_id for r in out.reports}


def _no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.auth.context.current_auth", lambda: None)


def test_the_list_is_reachable_by_a_viewer_and_never_replayed() -> None:
    """Fails when the queue is declared a write (a `readonly` MCP connection then refuses
    it and no SDK sends it again after a failure), and when it may be replayed."""
    op = OPERATIONS_BY_NAME["knowledge.reports.list"]
    assert op.required_role is Role.VIEWER
    assert op.idempotent and op.read_only
    # A replayed page would serve mirrored addresses without their proofs.
    assert op.replays is False


def test_a_caller_below_administrator_lists_only_their_own_reports(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    _submit()
    _as(monkeypatch, "bob")
    own = {_submit().report_id, _submit(problem="The plan was renamed.").report_id}
    for role in (Role.WRITER, Role.VIEWER):
        _as(monkeypatch, "bob", role)
        for filters in ({}, {"filed_by_me": True}, {"reporter": "bob"}):
            out = _list(**filters)
            assert (_ids(out), out.truncated) == (own, False), (role, filters)
            assert listed.calls[-1]["reporter"] == "bob", (role, filters)
        # Another person's name answers as for someone who filed nothing, with no read.
        listed.calls.clear()
        for filters in ({}, {"target_key": "pricing/plan"}, {"limit": 1}):
            out = _list(reporter="alice", **filters)
            assert (out.reports, out.truncated) == ([], False), (role, filters)
        assert listed.calls == [] and listed.copies == []


def test_a_caller_below_administrator_never_counts_another_caller_s_report(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    _submit()
    _submit(problem="The plan was renamed.")
    _as(monkeypatch, "bob")
    own = _submit().report_id
    # Two other reports match the page's filters; the caller's one row fills the page.
    out = _list(limit=1)
    assert (_ids(out), out.truncated) == ({own}, False)


def test_assigned_to_me_compares_the_stored_person(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def folded(org: str, subject: str) -> str:
        return subject.lower()

    monkeypatch.setattr(record_writes, "folded_person", folded)
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    taken = _submit().report_id
    _submit(problem="The plan was renamed.")
    _as(monkeypatch, "Maria@Example.test", Role.ADMIN)
    _update(report_id=taken, action="take")
    out = _list(assigned_to_me=True)
    assert _ids(out) == {taken}
    # The spelling the directory folds the token onto, which `take` stored.
    assert listed.calls[-1]["assignee"] == "maria@example.test"
    assert listed.calls[-1]["reporter"] == ""


def test_an_administrator_s_filed_by_me_lists_what_they_filed(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    _submit()
    _as(monkeypatch, "maria", Role.ADMIN)
    own = _submit().report_id
    assert len(_list().reports) == 2
    assert _ids(_list(filed_by_me=True)) == {own}
    # A named reporter is used as sent.
    assert len(_list(reporter="alice").reports) == 1


def test_a_person_filter_beside_its_named_filter_is_refused() -> None:
    base = {"org": ORG, "namespace": NS}
    for pair in (
        {"assigned_to_me": True, "assignee": "maria"},
        {"filed_by_me": True, "reporter": "alice"},
    ):
        with pytest.raises(PydanticValidationError):
            KnowledgeReportsListInput(**base, **pair)
        for name, value in pair.items():
            KnowledgeReportsListInput(**base, **{name: value})
    # The two flags name two columns, so they go together.
    KnowledgeReportsListInput(**base, assigned_to_me=True, filed_by_me=True)
    KnowledgeReportsListInput(**base, assigned_to_me=True, reporter="alice")


def test_a_full_list_says_it_is_truncated(listed: _Listed, monkeypatch: pytest.MonkeyPatch) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    for problem in ("The price changed.", "The plan was renamed.", "The tier is gone."):
        _submit(problem=problem)
    _as(monkeypatch, "maria", Role.ADMIN)
    cut = _list(limit=2)
    assert (len(cut.reports), cut.truncated) == (2, True)
    # One row more than the page answers it: no second read counts.
    assert [c["limit"] for c in listed.calls] == [3]
    whole = _list(limit=3)
    assert (len(whole.reports), whole.truncated) == (3, False)
    assert listed.calls[-1]["limit"] == 4


def test_the_detail_says_who_filed_it(
    store: _Store,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    rid = _submit().report_id
    assert _get(rid).report.filed_by_me is True
    _as(monkeypatch, "maria", Role.ADMIN)
    assert _get(rid).report.filed_by_me is False

    async def unfolded(org: str, subject: str) -> str:
        raise PersonUnresolved("the directory could not be read")

    # An admin whose person cannot be folded reads the report, unmatched as its reporter.
    monkeypatch.setattr(record_writes, "folded_person", unfolded)
    assert _get(rid).report.filed_by_me is False
    # With auth off no token names a caller, so every caller is the reporter.
    _no_token(monkeypatch)
    assert _get(rid).report.filed_by_me is True


def _row_identity(report_id: str) -> tuple[str, str, str]:
    report = _get(report_id).report
    return report.target_agent, report.target_user_id, report.target_session_id


def test_a_memory_target_s_identity_is_served_only_to_its_reader(
    store: _Store,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    memory = _submit(user_id="u1", session_id="s1").report_id
    document = _submit(
        target_kind="document", target_key="drive://plans/q3.md", target_doc_id=DOC_ID
    ).report_id
    missing = _submit(kind="missing", target_kind="", target_key="").report_id
    for subject, role in (("alice", Role.WRITER), ("maria", Role.ADMIN)):
        _as(monkeypatch, subject, role)
        assert _row_identity(memory) == ("claude-code", "u1", "s1"), subject
        assert _row_identity(document) == ("", "", ""), subject
        assert _row_identity(missing) == ("", "", ""), subject
    # The stored row still holds the tuple; a caller who cannot read the target, its
    # reporter included, is not served it.
    _target(monkeypatch, None)
    assert store.rows[memory]["user_id"] == "u1"
    for subject, role in (("alice", Role.WRITER), ("maria", Role.ADMIN)):
        _as(monkeypatch, subject, role)
        assert _row_identity(memory) == ("", "", ""), subject


def test_a_reporter_s_row_on_a_copy_they_may_not_know_lists_without_its_address(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "drive://plans/q3.md"
    _as(monkeypatch, "alice")
    _target(monkeypatch, (7, "a" * 64))
    rid = _submit(
        target_kind="document", target_key=uri, target_version=7, target_doc_id=DOC_ID
    ).report_id
    # The copy's access list drops the reporter.
    _target(monkeypatch, None)
    _known(monkeypatch, set())
    rows = _list().reports
    assert [(r.report_id, r.target_key, r.target_version) for r in rows] == [(rid, "", 0)]
    assert _list(target_key=uri).reports == []
    # The reporter wrote the address, so the detail serves it.
    assert _get(rid).report.target_key == uri


def test_with_auth_off_the_person_filters_filter_nothing(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    for subject in ("alice", "bob"):
        _as(monkeypatch, subject)
        _submit()
    _no_token(monkeypatch)
    out = _list(assigned_to_me=True, filed_by_me=True)
    assert len(out.reports) == 2
    assert listed.calls[-1] == {"reporter": "", "assignee": "", "limit": 51}


@pytest.mark.parametrize(
    ("failure", "refusal"),
    [
        (PersonUnresolved("the directory could not be read"), BackendUnavailableError),
        (PersonUnresolved("tied", tied=True), AuthInsufficientError),
    ],
)
def test_a_caller_whose_person_cannot_be_resolved_gets_no_list(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch, failure: Exception, refusal: type
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    _submit()
    asked: list[str] = []

    async def unfolded(org: str, subject: str) -> str:
        asked.append(subject)
        raise failure

    monkeypatch.setattr(record_writes, "folded_person", unfolded)
    for subject, role, filters in (
        ("alice", Role.WRITER, {}),
        ("alice", Role.VIEWER, {"filed_by_me": True}),
        ("maria", Role.ADMIN, {"assigned_to_me": True}),
        ("maria", Role.ADMIN, {"filed_by_me": True}),
    ):
        _as(monkeypatch, subject, role)
        with pytest.raises(refusal):
            _list(**filters)
    assert listed.calls == [] and listed.copies == []
    # An admin who sends no person filter is served, and the directory is not asked.
    asked.clear()
    _as(monkeypatch, "maria", Role.ADMIN)
    assert len(_list().reports) == 1 and asked == []


def test_a_caller_below_administrator_with_no_person_is_refused(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    _submit()
    # The store reads an empty reporter as no filter, so an empty person never reaches it.
    monkeypatch.setattr(record_writes, "person", AsyncMock(return_value=""))
    with pytest.raises(AuthInsufficientError):
        _list()
    assert listed.calls == []


@pytest.mark.parametrize("role", [Role.ADMIN, Role.WRITER])
def test_an_undecided_role_fails_the_list(
    listed: _Listed, monkeypatch: pytest.MonkeyPatch, role: Role
) -> None:
    _target(monkeypatch, (3, "a" * 64))
    _as(monkeypatch, "alice")
    _submit()
    # A grant or classification read failed: the role is neither admin nor less.
    monkeypatch.setattr("server.auth.authz.row_reach", AsyncMock(return_value=None))
    person = AsyncMock(return_value="alice")
    monkeypatch.setattr(record_writes, "person", person)
    _as(monkeypatch, "alice", role)
    for filters in ({}, {"filed_by_me": True}, {"reporter": "bob"}):
        with pytest.raises(BackendUnavailableError):
            _list(**filters)
    assert listed.calls == [] and listed.copies == []
    person.assert_not_awaited()
