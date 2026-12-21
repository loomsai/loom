"""A live reach answers from the caller's own principal set, reads each namespace's role
once, and refuses what it cannot verify."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.live.app import broker
from server.live.app.reach import LiveReach
from server.operations.base import Role
from tests.unit.principals import principal


@pytest.fixture
def row_reach(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Role]]:
    """The role checks made, answering from `verdicts` (an exception raises)."""
    reads: list[tuple[str, Role]] = []
    verdicts: dict[tuple[str, Role], Any] = {
        ("team", Role.VIEWER): True,
        ("team", Role.WRITER): False,
        ("team", Role.ADMIN): None,
        ("broken", Role.VIEWER): RuntimeError("store"),
    }

    async def fake(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        reads.append((namespace, role))
        verdict = verdicts.get((namespace, role), False)
        if isinstance(verdict, Exception):
            raise verdict
        return verdict

    monkeypatch.setattr("server.auth.authz.row_reach", fake)
    return reads


def _reach(**kw: Any) -> LiveReach:
    return LiveReach(org="acme", subject="alice@example.com", principal="p", headless=False, **kw)


async def test_each_namespace_and_role_is_read_once(row_reach: list[tuple[str, Role]]) -> None:
    reach = _reach()
    assert await reach.admits("team") is True
    assert await reach.admits("team") is True
    assert await reach.admits("team", Role.WRITER) is False
    assert await reach.admits("other") is False
    assert row_reach == [("team", Role.VIEWER), ("team", Role.WRITER), ("other", Role.VIEWER)]


async def test_legs_that_ask_at_once_share_one_read(
    row_reach: list[tuple[str, Role]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each leg classified beside the others sends its own role check."""
    release = asyncio.Event()

    async def slow(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        row_reach.append((namespace, role))
        await release.wait()
        return True

    monkeypatch.setattr("server.auth.authz.row_reach", slow)
    reach = _reach()
    first, second = (asyncio.create_task(reach.admits("team")) for _ in range(2))
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(first, second) == [True, True]
    assert row_reach == [("team", Role.VIEWER)]


async def test_a_cancelled_caller_leaves_the_read_to_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()

    async def slow(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        await release.wait()
        return True

    monkeypatch.setattr("server.auth.authz.row_reach", slow)
    reach = _reach()
    cut, kept = (asyncio.create_task(reach.admits("team")) for _ in range(2))
    await asyncio.sleep(0)
    cut.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cut
    release.set()
    assert await kept is True


async def test_a_role_that_cannot_be_read_is_unverified(row_reach: list[tuple[str, Role]]) -> None:
    reach = _reach()
    assert await reach.admits("broken") is None
    assert await reach.admits("team", Role.ADMIN) is None
    assert await _reach(unreadable=True).admits("team") is None
    assert len(row_reach) == 2


async def test_an_audience_admits_by_role_or_subject(row_reach: list[tuple[str, Role]]) -> None:
    reach = _reach()
    assert await reach.audience_admits("team", ()) is True
    assert await reach.audience_admits("team", ("subject:alice@example.com",)) is True
    assert await reach.audience_admits("team", ("subject:bob@example.com",)) is False
    assert await reach.audience_admits("team", ("role:writer",)) is False
    assert await reach.audience_admits("team", ("role:writer", "subject:alice@example.com"))
    # A role that cannot be read leaves the answer unverified when no entry admits.
    assert await reach.audience_admits("team", ("role:admin",)) is None
    assert await reach.audience_admits("team", ("role:owner", "label:x")) is False


def test_the_principal_is_the_one_principal_set_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker, "principal_of", lambda auth: "the-digest")
    auth = principal("viewer", org="acme", namespaces=("team",))
    reach = broker.request_reach(auth)
    assert (reach.org, reach.subject, reach.principal) == ("acme", auth.subject, "the-digest")
    assert not reach.unreadable


def test_a_token_that_cannot_be_read_gives_an_unreadable_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(auth: Any) -> str:
        raise ValueError("token")

    monkeypatch.setattr(broker, "principal_of", broken)
    reach = broker.request_reach(principal("viewer", org="acme", namespaces=("team",)))
    assert reach.unreadable and reach.principal == ""
    assert broker.request_reach(None).unreadable
