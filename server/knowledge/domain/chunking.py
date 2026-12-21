"""Structure-aware chunking for the knowledge plane, in windows of the embedder's tokens.

A length window cut across a heading mixes two sections and throws away the
one piece of global structure a document carries for free. Here a document
is first split on its headings (Markdown ATX `#..######`, Setext underlines,
and HTML `<h1>..<h6>`) into sections, each carrying the breadcrumb of
headings above it, and only then windowed *inside* each section. A document
with no headings is windowed over its whole text.

A window is sized in the serving embedder's tokens (`window_plan`): it holds at most its
budget by the embedder's own count of the text it embeds, its context included, so no
window passes the embedder's limit. Its end steps back to a paragraph, line, sentence or
word boundary near the longest end that fits, and the next window starts a share of its
length later (`stride_share`), past the word it would split.

A chat's or a transcript's windows hold whole turns instead: each starts at a turn's
start and ends at the next one's, the next window starts a share of its turns later, and a
turn too long for a window is cut into windows of its own. Each window's context ends with
the speakers it holds (`Speakers: A, B`).

Passages the original file hid (`apart`) are chunked on their own and never
read for headings, so a chunk is wholly hidden or wholly visible and hidden
text titles no section.

Each chunk records where it starts (its first character and line), its section path,
depth and ordinal, its token count and the document's content class in `meta`, which the
ingest path stores as `chunk_metadata`. Its breadcrumb, with the document title and
description, is the chunk's context (`chunk_context`, cut to at most half a window when
it is longer): stored as the chunk's `context`, it heads the embedded text and is scored
by the lexical leg. The stored `content` is the chunk text alone, so snippets read as
plain text.

Pure and I/O-free.
"""

from __future__ import annotations

import re
import sys
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Final, TypedDict

from server.core.hashing import sha256_text
from server.core.token_counter import TRUNCATION_MARK, TokenCounter, fit_text, longest_fit
from server.knowledge.domain.content_class import ContentClass
from server.knowledge.domain.discussion import TurnMap, speakers_of
from server.knowledge.domain.doc_lines import line_feeds, line_of
from server.knowledge.domain.hidden_text import blank_ranges
from server.knowledge.domain.section_split import (
    SEPARATOR,
    Section,
    blank_markers,
    detect_sections,
)

# The share of the embedder's limit a window keeps free: Loom's count and the provider's
# can differ by a few tokens.
WINDOW_MARGIN: Final = 0.1  # not a setting: a bound on tokenizer drift
HEADER_MAX_SHARE: Final = 0.5  # not a setting: a context holds at most half a window
SNAP_SHARE: Final = 0.15  # not a setting: how far back a window's end looks for a boundary
MAX_CHARS_PER_TOKEN: Final = 128  # not a setting: bounds one window's search, never its fit
MIN_WINDOW_TOKENS: Final = 32  # not a setting: the window settings' lower bound
MAX_HEADER_SPEAKERS: Final = 8  # not a setting: a context names at most 8, then "and N more"
_FIRST_CHARS_PER_TOKEN: Final = 4.0  # the first window's guess; later ones use the last's
# Where a window's end steps back to, best first: past a blank line, a line end, a
# sentence end, a space, a CJK comma.
_BOUNDARIES: Final = tuple(
    re.compile(p) for p in (r"\n\n", r"\n", r"[.!?] |[。！？]", r"\s", r"[、，]")
)
_SPACE: Final = re.compile(r"\s")


@dataclass(frozen=True, slots=True)
class TurnSpan:
    """One turn of a chat or a transcript: its characters, `char_end` exclusive, and who
    spoke it."""

    char_start: int
    char_end: int
    speaker: str


@dataclass(frozen=True, slots=True)
class Window:
    """One window of a planned text, in its offsets (`end` exclusive)."""

    start: int
    end: int
    # The context the window was counted with (`fit_header`): what is stored and embedded
    # before its text.
    header: str
    # Context and text as `embedding_text` joins them, by the embedder's own count.
    tokens: int
    # The speakers of the turns it holds (`speakers_of`: one per name, in its first
    # spelling), in the order they first speak; () when it holds no turn with a label.
    speakers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WindowSpec:
    """How one document is windowed: by whose count, into how many tokens, how far apart,
    and with which title and description in each window's context."""

    counter: TokenCounter
    budget_tokens: int
    stride_share: float
    content_class: ContentClass
    title: str = ""
    description: str = ""


@dataclass(frozen=True, slots=True)
class TextShape:
    """What decides a text's windows besides the text."""

    title: str = ""
    description: str = ""
    mime_type: str = ""
    name: str = ""  # the original file name, else the source_uri
    kind: str = ""  # the discussion kind: "chat", "meeting" or ""
    turns: tuple[TurnSpan, ...] = ()


@dataclass(frozen=True)
class Chunk:
    idx: int
    text: str
    section_path: tuple[str, ...] = ()
    section_depth: int = 0
    section_idx: int = 0
    # Where the chunk's text starts in the document's text and the line it starts on.
    char_start: int = 0
    line_start: int = 1
    # The context embedded before the text (`chunk_context`, cut to fit), the tokens of
    # both by the embedder's count, and the document's content class; unset ("" and 0)
    # for a chunk no window plan made.
    context: str = ""
    tokens: int = 0
    content_class: str = ""
    # The speakers of the turns a chat's or a transcript's chunk holds, as the text shows
    # them, in the order they first speak.
    speakers: tuple[str, ...] = ()

    @property
    def breadcrumb(self) -> str:
        return SEPARATOR.join(self.section_path)

    @property
    def keys(self) -> tuple[str, ...]:
        """A text chunk has no exact lookup keys."""
        return ()

    @property
    def meta(self) -> dict[str, object]:
        out: dict[str, object] = {"char_start": self.char_start, "line_start": self.line_start}
        if self.section_path:
            out |= {
                "section_path": list(self.section_path),
                "section_depth": self.section_depth,
                "section_idx": self.section_idx,
            }
        if self.content_class:
            out |= {"content_class": self.content_class, "tokens": self.tokens}
        if self.speakers:
            out["speakers"] = list(self.speakers)
        return out


def turn_spans(turn_map: TurnMap | None) -> tuple[TurnSpan, ...]:
    """Each turn of `turn_map` as its characters and its speaker's label as the text shows
    it ('' when none), in text order; () for no map."""
    if turn_map is None:
        return ()
    return tuple(TurnSpan(t.char_start, t.char_end, t.speaker) for t in turn_map.turns)


def chunk_context(title: str, description: str, breadcrumb: str) -> str:
    """What a chunk is about beyond its own text: the document title, description and
    the chunk's section breadcrumb, one per line, the empty ones left out. Both search
    legs read it: it heads the embedded text and the lexical leg scores it. A first
    heading that repeats the title stays; the repeat acts as a title boost."""
    parts = [p.strip() for p in (title, description, breadcrumb)]
    return "\n".join(p for p in parts if p)


def embedding_text(context: str, text: str) -> str:
    """The text a chunk's vector is computed from: its context, a blank line, its text."""
    return f"{context}\n\n{text}" if context else text


def embed_input_digest(text: str) -> str:
    """A chunk row's `embed_input_sha256`: the sha256 of its embedding input `text`
    (`embedding_text`), the key a write looks a stored vector up by. A change here makes
    every stored vector miss."""
    return sha256_text(text)


def fit_header(header: str, counter: TokenCounter, budget_tokens: int) -> str:
    """`header` as a window of `budget_tokens` carries it: cut with the truncation mark to
    at most HEADER_MAX_SHARE of the budget (`fit_text`), so every window has room for
    text. The cut header is the one stored and embedded."""
    if not header:
        return header
    return fit_text(header, counter, int(budget_tokens * HEADER_MAX_SHARE))[0]


def _speakers_line(speakers: tuple[str, ...]) -> str:
    """`Speakers: A, B` naming `speakers` (distinct labels, in the order they first speak),
    at most MAX_HEADER_SPEAKERS and then how many more; '' for none."""
    if not speakers:
        return ""
    line = "Speakers: " + ", ".join(speakers[:MAX_HEADER_SPEAKERS])
    more = len(speakers) - MAX_HEADER_SPEAKERS
    return f"{line} and {more} more" if more > 0 else line


def _fit_context(
    header: str, speakers: tuple[str, ...], counter: TokenCounter, budget_tokens: int
) -> str:
    """`header` and then the line naming `speakers` (`_speakers_line`), in at most half a
    window: where `fit_header` would cut the line off the tail, this cuts `header` before
    it, so the context names every speaker its window holds. The line is cut only when it
    alone passes half a window."""
    line = _speakers_line(speakers)
    if not header or not line:
        return fit_header(header or line, counter, budget_tokens)
    whole, cap = f"{header}\n{line}", int(budget_tokens * HEADER_MAX_SHARE)
    if (n := counter.count_tokens(whole)) <= cap:
        return whole
    tail = f"{TRUNCATION_MARK}\n{line}"
    k = longest_fit(
        lambda k: counter.count_tokens(header[:k] + tail) <= cap,
        -1,
        len(header),
        len(header) * cap // n,
    )
    return header[:k] + tail if k >= 0 else fit_text(line, counter, cap)[0]


def _clipped(turns: Sequence[TurnSpan], start: int, end: int) -> list[TurnSpan]:
    """The turns that share a character with `[start, end)`, clipped to it and shifted so
    that `start` is 0."""
    return [
        TurnSpan(max(t.char_start, start) - start, min(t.char_end, end) - start, t.speaker)
        for t in turns
        if t.char_start < end and t.char_end > start and t.char_start < t.char_end
    ]


def _segments(
    text: str, start: int, end: int, apart: Sequence[tuple[int, int]]
) -> list[tuple[int, str]]:
    """(offset, text) of the pieces of `text[start:end]` cut at the `apart` boundaries,
    each without its blank padding, the blank ones left out. With no `apart` span inside,
    the whole slice."""
    cuts = sorted({b for s, e in apart for b in (s, e) if start < b < end})
    if not cuts:
        return [(start, text[start:end])]
    out: list[tuple[int, str]] = []
    for a, b in zip([start, *cuts], [*cuts, end], strict=True):
        piece = text[a:b]
        lead = len(piece) - len(piece.lstrip("\n"))
        piece = piece.strip("\n")
        if piece.strip():
            out.append((a + lead, piece))
    return out


def _snap_back(seg: str, start: int, end: int) -> int:
    """`end` moved back to just past the best boundary within SNAP_SHARE of the window's
    length before it (`_BOUNDARIES`, in order); `end` with none."""
    lo = max(start + 1, end - int(SNAP_SHARE * (end - start)))
    for boundary in _BOUNDARIES:
        if ends := [m.end() for m in boundary.finditer(seg, lo, end)]:
            return ends[-1]
    return end


def _past_word(seg: str, start: int, limit: int, reach: int) -> int:
    """`start`, or just past the next space within `reach` of it when `start` would split
    a word; always before `limit`, the end of the window before it."""
    if start >= limit or seg[start - 1].isspace() or seg[start].isspace():
        return start
    space = _SPACE.search(seg, start, min(limit - 1, start + reach))
    return space.end() if space else start


def _plain(
    seg: str,
    base: int,
    header: str,
    counter: TokenCounter,
    budget: int,
    share: float,
    max_windows: int,
    speakers: tuple[str, ...] = (),
) -> list[Window]:
    """The windows of `seg`, which starts at `base` of the planned text, each naming
    `speakers`; at most one past `max_windows`."""

    def count(end: int) -> int:
        tokens = counted[end] = counter.count_tokens(embedding_text(header, seg[start:end]))
        return tokens

    def fits(end: int) -> bool:
        return count(end) <= budget

    head = counter.count_tokens(header) if header else 0
    out: list[Window] = []
    start, per_token, n = 0, _FIRST_CHARS_PER_TOKEN, len(seg)
    while start < n:
        counted: dict[int, int] = {}
        guess = start + int((budget - head) * per_token)
        reach = min(n, start + budget * MAX_CHARS_PER_TOKEN)
        # One character is taken to fit: the context holds at most half the window.
        end = longest_fit(fits, start + 1, reach + 1, guess)
        if end < n and (snapped := _snap_back(seg, start, end)) != end and fits(snapped):
            end = snapped
        tokens = counted[end] if end in counted else count(end)
        out.append(Window(base + start, base + end, header, tokens, speakers))
        if end >= n or len(out) > max_windows:
            break
        per_token = (end - start) / max(1, tokens - head)
        step = max(1, int((end - start) * share))
        start = _past_word(seg, start + step, end, int(SNAP_SHARE * (end - start)))
    return out


# A run of text a turn-snapped window takes whole: (start, end, speaker).
_Unit = tuple[int, int, str]


def _units(n: int, turns: Sequence[TurnSpan]) -> list[_Unit]:
    """`[0, n)` cut at each turn's start: a turn with the text after it up to the next
    turn's start (the blank lines or a date line between two turns) or to `n`, and the text
    before the first turn with no speaker. So a unit never starts between two turns.
    `turns` lie in `[0, n)`, sorted and disjoint."""
    starts = [t.char_start for t in turns]
    units: list[_Unit] = [(0, starts[0], "")] if starts[0] > 0 else []
    units += [
        (a, b, t.speaker) for t, a, b in zip(turns, starts, [*starts[1:], n], strict=True) if a < b
    ]
    return units


def _turned(
    seg: str,
    base: int,
    context: Callable[[tuple[str, ...]], str],
    turns: Sequence[TurnSpan],
    counter: TokenCounter,
    budget: int,
    share: float,
    max_windows: int,
) -> list[Window]:
    """The windows of `seg`, which starts at `base` of the planned text, over its `turns`
    (in its offsets, `_units`): each holds whole units, from a turn's start (or the
    segment's) to the next turn's start (or the segment's end), as many as fit, and the
    next one starts `share` of its units later. A unit that does not fit alone is cut into
    plain windows that name its speaker. Each window's context is `context` of its
    speakers (`speakers_of` its units' labels), which counts toward the budget. At most
    one past `max_windows`."""
    units = _units(len(seg), turns)
    ends = [b for _, b, _ in units]
    n = len(units)

    def fits(k: int) -> bool:
        speakers = speakers_of(s for _, _, s in units[i:k])
        a, b, said = units[i][0], units[k - 1][1], context(speakers)
        w = tried[k] = Window(
            base + a, base + b, said, counter.count_tokens(embedding_text(said, seg[a:b])), speakers
        )
        return w.tokens <= budget

    plain = context(())
    head = counter.count_tokens(plain) if plain else 0
    out: list[Window] = []
    i = done = 0  # units[:done] are in a window already
    per_token = _FIRST_CHARS_PER_TOKEN
    while i < n and len(out) <= max_windows:
        tried: dict[int, Window] = {}
        guess = bisect_right(ends, units[i][0] + int((budget - head) * per_token), lo=i)
        k = longest_fit(fits, i, n + 1, guess)
        if k <= done and i < done:  # no unit past the last window fits from here
            i = done
            continue
        if k == i:  # one unit alone is too long: cut it, each part naming its speaker
            a, b, speaker = units[i]
            speakers = speakers_of((speaker,))
            left = max_windows - len(out)
            out += _plain(
                seg[a:b], base + a, context(speakers), counter, budget, share, left, speakers
            )
            i = done = i + 1
            continue
        w = tried[k]
        out.append(w)
        if k >= n:
            break
        done = k
        per_token = (w.end - w.start) / max(1, w.tokens - head)
        i += max(1, int((k - i) * share))  # the stride counts whole units
    return out


def window_plan(
    text: str,
    content_class: ContentClass,
    counter: TokenCounter,
    *,
    budget_tokens: int,
    stride_share: float,
    apart: Sequence[tuple[int, int]] = (),
    turns: Sequence[TurnSpan] = (),
    header: str = "",
    max_windows: int = sys.maxsize,
) -> list[Window]:
    """`text` in windows of at most `budget_tokens` by `counter`, each counted with
    `header` before it (cut first to at most half a window, `fit_header`), covering the
    text with no gap. A window's next one starts `stride_share` (0.5 to 1.0) of its length
    after it, so 1.0 leaves no overlap. A passage of `apart` (sorted, disjoint spans) is
    windowed on its own. A piece that `turns` (a chat's or a transcript's turn spans,
    sorted and disjoint) reach is windowed in whole turns (`_turned`), each window's
    context naming its speakers; `content_class` leaves the windows unchanged. Planning
    stops at the first window past `max_windows`: a caller that refuses a text for its
    window count plans no more of it. ValueError for a budget under MIN_WINDOW_TOKENS or a
    share out of range."""
    if budget_tokens < MIN_WINDOW_TOKENS:
        raise ValueError(f"a window holds at least {MIN_WINDOW_TOKENS} tokens, not {budget_tokens}")
    if not 0.5 <= stride_share <= 1.0:
        raise ValueError(f"a window's stride share is from 0.5 to 1.0, not {stride_share}")

    @cache
    def context(speakers: tuple[str, ...]) -> str:
        """`header` and the line naming `speakers`, cut to half a window (`_fit_context`);
        `header` alone cut by `fit_header` for none. Fitted once per set of speakers."""
        return _fit_context(header, speakers, counter, budget_tokens)

    out: list[Window] = []
    for base, seg in _segments(text, 0, len(text), apart):
        if len(out) > max_windows:
            break
        left = max_windows - len(out)
        if inside := _clipped(turns, base, base + len(seg)):
            out += _turned(seg, base, context, inside, counter, budget_tokens, stride_share, left)
        else:
            out += _plain(seg, base, context(()), counter, budget_tokens, stride_share, left)
    return out


def _windowed(
    chunks: list[Chunk],
    text: str,
    span: tuple[int, int],
    sec: Section | None,
    spec: WindowSpec,
    apart: Sequence[tuple[int, int]],
    turns: Sequence[TurnSpan],
    max_chunks: int,
    feeds: Sequence[int],
) -> None:
    """Appends the chunks of `text[span]`, under section `sec` (None: no section), each
    with its line from `feeds` (`line_feeds`); at most one past `max_chunks` in all."""
    start, end = span
    path = sec.path if sec is not None else ()
    windows = window_plan(
        text[start:end],
        spec.content_class,
        spec.counter,
        budget_tokens=spec.budget_tokens,
        stride_share=spec.stride_share,
        apart=[(s - start, e - start) for s, e in apart if s < end and e > start],
        turns=_clipped(turns, start, end),
        header=chunk_context(spec.title, spec.description, SEPARATOR.join(path)),
        max_windows=max_chunks - len(chunks),
    )
    chunks += [
        Chunk(
            idx=len(chunks) + i,
            text=text[start + w.start : start + w.end],
            section_path=path,
            section_depth=sec.depth if sec is not None else 0,
            section_idx=sec.idx if sec is not None else 0,
            char_start=start + w.start,
            line_start=line_of(feeds, start + w.start),
            context=w.header,
            tokens=w.tokens,
            content_class=spec.content_class,
            speakers=w.speakers,
        )
        for i, w in enumerate(windows)
    ]


def chunk_document(
    content: str,
    *,
    spec: WindowSpec,
    apart: Sequence[tuple[int, int]] = (),
    turns: Sequence[TurnSpan] = (),
    max_chunks: int = sys.maxsize,
) -> list[Chunk]:
    """Chunk a document: split on headings, then window inside each section by `spec`.
    A document without headings is windowed over its whole text, and so is one of
    headings alone; an empty one is one empty chunk. Loom marker lines are blanked first,
    offsets kept: they are instructions, not text. `apart`: spans (sorted, apart) the
    original hid, each chunked on its own and never read for headings
    (`hidden_text.blank_ranges`): a chunk is wholly inside one or wholly outside all.
    `turns`: the text's turn spans, which snap the windows of the sections they reach to
    whole turns (`window_plan`). Chunk indices are dense and in document order, and each
    records where it starts in `content` and on which line. Chunking stops at the first
    chunk past `max_chunks`, which a caller that refuses such a document passes so as not
    to plan the rest of it."""
    text = blank_markers(content)
    feeds = line_feeds(content)
    shape = blank_ranges(text, apart)
    sections = detect_sections(shape)
    chunks: list[Chunk] = []
    if apart and sections and sections[0].path:
        # A preamble the original wholly hid reads blank, so the split kept no section
        # for it: the text before the first heading's line is chunked with no path.
        head = shape.rfind("\n", 0, len(shape) - len(shape.lstrip())) + 1
        sections.insert(0, Section(path=(), depth=0, start=0, end=head))
    for sec in sections:
        if len(chunks) > max_chunks:
            break
        body = text[sec.start : min(sec.end, len(text))]
        # Strip the blank padding around a section body but keep offsets honest.
        lead = len(body) - len(body.lstrip("\n"))
        body = body.strip("\n")
        if body.strip():
            start = sec.start + lead
            _windowed(
                chunks, text, (start, start + len(body)), sec, spec, apart, turns, max_chunks, feeds
            )
    if not chunks:  # no headings, or headings and no body: the whole text
        _windowed(chunks, text, (0, len(text)), None, spec, apart, turns, max_chunks, feeds)
    if not chunks:  # empty: one empty chunk, which still carries its context
        header = fit_header(
            chunk_context(spec.title, spec.description, ""), spec.counter, spec.budget_tokens
        )
        tokens = spec.counter.count_tokens(embedding_text(header, text))
        return [Chunk(0, text, context=header, tokens=tokens, content_class=spec.content_class)]
    return chunks


class OutlineEntry(TypedDict):
    path: list[str]
    title: str
    depth: int
    chunk_idxs: list[int]


def outline(chunks: list[Chunk]) -> list[OutlineEntry]:
    """The document's table of contents as seen through its chunks: one entry
    per section, in document order, with chunk indices. Sibling headings with one
    title are separate entries."""
    seen: dict[tuple[tuple[str, ...], int], OutlineEntry] = {}
    for c in chunks:
        if not c.section_path:
            continue
        entry = seen.get((c.section_path, c.section_idx))
        if entry is None:
            entry = OutlineEntry(
                path=list(c.section_path),
                title=c.section_path[-1],
                depth=c.section_depth,
                chunk_idxs=[],
            )
            seen[c.section_path, c.section_idx] = entry
        entry["chunk_idxs"].append(c.idx)
    return list(seen.values())


__all__ = [
    "HEADER_MAX_SHARE",
    "MAX_HEADER_SPEAKERS",
    "MIN_WINDOW_TOKENS",
    "WINDOW_MARGIN",
    "Chunk",
    "OutlineEntry",
    "TextShape",
    "TurnSpan",
    "Window",
    "WindowSpec",
    "chunk_context",
    "chunk_document",
    "embedding_text",
    "fit_header",
    "outline",
    "turn_spans",
    "window_plan",
]
