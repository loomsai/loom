"""The pages of a `knowledge.get` read: with no room a page is the rest of the span; a
chain's pages join to the span; a page's text costs no more than its room as JSON writes it
with every character outside ASCII escaped; a cut ends at a line break or a blank in the
page's back half and never inside a carriage return and line feed; a page of lines holds
whole lines unless one line alone does not fit."""

from __future__ import annotations

import json

import pytest

from server.knowledge.domain import doc_lines
from server.knowledge.domain.fetch_page import (
    DIGEST_CHARS,
    Page,
    PageRequest,
    PageTooSmall,
    plan_page,
    version_digest,
)

PROSE = "".join(f"Line {n} of the runbook says what to check next.\n" for n in range(1, 400))


def _cost(text: str) -> int:
    return len(json.dumps(text)) - 2


def _lines(text: str, first: int, last: int) -> str:
    """Lines `first` to `last` of `text` (from 1, both included) as `split_lines` gives
    them, joined by line feeds: what a `lines` read with no budget serves."""
    return "\n".join(doc_lines.split_lines(text)[first - 1 : last])


def _chain(text: str, req: PageRequest, room: int | None) -> list[Page]:
    """Every page of `req`, each read from where the one before stopped."""
    pages: list[Page] = []
    offset = req.offset
    while True:
        page = plan_page(text, PageRequest(req.start, req.end, req.by_lines, offset), room)
        pages.append(page)
        if page.end >= req.end:
            return pages
        offset = page.end - req.start


def test_no_room_serves_the_rest_of_the_span() -> None:
    page = plan_page(PROSE, PageRequest(10, 500), None)
    assert (page.start, page.end, page.content) == (10, 500, PROSE[10:500])
    later = plan_page(PROSE, PageRequest(10, 500, offset=90), None)
    assert (later.start, later.content) == (100, PROSE[100:500])


@pytest.mark.parametrize("room", [64, 300, 4_097, 9_000])
def test_a_chains_pages_join_to_the_span_each_within_its_room(room: int) -> None:
    req = PageRequest(7, len(PROSE) - 3)
    pages = _chain(PROSE, req, room)
    assert len(pages) > 1 or room > _cost(PROSE)
    assert "".join(p.content for p in pages) == PROSE[req.start : req.end]
    assert all(_cost(p.content) <= room for p in pages)
    assert [p.start for p in pages[1:]] == [p.end for p in pages[:-1]]


def test_a_cut_ends_after_a_line_feed_in_the_back_half() -> None:
    page = plan_page(PROSE, PageRequest(0, len(PROSE)), 500)
    assert page.content.endswith("\n") and 250 <= len(page.content) <= 500


def test_a_cut_without_a_line_feed_ends_after_a_blank_else_where_it_must() -> None:
    words = "alpha beta gamma delta " * 40
    page = plan_page(words, PageRequest(0, len(words)), 101)
    assert page.content.endswith(" ") and len(page.content) > 50
    solid = "x" * 1_000
    assert plan_page(solid, PageRequest(0, 1_000), 101).end == 101


def test_a_cut_never_splits_a_carriage_return_from_its_line_feed() -> None:
    text = "x" * 99 + "\r\n" + "y" * 100
    page = plan_page(text, PageRequest(0, len(text)), 100)
    assert page.content == "x" * 99
    pages = _chain(text, PageRequest(0, len(text)), 100)
    assert "".join(p.content for p in pages) == text


def test_text_outside_ascii_fits_by_its_escaped_cost() -> None:
    """Each 'é' costs 6 and each emoji 12 as JSON escapes them: a page of 600 such
    characters takes far fewer of them than the room's count."""
    text = ("é" * 50 + "😀" * 50 + "\n") * 20
    pages = _chain(text, PageRequest(0, len(text)), 600)
    assert all(_cost(p.content) <= 600 for p in pages)
    assert "".join(p.content for p in pages) == text
    assert max(len(p.content) for p in pages) < 100


def test_a_lines_page_holds_whole_lines_joined_by_line_feeds() -> None:
    """A page before the last keeps its final line break, so the pages join with nothing
    between them to the lines a read with no budget serves."""
    text = "one\r\ntwo\nthree\r\nfour\n"
    feeds = doc_lines.line_feeds(text)
    start, end = doc_lines.line_span(feeds, len(text), 2, 4)
    whole = plan_page(text, PageRequest(start, end, by_lines=True), None)
    assert whole.content == _lines(text, 2, 4) == "two\nthree\nfour"
    # "two\nthree\r\n" costs 14 as JSON writes it; one character less ends after "two".
    first = plan_page(text, PageRequest(start, end, by_lines=True), 14)
    assert first.content == "two\nthree\n" and text[first.end - 1] == "\n"
    assert plan_page(text, PageRequest(start, end, by_lines=True), 13).content == "two\n"
    rest = plan_page(text, PageRequest(start, end, by_lines=True, offset=first.end - start), 14)
    assert rest.content == "four" and rest.end == end
    assert first.content + rest.content == whole.content
    # Each offset of the text maps to its place in the lines served.
    places = (start, text.index("three"), text.index("four"))
    assert [whole.content[whole.at(o)] for o in places] == ["t", "t", "f"]


def test_a_first_line_longer_than_the_room_continues_inside_it() -> None:
    """The line is served in pieces as it stands, and the page after its last piece
    starts with its line break, so the pieces join back to the lines."""
    text = "a" * 300 + "\nshort\n"
    pages = _chain(text, PageRequest(0, len(text), by_lines=True), 100)
    assert [p.content for p in pages] == ["a" * 100] * 3 + ["\nshort"]
    assert "".join(p.content for p in pages) == _lines(text, 1, 2)


def test_no_room_for_a_character_raises() -> None:
    with pytest.raises(PageTooSmall):
        plan_page(PROSE, PageRequest(0, 10), 0)
    with pytest.raises(PageTooSmall):
        plan_page("😀", PageRequest(0, 1), 11)
    # An empty span, or one already read, needs no room.
    assert plan_page(PROSE, PageRequest(5, 5), 0).content == ""
    assert plan_page(PROSE, PageRequest(0, 10, offset=10), 0).content == ""


def test_the_digest_names_the_version_and_the_text_served() -> None:
    digest = version_digest("doc-1", "text")
    assert len(digest) == DIGEST_CHARS and int(digest, 16) >= 0
    assert digest == version_digest("doc-1", "text")
    assert digest != version_digest("doc-2", "text") != version_digest("doc-1", "text ")
