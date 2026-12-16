"""code.calibrate's probes come from the namespace's own documented units."""

from __future__ import annotations

import json
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.ingest_chunks import _chunks_for
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.domain.calibration_probes import (
    Unit,
    probe_query,
    sample_probes,
    stratum,
    without_doc,
)
from server.code.domain.extract import lang_gotemplate, lang_lua
from server.code.domain.extract.chunker import _COMMENT_LEADER, _split_oversized, chunk_file
from server.code.domain.extract.lane_units import (
    LANE_UNIT_LANGS,
    lane_module,
    span_chunks,
)
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.index.test_gate import TEST_PATH_PATTERN


def test_probe_query_reads_the_first_paragraph_of_a_python_docstring() -> None:
    doc = "Apply repetition penalties to the logits.\n\n    Args:\n        logits: scores"
    assert probe_query(doc) == "Apply repetition penalties to the logits."


def test_probe_query_strips_cpp_comment_leaders_and_brief_tags() -> None:
    doc = "/**\n * @brief Batch version of swap_blocks: copies N independent\n *        triples in one call.\n *\n * Thin wrapper.\n */"
    assert (
        probe_query(doc)
        == "Batch version of swap_blocks: copies N independent triples in one call."
    )
    assert probe_query(
        "// Floats ordered as unsigned integers, so a larger float\n// gives a larger key."
    ) == ("Floats ordered as unsigned integers, so a larger float gives a larger key.")


def test_probe_query_refuses_what_does_not_describe_the_unit() -> None:
    assert probe_query("Returns the size.") == ""  # too short to read as a question
    assert probe_query("TODO: split this function into two parts") == ""
    assert (
        probe_query("// namespace kernels\n// taken from\n// https://github.com/x/y/blob/z") == ""
    )
    assert probe_query("@param a the first operand of it") == ""
    # a namespace-closing comment above the function's own is not part of the query
    assert probe_query("// namespace\n// Conv stage of the linear attention path.") == (
        "Conv stage of the linear attention path."
    )
    assert probe_query("// end namespace kernels\n// Conv stage of the linear attention path.") == (
        "Conv stage of the linear attention path."
    )
    assert probe_query("End the span and record its duration.") == (
        "End the span and record its duration."
    )
    assert probe_query('r"""Applies a 1D convolution over the input signal.') == (
        "Applies a 1D convolution over the input signal."
    )


@pytest.mark.parametrize(
    "doc",
    [
        "Hacking around the parser is what this unit does.",
        "Hackday notes the tool that reads the logs.",
        "Todos are written to the ledger by hand.",
        "Today we build the index from scratch.",
        "Copyrighted material stays out of the store.",
        "Type the payload into the buffer at once.",
        # a word the sentence quotes as its subject, not a note
        "``todo`` rows a pull may claim are listed by priority.",
    ],
)
def test_probe_query_keeps_a_description_that_opens_like_a_marker(doc: str) -> None:
    """A marker is a word of its own, so a longer first word is a description."""
    assert probe_query(doc) == doc


@pytest.mark.parametrize(
    "doc",
    [
        "TODO: split this function into two parts",
        "FIXME the retry loop is wrong here",
        "XXX this is a placeholder body of text",
        "hack: temporary shim for the old api call",
        "noqa keeps the lint quiet in this body",
        "pylint: disable the unused import in here",
        "type: str the payload is a string value",
        "SPDX-License-Identifier: Apache-2.0 for this file",
        # a section line, which the tag rule upstream of the marker rule refuses
        "@type: str the payload is typed as a string",
    ],
)
def test_probe_query_refuses_a_doc_that_opens_with_a_marker(doc: str) -> None:
    assert probe_query(doc) == ""


def test_probe_query_drops_the_name_a_go_doc_comment_opens_with() -> None:
    doc = "// ParseConfig reads the file at path into a Config."
    assert probe_query(doc, "ParseConfig") == "reads the file at path into a Config."
    # a name later in the sentence is part of the description
    assert probe_query("// Load the file and return a Config.", "Config") == (
        "Load the file and return a Config."
    )


def test_probe_query_keeps_a_glob_that_ends_a_line() -> None:
    # The block-comment closer is the two characters `*/`, not a set of characters:
    # a description that ends in `testdata/*` keeps its glob.
    doc = "/**\n * Load every fixture listed in testdata/*\n */"
    assert probe_query(doc) == "Load every fixture listed in testdata/*"
    # The closer still comes off, with or without a space before it.
    assert probe_query("/* Load every fixture listed in testdata/* */") == (
        "Load every fixture listed in testdata/*"
    )
    assert probe_query("/* Load every fixture listed in testdata */") == (
        "Load every fixture listed in testdata"
    )


def test_probe_query_cuts_a_long_paragraph_to_a_sentence_of_words() -> None:
    assert len(probe_query(" ".join(["word"] * 80)).split()) == 32


def test_without_doc_removes_the_query_from_its_positive() -> None:
    doc = "Compute the RMS norm of each row in place."
    text = (
        "csrc/norm.py · csrc\nnorm::rms(x)\n---\n"
        'def rms(x):\n    """Compute the RMS norm of each row in place."""\n    return x / x.norm()\n'
    )
    stripped = without_doc(text, doc, (2,))
    assert "Compute the RMS norm" not in stripped
    assert stripped.startswith("csrc/norm.py · csrc\nnorm::rms(x)\n---\ndef rms(x):")
    assert "return x / x.norm()" in stripped


def test_without_doc_removes_a_multi_line_cpp_comment() -> None:
    doc = "// Load elements and compute\n// the sum of squares."
    text = "a.cpp · a.cpp\nf()\n---\n// Load elements and compute\n// the sum of squares.\nvoid f() {}\n"
    assert without_doc(text, doc) == "a.cpp · a.cpp\nf()\n---\nvoid f() {}"


def test_without_doc_removes_every_copy_of_a_multi_paragraph_docstring() -> None:
    # The chunk carries the docstring ahead of the declaration and inside it.
    doc = "Get the port from the environment.\n\n    Returns:\n        The port, or None."
    text = (
        "tools/envs.py · tools\nenvs::port()\n---\n"
        "Get the port from the environment.\n\n    Returns:\n        The port, or None.\n"
        'def port():\n    """Get the port from the environment.\n\n    Returns:\n'
        '        The port, or None.\n    """\n    return 1\n'
    )
    # the chunk reports both copies: the four rows it wrote ahead of the body, and the
    # five the source keeps inside it
    stripped = without_doc(text, doc, (1, 2, 3, 4, 6, 7, 8, 9, 10))
    assert stripped is not None
    assert "Get the port" not in stripped
    assert "The port, or None" not in stripped
    assert stripped.endswith("def port():\n    return 1")


def test_without_doc_ignores_comment_lines_without_words() -> None:
    doc = "#\n# Determine the number of compile jobs.\n#"
    text = "setup.py · setup.py\njobs()\n---\n#\n# Determine the number of compile jobs.\n#\n    def jobs(self):\n        # keep\n"
    stripped = without_doc(text, doc)
    assert "Determine" not in stripped
    assert "# keep" in stripped


def _chunked(path: str, source: str, name: str = "total") -> Unit:
    """The unit a probe reads for a function in `source`: its text, its doc, and the
    rows of that text the chunk says the doc stands on."""
    parsed, error = parse_for_ingest(path, source.encode())
    assert parsed is not None and not error
    symbol = next(s for s in parsed.symbols if s.name == name and s.kind == "function")
    chunk = next(c for c in chunk_file(parsed) if symbol.id in c.symbol_ids)
    text = f"{path} · x\n{name}()\n---\n{chunk.content}"
    return Unit(path, text, symbol.doc_comment, name, tuple(chunk.doc_lines))


def _positive(unit: Unit) -> str | None:
    """The unit's positive, taken the way sample_probes takes it."""
    return without_doc(unit.context_text, unit.doc_comment, unit.doc_lines)


_SUM = "Return the sum of both page counts."
_Q3 = "'" * 3


@pytest.mark.parametrize(
    ("path", "source", "kept"),
    [
        (
            "a.cpp",
            f"/// {_SUM}\nint total() {{ return 123 + 456; }}\n",
            "int total() { return 123 + 456; }",
        ),
        (
            "a.cpp",
            f"// {_SUM}\nint total() {{ return 123 + 456; }}\n",
            "int total() { return 123 + 456; }",
        ),
        (
            "a.cpp",
            f"/**\n * {_SUM}\n */\nint total() {{ return 123 + 456; }}\n",
            "int total() { return 123 + 456; }",
        ),
        (
            "a.ts",
            f"/** {_SUM} */\nfunction total() {{ return 123 + 456; }}\n",
            "function total() { return 123 + 456; }",
        ),
        (
            "a.go",
            "// total returns the sum of both page counts.\nfunc total() int { return 123 + 456 }\n",
            "func total() int { return 123 + 456 }",
        ),
        (
            "a.rs",
            f"/// {_SUM}\nfn total() -> u32 {{ 123 + 456 }}\n",
            "fn total() -> u32 { 123 + 456 }",
        ),
    ],
    ids=[
        "cpp-triple-slash",
        "cpp-double-slash",
        "cpp-javadoc-block",
        "ts-jsdoc-above",
        "go",
        "rust",
    ],
)
def test_without_doc_removes_a_doc_that_stands_on_lines_of_its_own(
    path: str, source: str, kept: str
) -> None:
    # A chunk's text goes through the parser and the chunker, which prepend the doc to
    # the body.
    unit = _chunked(path, source)
    assert _positive(unit) == f"{path} · x\ntotal()\n---\n{kept}"


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("a.py", f'def total(): """{_SUM}"""; return 123 + 456\n'),
        ("a.py", f'def total():\n    """{_SUM}"""; return 123 + 456\n'),
        ("a.py", 'def total():\n    """Return the sum of\n    both page counts."""; return 1\n'),
        ("a.py", f"def total():\n    {_Q3}{_SUM}{_Q3} ; x = 1\n    return x\n"),
        ("a.cpp", f"/* {_SUM} */ int total() {{ return 123 + 456; }}\n"),
        ("a.ts", f"/** {_SUM} */ function total() {{ return 123 + 456; }}\n"),
        # the body holds the doc's text as a string literal
        ("a.py", f'def total():\n    """{_SUM}"""\n    return "{_SUM}"\n'),
        ("a.py", f'def total():\n    """{_SUM}"""\n    label = "{_SUM}"\n    return label\n'),
        ("a.py", f'def total():\n    """{_SUM}"""\n    return ("{_SUM}")\n'),
        ("a.cpp", f'/// {_SUM}\nstd::string total() {{ return "{_SUM}"; }}\n'),
        # a doc string that shares its row with a short statement, carrying enough
        # non-ASCII that a byte column and a character index disagree
        (
            "a.py",
            "def total(a, b):\n"
            '    """Résumé über die Größe beider Zahlungen für Prüfungen.""";x=1\n'
            "    return a + b\n",
        ),
    ],
    ids=[
        "py-one-line",
        "py-docstring-line",
        "py-two-line-docstring",
        "py-single-quotes",
        "cpp-block-one-line",
        "ts-jsdoc-one-line",
        "py-identical-literal-returned",
        "py-identical-literal-assigned",
        "py-identical-literal-parenthesised",
        "cpp-identical-literal",
        "py-non-ascii-docstring-shared-row",
    ],
)
def test_without_doc_refuses_a_doc_it_cannot_remove_by_itself(path: str, source: str) -> None:
    # The doc shares a source line with code, or its text occurs again in the body: the
    # unit is not a probe, nothing is rewritten.
    unit = _chunked(path, source)
    assert _positive(unit) is None


def test_a_non_ascii_docstring_that_shares_its_row_with_code_reports_no_span() -> None:
    # The parser reports columns in bytes. A guard that sliced a DECODED row by those
    # columns measured this doc's end short of where it ends -- the row is longer in
    # bytes than in characters -- read `;x=1` as part of the doc, and let the unit
    # through with `x=1` deleted. The doc shares its row with code, so the symbol
    # reports no span, the chunker writes the text as it stands, and the unit is refused.
    source = (
        "def total(a, b):\n"
        '    """Résumé über die Größe beider Zahlungen für Prüfungen.""";x=1\n'
        "    return a + b\n"
    )
    parsed, error = parse_for_ingest("a.py", source.encode())
    assert parsed is not None and not error
    symbol = next(s for s in parsed.symbols if s.name == "total")
    assert symbol.doc_span == (0, 0)
    unit = _chunked("a.py", source)
    assert unit.doc_lines, "the copy the chunker writes ahead of the body is still reported"
    assert _positive(unit) is None


@pytest.mark.parametrize("empty", ['""', '""""""', "''", "'  '"])
def test_an_empty_docstring_leaves_the_comment_above_the_def_as_its_doc(empty: str) -> None:
    # An empty docstring says nothing, so the comment above the def stays the doc, as it
    # is when there is no docstring at all.
    source = (
        f"# Sum the page counts of both volumes.\ndef total(a, b):\n    {empty}\n    return a + b\n"
    )
    symbol = next(s for s in parse_python("a.py", source.encode()).symbols if s.name == "total")
    assert symbol.doc_comment == "# Sum the page counts of both volumes."
    assert symbol.doc_span == (1, 1)


@pytest.mark.parametrize(
    "before", ['label = "x"', "total = 1  #", "x = a *", "path = base /", "n = 1 -"]
)
def test_without_doc_refuses_a_doc_that_does_not_open_the_body(before: str) -> None:
    # A doc block ahead of the declaration opens the chunk's text or is fenced. Behind a
    # line that says something it cannot be told from the body, so the unit is not a
    # probe; no line of either side is rewritten.
    text = f"a.py · x\ntotal()\n---\n{before}\n{_SUM}\ndef total():\n    return 1\n"
    assert without_doc(text, _SUM) is None


def test_without_doc_keeps_a_multi_line_docstring_apart_from_the_code_around_it() -> None:
    source = (
        "def total(a, b):\n"
        '    """Return the sum of both page counts.\n\n'
        "    Args:\n        a: pages of the first.\n        b: pages of the second.\n"
        '    """\n'
        "    return a + b\n"
    )
    unit = _chunked("a.py", source)
    assert _positive(unit) == "a.py · x\ntotal()\n---\ndef total(a, b):\n    return a + b"


@pytest.mark.parametrize(("size", "cap"), [(6000, 6000), (200, 160)])
def test_oversized_function_reports_doc_offsets_per_piece(size: int, cap: int) -> None:
    doc = "Returns a stable result today."
    source = f'def total(value="{"x" * size}"):\n    """{doc}"""\n    return 17\n'
    parsed, error = parse_for_ingest("src/a.py", source.encode())
    assert parsed is not None and not error
    symbol = next(s for s in parsed.symbols if s.name == "total")
    first, *continuations = [c for c in chunk_file(parsed, cap) if symbol.id in c.symbol_ids]
    assert continuations[0].start_line == first.start_line
    assert first.doc_lines == [1]

    for chunk in continuations:
        marker, *body = chunk.content.splitlines()
        assert marker.startswith("# … continued from ")
        assert chunk.doc_lines == [
            row for row, line in enumerate(body, 2) if line.strip() == f'"""{doc}"""'
        ]


def test_sample_probes_refuses_a_continuation_when_the_first_piece_is_unavailable() -> None:
    doc = "Returns a stable result today."
    continuation = Unit(
        "src/a.py",
        "src/a.py · src\ntotal()\n---\n# … continued from def total():\n    return 17\n",
        doc,
        "total",
        (1, 2, 3),  # rows already indexed with the first piece's doc offset
    )
    assert sample_probes("ns", [continuation], [], size=1).positives == []


def test_without_doc_refuses_a_doc_line_a_returned_template_literal_holds() -> None:
    # The body reads the doc's line, inside a template literal. It is body, not doc:
    # nothing is taken from it, and the unit is not a probe.
    source = (
        f"/**\n * {_SUM}\n */\nexport function total(): string {{\n  return `\n{_SUM}\n`;\n}}\n"
    )
    unit = _chunked("a.ts", source)
    assert _positive(unit) is None


def test_without_doc_refuses_a_complete_doc_block_a_returned_template_literal_holds() -> None:
    # A body returns the doc's complete block, delimiters and all, inside a template
    # literal. The delimiters make the second block look like a doc, so matching one
    # empties the literal and the positive is no longer the source. The chunk carries
    # the unit's doc ahead of the declaration; a block anywhere but that position is
    # body, and which of the two the text holds cannot be told, so the unit is refused.
    block = f"/**\n * {_SUM}\n */"
    source = f"{block}\nexport function total(): string {{\n  return `\n{block}\n`;\n}}\n"
    unit = _chunked("a.ts", source)
    assert _positive(unit) is None


def test_without_doc_refuses_a_doc_block_a_brace_ended_template_literal_holds() -> None:
    # The literal's first line ends with a brace -- the shape a declaration opens its
    # body with -- and the doc's complete block follows it inside the literal. The block
    # is body all the same: nothing is cut from it, and a positive that still reads the
    # query is not a positive, so the unit is refused. Built through the parser and the
    # chunker: the doc's position comes from the parser, never from the shape of the text.
    block = f"/**\n * {_SUM}\n */"
    source = f"{block}\nexport function total(): string {{\n  return `{{\n{block}\n`;\n}}\n"
    unit = _chunked("a.ts", source)
    assert _positive(unit) is None


def test_without_doc_keeps_a_brace_ended_template_literal_whole() -> None:
    # The control for the refusal above: the same literal holding no line of the doc is
    # a probe, and every line of it comes through as written.
    source = (
        f"/**\n * {_SUM}\n */\n"
        "export function total(): string {\n"
        "  return `{\n  count: 1,\n}`;\n"
        "}\n"
    )
    unit = _chunked("a.ts", source)
    assert _positive(unit) == (
        "a.ts · x\ntotal()\n---\nexport function total(): string {\n"
        "  return `{\n  count: 1,\n}`;\n}"
    )


def test_without_doc_refuses_a_doc_block_repeated_inside_the_body() -> None:
    # The block stands again as a comment in a nested scope, behind a line that opens
    # one. Only the stored copy ahead of the declaration is the doc.
    block = f"/**\n * {_SUM}\n */"
    source = (
        f"{block}\nexport function total(n: number): number {{\n"
        f"  if (n) {{\n{block}\n    n += 1;\n  }}\n  return n;\n}}\n"
    )
    unit = _chunked("a.ts", source)
    assert _positive(unit) is None


@pytest.mark.parametrize(
    "opening",
    [f"# {_SUM}", f'"""{_SUM}"""', f"/* {_SUM} */"],
    ids=["hash", "docstring-quotes", "block"],
)
def test_without_doc_removes_only_the_stored_doc_verbatim(opening: str) -> None:
    # The first row says the doc's words but is not the stored doc, and the chunk reports
    # no rows: nothing says this row is the doc, so it is not cut and the unit is refused.
    text = f"a.cpp · x\ntotal()\n---\n{opening}\nint total() {{ return 1; }}\n"
    assert without_doc(text, f"// {_SUM}") is None


def test_without_doc_refuses_a_later_doc_line_the_body_still_holds() -> None:
    # Only the doc's first line is gone from the body; a later line the body repeats
    # would leave part of the query in its own positive, so the unit is not a probe.
    later = "The label is what a missing row reads as."
    source = (
        "/**\n"
        f" * {_SUM}\n"
        f" * {later}\n"
        " */\n"
        "export function total(): string {\n"
        f'  return "{later}";\n'
        "}\n"
    )
    unit = _chunked("a.ts", source)
    assert _positive(unit) is None


def test_without_doc_removes_every_line_of_a_multi_line_doc() -> None:
    # The control for the two refusals above: a doc block ahead of the declaration goes
    # whole, every line of it, when the body does not read it.
    later = "The label is what a missing row reads as."
    source = (
        f'/**\n * {_SUM}\n * {later}\n */\nexport function total(): string {{\n  return "x";\n}}\n'
    )
    unit = _chunked("a.ts", source)
    assert _positive(unit) == (
        'a.ts · x\ntotal()\n---\nexport function total(): string {\n  return "x";\n}'
    )


def _lane_chunks(path: str, source: str, cap: int = 6000):
    """The chunks the ingest writes for a lane file, and its symbols."""
    parsed, error = parse_for_ingest(path, source.encode())
    assert parsed is not None and not error
    chunks, _, _ = _chunks_for(parsed, path, source.encode(), cap)
    return parsed, chunks


def _lane_unit(path: str, source: str, name: str = "total") -> tuple[Unit, list[int]]:
    """The unit a probe reads for a lane function: the text its first chunk is embedded
    from, the doc the symbol carries, and the rows that chunk reports for it."""
    parsed, chunks = _lane_chunks(path, source)
    symbol = next(s for s in parsed.symbols if s.name == name and s.kind == "function")
    chunk = next(c for c in chunks if c.symbol_ids and c.symbol_ids[0] == symbol.id)
    text = f"{path} · x\n{name}()\n---\n{chunk.content}"
    return Unit(path, text, symbol.doc_comment, name, tuple(chunk.doc_lines)), chunk.doc_lines


_RUBY_DOC = f"  # {_SUM}\n  # The counts come from the page header.\n"


def test_a_lane_chunk_reports_the_comment_run_it_attached_as_the_doc_rows() -> None:
    # A Ruby method's comment run stands indented in the source, so the stored doc cannot
    # match the chunk's text. The chunk that attached the run says which rows it is.
    source = f"class Pages\n{_RUBY_DOC}  def total\n    123 + 456\n  end\nend\n"
    unit, rows = _lane_unit("a.rb", source)
    assert rows == [1, 2]
    assert _positive(unit) == "a.rb · x\ntotal()\n---\n  def total\n    123 + 456\n  end"


def test_a_lane_chunk_without_a_comment_run_reports_no_doc_rows() -> None:
    source = "class Pages\n  def total\n    123 + 456\n  end\nend\n"
    _, rows = _lane_unit("a.rb", source)
    assert rows == []


def test_a_lane_unit_is_refused_when_its_body_repeats_the_doc() -> None:
    # The rows say which lines are the doc; a string in the body that reads it again is
    # still not told apart from it, so the unit is not a probe.
    source = f'class Pages\n{_RUBY_DOC}  def total\n    "{_SUM}"\n  end\nend\n'
    unit, rows = _lane_unit("a.rb", source)
    assert rows == [1, 2]
    assert _positive(unit) is None


def test_an_oversized_lane_unit_reports_the_doc_rows_on_its_first_piece_only() -> None:
    body = "".join(f"    value_{n} = {n} + {n}\n" for n in range(40))
    source = f"class Pages\n{_RUBY_DOC}  def total\n{body}  end\nend\n"
    parsed, chunks = _lane_chunks("a.rb", source, cap=300)
    symbol = next(s for s in parsed.symbols if s.name == "total" and s.kind == "function")
    pieces = [c for c in chunks if c.symbol_ids and c.symbol_ids[0] == symbol.id]
    assert len(pieces) > 2
    assert pieces[0].doc_lines == [1, 2]
    assert all(piece.doc_lines == [] for piece in pieces[1:])
    assert pieces[0].content.startswith(_RUBY_DOC)


def _unit(path: str, n: int) -> Unit:
    return Unit(
        path=path,
        context_text=f'{path} · x\nf{n}()\n---\ndef f{n}():\n    """Describe unit number {n} of {path} well."""\n',
        doc_comment=f"Describe unit number {n} of {path} well.",
        # the store reports the docstring's row, as the chunker does
        doc_lines=(2,),
    )


def test_sample_probes_spreads_across_strata() -> None:
    units = [_unit(f"src/big/m{i}.py", i) for i in range(50)]
    units += [_unit("src/small/one.py", 99), _unit("csrc/kern/k.cpp", 98)]
    probes = sample_probes("ns", units, units, size=6)
    paths = {p for q, p in probes.positives}
    assert len(probes.positives) == 6
    assert probes.strata == 3
    assert any("src/small/one.py" in p for p in paths)
    assert any("csrc/kern/k.cpp" in p for p in paths)
    assert all(q not in p for q, p in probes.positives)


def _one_line_unit(path: str, n: int) -> Unit:
    # the doc shares its line with the code: not a probe
    return Unit(
        path=path,
        context_text=f'{path} · x\nf{n}()\n---\ndef f{n}(): """Describe unit number {n} of {path} well."""; return 1\n',
        doc_comment=f"Describe unit number {n} of {path} well.",
    )


def test_sample_probes_skips_a_unit_whose_doc_cannot_come_out_and_still_fills_the_strata() -> None:
    units = [_unit(f"src/big/m{i}.py", i) for i in range(10)]
    units += [_one_line_unit(f"src/big/n{i}.py", 100 + i) for i in range(10)]
    units += [_unit("src/small/one.py", 99), _one_line_unit("src/small/two.py", 98)]
    # a stratum of nothing but such units adds no probe and does not stall the draw
    units += [_one_line_unit(f"csrc/kern/k{i}.cpp", 200 + i) for i in range(3)]
    probes = sample_probes("ns", units, units, size=8)
    assert len(probes.positives) == 8
    assert probes.strata == 2
    assert any("src/small/one.py" in p for _, p in probes.positives)
    assert all("return 1" not in p and "Describe unit" not in p for _, p in probes.positives)


def test_sample_probes_draws_each_distractor_from_another_stratum() -> None:
    units = [_unit("src/a/x.py", 1), _unit("src/a/y.py", 2)]
    pool = [*units, _unit("lib/b/z.py", 3)]
    probes = sample_probes("ns", units, pool, size=2)
    assert len(probes.distractors) == 2
    assert all(d.startswith("lib/b/z.py") for _, d in probes.distractors)


def test_sample_probes_draws_from_another_file_when_the_namespace_has_one_stratum() -> None:
    units = [_unit("src/a/x.py", 1), _unit("src/a/y.py", 2)]
    probes = sample_probes("ns", units, units, size=2)
    assert len(probes.distractors) == 2
    for (_, positive), (_, distractor) in zip(probes.positives, probes.distractors, strict=True):
        assert positive.split(" ")[0] != distractor.split(" ")[0]


def test_sample_probes_parses_each_unit_path_once_not_once_per_probe(monkeypatch) -> None:
    """Grouping the pool again for every probe would parse size x pool paths:
    seconds of blocked event loop at the 1,000-probe bound."""
    from server.code.domain import calibration_probes

    calls = 0
    real = calibration_probes.stratum

    def counting(path: str) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        return real(path)

    monkeypatch.setattr(calibration_probes, "stratum", counting)
    units = [_unit(f"src/d{i % 40}/m{i}.py", i) for i in range(40)]
    pool = [_unit(f"src/p{i % 25}/n{i}.py", 1000 + i) for i in range(200)]
    probes = sample_probes("ns", units, pool, size=40)
    assert len(probes.distractors) == len(probes.positives) > 0
    assert calls <= 3 * (len(units) + len(pool) + 40)


def test_sample_probes_is_stable_per_namespace() -> None:
    units = [_unit(f"src/d{i % 7}/m{i}.py", i) for i in range(200)]
    assert sample_probes("ns", units, units, size=20) == sample_probes("ns", units, units, size=20)


def test_stratum_is_language_and_component() -> None:
    assert stratum("csrc/moe/kernels/topk.cpp") == (".cpp", "csrc/moe")
    assert stratum("setup.py") == (".py", "")


def _vec(cosine: float) -> list[float]:
    # a unit vector at `cosine` to the query vector [1, 0, 0]
    return [cosine, math.sqrt(1.0 - cosine * cosine), 0.0]


class _Embedder:
    """Queries embed to [1, 0, 0]; a namespace unit (`src/`) sits at `answer` to them,
    anything else at `other`."""

    model_name = "probe-test-embedder"
    answer, other = 0.7, 0.2

    async def embed(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [_vec(self.answer if t.startswith("src/") else self.other) for t in texts]


def _documented(n: int) -> list[dict[str, str]]:
    return [
        {
            "path": f"src/d{i % 4}/m{i}.py",
            "context_text": (
                f"src/d{i % 4}/m{i}.py · src/d{i % 4}\nm{i}::weight()\n---\n"
                f'def weight():\n    """Return the total weight of bucket {i} now."""\n'
            ),
            "doc": f"Return the total weight of bucket {i} now.",
            "name": "weight",
            # the docstring stands on the second row of the text the store returns
            "doc_lines": (2,),
        }
        for i in range(n)
    ]


def _pool(n: int) -> list[dict[str, str]]:
    return [
        {"path": f"lib/p{i}.cpp", "context_text": f"lib/p{i}.cpp · lib\ng{i}()"} for i in range(n)
    ]


def _calibrate_with(monkeypatch, documented, pool, *, size=24):
    from server.code.app import admin
    from server.settings import settings

    reads: list[tuple[str, str, str, str, int]] = []

    class Repo:
        async def calibration_units(self, org, ns, model, *, limit: int):
            reads.append(("units", org, ns, model, limit))
            return documented

        async def calibration_pool(self, org, ns, model, *, limit: int):
            reads.append(("pool", org, ns, model, limit))
            return pool

        written: dict[str, str] = {}

        async def get_state(self, org, ns, key):
            # The chunk stage converges while the probes are drawn: the stamp to record is
            # the one the chunks were at before the units were read.
            assert key == "extractor_stamp_chunk"
            return "chunks-later" if reads else "chunks-at"

        async def set_state(self, org, ns, key, value, detail=""):
            self.written[key] = value

    insert = AsyncMock()
    monkeypatch.setattr("server.core.ch.get_client", lambda: SimpleNamespace(insert=insert))
    monkeypatch.setattr("server.embedding.embedder.get_embedder", _Embedder)
    monkeypatch.setattr(admin, "CodeRepo", Repo)
    monkeypatch.setattr(admin, "require_code_intel", lambda: None)
    monkeypatch.setattr(admin, "resolve_code_identity", lambda *args: ("org", "team"))
    monkeypatch.setattr(settings, "code_calibrate_probes", size)
    return admin, reads, insert


async def test_code_calibrate_samples_the_namespace(monkeypatch, tmp_path) -> None:
    from server.code.api.models_ingest import CodeCalibrateInput

    admin, reads, insert = _calibrate_with(monkeypatch, _documented(40), _pool(40))
    # the fixed corpus is not read when the namespace has enough probes
    monkeypatch.setattr(admin, "_PROBES_PATH", tmp_path / "absent.jsonl")
    result = await admin.handle_code_calibrate(CodeCalibrateInput())
    assert reads == [
        ("units", "org", "team", "probe-test-embedder", 120),
        ("pool", "org", "team", "probe-test-embedder", 120),
    ]
    assert (result.probe_source, result.positives, result.distractors) == ("namespace", 24, 24)
    assert result.strata == 4
    # distractors at 0.2: noise floor 0.22, abstain 0.27; positives at 0.7
    assert result.noise_floor == pytest.approx(0.22)
    assert result.abstain_threshold == pytest.approx(0.27)
    assert result.rerank_skip_above == pytest.approx(0.7)
    row = insert.call_args.args[1][0]
    assert (row["org"], row["namespace"], row["distractor_pairs_n"]) == ("org", "team", 24)
    assert admin.CodeRepo.written == {"calibration_source": "namespace"}


async def test_code_calibrate_caps_abstain_at_the_probes_p10(
    monkeypatch,
) -> None:
    """Units of one repository share its vocabulary, so an unrelated unit can score
    close to the right one. The abstain threshold then stays at the answers' 10th
    percentile instead of rising above most of them."""
    from server.code.api.models_ingest import CodeCalibrateInput

    admin, _, _ = _calibrate_with(monkeypatch, _documented(40), _pool(40))
    monkeypatch.setattr(_Embedder, "answer", 0.55)
    monkeypatch.setattr(_Embedder, "other", 0.52)
    result = await admin.handle_code_calibrate(CodeCalibrateInput())
    # distractor p90 0.52 alone would put abstain at 0.59, above every answer
    assert result.abstain_threshold == pytest.approx(0.55)
    assert result.noise_floor == pytest.approx(0.50)
    assert result.noise_floor <= result.abstain_threshold <= result.rerank_skip_above


def _refuses_over_300_tokens(text: str) -> None:
    from server.embedding._provider import check_size

    check_size(text, 300, "probe-test-embedder")  # a provider that states its limit


def _refuses_over_1500_chars(text: str) -> None:
    # an OpenAI-compatible server that states none and answers 413
    if len(text) > 1500:
        raise RuntimeError("Client error '413 Payload Too Large' for url 'http://embed/v1'")


@pytest.mark.parametrize("refuse", [_refuses_over_300_tokens, _refuses_over_1500_chars])
async def test_code_calibrate_shrinks_each_probe_text_the_provider_refuses_as_too_long(
    monkeypatch, refuse
) -> None:
    """A refused chunk would fail the phase on every rerun of the same draw; the probe
    halves it as ingest did before storing its vector."""
    from server.code.api.models_ingest import CodeCalibrateInput

    class _Limited(_Embedder):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            for text in texts:
                refuse(text)
            return await super().embed_many(texts)

    body = "    total += 1\n" * 400  # a 6,000-character chunk, the default chunk size
    documented = [dict(r, context_text=r["context_text"] + body) for r in _documented(40)]
    pool = [dict(r, context_text=r["context_text"] + body) for r in _pool(40)]
    admin, _, _ = _calibrate_with(monkeypatch, documented, pool)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", _Limited)
    result = await admin.handle_code_calibrate(CodeCalibrateInput())
    assert (result.probe_source, result.positives, result.distractors) == ("namespace", 24, 24)
    assert result.abstain_threshold == pytest.approx(0.27)


async def test_code_calibrate_clips_each_probe_text_as_ingest_did(monkeypatch) -> None:
    """Ingest embeds a chunk over `EMBED_MAX_CHARS` by its head; the probe measures that
    head, not a halving of the whole stored text."""
    from server.code.api.models_ingest import CodeCalibrateInput
    from server.code.app.index.embed_text import EMBED_MAX_CHARS

    sent: list[int] = []

    class _Recording(_Embedder):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            sent.extend(len(t) for t in texts)
            return await super().embed_many(texts)

    body = "    total += 1\n" * 2000  # 30,000 characters, a raised `code_chunk_max_chars`
    documented = [dict(r, context_text=r["context_text"] + body) for r in _documented(40)]
    pool = [dict(r, context_text=r["context_text"] + body) for r in _pool(40)]
    admin, _, _ = _calibrate_with(monkeypatch, documented, pool)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", _Recording)
    result = await admin.handle_code_calibrate(CodeCalibrateInput())
    assert result.probe_source == "namespace"
    assert sent and max(sent) == EMBED_MAX_CHARS


async def test_code_calibrate_names_an_unbuilt_embedder_by_its_kind(monkeypatch) -> None:
    from server.code.app import admin
    from server.core.errors import ValidationError
    from server.embedding import embedder

    def _unbuilt() -> None:
        raise RuntimeError("connect to the embedding host refused")

    monkeypatch.setattr(embedder, "get_embedder", _unbuilt)
    with pytest.raises(ValidationError) as raised:
        await admin._namespace_probes("org", "team")
    assert raised.value.message == "embedder unavailable: RuntimeError"


def _fixture_corpus(tmp_path):
    corpus = tmp_path / "probes.jsonl"
    corpus.write_text(
        "\n".join(
            json.dumps({"query": f"q{i}", "positive": f"src/c{i}", "distractor": f"x{i}"})
            for i in range(6)
        )
    )
    return corpus


async def test_code_calibrate_falls_back_to_the_fixture_for_a_small_namespace(
    monkeypatch, tmp_path
) -> None:
    from server.code.api.models_ingest import CodeCalibrateInput

    admin, reads, _ = _calibrate_with(monkeypatch, _documented(5), _pool(40))
    monkeypatch.setattr(admin, "_PROBES_PATH", _fixture_corpus(tmp_path))
    result = await admin.handle_code_calibrate(CodeCalibrateInput())
    assert (result.probe_source, result.positives, result.distractors) == ("fixture", 6, 6)
    assert result.strata == 0
    # the chunk stamp it was taken at: the worker tries again once the chunks move on
    assert admin.CodeRepo.written == {"calibration_source": "chunks-at"}
    # under 20 documented units the fallback is certain: the pool is not read
    assert [read[0] for read in reads] == ["units"]


@pytest.mark.parametrize(
    "documented",
    [
        # one file: no distractor can come from another file
        [dict(r, path="src/d0/m.py") for r in _documented(40)],
        # doc comments that do not describe their unit
        [dict(r, doc=f"TODO: weigh bucket {i} again") for i, r in enumerate(_documented(40))],
    ],
    ids=["one-file", "no-usable-doc-comment"],
)
async def test_code_calibrate_falls_back_to_the_fixture_after_sampling(
    monkeypatch, tmp_path, documented
) -> None:
    """Enough documented units to read the pool, too few usable probes to keep."""
    from server.code.api.models_ingest import CodeCalibrateInput

    admin, reads, _ = _calibrate_with(monkeypatch, documented, documented)
    monkeypatch.setattr(admin, "_PROBES_PATH", _fixture_corpus(tmp_path))
    result = await admin.handle_code_calibrate(CodeCalibrateInput())
    assert (result.probe_source, result.positives, result.distractors) == ("fixture", 6, 6)
    assert [read[0] for read in reads] == ["units", "pool"]
    assert admin.CodeRepo.written == {"calibration_source": "chunks-at"}


async def test_a_fixture_calibration_before_the_first_chunk_stamp_records_unstamped(
    monkeypatch, tmp_path
) -> None:
    """A namespace calibrated while its first index runs has no chunk stamp yet: the row
    records `unstamped`, which the worker reads as fixed-corpus, not as no record."""
    from server.code.api.models_ingest import CodeCalibrateInput

    admin, _, _ = _calibrate_with(monkeypatch, _documented(3), _pool(3))
    monkeypatch.setattr(admin, "_PROBES_PATH", _fixture_corpus(tmp_path))

    async def no_stamp(self, org, ns, key):
        return ""

    monkeypatch.setattr(admin.CodeRepo, "get_state", no_stamp)
    result = await admin.handle_code_calibrate(CodeCalibrateInput())
    assert result.probe_source == "fixture"
    assert admin.CodeRepo.written == {"calibration_source": "unstamped"}


async def test_code_calibrate_falls_back_to_the_fixture_when_its_probes_do_not_separate(
    monkeypatch, tmp_path
) -> None:
    """Distractors as close as the answers: no abstain from them keeps most answers, so the
    namespace takes the fixed corpus's gates rather than abstaining on most of its hits."""
    from server.code.api.models_ingest import CodeCalibrateInput

    class _Alike(_Embedder):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            return [
                _vec(self.answer if t.startswith(("src/", "lib/")) else self.other) for t in texts
            ]

    admin, _, insert = _calibrate_with(monkeypatch, _documented(40), _pool(40))
    monkeypatch.setattr("server.embedding.embedder.get_embedder", _Alike)
    monkeypatch.setattr(admin, "_PROBES_PATH", _fixture_corpus(tmp_path))
    result = await admin.handle_code_calibrate(CodeCalibrateInput())
    assert (result.probe_source, result.positives, result.distractors) == ("fixture", 6, 6)
    assert result.abstain_threshold == pytest.approx(0.27)
    assert insert.call_count == 1
    assert admin.CodeRepo.written == {"calibration_source": "chunks-at"}


async def test_calibration_units_pair_each_documented_chunk_with_its_doc_comment() -> None:
    from server.code.store.index import CodeRepo
    from tests.unit.ch_fake import RecordingCH

    text = "a/x.py · a\nf()\n---\ndef f():\n    pass\n"
    ch = RecordingCH()
    ch.on("FROM loom.code_symbols", [{"symbol_id": "s1", "name": "f", "doc": "Sum each row."}])
    ch.on(
        "symbol_ids[1] IN",
        [
            {
                "path": "a/x.py",
                "context_text": text,
                "doc_lines": [],
                "symbol_id": "s1",
                "draw": 3,
            }
        ],
    )
    ch.on("SELECT path, context_text", [{"path": "b/y.py", "context_text": "b"}])
    units = await CodeRepo(ch).calibration_units("org", "ns", "m", limit=10)
    pool = await CodeRepo(ch).calibration_pool("org", "ns", "m", limit=7)
    assert units == [
        {
            "path": "a/x.py",
            "context_text": text,
            "doc": "Sum each row.",
            "name": "f",
            "doc_lines": (),
        }
    ]
    assert pool == [{"path": "b/y.py", "context_text": "b"}]
    docs, chunks, others = ch.calls
    assert docs.params == {
        "org": "org",
        "ns": "ns",
        "limit": 10,
        "test_path_pattern": TEST_PATH_PATTERN,
    }
    assert (chunks.params["ids"], chunks.params["model"]) == (["s1"], "m")
    assert "startsWith(content, prefix)" in chunks.sql
    assert chunks.sql.index("startsWith(content, prefix)") < chunks.sql.index("LIMIT 1 BY")
    assert "ORDER BY symbol_id, start_line, chunk_id" in chunks.sql
    assert (others.params["model"], others.params["limit"]) == ("m", 7)


def test_code_calibrate_probes_is_bounded() -> None:
    from pydantic import ValidationError

    from server.settings.catalog import CodeSettings

    for bad in (-1, 0, 19, 1001):
        with pytest.raises(ValidationError):
            CodeSettings(code_calibrate_probes=bad)
    assert CodeSettings(code_calibrate_probes=20).code_calibrate_probes == 20
    assert CodeSettings(code_calibrate_probes=1000).code_calibrate_probes == 1000


def test_the_probe_fields_are_optional_in_the_reply() -> None:
    # A replica on the build before this one answers without them.
    from server.code.api.models_ingest import CodeCalibrateOutput

    required = CodeCalibrateOutput.model_json_schema()["required"]
    assert "probe_source" not in required and "strata" not in required


_CONTINUATION = "… continued from "


def _lane_pieces(chunks: list) -> list[str]:
    pieces = [c.content for c in chunks if _CONTINUATION in c.content.splitlines()[0]]
    assert pieces, "the source was meant to be cut into pieces"
    return pieces


def _as_unit_text(piece: str) -> str:
    return f"src/a · src\ntotal()\n---\n{piece}"


def test_a_lua_continuation_piece_is_not_a_probe() -> None:
    source = "function total(x)\n" + "  x = x + 1\n" * 40 + "end\n"
    pf = lang_lua.parse_lua("lib/a.lua", source.encode())
    pieces = _lane_pieces(span_chunks(pf, 200, **lang_lua.CHUNK_OPTIONS))
    assert pieces[0].startswith("-- " + _CONTINUATION)
    for piece in pieces:
        assert without_doc(_as_unit_text(piece), _SUM) is None


def test_a_go_template_continuation_piece_is_not_a_probe() -> None:
    source = '{{- define "chart.total" -}}\n' + "{{ .Values.a }}\n" * 40 + "{{- end -}}\n"
    pf = lang_gotemplate.parse_gotemplate("charts/c/templates/_h.tpl", source.encode())
    pieces = _lane_pieces(span_chunks(pf, 200, **lang_gotemplate.CHUNK_OPTIONS))
    assert pieces[0].startswith("{{/* " + _CONTINUATION)
    for piece in pieces:
        assert without_doc(_as_unit_text(piece), _SUM) is None


def _emitted_leaders() -> dict[str, str]:
    """The leader each chunker writes its continuation pieces with, by language."""
    leaders = dict(_COMMENT_LEADER)
    for lang in sorted(LANE_UNIT_LANGS):
        options = lane_module(lang).CHUNK_OPTIONS.get("comment_leaders", ("//", "/*", "*"))
        leaders[lang] = options[0]
    return leaders


@pytest.mark.parametrize("lang", sorted(_emitted_leaders()))
def test_the_probe_filter_recognises_every_leader_a_chunker_writes(lang: str) -> None:
    # A lane added later writes its own leader; the filter has to read it without a
    # second list being edited.
    leader = _emitted_leaders()[lang]
    content = "".join(f"  step_{i}();\n" for i in range(60))
    _, piece, *_ = _split_oversized(content, "total()", 1, 200, leader=leader)
    assert piece[0].startswith(leader + " " + _CONTINUATION)
    assert without_doc(_as_unit_text(piece[0]), _SUM) is None


class _CountingSource(bytes):
    """A source that counts how often it is split into rows."""

    splits = 0

    def split(self, *args, **kwargs):
        type(self).splits += 1
        return super().split(*args, **kwargs)


def test_python_doc_rows_are_split_once_per_file() -> None:
    src = "".join(f'def f{i}():\n    """doc {i}"""\n    return {i}\n\n' for i in range(12))
    _CountingSource.splits = 0
    pf = parse_python("pkg/mod.py", _CountingSource(src.encode()))
    assert sum(1 for s in pf.symbols if s.doc_span != (0, 0)) == 12
    assert _CountingSource.splits == 1


def test_domain_lane_registry_needs_no_app_package() -> None:
    from server.code.domain.extract import lane_units

    assert lane_units.lane_module("ruby").__name__.endswith("lang_ruby")
    assert lane_units.lane_leaders() >= {"//"}
