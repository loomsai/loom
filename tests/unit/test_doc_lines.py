"""A document's lines: the one split every surface numbers them by, a range of them and
the bounds a range is refused past."""

from __future__ import annotations

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import doc_lines


def test_lines_split_on_line_feed_and_drop_a_carriage_return_before_it() -> None:
    assert doc_lines.split_lines("a\r\nb\n") == ["a", "b"]
    assert doc_lines.split_lines("a\nb\r\nc\r") == ["a", "b", "c"]


def test_a_trailing_line_break_makes_no_empty_line_and_empty_text_has_none() -> None:
    assert doc_lines.split_lines("a\n") == ["a"]
    assert doc_lines.split_lines("\n") == [""]
    assert doc_lines.split_lines("a\n\n") == ["a", ""]
    assert doc_lines.split_lines("") == []


def test_a_lone_carriage_return_stays_in_its_line() -> None:
    assert doc_lines.split_lines("a\rb") == ["a\rb"]


def test_only_a_line_feed_breaks_a_line() -> None:
    """Fails when the split is `str.splitlines()`, which also breaks at these."""
    text = "a\vb\fc\x1cd\x85e f g"
    assert doc_lines.split_lines(text) == [text]


def test_check_range_refuses_a_reversed_range_and_accepts_any_length() -> None:
    with pytest.raises(ValidationError, match="lines.end must be at least lines.start") as raised:
        doc_lines.check_range(5, 4)
    assert raised.value.extra == {"reason": "bad_lines"}
    doc_lines.check_range(1, 10_000)


@pytest.mark.parametrize(
    "text",
    ["", "a", "a\n", "\n", "\r", "a\r\nb\r\n", "a\rb\n\nc", "x\r\n\r\ny\r", "доки\n中文\r\n終"],
)
def test_a_line_index_reads_the_lines_split_lines_counts(text: str) -> None:
    data = text.encode()
    index = doc_lines.LineIndex(data)
    assert [index[i] for i in range(len(index))] == doc_lines.split_lines(text)
    with pytest.raises(IndexError):
        index[len(index)]


def test_a_line_index_names_the_line_of_a_byte_and_where_each_line_ends() -> None:
    data = "ab\r\nцd\n\ne".encode()
    index = doc_lines.LineIndex(data)
    # Each byte belongs to its line, the line feed to the line it ends.
    lines_of = [index.line_of(i) for i in range(len(data))]
    assert lines_of == [1, 1, 1, 1, 2, 2, 2, 2, 3, 4]
    # The last line has no line feed: it ends with the text.
    assert [index.end_of(n) for n in (1, 2, 3, 4)] == [3, 7, 8, len(data)]


@pytest.mark.parametrize("text", ["", "a", "a\n", "\n\n", "ab\r\ncd\n\ne", "доки\n中文\r\n終"])
def test_line_of_numbers_each_character_by_the_line_split_lines_puts_it_in(text: str) -> None:
    """Fails when `line_of` numbers a character of a text by another line than the one
    `split_lines` puts it in (a line feed belongs to the line it ends)."""
    feeds = doc_lines.line_feeds(text)
    at = 0
    for number, line in enumerate(doc_lines.split_lines(text), start=1):
        end = text.find("\n", at)
        end = len(text) if end == -1 else end + 1
        assert text[at:end].removesuffix("\n").removesuffix("\r") == line
        assert [doc_lines.line_of(feeds, i) for i in range(at, end)] == [number] * (end - at)
        at = end
    assert at == len(text)


@pytest.mark.parametrize("text", ["a", "a\n", "\n\n", "ab\r\ncd\n\ne", "доки\n中文\r\n終"])
def test_line_at_numbers_an_offset_as_line_of_does(text: str) -> None:
    """Fails when `line_at` numbers an offset by another line than `line_of`, counted from
    the text's start or on from a known offset and its line."""
    feeds = doc_lines.line_feeds(text)
    for start in range(len(text)):
        line = doc_lines.line_of(feeds, start)
        assert doc_lines.line_at(text, start) == line
        for offset in range(start, len(text)):
            assert doc_lines.line_at(text, offset, start, line) == doc_lines.line_of(feeds, offset)


@pytest.mark.parametrize("text", ["", "a", "a\n", "a\r\nb", "a\rb\n", "\n\n", "one\ntwo\r\n\nfour"])
def test_line_count_and_line_span_match_split_lines(text: str) -> None:
    """Fails when `line_count` counts other lines than `split_lines`, or when the span of
    a range of lines holds other lines than `split_lines` gives for it; a range past the
    last line stops at the text's end."""
    feeds = doc_lines.line_feeds(text)
    count = doc_lines.line_count(text)
    assert count == len(doc_lines.split_lines(text))
    for first in range(1, count + 3):
        for last in range(first, count + 3):
            start, end = doc_lines.line_span(feeds, len(text), first, last)
            assert 0 <= start <= end <= len(text)
            spanned = doc_lines.split_lines(text[start:end])
            assert spanned == doc_lines.split_lines(text)[first - 1 : last], (first, last)
    assert doc_lines.line_span(feeds, len(text), count + 1, count + 5) == (len(text), len(text))
