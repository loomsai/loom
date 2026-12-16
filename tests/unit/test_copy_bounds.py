"""The flag of a source whose turns arrive less often than a copy bound, and the warnings
a change of a bound answers (`server.knowledge.app.copy_bounds`)."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import copy_bounds
from server.knowledge.store import sources as store
from server.settings import settings

HOUR = 3600
DAY = 86_400
WITHHOLD = "knowledge_source_worker_copy_withhold_seconds"
DELETE = "knowledge_source_worker_copy_max_age_seconds"
FULL = "knowledge_source_sync_full_interval_seconds"


@pytest.mark.parametrize(
    ("gap", "withhold", "delete", "word"),
    [
        (2 * HOUR, HOUR, 7 * DAY, "withhold"),
        # A gap at a bound is inside it.
        (HOUR, HOUR, 7 * DAY, ""),
        (HOUR + 1, HOUR, 7 * DAY, "withhold"),
        (7 * DAY, HOUR, 7 * DAY, "withhold"),
        (7 * DAY + 1, HOUR, 7 * DAY, "delete"),
        (30 * DAY, 36 * HOUR, 7 * DAY, "delete"),
        (2 * HOUR, 36 * HOUR, 7 * DAY, ""),
        # A withhold setting above the delete bound never answers `withhold`: the delete
        # bound is the one that applies.
        (2 * DAY, 3 * DAY, DAY, "delete"),
        (DAY, 3 * DAY, DAY, ""),
        (12 * HOUR, 3 * DAY, DAY, ""),
    ],
)
def test_the_flag_follows_the_two_bounds(
    monkeypatch: pytest.MonkeyPatch, gap: int, withhold: int, delete: int, word: str
) -> None:
    """Fails when a gap above a bound is not flagged with that bound's word, a gap at a
    bound is flagged, `withhold` outranks `delete`, or a bound is read once and kept."""
    monkeypatch.setattr(settings, WITHHOLD, withhold)
    monkeypatch.setattr(settings, DELETE, delete)
    assert copy_bounds.outside_bound(gap) == word


def _row(value: Any, source: str = "override") -> dict[str, Any]:
    return {"value": value, "source": source}


def _never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_: Any, **__: Any) -> Any:
        raise AssertionError("the adviser read the store")

    monkeypatch.setattr(store, "sources_with_gap_above", read)


async def test_a_setting_that_is_no_bound_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a change of another setting, the reset of a setting this build lacks,
    or a change of the full interval reads the store, or when a full interval under the
    bound warns."""
    _never_read(monkeypatch)
    text = {"before": _row("a,b", "default"), "after": _row("c")}
    assert await copy_bounds.advise("memory_search_fanout_kinds", **text) == []
    assert await copy_bounds.advise(WITHHOLD, before=None, after=None) == []
    monkeypatch.setattr(settings, WITHHOLD, 36 * HOUR)
    monkeypatch.setattr(settings, DELETE, 7 * DAY)
    was = {"before": _row(DAY, "default")}
    assert await copy_bounds.advise(FULL, **was, after=_row(36 * HOUR - 1)) == []
    assert await copy_bounds.advise(FULL, **was, after=_row(36 * HOUR)) == [
        {
            "code": "interval_reaches_bound",
            "setting": FULL,
            "previous": DAY,
            "previous_source": "default",
        }
    ]


async def test_the_first_twenty_are_named_and_the_rest_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the warning names more sources than its bound, loses the count of the
    others, asks the store for another bound than the value in force, or warns when no
    source is outside the bound."""
    asked: list[tuple[int, int]] = []
    outside = [store.GapSource("acme", f"team-{n:02}", "notes", 7200 + n) for n in range(30)]

    async def read(bound: int, *, limit: int, ch: Any = None) -> tuple[int, list[Any]]:
        asked.append((bound, limit))
        found = [s for s in outside if s.gap_seconds > bound]
        return len(found), found[:limit]

    monkeypatch.setattr(store, "sources_with_gap_above", read)
    change = {"before": _row(36 * HOUR, "default"), "after": _row(HOUR)}
    (warning,) = await copy_bounds.advise(WITHHOLD, **change)
    assert asked == [(HOUR, copy_bounds.NAMED_SOURCES)] and copy_bounds.NAMED_SOURCES == 20
    assert (warning["code"], warning["setting"]) == ("bound_shorter_than_turns", WITHHOLD)
    assert (warning["previous"], warning["previous_source"]) == (36 * HOUR, "default")
    assert warning["sources"] == [
        {"org": "acme", "namespace": f"team-{n:02}", "name": "notes", "gap_seconds": 7200 + n}
        for n in range(20)
    ]
    assert warning["more"] == 10
    (warning,) = await copy_bounds.advise(DELETE, before=_row(7 * DAY), after=_row(7210))
    assert len(warning["sources"]) == 19 and warning["more"] == 0
    assert await copy_bounds.advise(DELETE, before=_row(7 * DAY), after=_row(DAY)) == []
