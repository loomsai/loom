"""`window_plan`: a text in windows of at most a budget of the embedder's tokens, each
counted with its context, covering the text with no gap, ending at a boundary near the
longest end that fits and starting a share of its length after the one before. A text with
turns is windowed in whole turns, each window's context naming its speakers."""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

import pytest

from server.core.token_counter import TRUNCATION_MARK
from server.knowledge.domain.chunking import (
    HEADER_MAX_SHARE,
    MAX_CHARS_PER_TOKEN,
    MIN_WINDOW_TOKENS,
    TurnSpan,
    Window,
    chunk_document,
    embedding_text,
    window_plan,
)
from tests.unit.embedder_tokens import TokenEmbedder, window_spec

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "windows"
NAMES = sorted(p.name for p in FIXTURES.iterdir() if not p.name.endswith(".turns.json"))


class _Counting(TokenEmbedder):
    """A TokenEmbedder that counts its counts."""

    def __init__(self) -> None:
        super().__init__()
        self.counts = 0

    def count_tokens(self, text: str) -> int:
        self.counts += 1
        return super().count_tokens(text)


class _Bumpy:
    """A count that is not monotone in the text's length: a text of odd length costs
    five tokens more, as a subword merge can make a longer text cheaper."""

    model_name = "bumpy"
    max_input_tokens = None

    def count_tokens(self, text: str) -> int:
        return len(text.split()) + (5 if len(text) % 2 else 0)


def _plan(text: str, budget: int, share: float = 0.82, header: str = "", **kw: Any) -> list[Window]:
    return window_plan(
        text,
        "prose",
        TokenEmbedder(),
        budget_tokens=budget,
        stride_share=share,
        header=header,
        **kw,
    )


def _assert_covers(text: str, windows: list[Window]) -> None:
    assert windows[0].start == 0 and windows[-1].end == len(text)
    for a, b in itertools.pairwise(windows):
        assert a.start < b.start <= a.end, (a, b)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(("budget", "share"), [(32, 0.5), (57, 0.82), (200, 1.0)])
def test_every_window_holds_at_most_its_budget_and_the_text_is_covered(
    name: str, budget: int, share: float
) -> None:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    counter = TokenEmbedder()
    windows = _plan(text, budget, share, header="Guide › Part")
    _assert_covers(text, windows)
    for w in windows:
        assert w.tokens == counter.count_tokens(embedding_text(w.header, text[w.start : w.end]))
        assert w.tokens <= budget


def test_a_share_of_one_leaves_no_overlap() -> None:
    text = (FIXTURES / "prose.md").read_text(encoding="utf-8")
    windows = _plan(text, 64, 1.0)
    assert len(windows) > 3
    assert all(a.end == b.start for a, b in itertools.pairwise(windows))


def test_the_next_window_starts_a_share_of_the_length_later() -> None:
    text = "word " * 2_000
    windows = _plan(text, 100, 0.75)
    for a, b in itertools.pairwise(windows[:-1]):
        step = b.start - a.start
        assert 0.7 * (a.end - a.start) <= step <= 0.8 * (a.end - a.start), (a, b)


def test_a_window_ends_past_a_paragraph_when_one_is_near() -> None:
    para = "This sentence fills a paragraph of the guide. " * 6
    text = "\n\n".join([para.strip()] * 8)
    windows = _plan(text, 64)
    for w in windows[:-1]:
        assert text[w.start : w.end].endswith(("\n\n", ". ", " ")), repr(text[w.end - 5 : w.end])
    assert any(text[w.start : w.end].endswith("\n\n") for w in windows[:-1])


def test_a_window_does_not_start_inside_a_word_when_a_space_is_near() -> None:
    text = ("alpha beta gamma delta epsilon " * 200).strip()
    for w in _plan(text, 40, 0.67)[1:]:
        assert text[w.start - 1] == " ", repr(text[w.start - 5 : w.start + 5])


def test_the_header_is_counted_and_cut_to_half_a_window() -> None:
    text = "word " * 400
    short = _plan(text, 64, header="Guide")
    bare = _plan(text, 64)
    # The header takes room: the same budget holds less text.
    assert short[0].end < bare[0].end and short[0].header == "Guide"
    long_header = " › ".join(f"Heading{i}" for i in range(100))
    windows = _plan(text, 64, header=long_header)
    header = windows[0].header
    assert header.endswith(TRUNCATION_MARK) and header != long_header
    assert TokenEmbedder().count_tokens(header) <= 64 * HEADER_MAX_SHARE
    assert all(w.header == header and w.tokens <= 64 for w in windows)


def test_dense_text_with_no_space_is_windowed_within_the_budget() -> None:
    text = (FIXTURES / "cjk.md").read_text(encoding="utf-8").replace(" ", "").replace("\n", "")
    windows = _plan(text, 40)
    _assert_covers(text, windows)
    assert len(windows) > 5 and all(w.tokens <= 40 for w in windows)
    # Its sentence ends are boundaries too.
    assert any(text[w.end - 1] == "。" for w in windows[:-1])


def test_a_word_longer_than_any_window_ends_each_window_at_the_search_s_reach() -> None:
    """One token of 100,000 characters by the test tokenizer: each window fits, and its
    end is searched no further than MAX_CHARS_PER_TOKEN characters per token of budget."""
    text = "a" * 100_000
    budget = 64
    windows = _plan(text, budget)
    _assert_covers(text, windows)
    assert len(windows) > 10 and all(w.tokens <= budget for w in windows)
    assert all(w.end == w.start + budget * MAX_CHARS_PER_TOKEN for w in windows[:-1])


def test_a_passage_apart_is_windowed_on_its_own() -> None:
    text = "visible words here " * 50 + "hidden words " * 50 + "visible again " * 50
    start = len("visible words here " * 50)
    end = start + len("hidden words " * 50)
    windows = _plan(text, 48, apart=[(start, end)])
    for w in windows:
        assert w.end <= start or w.start >= start, w
        assert w.end <= end or w.start >= end, w
    assert any(w.start == start for w in windows)


def test_a_count_that_is_not_monotone_still_keeps_every_window_in_its_budget() -> None:
    text = "word " * 1_000
    counter = _Bumpy()
    windows = window_plan(text, "prose", counter, budget_tokens=50, stride_share=0.82)
    _assert_covers(text, windows)
    assert all(counter.count_tokens(text[w.start : w.end]) <= 50 for w in windows)


def test_a_window_costs_a_bounded_number_of_counts() -> None:
    text = (FIXTURES / "prose.md").read_text(encoding="utf-8") * 4
    counter = _Counting()
    windows = window_plan(text, "prose", counter, budget_tokens=64, stride_share=0.82)
    assert counter.counts <= 12 * len(windows), (counter.counts, len(windows))


def test_planning_stops_at_the_first_window_past_the_most() -> None:
    """A caller that refuses a text past a window count plans only one window past it,
    across sections and hidden passages alike."""
    text = (FIXTURES / "prose.md").read_text(encoding="utf-8") * 4
    whole, capped = _Counting(), _Counting()
    windows = window_plan(text, "prose", whole, budget_tokens=64, stride_share=0.82)
    stopped = window_plan(text, "prose", capped, budget_tokens=64, stride_share=0.82, max_windows=3)
    assert stopped == windows[:4] and len(windows) > 20
    assert capped.counts < whole.counts / 4
    apart = [(len(text) // 2, len(text) // 2 + 400)]
    split = window_plan(
        text,
        "prose",
        TokenEmbedder(),
        budget_tokens=64,
        stride_share=0.82,
        apart=apart,
        max_windows=3,
    )
    assert len(split) == 4


def test_chunking_stops_at_the_first_chunk_past_the_most() -> None:
    text = (FIXTURES / "prose.md").read_text(encoding="utf-8")
    spec = window_spec(64)
    chunks = chunk_document(text, spec=spec)
    assert len({c.section_idx for c in chunks}) > 2 and len(chunks) > 6
    stopped = chunk_document(text, spec=spec, max_chunks=5)
    assert stopped == chunks[:6]


def test_an_empty_document_counts_the_input_it_embeds() -> None:
    (chunk,) = chunk_document("", spec=window_spec(64, title="Runbook"))
    assert chunk.context == "Runbook" and chunk.text == ""
    assert chunk.tokens == TokenEmbedder().count_tokens(embedding_text(chunk.context, ""))


def test_an_empty_text_has_no_window() -> None:
    assert _plan("", 64) == []


@pytest.mark.parametrize(
    ("budget", "share", "message"),
    [
        (MIN_WINDOW_TOKENS - 1, 0.82, "at least 32 tokens"),
        (64, 0.49, "from 0.5 to 1.0"),
        (64, 1.01, "from 0.5 to 1.0"),
    ],
)
def test_a_budget_or_a_share_out_of_range_is_refused(
    budget: int, share: float, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _plan("word " * 10, budget, share)


def _chat(*turns: tuple[str, str], preamble: str = "") -> tuple[str, list[TurnSpan]]:
    """A chat's text, its turns `speaker: said` (or `said` alone for no speaker) apart by
    blank lines after `preamble`, and their spans."""
    text, spans = preamble, []
    for speaker, said in turns:
        text += "\n\n" if text else ""
        line = f"{speaker}: {said}" if speaker else said
        spans.append(TurnSpan(len(text), len(text) + len(line), speaker))
        text += line
    return text, spans


def _turned(
    text: str, spans: list[TurnSpan], budget: int, share: float = 0.82, **kw: Any
) -> list[Window]:
    return _plan(text, budget, share, turns=spans, **kw)


# Twelve turns of one speaker, five tokens each: with its context (`Speakers: ana`, three
# tokens) and the two special tokens, six turns hold 35 tokens and seven 40.
TWELVE = _chat(*[("ana", "one two three")] * 12)


def test_the_next_window_starts_a_share_of_its_turns_later() -> None:
    text, spans = TWELVE
    windows = _turned(text, spans, 37, 0.5)
    assert [w.start for w in windows] == [spans[i].char_start for i in (0, 3, 6)]
    assert [w.end for w in windows] == [spans[6].char_start, spans[9].char_start, len(text)]
    assert all(w.header == "Speakers: ana" and w.speakers == ("ana",) for w in windows)


def test_a_share_of_one_shares_no_turn() -> None:
    text, spans = TWELVE
    windows = _turned(text, spans, 37, 1.0)
    assert [(w.start, w.end) for w in windows] == [
        (0, spans[6].char_start),
        (spans[6].char_start, len(text)),
    ]


def test_a_turn_longer_than_a_window_is_cut_into_parts_that_name_its_speaker() -> None:
    text, spans = _chat(("ana", "short"), ("ben", "word " * 300), ("chris", "short"))
    counter = TokenEmbedder()
    windows = _turned(text, spans, 64)
    ben = [w for w in windows if w.speakers == ("ben",)]
    assert len(ben) > 4
    assert ben[0].start == spans[1].char_start and ben[-1].end == spans[2].char_start
    for w in ben:
        assert w.header == "Speakers: ben"
        assert w.tokens == counter.count_tokens(embedding_text(w.header, text[w.start : w.end]))
        assert w.tokens <= 64
    assert [w.speakers for w in windows if w not in ben] == [("ana",), ("chris",)]


def test_a_context_names_eight_speakers_then_how_many_more() -> None:
    names = [f"p{i}" for i in range(12)]
    text, spans = _chat(*[(n, "hi") for n in names])
    (window,) = _turned(text, spans, 200, header="Standup")
    assert window.header == "Standup\nSpeakers: p0, p1, p2, p3, p4, p5, p6, p7 and 4 more"
    assert window.speakers == tuple(names)


def test_an_empty_label_and_a_repeat_are_left_out_of_the_speakers() -> None:
    text, spans = _chat(
        ("", "joined the channel"), ("ana", "hi"), ("ben", "hello"), ("ana", "again")
    )
    (window,) = _turned(text, spans, 64, header="Channel")
    assert window.header == "Channel\nSpeakers: ana, ben" and window.speakers == ("ana", "ben")
    (alone,) = _turned(*_chat(("", "joined the channel")), 64, header="Channel")
    assert alone.header == "Channel" and alone.speakers == ()


def test_two_spellings_of_one_speaker_are_named_once_in_the_first() -> None:
    text, spans = _chat(("Ana Ruiz", "hi"), ("ben", "hello"), ("ana  ruiz", "again"), (" ", "ok"))
    (window,) = _turned(text, spans, 64)
    assert window.header == "Speakers: Ana Ruiz, ben" and window.speakers == ("Ana Ruiz", "ben")


def test_a_long_context_is_cut_before_its_speakers_line() -> None:
    text, spans = _chat(("ana", "one two"), ("ben", "three four"))
    (window,) = _turned(text, spans, 64, header="Operations\n" + "background " * 40)
    assert window.header.startswith("Operations\nbackground")
    assert window.header.endswith(f"{TRUNCATION_MARK}\nSpeakers: ana, ben")
    assert window.speakers == ("ana", "ben")
    assert TokenEmbedder().count_tokens(window.header) <= 64 * HEADER_MAX_SHARE
    # A line longer than half a window alone is the part that is cut.
    name = " ".join(["Ana"] * 20)
    first, *_ = _turned(*_chat((name, "hi")), 32, header="Operations")
    assert first.header.startswith("Speakers: Ana") and first.header.endswith(TRUNCATION_MARK)
    assert first.speakers == (name,)


def test_a_window_that_would_end_where_the_last_one_did_is_skipped() -> None:
    # Three short turns fit together; the long one fits alone and not after a short one.
    text, spans = _chat(*[("ana", "one two")] * 3, ("ben", "word " * 30))
    windows = _turned(text, spans, 40)
    assert [(w.start, w.end) for w in windows] == [
        (0, spans[3].char_start),
        (spans[3].char_start, len(text)),
    ]
    assert windows[-1].speakers == ("ben",)


def test_turns_crossing_a_passage_apart_are_clipped_to_it() -> None:
    text, spans = _chat(("ana", "visible " * 20), ("ben", "words " * 60))
    hidden = (spans[1].char_start + 120, spans[1].char_start + 240)
    windows = _turned(text, spans, 48, apart=[hidden])
    for w in windows:
        assert w.end <= hidden[0] or w.start >= hidden[0], w
        assert w.end <= hidden[1] or w.start >= hidden[1], w
    inside = [w for w in windows if w.start >= hidden[0]]
    assert inside and all(w.speakers == ("ben",) for w in inside)
    assert any(w.start == hidden[0] for w in windows)


def test_text_before_the_first_turn_is_a_unit_with_no_speaker() -> None:
    preamble = (
        "Notes from the Monday call, kept for the team that missed it, with the open actions below."
    )
    text, spans = _chat(("ana", "one two three four five six"), preamble=preamble)
    # The preamble fits alone and not with the first turn.
    first, second = _turned(text, spans, 32, 1.0)
    assert (first.start, first.end, first.header, first.speakers) == (
        0,
        spans[0].char_start,
        "",
        (),
    )
    assert (second.start, second.speakers) == (spans[0].char_start, ("ana",))


def test_turn_snapped_planning_stops_at_the_first_window_past_the_most() -> None:
    text, spans = TWELVE
    windows = _turned(text, spans, 37, 0.5)
    assert _turned(text, spans, 37, 0.5, max_windows=1) == windows[:2]
