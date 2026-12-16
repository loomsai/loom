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


def test_select_lines_stops_at_the_end_and_answers_the_count() -> None:
    text = "one\r\ntwo\nthree\nfour\n"
    assert doc_lines.select_lines(text, 2, 3) == ("two\nthree", 4)
    assert doc_lines.select_lines(text, 3, 2000) == ("three\nfour", 4)
    assert doc_lines.select_lines(text, 1, 1) == ("one", 4)


def test_select_lines_a_start_past_the_end_answers_no_text() -> None:
    assert doc_lines.select_lines("one\ntwo", 3, 9) == ("", 2)
    assert doc_lines.select_lines("", 1, 5) == ("", 0)


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        (5, 4, "lines.end must be at least lines.start"),
        (1, 2001, "lines asks for 2001 lines; one read returns at most 2000"),
    ],
)
def test_check_range_refuses_reversed_and_over_2000(start: int, end: int, message: str) -> None:
    with pytest.raises(ValidationError, match=message) as raised:
        doc_lines.check_range(start, end)
    assert raised.value.extra == {"reason": "bad_lines"}
    doc_lines.check_range(7, 7 + doc_lines.LINES_MAX - 1)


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
