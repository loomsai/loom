"""The citation check against text the chunkers cut: every span of whole words of a
chunk is found in its own document, a span that takes in a word a chunk edge cut is not,
and a retyped span is found only where the document holds the retyped words.

The measurement covers the eleven formats an ingest reads (`KNOWN_FORMATS`). The nine
files of `tests/unit/fixtures/knowledge/` (SQL, TOML, HTML, Markdown, text and CSV) go
through both write paths: as text (`chunk_document`, what `knowledge.add` runs) and as an
extracted file (the reference extractor, `chunk_artifact`, and `render_text` for the
document's text, what `knowledge.ingest` runs). A PDF, a DOCX, a PPTX, an XLSX and a
Parquet file are built from the lines of `handover.txt` and the rows of `shipments.csv`
and go through the extracted path alone: a binary file has no text write path. Spans of
12 to 200 characters are sampled from every chunk with a fixed seed.

`EXPECTED_MISSED` holds the number of sampled spans of each format the check does not
find, and the table of docs/features/knowledge.md states the same counts.

Run with `-s` to print the tables.
"""

from __future__ import annotations

import csv
import functools
import random
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa

from loom_extractor import extract
from loom_extractor.source import BINARY_PARSED, KNOWN_FORMATS
from server.knowledge.api.models_citations import MIN_QUOTE_CHARS
from server.knowledge.app.ingest_run import render_text
from server.knowledge.domain.chunking import chunk_document
from server.knowledge.domain.citations import compared_text, locate_each
from server.knowledge.domain.extract import parse_artifact, structural
from tests.fixtures.office_files import docx, pdf, pptx, slide, sp, wp
from tests.fixtures.parquet_files import parquet
from tests.fixtures.xlsx_files import cell, sheet, workbook
from tests.unit.embedder_tokens import window_spec

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "knowledge"
PAGE = Path(__file__).resolve().parents[2] / "docs" / "features" / "knowledge.md"
# The default window and stride share, and the smallest window, at which chunk edges cut
# these short files mid-line.
WINDOWS = ((400, 0.82), (32, 0.75))
SPANS_PER_CHUNK = 12
MAX_SPAN_CHARS = 200
SEED = 7
_WORD = re.compile(r"\S+")
# The sampled spans of each format the check does not find in their own document,
# over both write paths and both windows.
EXPECTED_MISSED: dict[str, int] = {
    "markdown": 0,
    "html": 0,
    "text": 0,
    "sql": 0,
    "toml": 0,
    "csv": 0,
    "pdf": 0,
    "docx": 0,
    "pptx": 0,
    "xlsx": 0,
    "parquet": 0,
}
# The header of the page's table of these counts.
PAGE_HEADER = ("Format", "Spans sampled", "Spans missed")


@dataclass(frozen=True)
class Span:
    format: str
    path: str  # `text` or `extracted`
    document: str  # in the compared form
    text: str  # as the chunk holds it


def _built() -> dict[str, bytes]:
    """A file of each format read from its bytes, by name: the lines of `handover.txt`
    as pages, paragraphs and slides, and the rows of `shipments.csv` as a sheet and a
    table."""
    text = (FIXTURES / "handover.txt").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line]
    with (FIXTURES / "shipments.csv").open(encoding="utf-8", newline="") as f:
        header, *rows = csv.reader(f)
    # A number is a number cell and anything else is text written in the cell.
    cells = {
        n: [
            cell(f"{column}{n}", value, t="" if value.isdigit() else "inlineStr")
            for column, value in zip("ABCD", row, strict=True)
        ]
        for n, row in enumerate([header, *rows], start=1)
    }
    table = pa.table(
        {
            name: [int(row[n]) if row[n].isdigit() else row[n] for row in rows]
            for n, name in enumerate(header)
        }
    )
    return {
        "handover.pdf": pdf(["\n".join(lines[n : n + 11]) for n in range(0, len(lines), 11)], []),
        "handover.docx": docx("".join(wp(line) for line in lines)),
        "handover.pptx": pptx(
            [slide(sp("\n".join(lines[n : n + 4]))) for n in range(0, len(lines), 4)]
        ),
        "shipments.xlsx": workbook([("Shipments", sheet(cells))]),
        "shipments.parquet": parquet(table),
    }


def _cut(name: str, raw: bytes) -> Iterator[tuple[str, str, str, list[str]]]:
    """(format, path, document text, chunk texts) for one file on each write path it has
    and at each window: a format read from its bytes has the extracted path alone."""
    artifact = extract(raw, name)
    parsed = parse_artifact(artifact.to_json(), fmt=artifact.format, max_bytes=1 << 30)
    for budget, share in WINDOWS:
        if artifact.format not in BINARY_PARSED:
            content = raw.decode("utf-8")
            plain = chunk_document(content, spec=window_spec(budget, share))
            yield artifact.format, "text", content, [c.text for c in plain]
        cut = structural.chunk_artifact(parsed, spec=window_spec(budget, share))
        yield artifact.format, "extracted", render_text(parsed).content, [c.text for c in cut]


def _documents() -> Iterator[tuple[str, str, str, list[str]]]:
    """Every fixture, cut: the files of the folder, then the built ones."""
    for file in sorted(FIXTURES.iterdir()):
        yield from _cut(file.name, file.read_bytes())
    for name, raw in _built().items():
        yield from _cut(name, raw)


@functools.cache
def _spans() -> tuple[Span, ...]:
    """Runs of the words a chunk holds between spaces, its first and its last left out:
    a chunk edge can cut those inside a word."""
    rng = random.Random(SEED)
    out: list[Span] = []
    for fmt, path, document, chunks in _documents():
        compared = compared_text(document)
        for chunk in chunks:
            words = [m.span() for m in _WORD.finditer(chunk)][1:-1]
            taken = 0
            for _ in range(SPANS_PER_CHUNK * 8 if words else 0):
                first = rng.randrange(len(words))
                longest = rng.randint(MIN_QUOTE_CHARS, MAX_SPAN_CHARS)
                last = first
                while last + 1 < len(words) and words[last + 1][1] - words[first][0] <= longest:
                    last += 1
                text = chunk[words[first][0] : words[last][1]]
                if not MIN_QUOTE_CHARS <= len(compared_text(text)) <= MAX_SPAN_CHARS:
                    continue
                out.append(Span(fmt, path, compared, text))
                taken += 1
                if taken == SPANS_PER_CHUNK:
                    break
    return tuple(out)


def _token(document: str, quote: str) -> str:
    """The token of the first place `quote` stands in `document`; '' when it does not."""
    return locate_each(document, [quote])[0][0]


@functools.cache
def _measured() -> tuple[dict[tuple[str, str], tuple[int, int]], tuple[Span, ...]]:
    """(sampled, missed) by format and write path, and the spans that were not found."""
    counts: dict[tuple[str, str], list[int]] = {}
    missed: list[Span] = []
    for span in _spans():
        tally = counts.setdefault((span.format, span.path), [0, 0])
        tally[0] += 1
        if not _token(span.document, compared_text(span.text)):
            tally[1] += 1
            missed.append(span)
    return {key: (sampled, miss) for key, (sampled, miss) in counts.items()}, tuple(missed)


def _by_format() -> dict[str, tuple[int, int]]:
    """(sampled, missed) of each format, its write paths summed."""
    out: dict[str, tuple[int, int]] = {}
    for (fmt, _), (sampled, miss) in _measured()[0].items():
        had = out.get(fmt, (0, 0))
        out[fmt] = (had[0] + sampled, had[1] + miss)
    return out


def test_every_span_of_whole_words_is_found_in_its_document() -> None:
    """Whole words copied from a chunk are in the document the chunk was cut from, on
    every write path of every format. A miss in a format whose expected count is 0
    fails."""
    counts, missed = _measured()
    print("\nspans of whole words, by format and write path: sampled, missed")
    for (fmt, path), (sampled, miss) in sorted(counts.items()):
        print(f"  {fmt:<9} {path:<10} {sampled:>5} {miss:>4}")
    assert {fmt for fmt, _ in counts} == set(KNOWN_FORMATS)
    assert {path for _, path in counts} == {"text", "extracted"}
    assert all(sampled >= 20 for sampled, _ in counts.values()), counts
    unexpected = [s for s in missed if not EXPECTED_MISSED[s.format]]
    assert not unexpected, [(s.format, s.path, s.text) for s in unexpected[:5]]


def test_the_missed_count_of_each_format_is_the_expected_one() -> None:
    """The table names every format an ingest reads and no other, and a format misses
    exactly the spans the table says: one more is a regression of the check or of a
    chunker, one fewer is a count the table and the page overstate."""
    assert tuple(EXPECTED_MISSED) == KNOWN_FORMATS
    assert {fmt: miss for fmt, (_, miss) in _by_format().items()} == EXPECTED_MISSED


def test_every_ingest_format_has_a_fixture() -> None:
    """A format the extractor reads yields sampled spans on each write path it has, so a
    format added to `KNOWN_FORMATS` cannot stay unmeasured."""
    assert set(_measured()[0]) == {(fmt, "extracted") for fmt in KNOWN_FORMATS} | {
        (fmt, "text") for fmt in KNOWN_FORMATS if fmt not in BINARY_PARSED
    }


def _page_counts() -> dict[str, tuple[int, int]]:
    """(sampled, missed) by format, in the page's order, from the table under
    `PAGE_HEADER`."""

    def cells(line: str) -> tuple[str, ...]:
        return tuple(c.strip() for c in line.strip().strip("|").split("|"))

    lines = PAGE.read_text(encoding="utf-8").splitlines()
    start = next(n for n, line in enumerate(lines) if cells(line) == PAGE_HEADER)
    out: dict[str, tuple[int, int]] = {}
    for line in lines[start + 2 :]:  # past the header and its rule
        if not line.startswith("|"):
            break
        fmt, sampled, miss = cells(line)
        out[fmt.strip("`")] = (int(sampled.replace(",", "")), int(miss.replace(",", "")))
    return out


def test_the_knowledge_page_states_the_expected_counts() -> None:
    """The page's table has a row for each format, in the order of `KNOWN_FORMATS`, with
    the sampled and missed counts of this run."""
    stated = _page_counts()
    assert tuple(stated) == KNOWN_FORMATS
    assert stated == _by_format()


def _joins(a: str, b: str) -> bool:
    """Whether two neighbouring characters are of one word."""
    return all(c.isalnum() or c == "_" for c in (a, b)) and bool(a) and bool(b)


class _CharCounter:
    """A tokenizer whose every character is a token, as one counts a dense text in
    pieces of words."""

    model_name = "char-test"
    max_input_tokens = None

    def count_tokens(self, text: str) -> int:
        return len(text)


def test_a_quote_that_takes_in_a_word_a_chunk_edge_cut_is_the_known_miss() -> None:
    """A window ends at a boundary near the longest end that fits, but where none stands
    within reach it starts or ends inside a word. A quote that takes in that piece of a
    word is not the document's words, and the matcher says its characters are there (the
    answer's `partial_word`); the same quote without the piece is found."""
    edges = cut = 0
    spec = window_spec(WINDOWS[1][0], WINDOWS[1][1], counter=_CharCounter())
    for file in sorted(FIXTURES.iterdir()):
        content = file.read_text(encoding="utf-8")
        compared = compared_text(content)
        for chunk in chunk_document(content, spec=spec):
            words = [m.span() for m in _WORD.finditer(chunk.text)]
            end = chunk.char_start + len(chunk.text)
            for at_start in (True, False):
                edges += 1
                inside = (
                    _joins(content[chunk.char_start - 1 : chunk.char_start], chunk.text[:1])
                    if at_start
                    else _joins(chunk.text[-1:], content[end : end + 1])
                )
                if not inside or len(words) < 6:
                    continue
                # Five words from the edge, then the same less the word the edge cut.
                taken = words[:5] if at_start else words[-5:]
                whole = taken[1:] if at_start else taken[:-1]
                with_piece = compared_text(chunk.text[taken[0][0] : taken[-1][1]])
                without = compared_text(chunk.text[whole[0][0] : whole[-1][1]])
                if len(without) < MIN_QUOTE_CHARS:
                    continue
                cut += 1
                assert locate_each(compared, [with_piece]) == [("", True)], with_piece
                assert _token(compared, without), without
    print(f"\nchunk edges at a {WINDOWS[1][0]}-token window: {edges}, inside a word: {cut}")
    assert cut, "no chunk edge of the fixtures falls inside a word"


def _first_letter_case(text: str) -> str:
    for n, char in enumerate(text):
        if char.swapcase() != char:
            return text[:n] + char.swapcase() + text[n + 1 :]
    return text


def _with_ellipsis(text: str) -> str:
    """The middle third left out, as a model shortens a long quote."""
    words = compared_text(text).split(" ")
    if len(words) < 6:
        return text
    third = len(words) // 3
    return " ".join([*words[:third], "...", *words[-third:]])


# What a model does to a quote it retypes instead of copying, for the changes the
# fixtures' text can show, and whether a span so changed still stands in its document
# whatever else the document holds.
TRANSFORMATIONS: dict[str, tuple[Callable[[str], str], bool]] = {
    "the first letter's case changed": (_first_letter_case, False),
    "the whole quote's case changed": (
        lambda t: t.lower() if t != t.lower() else t.upper(),
        False,
    ),
    "trailing punctuation dropped": (lambda t: t.rstrip().rstrip(".,;:!?)"), True),
    "an ellipsis for the middle of the quote": (_with_ellipsis, False),
}


def test_a_retyped_span_is_found_only_where_its_words_stand() -> None:
    """The check is exact: a span whose case changed, or whose middle became an
    ellipsis, is found only if the document holds the changed words too, and a span
    that lost only its trailing punctuation is still found."""
    spans = _spans()
    print(f"\nretyped spans, of {len(spans)} sampled: changed, then not found")
    for name, (change, stands) in TRANSFORMATIONS.items():
        changed = missed = 0
        for span in spans:
            after = compared_text(change(span.text))
            if after == compared_text(span.text):
                continue
            changed += 1
            found = bool(_token(span.document, after))
            missed += not found
            assert found if stands else (not found or after in span.document), (name, span.text)
        print(f"  {name:<40} {changed:>5} {missed:>5}")
        assert changed, f"no sampled span shows {name}"
