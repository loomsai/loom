"""The code namespaces a caller reads and maintains (`server/code/app/reach.py`)."""

from __future__ import annotations

import asyncio
import contextvars
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app import reach as reach_mod
from server.code.app import repos
from server.core import request_work
from server.observability import degradations
from server.operations.base import Role


class _Calls:
    def __init__(self, readable: list[str], verdicts: dict[str, bool | None]) -> None:
        self.readable = readable
        self.verdicts = verdicts
        self.reads: list[str] = []
        self.checks: list[tuple[str, str, Role]] = []

    async def readable_namespaces(self, auth: Any, org: str) -> list[str]:
        self.reads.append(org)
        return list(self.readable)

    async def row_reach(self, org: str, ns: str, role: Role) -> bool | None:
        self.checks.append((org, ns, role))
        return self.verdicts.get(ns)


@pytest.fixture
def calls(monkeypatch) -> _Calls:
    stub = _Calls(["a", "b", "c", "d"], {"a": True, "b": False, "c": None, "d": True})
    monkeypatch.setattr(repos, "readable_namespaces", stub.readable_namespaces)
    monkeypatch.setattr(reach_mod, "row_reach", stub.row_reach)
    return stub


def _auth(subject: str) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org="acme",
        namespaces=("*",),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


def _run(coro_fn, *, subject: str = "kim", bag: bool = True):
    """Run `coro_fn` in a request of its own: a token, a note list and, unless `bag` is
    False, a request work bag."""

    async def main():
        set_current_auth(_auth(subject))
        degradations.begin()
        if bag:
            request_work.begin()
        return await coro_fn()

    return contextvars.copy_context().run(asyncio.run, main())


def test_readable_comes_from_the_readable_namespaces(calls):
    got = _run(lambda: reach_mod.code_reach("acme"))
    assert got.readable == frozenset({"a", "b", "c", "d"})
    assert calls.reads == ["acme"]


def test_admin_holds_only_the_true_verdicts_and_an_unverified_one_is_noted(calls):
    async def go():
        got = await reach_mod.code_reach("acme")
        return got, degradations.current()

    got, notes = _run(go)
    assert got.admin == frozenset({"a", "d"})
    assert "c" not in got.admin, "an unverified check is not admin"
    assert {(org, role) for org, _, role in calls.checks} == {("acme", Role.ADMIN)}
    assert sorted(ns for _, ns, _ in calls.checks) == ["a", "b", "c", "d"]
    assert any("code_reach_unverified" in n for n in notes), notes


def test_every_verified_check_leaves_no_note(calls):
    calls.verdicts["c"] = False

    async def go():
        await reach_mod.code_reach("acme")
        return degradations.current()

    assert _run(go) == []


def test_a_second_call_in_the_same_request_makes_no_new_calls(calls):
    async def go():
        first = await reach_mod.code_reach("acme")
        second = await reach_mod.code_reach("acme")
        return first, second

    first, second = _run(go)
    assert first is second
    assert calls.reads == ["acme"]
    assert len(calls.checks) == 4


def test_another_request_recomputes(calls):
    _run(lambda: reach_mod.code_reach("acme"))
    _run(lambda: reach_mod.code_reach("acme"))
    assert calls.reads == ["acme", "acme"]


def test_a_new_bag_in_the_same_context_recomputes(calls):
    async def go():
        await reach_mod.code_reach("acme")
        request_work.begin()
        await reach_mod.code_reach("acme")

    _run(go)
    assert calls.reads == ["acme", "acme"]


def test_another_org_or_subject_in_the_same_bag_recomputes(calls):
    async def go():
        await reach_mod.code_reach("acme")
        await reach_mod.code_reach("other")
        set_current_auth(_auth("lee"))
        await reach_mod.code_reach("other")
        await reach_mod.code_reach("other")

    _run(go)
    assert calls.reads == ["acme", "other", "other"]


def test_with_no_bag_nothing_is_memoised(calls):
    async def go():
        await reach_mod.code_reach("acme")
        await reach_mod.code_reach("acme")

    _run(go, bag=False)
    assert calls.reads == ["acme", "acme"]


def test_the_admin_checks_run_at_most_the_bound_at_once(monkeypatch):
    readable = [f"ns{i}" for i in range(100)]
    running = peak = 0

    async def list_all(auth: Any, org: str) -> list[str]:
        return readable

    async def check(org: str, ns: str, role: Role) -> bool:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return True

    monkeypatch.setattr(repos, "readable_namespaces", list_all)
    monkeypatch.setattr(reach_mod, "row_reach", check)
    got = _run(lambda: reach_mod.code_reach("acme"))
    assert got.admin == frozenset(readable)
    assert peak <= reach_mod._ADMIN_CHECKS
