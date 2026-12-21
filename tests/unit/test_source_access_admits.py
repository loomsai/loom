"""`ReadPlan.admits`: which access sets of a mirrored source's copies admit the plan's
reader now, judged as a copy is, as decision statements, failing closed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.core import ch, request_work
from server.core.diagnostics import public_diagnostics
from server.knowledge.app import source_access as app
from server.knowledge.domain.access_list import AccessList, to_json
from server.operations.base import Role

SID = "22222222-2222-4222-8222-222222222222"
MIRROR = "acl-" + "2" * 24
NOW = datetime(2026, 1, 1, tzinfo=UTC)
LEE = to_json(AccessList(emails=("lee@example.com",)))
SAM = to_json(AccessList(emails=("sam@example.com",)))
TEAM = to_json(AccessList(groups=("team@example.com",)))
OWNED = to_json(AccessList(owner="lee-subject"))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    token = request_work._current.set(None)
    request_work.begin()
    auth = AuthInfo(
        subject="lee",
        org="acme",
        namespaces=("docs",),
        roles=(Role.VIEWER,),
        session_id="sid",
        is_service_account=False,
    )
    seen: list[tuple[bool, bool, bool]] = []

    async def groups(*_: Any, **__: Any) -> list[dict[str, Any]]:
        seen.append(
            (ch.decision_reads_var.get(), ch.sequential_reads_active(), public_diagnostics())
        )
        return list(mocks["group_rows"])

    mocks: dict[str, Any] = {
        "sources": AsyncMock(return_value=[{"namespace": "docs", "source_id": SID}]),
        "mirrors": AsyncMock(return_value={MIRROR: "docs"}),
        "listings": AsyncMock(
            return_value=[{"namespace": MIRROR, "source_id": SID, "started_at": NOW}]
        ),
        "group_rows": [],
        "seen": seen,
        "reader": AsyncMock(
            return_value=ReaderIdentity("lee", frozenset({"lee@example.com"}), frozenset())
        ),
        "owner": AsyncMock(return_value="lee"),
    }
    monkeypatch.setattr(app, "current_auth", lambda: auth)
    monkeypatch.setattr(app.settings, "auth_required", True)
    monkeypatch.setattr(app.settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(app, "now", lambda: NOW)
    monkeypatch.setattr(app, "check_authorized", AsyncMock())
    monkeypatch.setattr(app, "resolve_reader", mocks["reader"])
    monkeypatch.setattr(app, "canonical_subject", mocks["owner"])
    monkeypatch.setattr(app.pg, "enabled", lambda: False)
    monkeypatch.setattr(app.store, "active_sources", mocks["sources"])
    monkeypatch.setattr(app.mirrors_repo, "mirrors_of", mocks["mirrors"])
    monkeypatch.setattr(app.store, "listings", mocks["listings"])
    monkeypatch.setattr(app.store, "group_members", groups)
    yield mocks
    request_work._current.reset(token)


async def test_a_list_naming_the_reader_admits_and_another_does_not(world: Any) -> None:
    plan = await app.prepare("acme", ["docs"])
    sets = [(MIRROR, SID, LEE), (MIRROR, SID, SAM), (MIRROR, "other-source", LEE)]
    assert await plan.admits(sets) == frozenset({(MIRROR, SID, LEE)})
    assert not plan.failed


async def test_a_stale_listing_admits_nothing(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = await app.prepare("acme", ["docs"])
    monkeypatch.setattr(app, "now", lambda: NOW + timedelta(seconds=3601))
    assert await plan.admits([(MIRROR, SID, LEE)]) == frozenset()


async def test_a_stale_group_read_does_not_admit_through_its_group(world: Any) -> None:
    row = {
        "namespace": MIRROR,
        "source_id": SID,
        "group": "team@example.com",
        "members": ["lee@example.com"],
        "read_at": NOW,
        "deleted": False,
    }
    world["group_rows"] = [row]
    plan = await app.prepare("acme", ["docs"])
    assert await plan.admits([(MIRROR, SID, TEAM)]) == frozenset({(MIRROR, SID, TEAM)})
    world["group_rows"] = [{**row, "read_at": NOW - timedelta(seconds=3601)}]
    assert await plan.admits([(MIRROR, SID, TEAM)]) == frozenset()


async def test_an_owner_list_admits_its_canonical_subject(world: Any) -> None:
    plan = await app.prepare("acme", ["docs"])
    assert await plan.admits([(MIRROR, SID, OWNED)]) == frozenset({(MIRROR, SID, OWNED)})
    world["owner"].assert_awaited_with("acme", "lee-subject")
    world["owner"].return_value = "someone-else"
    assert await plan.admits([(MIRROR, SID, OWNED)]) == frozenset()


async def test_a_failed_read_fails_the_plan_and_admits_nothing(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = await app.prepare("acme", ["docs"])
    monkeypatch.setattr(app.store, "listings", AsyncMock(side_effect=RuntimeError("down")))
    assert await plan.admits([(MIRROR, SID, LEE)]) == frozenset()
    assert plan.failed
    monkeypatch.setattr(app.store, "listings", world["listings"])
    assert await plan.admits([(MIRROR, SID, LEE)]) == frozenset()  # failed stays failed


async def test_its_reads_are_private_decision_statements_and_later_ones_are_not(
    world: Any,
) -> None:
    plan = await app.prepare("acme", ["docs"])
    await plan.admits([(MIRROR, SID, TEAM)])
    assert world["seen"] == [(True, True, False)]
    assert ch.decision_reads_var.get() is False
    assert ch.decision_settings() == {"use_query_condition_cache": 0}
