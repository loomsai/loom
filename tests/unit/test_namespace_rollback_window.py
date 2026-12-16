"""namespace.rollback under a memory retention window: an instant before the window's
start is refused before the history is read, since no version from before it is retained,
and the history reads test the window at the instant the refusal used."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.identity.api.models import NamespaceRollbackInput
from server.identity.app import namespace_rollback as handler
from server.memory.store import history
from tests.unit.ch_fake import RecordingCH


class _HistoryRead(Exception):
    """The handler went on to the reads its plan is made from."""


@pytest.fixture
def window(monkeypatch: pytest.MonkeyPatch) -> dict[str, int | None]:
    """The window the handler reads, and a history that says when it is reached."""
    held: dict[str, int | None] = {"days": 30}

    async def _days(org: str, namespace: str) -> int | None:
        return held["days"]

    async def _reached(*_a: Any, **_k: Any) -> None:
        raise _HistoryRead

    monkeypatch.setattr(handler.past_time, "window_days", _days)
    monkeypatch.setattr(handler.memory_rollback, "wait_published", _reached)
    return held


def _rollback(age: timedelta) -> NamespaceRollbackInput:
    return NamespaceRollbackInput(org="acme", namespace="notes", as_of=datetime.now(UTC) - age)


async def test_an_instant_before_the_window_is_refused(window: dict[str, int | None]) -> None:
    """The refusal names the earliest instant it accepts: the start of the window on the
    handler's clock."""
    asked = datetime.now(UTC)
    with pytest.raises(ValidationError, match="30-day retention window of acme/notes") as refused:
        await handler.handle_namespace_rollback(_rollback(timedelta(days=31)))
    named = re.search(r"\(earliest ([^)]+)\)", str(refused.value))
    assert named, str(refused.value)
    start = datetime.fromisoformat(named.group(1))
    assert asked <= start + timedelta(days=30) <= datetime.now(UTC)


async def test_an_instant_inside_the_window_is_planned(window: dict[str, int | None]) -> None:
    with pytest.raises(_HistoryRead):
        await handler.handle_namespace_rollback(_rollback(timedelta(days=29)))


async def test_no_window_refuses_no_past_instant(window: dict[str, int | None]) -> None:
    window["days"] = None
    with pytest.raises(_HistoryRead):
        await handler.handle_namespace_rollback(_rollback(timedelta(days=4000)))


async def test_the_history_reads_test_the_window_at_the_instant_of_the_refusal(
    window: dict[str, int | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both history reads take the window and the handler's one `now`, the instant it
    tested `as_of` against: a head they find past the window was then first written at
    or before every `as_of` the handler lets through."""
    seen: list[tuple[int | None, datetime]] = []

    async def _published(*_a: Any, **_k: Any) -> None:
        return None

    async def _earliest(org: str, namespace: str, *, retention_days: Any, now: Any, ch: Any) -> int:
        seen.append((retention_days, now))
        return 1

    async def _rows(*_a: Any, retention_days: Any, now: Any, **_k: Any) -> list[Any]:
        seen.append((retention_days, now))
        return []

    monkeypatch.setattr(handler, "get_client", lambda: object())
    monkeypatch.setattr(handler.memory_rollback, "wait_published", _published)
    monkeypatch.setattr(handler.memory_rollback, "earliest_version", _earliest)
    monkeypatch.setattr(handler.memory_rollback, "change_rows", _rows)
    asked = _rollback(timedelta(days=30) - timedelta(seconds=5))
    started = datetime.now(UTC)
    await handler.handle_namespace_rollback(asked)
    (days, now), second = seen
    assert second == (days, now) and days == 30
    assert started <= now <= datetime.now(UTC)
    assert asked.as_of >= now - timedelta(days=30)


async def test_the_window_predicates_bind_the_instant_they_test() -> None:
    """Neither history read of a rollback asks ClickHouse for the time: each tests the
    window at the bound second. The plan read leaves a head past the window whose own
    version is at or before the bound, and never a key that has no head."""
    ch = RecordingCH().on("min(version)", [{"v": 7}]).on("FULL OUTER JOIN", [])
    at = {"retention_days": 30, "now_s": 1_900_000_123}
    assert await history.earliest_version_in_namespace("o", "ns", **at, ch=ch) == 7
    assert await history.rollback_change_rows("o", "ns", 5, **at, ch=ch) == []
    earliest, plan = ch.calls
    retained = "created_at + INTERVAL {days:UInt32} DAY > toDateTime({now_s:UInt32}, 'UTC')"
    for sent in (earliest, plan):
        assert "now()" not in sent.sql
        assert retained in sent.sql
        assert (sent.params["days"], sent.params["now_s"]) == (30, 1_900_000_123)
    passed = "created_at + INTERVAL {days:UInt32} DAY <= toDateTime({now_s:UInt32}, 'UTC')"
    left = " ".join(plan.sql.split("AND NOT (", 1)[1].split())
    assert left.startswith(
        f"{passed} AND (version_at = 0 OR version_now BETWEEN 1 AND {{v:UInt64}}))"
    )

    ch.calls.clear()
    assert await history.earliest_version_in_namespace("o", "ns", ch=ch) == 7
    assert await history.rollback_change_rows("o", "ns", 5, ch=ch) == []
    for sent in ch.calls:
        assert "created_at +" not in sent.sql and "now_s" not in sent.params
