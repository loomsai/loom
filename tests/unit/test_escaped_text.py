"""A text's length as JSON writes it, escaped or not, and the longest run of it that fits a
room: the run the block search finds is the one a character-by-character search finds,
inside a block, across blocks and in a slice of the text."""

from __future__ import annotations

import json

import pytest

from server.core.escaped_text import escaped_len, fitting_end

# Characters of each width: ASCII, a quote and a control character that JSON escapes, one
# outside ASCII and one past the Basic Multilingual Plane.
TEXT = ('plain, "quoted"\tcafé 😀 ' * 400)[:9000]


@pytest.mark.parametrize("ascii", [True, False])
def test_the_length_is_json_s_without_the_quotes(ascii: bool) -> None:
    assert escaped_len(TEXT, ascii=ascii) == len(json.dumps(TEXT, ensure_ascii=ascii)) - 2


@pytest.mark.parametrize("ascii", [True, False])
@pytest.mark.parametrize("start", [0, 17, 4100])
@pytest.mark.parametrize("room", [-1, 0, 1, 5, 6, 4095, 4096, 9000, 10**6])
def test_the_run_is_the_longest_that_fits(ascii: bool, start: int, room: int) -> None:
    """Fails when the run takes more than `room`, or when one more character still fits."""
    end = fitting_end(TEXT, start, len(TEXT), room, ascii=ascii)
    assert start <= end <= len(TEXT)
    assert end == start or escaped_len(TEXT[start:end], ascii=ascii) <= room
    assert end == len(TEXT) or escaped_len(TEXT[start : end + 1], ascii=ascii) > room
