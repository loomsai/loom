"""core/html_comments.py — a comment ends where HTML ends it."""

from __future__ import annotations

import pytest

from server.core.html_comments import Close, comment_close, drop_comments


@pytest.mark.parametrize(
    ("text", "close"),
    [
        ("<!-- a -->", Close(7, 10)),
        ("<!-- a --!>", Close(7, 11)),
        ("<!-- a --->", Close(8, 11)),
        ("<!-- a ---!>", Close(8, 12)),
        ("<!-- a --!--> b", Close(10, 13)),
        ("<!---->", Close(4, 7)),
        ("<!-->", Close(4, 5)),
        ("<!--->", Close(4, 6)),
        ("<!-- a --!- b -->", Close(14, 17)),
        ("<!-- a <!--> b -->", Close(9, 12)),
        ("<!-- a -- > b", None),
        ("<!-- a --\n> b", None),
        ("<!-- open", None),
    ],
)
def test_a_comment_closes_where_html_closes_it(text: str, close: Close | None) -> None:
    assert comment_close(text, 0) == close


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("a<!--x-->b<!--y-->c", "a b c"),
        ("a<!-->b-->c", "a b-->c"),
        ("a<!--x--!>b-->c", "a b-->c"),
        ("a<!--x-->b<!--open", "a b<!--open"),
        ("a<!--open<!--x", "a<!--open<!--x"),
        ("no comment", "no comment"),
    ],
)
def test_each_comment_is_dropped_and_an_unended_one_is_kept(text: str, kept: str) -> None:
    assert drop_comments(text) == kept
