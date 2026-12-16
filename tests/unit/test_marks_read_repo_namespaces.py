"""The namespaces a `repo` list and inspect's repository totals read
(`marks_read.repo_namespaces`, `event_namespaces`): candidates read a page at a time, the
ones the caller cannot read dropped before the cap of 200, a cut list noted under the op
reading it, and the gate's own rules when auth is off; no statement runs."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from server.knowledge.app import marks_read
from server.knowledge.store import document_marks
from server.observability import degradations
from server.operations.base import Role

CAP = marks_read.REPO_NAMESPACES_MAX


class _Gate:
    """A token's gate that admits the namespaces in `readable` at viewer."""

    readable: frozenset[str] = frozenset()

    def __init__(self, auth: Any, org: str) -> None:
        assert org == "acme"

    async def admits(self, namespace: str, role: Role) -> bool:
        assert role is Role.VIEWER
        return namespace in self.readable


class _Pages:
    """The candidate namespaces a store read pages through, as a test sets them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.namespaces: list[str] = []
        self.afters: list[str] = []
        monkeypatch.setattr(document_marks, "repo_namespaces_page", self._open)
        monkeypatch.setattr(document_marks, "event_namespaces_page", self._events)
        monkeypatch.setattr(document_marks, "NAMESPACES_PAGE", 100)
        monkeypatch.setattr(marks_read, "current_auth", lambda: object())
        monkeypatch.setattr(marks_read, "CachedGate", _Gate)

    def _page(self, after: str) -> list[str]:
        self.afters.append(after)
        later = [ns for ns in self.namespaces if ns > after]
        return later[: document_marks.NAMESPACES_PAGE]

    async def _open(self, org: str, repo_id: str, *, after: str) -> list[str]:
        assert (org, repo_id) == ("acme", "r1")
        return self._page(after)

    async def _events(
        self, org: str, repo_id: str, *, first: date, last: date, after: str
    ) -> list[str]:
        assert (org, repo_id, first, last) == ("acme", "r1", date(2026, 3, 1), date(2026, 3, 30))
        return self._page(after)


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> _Pages:
    return _Pages(monkeypatch)


def _names(count: int, prefix: str = "ns") -> list[str]:
    return [f"{prefix}{n:04}" for n in range(count)]


async def _repo(op: str = "knowledge.list") -> list[str]:
    return await marks_read.repo_namespaces("acme", "r1", op=op)


async def _events(op: str = "knowledge.inspect") -> list[str]:
    first, last = date(2026, 3, 1), date(2026, 3, 30)
    return await marks_read.event_namespaces("acme", "r1", first=first, last=last, op=op)


@pytest.mark.parametrize("read", [_repo, _events])
async def test_unreadable_namespaces_are_dropped_before_the_cap(
    pages: _Pages, monkeypatch: pytest.MonkeyPatch, read: Any
) -> None:
    """Fails when namespaces the caller cannot read count toward the cap and crowd out
    readable ones on a later page, or a page is read past the last."""
    secret, open_ = _names(300, "a-secret"), _names(CAP, "b-open")
    pages.namespaces = [*secret, *open_]
    monkeypatch.setattr(_Gate, "readable", frozenset(open_))
    with degradations.scoped():
        assert await read() == open_
        assert degradations.current() == []
    assert pages.afters == ["", secret[99], secret[199], secret[299], open_[99], open_[199]]


@pytest.mark.parametrize(
    ("read", "op"),
    [(_repo, "knowledge.list"), (_repo, "knowledge.inspect"), (_events, "knowledge.inspect")],
)
@pytest.mark.parametrize(("readable", "capped"), [(CAP, False), (CAP + 1, True)])
async def test_a_cut_list_is_noted_under_the_op_reading_it(
    pages: _Pages, monkeypatch: pytest.MonkeyPatch, read: Any, op: str, readable: int, capped: bool
) -> None:
    """Fails when exactly 200 readable namespaces are noted as cut, 201 are not cut to 200
    with a note, or the note names another op than the one reading them."""
    pages.namespaces = _names(readable)
    monkeypatch.setattr(_Gate, "readable", frozenset(pages.namespaces))
    with degradations.scoped():
        assert await read(op) == pages.namespaces[:CAP]
        noted = degradations.current()
    assert noted == ([f"{op}: repo_namespaces_capped (r1)"] if capped else [])


async def test_auth_off_asks_the_gate_for_each_namespace(
    pages: _Pages, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, with auth off, a namespace is kept without the gate's own rules
    (`row_reach`) admitting it at viewer, or a refusal it could not verify keeps one."""
    asked: list[tuple[str, str, Role]] = []
    answers = {"docs": True, "secret": False, "team": True, "unverified": None}

    async def reach(org: str, namespace: str, role: Role) -> bool | None:
        asked.append((org, namespace, role))
        return answers[namespace]

    monkeypatch.setattr(marks_read, "current_auth", lambda: None)
    monkeypatch.setattr(marks_read, "row_reach", reach)
    pages.namespaces = sorted(answers)
    assert await _repo() == ["docs", "team"]
    assert asked == [("acme", ns, Role.VIEWER) for ns in pages.namespaces]
