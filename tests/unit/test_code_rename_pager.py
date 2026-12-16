"""A rename plan's pages: whole files in path order, cut by tokens and by characters,
each page starting where the one before ended."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from server.code.domain.rename.limits import FIRST_PAGE_MIN_TOKENS, PAGE_TOKENS
from server.code.domain.rename.patch import page, page_tokens

_GENERATED = settings(max_examples=300, derandomize=True, database=None, deadline=None)
_FILES = st.lists(st.tuples(st.integers(0, 3 * PAGE_TOKENS), st.integers(0, 60_000)), max_size=60)


def _pages(
    files: list[tuple[int, int]], lists_tokens: int, char_budget: int
) -> list[tuple[int, int, int]]:
    """(start, end, token budget) of every page, following next_offset from 0."""
    costs, chars = [c for c, _ in files], [c for _, c in files]
    out, start = [], 0
    while True:
        budget = page_tokens(start, lists_tokens)
        end, next_offset = page(costs, chars, start, budget, char_budget)
        out.append((start, end, budget))
        if next_offset is None:
            return out
        assert next_offset == end > start
        start = next_offset


@_GENERATED
@given(_FILES, st.integers(0, 3 * PAGE_TOKENS), st.integers(1, 60_000))
def test_pages_cover_every_file_once_within_both_budgets(
    files: list[tuple[int, int]], lists_tokens: int, char_budget: int
) -> None:
    pages = _pages(files, lists_tokens, char_budget)

    assert [i for start, end, _ in pages for i in range(start, end)] == list(range(len(files)))
    assert pages[-1][1] == len(files)
    for n, (start, end, budget) in enumerate(pages):
        tokens = sum(c for c, _ in files[start:end])
        size = sum(c for _, c in files[start:end])
        expected = max(FIRST_PAGE_MIN_TOKENS, PAGE_TOKENS - lists_tokens) if n == 0 else PAGE_TOKENS
        assert budget == expected
        if files:
            assert end > start  # a page takes at least one file, however large
        if end - start > 1:
            assert tokens <= budget and size <= char_budget
        if end < len(files):  # the cut is the longest prefix that fits
            assert tokens + files[end][0] > budget or size + files[end][1] > char_budget


def test_page_one_keeps_room_for_a_diff_however_long_its_lists_are() -> None:
    assert page_tokens(0, 0) == PAGE_TOKENS
    assert page_tokens(0, 1_000) == PAGE_TOKENS - 1_000
    assert page_tokens(0, 50_000) == FIRST_PAGE_MIN_TOKENS
    assert page_tokens(3, 50_000) == PAGE_TOKENS


def test_an_offset_past_the_files_is_refused() -> None:
    assert page([], [], 0, 10, 10) == (0, None)
    assert page([5, 5], [5, 5], 2, 10, 10) == (2, None)
    for start in (3, -1):
        with pytest.raises(ValueError, match="beyond the plan's 2 files"):
            page([5, 5], [5, 5], start, 10, 10)
