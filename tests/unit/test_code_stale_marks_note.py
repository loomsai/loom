"""A stale mark in the namespace lowers the PR pack's callers line, and the callers note
names the marks it could not read instead of counting the placeholder as a file."""

from __future__ import annotations

from typing import Any

from server.code.app.index.packs import _envelope_line
from server.code.app.symbol.coverage import MARKS_UNREAD
from server.code.app.symbol.graph import _stale_note


class _Repo:
    """The three store reads the pack line makes."""

    def __init__(self, marks: set[str] | Exception) -> None:
        self._marks = marks

    async def call_misses_for_names(self, org: str, ns: str, names: list[str]) -> dict[str, Any]:
        return {}

    async def scip_covered_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths)

    async def scip_stale_sample(
        self, org: str, ns: str, tier: str | None = None, *, limit: int = 3
    ) -> set[str]:
        if isinstance(self._marks, Exception):
            raise self._marks
        return self._marks


_CHANGED = [{"name": "f", "path": "src/a.cpp", "tier": "scip"}]


async def test_pack_callers_line_reads_exact_with_no_mark() -> None:
    line = await _envelope_line(_Repo(set()), "o", "n", _CHANGED)  # type: ignore[arg-type]
    assert line == "callers below are exact"


async def test_pack_callers_line_is_a_lower_bound_with_one_stale_mark() -> None:
    line = await _envelope_line(_Repo({"src/bad.cpp"}), "o", "n", _CHANGED)  # type: ignore[arg-type]
    assert line == "callers below are lower_bound (scip_stale_files)"


async def test_pack_callers_line_is_absent_when_the_marks_read_fails() -> None:
    line = await _envelope_line(_Repo(RuntimeError("down")), "o", "n", _CHANGED)  # type: ignore[arg-type]
    assert line == ""


def test_stale_note_counts_and_names_files() -> None:
    note = _stale_note({"src/b.cpp", "src/a.cpp"})
    assert note.startswith("file(s) changed since the compiler tier last ran or skipped by it")
    assert "(src/a.cpp, src/b.cpp)" in note
    assert "could not be read" not in note


def test_stale_note_says_the_marks_could_not_be_read() -> None:
    note = _stale_note({MARKS_UNREAD})
    assert note == "the stale marks could not be read"
    assert "file(s)" not in note and MARKS_UNREAD not in note


def test_stale_note_does_not_count_the_placeholder_as_a_file() -> None:
    note = _stale_note({MARKS_UNREAD, "src/a.cpp"})
    assert note.startswith("file(s) changed")
    assert "(src/a.cpp)" in note
    assert MARKS_UNREAD not in note
    assert note.endswith("the stale marks could not be read")


def test_stale_note_marks_that_there_are_more_files_only_when_a_fourth_is_sampled() -> None:
    three = _stale_note({"src/a.cpp", "src/b.cpp", "src/c.cpp"})
    assert "(src/a.cpp, src/b.cpp, src/c.cpp)" in three and "..." not in three
    four = _stale_note({"src/a.cpp", "src/b.cpp", "src/c.cpp", "src/d.cpp"})
    assert "(src/a.cpp, src/b.cpp, src/c.cpp, ...)" in four
