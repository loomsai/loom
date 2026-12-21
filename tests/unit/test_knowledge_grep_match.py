"""knowledge.grep's matching (`server.knowledge.domain.grep_match`): the pattern RE2
compiles, the condition the documents read keeps a document by, the candidate lines and the
line scan. The scan must find exactly the lines RE2 matches one at a time, as
`doc_lines.split_lines` counts them, and the condition and the candidates must never leave
one out."""

from __future__ import annotations

import random
import string
from collections.abc import Iterator

import pytest

from server.code.domain.index import grep_plan
from server.core.errors import ValidationError
from server.knowledge.domain import grep_match
from server.knowledge.domain.doc_lines import LineIndex, split_lines
from server.knowledge.domain.grep_match import CUT, LINE_CHARS_MAX, DocText, GrepMatcher
from tests.unit.clock_fake import ManualClock
from tests.unit.test_grep_plan import _FOLDS, _gen_regex, _gen_text


def _doc(text: str, uri: str = "d.md", *, hit: bool = True) -> DocText:
    return DocText("team", uri, text.encode() if hit else b"", hit=hit)


def _lines(m: GrepMatcher, text: str) -> list[int]:
    """The numbers of the lines the scan finds in one document."""
    scanned = grep_match.scan_rows(
        [_doc(text)], m, context=0, resume=None, room=10**6, deadline=None
    )
    return [f.line for f in scanned.found]


def _rescan(m: GrepMatcher, text: str) -> list[int]:
    """The lines RE2 matches, one at a time."""
    return [n for n, line in enumerate(split_lines(text), 1) if m.rx.search(line) is not None]


def test_a_bad_regex_is_refused_naming_the_re2_error_and_where() -> None:
    with pytest.raises(ValidationError) as refused:
        grep_match.build("token(", "regex", False)
    assert refused.value.extra == {"reason": "bad_pattern", "refused": "token(", "position": 0}
    assert "missing )" in refused.value.message
    # Lookaround is not RE2.
    with pytest.raises(ValidationError) as refused:
        grep_match.build("x(?<=a)b", "regex", True)
    assert (refused.value.extra["refused"], refused.value.extra["position"]) == ("(?<=", 1)


@pytest.mark.parametrize("pattern", ["a\nb", "a\rb", "\n"])
def test_a_literal_with_a_line_break_is_refused(pattern: str) -> None:
    with pytest.raises(ValidationError) as refused:
        grep_match.build(pattern, "literal", False)
    assert refused.value.extra["reason"] == "bad_pattern"
    assert refused.value.message == grep_match.LINE_BREAK


@pytest.mark.parametrize("ignore_case", [False, True])
def test_a_literal_matches_regex_metacharacters_as_written(ignore_case: bool) -> None:
    for c in string.printable.strip():
        pattern = f"x{c}y"
        m = grep_match.build(pattern, "literal", ignore_case)
        text = f"zzz\n--{pattern}--\nxzy\n"
        # Line 3 matches only when the character is `z` as the case mode compares it.
        is_z = (c.lower() if ignore_case else c) == "z"
        assert _lines(m, text) == ([2, 3] if is_z else [2]), pattern


@pytest.mark.parametrize(
    ("pattern", "text"),
    [("kelvin", "Kelvin"), ("KELVIN", "kelvin"), ("café", "CAFÉ"), ("ſoft", "SOFT")],
)
def test_ignore_case_folds_as_re2_does(pattern: str, text: str) -> None:
    for mode in ("literal", "regex"):
        m = grep_match.build(pattern, mode, True)  # type: ignore[arg-type]
        assert _lines(m, f"other\n{text}\n") == [2]
        # The documents read keep it: the plan the condition is written from admits it.
        assert grep_plan.admits(grep_plan.plan_regex(m.rx.pattern, ignore_case=True), text)
        assert _lines(grep_match.build(pattern, mode, False), f"other\n{text}\n") == []  # type: ignore[arg-type]


def test_a_case_sensitive_literal_condition_is_an_exact_position() -> None:
    m = grep_match.build("Token_%", "literal", False)
    assert m.sql == "position(content, {gq_needle:String}) > 0"
    assert m.params == {"gq_needle": "Token_%"}
    assert (m.needles, m.folded) == ((b"Token_%",), False)


def test_a_regex_condition_is_the_required_literal_plan() -> None:
    m = grep_match.build("auth(Token|Key)s?_valid", "regex", False)
    plan = grep_plan.plan_regex("auth(Token|Key)s?_valid")
    assert (m.sql, m.params) == grep_plan.to_sql(plan, prefix="gq")
    assert "lower(content) LIKE {gq_0:String}" in m.sql
    assert m.folded and m.needles == tuple(
        n.encode() for n in grep_plan.scan_needles(plan, ignore_case=True)
    )


@pytest.mark.parametrize("pattern", ["^", "a*", ".", "[0-9]+", "x|yy"])
def test_a_regex_with_no_required_literal_keeps_every_document(pattern: str) -> None:
    m = grep_match.build(pattern, "regex", False)
    assert (m.sql, m.params, m.needles) == ("1", {}, ())
    assert grep_match.candidate_lines(b"a\nb\n", LineIndex(b"a\nb\n"), m) is None


def _regexes(seed: int, count: int) -> Iterator[tuple[str, list[str]]]:
    """Generated patterns RE2 compiles, with the literals their texts are seeded from."""
    rng = random.Random(seed)
    made = 0
    while made < count:
        pattern = _gen_regex(rng, alphabet="abcAB_(:" + _FOLDS)
        try:
            grep_match.build(pattern, "regex", False)
        except ValidationError:
            continue
        made += 1
        seeds = [s for s in pattern.replace("\\(", "(").split("|") if s]
        yield pattern, seeds


def _texts(rng: random.Random, seeds: list[str]) -> Iterator[str]:
    """A generated text and its CRLF form, so lines end both ways."""
    text = "\n".join(_gen_text(rng, seeds) for _ in range(rng.randint(1, 5)))
    yield text
    yield text.replace("\n", "\r\n")


@pytest.mark.parametrize("seed", range(4))
def test_candidate_lines_never_leave_out_a_matching_line(seed: int) -> None:
    rng = random.Random(seed)
    checked = 0
    for pattern, seeds in _regexes(seed, 400):
        for ignore_case in (False, True):
            m = grep_match.build(pattern, "regex", ignore_case)
            for text in _texts(rng, seeds):
                data = text.encode()
                candidates = grep_match.candidate_lines(data, LineIndex(data), m)
                matched = _rescan(m, text)
                checked += len(matched)
                assert candidates is None or set(matched) <= set(candidates), (pattern, text)
    assert checked > 200  # the generator produced real matches


@pytest.mark.parametrize("seed", range(4))
def test_scan_rows_equals_a_line_by_line_rescan(seed: int) -> None:
    rng = random.Random(100 + seed)
    for pattern, seeds in _regexes(100 + seed, 300):
        for ignore_case in (False, True):
            m = grep_match.build(pattern, "regex", ignore_case)
            for text in _texts(rng, seeds):
                assert _lines(m, text) == _rescan(m, text), (pattern, text)
        for literal in seeds:
            if "\n" in literal or "\r" in literal:
                continue
            for ignore_case in (False, True):
                m = grep_match.build(literal, "literal", ignore_case)
                for text in _texts(rng, seeds):
                    assert _lines(m, text) == _rescan(m, text), (literal, text)


@pytest.mark.parametrize(
    ("pattern", "across"),
    [
        ("needle", "NEEDLE"),
        # Four needles of 6 to 9 bytes; the edge cuts the longest, a Kelvin sign and a long s.
        ("tokens", "TO\u212aEN\u017f"),
    ],
)
def test_a_needle_found_across_a_window_edge_is_a_candidate(
    monkeypatch: pytest.MonkeyPatch, pattern: str, across: str
) -> None:
    monkeypatch.setattr(grep_match, "_WINDOW", 8)
    m = grep_match.build(pattern, "regex", True)
    text = f"0123456{across}\nnone\n" + "x" * 30 + pattern.capitalize() + "\n"
    data = text.encode()
    assert grep_match.candidate_lines(data, LineIndex(data), m) == [1, 3]


@pytest.mark.parametrize("pattern", ["^foo$", r"\Afoo\z"])
def test_anchors_apply_per_line(pattern: str) -> None:
    m = grep_match.build(pattern, "regex", False)
    assert _lines(m, "a foo\nfood\nfoo\nfoo bar") == [3]


def test_a_crlf_line_matches_without_its_carriage_return() -> None:
    m = grep_match.build("foo$", "regex", False)
    assert _lines(m, "x\r\nfoo\r\n") == [2]


def test_context_lines_are_never_repeated_within_an_answer() -> None:
    m = grep_match.build("hit", "literal", False)
    text = "a\nhit 1\nb\nc\nhit 2\nd\ne\nf\ng\nhit 3\n"
    found = grep_match.scan_rows(
        [_doc(text)], m, context=2, resume=None, room=10, deadline=None
    ).found
    assert [(f.line, f.before, f.after) for f in found] == [
        (2, ("a",), ("b", "c")),
        (5, (), ("d", "e")),
        (10, ("f", "g"), ()),
    ]


def test_after_context_stops_before_the_next_match() -> None:
    m = grep_match.build("hit", "literal", False)
    found = grep_match.scan_rows(
        [_doc("hit\nx\nhit\nhit\ny\n")], m, context=3, resume=None, room=10, deadline=None
    ).found
    assert [(f.line, f.before, f.after) for f in found] == [
        (1, (), ("x",)),
        (3, (), ()),
        (4, (), ("y",)),
    ]


def test_resume_skips_lines_up_to_the_cursor_line() -> None:
    m = grep_match.build("hit", "literal", False)
    rows = [_doc("hit\nhit\nb\nhit\n"), _doc("hit\n", "e.md")]
    found = grep_match.scan_rows(
        rows, m, context=3, resume=("team", "d.md", 2), room=10, deadline=None
    ).found
    # The lines up to the cursor's are neither matched again nor shown as context.
    assert [(f.source_uri, f.line, f.before) for f in found] == [
        ("d.md", 4, ("b",)),
        ("e.md", 1, ()),
    ]


def test_a_long_line_is_cut_around_its_match() -> None:
    m = grep_match.build("NEEDLE", "literal", False)
    long_line = "x" * 1000 + "NEEDLE" + "y" * 1000
    exact = "z" * LINE_CHARS_MAX + "NEEDLE"
    text = f"{'c' * 900}\n{long_line}\n{exact[-LINE_CHARS_MAX:]}\n"
    found = grep_match.scan_rows(
        [_doc(text)], m, context=1, resume=None, room=10, deadline=None
    ).found
    cut = found[0].text
    assert cut.startswith(CUT) and cut.endswith(CUT) and "NEEDLE" in cut
    assert len(cut) == LINE_CHARS_MAX + 2
    assert cut.index("NEEDLE") == LINE_CHARS_MAX // 4 + 1
    # A context line is cut from its start; a line of LINE_CHARS_MAX characters is whole.
    assert found[0].before == ("c" * LINE_CHARS_MAX + CUT,)
    assert found[1].text == exact[-LINE_CHARS_MAX:]
    assert grep_match._cut("ab" * 300, 590) == CUT + ("ab" * 300)[100:]


def test_room_stops_the_scan_and_counts_the_rows_scanned() -> None:
    m = grep_match.build("hit", "literal", False)
    rows = [
        _doc("", "a.md", hit=False),
        _doc("hit\nhit\nhit\n", "b.md"),
        DocText("team", "c.md", b"", hit=False, counted=False),
        _doc("hit\nhit\n", "d.md"),
        _doc("hit\n", "e.md"),
    ]
    scanned = grep_match.scan_rows(rows, m, context=0, resume=None, room=4, deadline=None)
    assert [(f.source_uri, f.line) for f in scanned.found] == [
        ("b.md", 1),
        ("b.md", 2),
        ("b.md", 3),
        ("d.md", 1),
    ]
    assert (scanned.documents, scanned.counted, scanned.stopped_by) == (4, 3, "room")


def test_the_deadline_stops_before_a_hit_row() -> None:
    m = grep_match.build("hit", "literal", False)
    clock = ManualClock(t=100.0)

    def rows() -> Iterator[DocText]:
        yield _doc("hit\n", "a.md")
        clock.advance(5)
        yield _doc("", "b.md", hit=False)  # a row with no text is passed whatever the clock
        yield _doc("hit\n", "c.md")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(grep_match.time, "monotonic", clock.monotonic)
        scanned = grep_match.scan_rows(rows(), m, context=0, resume=None, room=9, deadline=101.0)
    assert [f.source_uri for f in scanned.found] == ["a.md"]
    assert (scanned.documents, scanned.stopped_by) == (2, "deadline")


def test_dropped_rows_advance_positions_but_are_not_counted() -> None:
    m = grep_match.build("hit", "literal", False)
    rows = [
        DocText("team", "a.md", b"", hit=False, counted=False),
        _doc("hit\n", "b.md"),
    ]
    scanned = grep_match.scan_rows(rows, m, context=0, resume=None, room=9, deadline=None)
    assert (scanned.documents, scanned.counted, scanned.stopped_by) == (2, 1, "")
