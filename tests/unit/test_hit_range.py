"""Where a search hit's chunk sits in the text a default read serves of its document."""

from __future__ import annotations

from server.core.evidence import TextRange
from server.knowledge.domain import hidden_text
from server.knowledge.domain.hidden_text import HiddenSpan
from server.knowledge.domain.hit_range import first_cut, text_range

TEXT = "alpha\nbeta\n\nwhite words\n\ngamma\ndelta\n"


def _hidden(start: int, end: int, reason: str = "low_contrast") -> HiddenSpan:
    passage = TEXT[start:end]
    return HiddenSpan(hidden_text.passage_sha256(passage), reason, "p1", start, end)


def _json(*spans: HiddenSpan) -> str:
    return hidden_text.spans_json(spans, checked=True)


def test_a_chunk_with_no_hidden_passage_keeps_its_stored_range() -> None:
    """Fails when the range is not the chunk's own characters, end exclusive, or when its
    last line is not the one its last character is on."""
    at = TEXT.index("gamma")
    chunk = "gamma\ndelta\n"
    found = text_range(at, chunk, 6, first_cut(""))
    assert found == TextRange(char_start=at, char_end=at + len(chunk), line_start=6, line_end=7)
    assert TEXT[found.char_start : found.char_end] == chunk
    assert TEXT.count("\n", 0, at) + 1 == found.line_start


def test_a_one_line_chunk_starts_and_ends_on_its_line() -> None:
    """Fails when a chunk with no line feed spans two lines."""
    assert text_range(0, "alpha", 1, None) == TextRange(
        char_start=0, char_end=5, line_start=1, line_end=1
    )


def test_an_excluded_passage_before_the_chunk_s_end_nulls_the_range() -> None:
    """Fails when a chunk at or after a passage the default read leaves out keeps the
    stored offsets, which that read no longer serves at those places."""
    start = TEXT.index("white")
    cut = first_cut(_json(_hidden(start, start + len("white words"))))
    assert cut == start
    after = TEXT.index("gamma")
    assert text_range(after, "gamma\ndelta\n", 6, cut) is None
    assert text_range(start, "white words", 4, cut) is None


def test_the_first_cut_is_the_earliest_passage_the_read_leaves_out() -> None:
    """Fails when the cut is not the first excluded passage's start, or when a passage
    the read keeps (a hidden slide, one a person showed to agents) counts as one."""
    white, gamma = TEXT.index("white"), TEXT.index("gamma")
    slide = _hidden(TEXT.index("beta"), TEXT.index("beta") + 4, "hidden_slide")
    shown = _hidden(white, white + len("white words"))
    later = _hidden(gamma, gamma + len("gamma"))
    assert first_cut(_json(slide, shown, later), (shown.passage_sha256,)) == gamma
    assert first_cut(_json(slide, shown, later)) == white
    assert first_cut(_json(slide)) is None


def test_a_passage_after_the_chunk_or_shown_to_agents_keeps_the_range() -> None:
    """Fails when a passage the read keeps (a hidden slide, one a person showed to
    agents) or one past the chunk's end nulls a range that still holds."""
    start = TEXT.index("white")
    hidden = _hidden(start, start + len("white words"))
    assert text_range(0, "alpha\nbeta", 1, first_cut(_json(hidden))) is not None
    gamma = TEXT.index("gamma")
    shown = text_range(gamma, "gamma", 6, first_cut(_json(hidden), (hidden.passage_sha256,)))
    assert shown is not None and shown.char_start == gamma
    slide = _hidden(start, start + len("white words"), "hidden_slide")
    assert text_range(gamma, "gamma", 6, first_cut(_json(slide))) is not None


def test_unparseable_spans_give_the_stored_range() -> None:
    """Fails when spans the read cannot parse null the range: that read serves the
    stored text whole."""
    assert first_cut("{not json") is None
    assert text_range(0, "alpha", 1, first_cut("{not json")) == TextRange(
        char_start=0, char_end=5, line_start=1, line_end=1
    )


def test_a_chunk_that_records_no_place_has_no_range() -> None:
    """Fails when a chunk written before its place was recorded is served a guess."""
    assert text_range(-1, "alpha", None, None) is None


def test_lines_are_null_when_the_chunk_records_none() -> None:
    """Fails when a chunk that records its character but not its line gets line
    numbers."""
    found = text_range(6, "beta", None, None)
    assert found == TextRange(char_start=6, char_end=10, line_start=None, line_end=None)
