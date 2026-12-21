"""Structure-aware chunking: split on headings, window inside sections in the embedder's
tokens, breadcrumb into the embed text; unstructured text one run of windows."""

from __future__ import annotations

import json
import time

import pytest

from server.knowledge.domain.chunking import WindowSpec, chunk_document, outline, window_plan
from server.knowledge.domain.section_split import detect_sections
from tests.unit.embedder_tokens import TokenEmbedder, window_spec

DOC = """Preamble paragraph before any heading.

# Chapter 1: Governance {#gov}

Intro to chapter one.

## 1.1 Institutions

Institutions text line one.
Institutions text line two.

### 1.1.1 Electoral Systems

The plurality voting system awards the seat to the candidate with the most votes.

```python
# not a heading: a comment inside a fence
x = 1
```

## 1.2 Parties

Parties text.

Setext Heading
==============

Setext body.

<h2>HTML heading</h2>
Html body.
"""


def test_detect_sections_builds_breadcrumbs_and_ignores_fenced_hashes() -> None:
    secs = detect_sections(DOC)
    paths = [s.path for s in secs]
    assert paths[0] == ()  # preamble
    assert ("Chapter 1: Governance",) in paths  # anchor `{#gov}` stripped
    assert ("Chapter 1: Governance", "1.1 Institutions", "1.1.1 Electoral Systems") in paths
    assert ("Chapter 1: Governance", "1.2 Parties") in paths
    assert ("Setext Heading",) in paths
    assert ("Setext Heading", "HTML heading") in paths
    # the `# not a heading` inside the fence did not open a section
    assert not any("not a heading" in " ".join(p) for p in paths)
    electoral = next(s for s in secs if s.path[-1:] == ("1.1.1 Electoral Systems",))
    assert "plurality voting" in "\n".join(electoral.lines)
    assert "# not a heading" in "\n".join(electoral.lines)  # fence content stays in the body


def test_chunk_document_sections_never_straddle_a_heading() -> None:
    chunks = chunk_document(DOC, spec=window_spec(32))
    assert [c.idx for c in chunks] == list(range(len(chunks)))  # dense, in order
    for c in chunks:
        # a chunk's text never contains a heading line of another section
        assert not any(
            line.startswith("#") and "not a heading" not in line for line in c.text.split("\n")
        )
    by_path = {c.section_path for c in chunks}
    assert ("Chapter 1: Governance", "1.1 Institutions", "1.1.1 Electoral Systems") in by_path
    electoral = [c for c in chunks if c.section_path[-1:] == ("1.1.1 Electoral Systems",)]
    assert len(electoral) >= 2  # long section windowed inside itself
    assert (
        electoral[0].breadcrumb
        == "Chapter 1: Governance > 1.1 Institutions > 1.1.1 Electoral Systems"
    )
    assert electoral[0].meta["section_depth"] == 3
    assert json.dumps(electoral[0].meta, sort_keys=True)  # serialisable for chunk_metadata
    pre = [c for c in chunks if not c.section_path]
    assert pre and "Preamble" in pre[0].text
    assert pre[0].meta == {
        "char_start": 0,
        "line_start": 1,
        "content_class": "prose",
        "tokens": pre[0].tokens,
    }


def test_unstructured_text_chunks_as_one_window_plan_over_the_text() -> None:
    text = "lorem ipsum " * 400
    e = TokenEmbedder()
    chunks = chunk_document(text, spec=window_spec(64, counter=e))
    plan = window_plan(text, "prose", e, budget_tokens=64, stride_share=0.82)
    assert [(w.start, text[w.start : w.end], w.tokens) for w in plan] == [
        (c.char_start, c.text, c.tokens) for c in chunks
    ]
    assert [c.idx for c in chunks] == list(range(len(chunks)))
    assert all(
        set(c.meta) == {"char_start", "line_start", "content_class", "tokens"} for c in chunks
    )
    # small text is one chunk; empty content is one empty chunk
    assert [c.text for c in chunk_document("short", spec=window_spec(64))] == ["short"]
    assert [c.text for c in chunk_document("", spec=window_spec(64))] == [""]


def test_an_empty_document_s_one_chunk_carries_its_context() -> None:
    (chunk,) = chunk_document("", spec=window_spec(64, title="Guide"))
    assert (chunk.text, chunk.context, chunk.tokens) == ("", "Guide", 3)


def test_headings_only_document_keeps_one_chunk() -> None:
    chunks = chunk_document("# A\n## B\n### C\n", spec=window_spec(100))
    assert len(chunks) == 1 and chunks[0].idx == 0


def test_a_headingless_document_s_chunks_record_their_character_and_line() -> None:
    """Fails when a chunk of a document with no heading records no place: a hit of it
    could then say where its text sits only by guessing."""
    text = "".join(f"line {n} of the notes, with some words.\n" for n in range(1, 200))
    chunks = chunk_document(text, spec=window_spec(32))
    assert len(chunks) > 2
    for c in chunks:
        assert c.meta["char_start"] == c.char_start and text[c.char_start :].startswith(c.text)
        assert c.meta["line_start"] == text.count("\n", 0, c.char_start) + 1
        assert "section_path" not in c.meta


def test_every_chunk_s_line_is_the_line_its_first_character_is_on() -> None:
    """Fails when a chunk's recorded line drifts from its text over a long document, or
    when a sectioned chunk loses its section keys for its place."""
    lines = [
        f"# Part {n}" if n % 500 == 1 else f"row {n}: the value is {n * 7}" for n in range(5_000)
    ]
    text = "\n".join(lines) + "\n"
    chunks = chunk_document(text, spec=window_spec(256))
    assert len(chunks) > 10
    for c in chunks:
        assert c.line_start == text.count("\n", 0, c.char_start) + 1
        assert text[c.char_start :].startswith(c.text)
        assert c.meta["line_start"] == c.line_start
    sectioned = [c for c in chunks if c.section_path]
    assert sectioned and all(
        {"section_path", "section_depth", "section_idx", "char_start"} <= set(c.meta)
        for c in sectioned
    )


def test_outline_lists_sections_in_document_order_with_chunk_indices() -> None:
    chunks = chunk_document(DOC, spec=window_spec(32))
    toc = outline(chunks)
    titles = [e["title"] for e in toc]
    assert titles[:4] == [
        "Chapter 1: Governance",
        "1.1 Institutions",
        "1.1.1 Electoral Systems",
        "1.2 Parties",
    ]
    electoral = next(e for e in toc if e["title"] == "1.1.1 Electoral Systems")
    assert electoral["depth"] == 3 and len(electoral["chunk_idxs"]) >= 2  # type: ignore[arg-type]


def test_a_chunk_context_is_title_description_and_breadcrumb_and_heads_the_embedded_text() -> None:
    from server.knowledge.domain.chunking import chunk_context, embedding_text

    assert chunk_context("Book", "desc", "A > B") == "Book\ndesc\nA > B"
    assert chunk_context(" ", "", "A > B") == "A > B"
    assert chunk_context("", "", "") == ""
    # a first heading repeating the title stays
    assert chunk_context("Book", "", "Book > A") == "Book\nBook > A"
    assert embedding_text("Book\nA > B", "body") == "Book\nA > B\n\nbody"
    assert embedding_text("", "body") == "body"


def test_chunk_text_uses_the_class_window_and_the_stride_share(monkeypatch) -> None:
    from server.knowledge.app import writes as h
    from server.knowledge.domain.chunking import TextShape
    from server.settings import settings

    e = TokenEmbedder(limit=8191)
    monkeypatch.setattr(settings, "knowledge_window_tokens_prose", 40)
    monkeypatch.setattr(settings, "knowledge_window_stride_share", 0.9)
    structured = h.chunk_text(DOC, shape=TextShape(title="Book"), counter=e)
    assert structured == chunk_document(DOC, spec=WindowSpec(e, 40, 0.9, "prose", "Book"))
    assert any(c.section_path for c in structured)
    assert all(c.context.startswith("Book") for c in structured)


def test_a_window_setting_past_the_embedders_bound_is_used_at_the_bound(monkeypatch) -> None:
    """Fails when a value stored before the embedder changed sizes windows past its limit."""
    from server.knowledge.app import writes as h
    from server.settings import settings

    e = TokenEmbedder(limit=64)
    monkeypatch.setattr(settings, "knowledge_window_tokens_prose", 900)
    assert h.chunk_text(DOC, counter=e) == chunk_document(
        DOC, spec=WindowSpec(e, 57, 0.82, "prose")
    )


def test_a_fence_closes_only_on_its_own_run_at_least_as_long() -> None:
    text = "# A\n\n````md\n```bash\n# not a heading\n```\n````\n\n# B\n\nbody\n"
    assert [s.path for s in detect_sections(text)] == [("A",), ("B",)]
    assert [c.section_path for c in chunk_document(text, spec=window_spec(500))] == [("A",), ("B",)]


def test_crlf_headings_are_sections_with_clean_titles() -> None:
    text = "Intro\r\n=====\r\n\r\nbody\r\n\r\n## Closed ##\r\n\r\nmore\r\n"
    assert [s.path for s in detect_sections(text)] == [("Intro",), ("Intro", "Closed")]


def test_a_fence_line_with_an_info_string_does_not_close_the_fence() -> None:
    text = "# A\n\n```md\n```python\n# not a heading\n```\n\n# B\n"
    assert [s.path for s in detect_sections(text)] == [("A",), ("B",)]


# Heading, fence and HTML-block rules, after CommonMark.


def test_a_bold_line_over_a_rule_is_a_heading() -> None:
    assert [s.path for s in detect_sections("**Warning**\n---\n\ntext\n")] == [("Warning",)]


def test_a_rule_over_a_rule_is_no_heading() -> None:
    for text in (
        "***\n---\n\ntext\n",
        "---\n---\n\ntext\n",
        "intro\n\n_ _ _\n---\n",
        "## #\n---\n\ntext\n",  # an empty ATX heading is never a setext title
        "## \n===\n",
    ):
        assert all(s.path == () for s in detect_sections(text)), text


def test_an_underline_indented_up_to_three_spaces_is_an_underline() -> None:
    for text in ("Title\n  ---\n\ntext\n", "Title\n   ===\n\ntext\n"):
        assert [s.path for s in detect_sections(text)] == [("Title",)]
    assert not any(s.path for s in detect_sections("Title\n    ---\n")), "four spaces is code"
    assert not any(s.path for s in detect_sections("Title\n\t---\n")), "a tab is four columns"


def test_a_list_item_over_a_rule_is_no_heading() -> None:
    for text in ("1. Overview\n-----------\n", "2) Setup\n=====\n", "+ x\n---\n", "-\n---\n"):
        assert all(s.path == () for s in detect_sections(text)), text


def test_an_html_block_line_over_a_rule_is_no_heading() -> None:
    for text in (
        '<p align="center">\n  <img src="logo.svg">\n</p>\n---\n\nIntro\n',
        "</div>\n---\n\nbody\n",
        "<!-- x -->\n---\n\nbody\n",
        "<!--\nTODO\n-->\n---\n\nbody\n",  # a comment's closing line
        '<p align="center"><img src="logo.svg"></p>\n---\n\nIntro\n',  # a block tag opens it
        "<div></div>\n---\n",
        "<p>Title</p>\n---\n",
        "<pre>x</pre>\n---\n",  # a raw-text block
        "<!DOCTYPE html>\n---\n",
        "<!--\n\nnote\n\n-->\n---\n\nbody\n",
        "<!-- note --> Install\n---\n\nbody\n",
        # A line ending in `-->` may close a comment: a line-based splitter cannot tell.
        "Next step -->\n---\n\nbody\n",
    ):
        assert not any(s.path for s in detect_sections(text)), text
    assert [s.path for s in detect_sections("<b>Warning</b>\n---\n\nx\n")] == [("Warning",)]


def test_the_line_after_an_html_block_s_end_marker_can_be_a_title() -> None:
    """A comment, `<?`, `<!` or raw-text block ends on the line holding its end
    marker and interrupts a paragraph, so the line after it can be a title."""
    for text in (
        "<!-- toc -->\nInstall\n---\n\nbody\n",
        "Intro\n<!-- c -->\nInstall\n---\n\nbody\n",
        "<!--\nTODO\n-->\nInstall\n---\n\nbody\n",
        "<pre>\nx\n</pre>\nInstall\n---\n\nbody\n",
        "<!DOCTYPE html>\nInstall\n---\n\nbody\n",
        "<!-->\nInstall\n---\n\nbody\n",  # an opener that is its own end
        "<!--->\nInstall\n---\n\nbody\n",
        "<?>\nInstall\n---\n\nbody\n",
    ):
        assert [s.path for s in detect_sections(text) if s.path] == [("Install",)], text


def test_an_autolink_in_a_heading_keeps_its_url_in_the_section_path() -> None:
    assert [s.path for s in detect_sections("## See <https://loom.dev>\n\nx\n")] == [
        ("See https://loom.dev",)
    ]


def test_a_bare_hash_is_an_empty_heading_and_never_a_setext_title() -> None:
    for text in ("#\n---\n\nbody\n", "##\n===\n"):
        assert not any(s.path for s in detect_sections(text)), text


def test_a_long_heading_keeps_its_text_and_reads_markup_in_a_bounded_head() -> None:
    long = "**x** " + "w " * 300 + "**tail**"  # its closing emphasis past the first 500
    ((title,),) = [s.path for s in detect_sections(f"# {long}\n\nbody\n") if s.path]
    assert title.startswith("x w w") and title.endswith("**tail**")
    assert len(title) == len(" ".join(long.split())) - 4, "only the first `**` pair is dropped"


def test_a_heading_line_with_a_long_run_of_blanks_is_read_whole() -> None:
    line = "# a" + " " * 40_000 + "b ##"
    assert [s.path for s in detect_sections(line + "\n\nx\n") if s.path] == [("a b",)]


def test_hostile_markdown_lines_chunk_in_bounded_time() -> None:
    for line in (
        "`" * 1_000_000 + "a`",  # a 1 MB backtick run with a trailing backtick
        "# a" + " " * 200_000 + "b",  # a heading's blanks before its closing run
        "# " + "*a " * 200_000,  # unclosed emphasis
        "<div>\n" + "===\n" * 50_000,  # an HTML line over many underlines
        "<br />" * 40 + "x\n---\n",  # self-closing tags a tag-only pattern could try 2^n ways
        "<img src=a /> " * 40 + "text\n---\n",
        "<pre " + "<pre\n" * 100_000,  # a raw-text block never closed
    ):
        start = time.perf_counter()
        chunk_document(line, spec=window_spec(400))
        assert time.perf_counter() - start < 5.0, line[:20]


@pytest.mark.parametrize(
    "text",
    [
        "<!--\n## Draft\n-->\n\nbody\n",  # a comment runs to its `-->`
        "<pre>\n# not a heading\n</pre>\n",  # a raw-text block to its end tag
        "<PRE>\n# not a heading\n</Pre>\n",
        "<div>\nTitle\n---\n</div>\n",  # a block-tag block to the next blank line
        "<div>\n# Title\n</div>\n",
        "<!DOCTYPE html\n# x\n>\n",  # a declaration to its `>`
    ],
)
def test_a_line_inside_an_html_block_is_no_heading(text: str) -> None:
    assert not any(s.path for s in detect_sections(text)), text


def test_an_html_block_ends_where_commonmark_ends_it() -> None:
    assert [s.path for s in detect_sections("<div>\nx\n\n# After\n") if s.path] == [("After",)]
    assert [s.path for s in detect_sections("<!-- one line -->\n# After\n") if s.path] == [
        ("After",)
    ]
    # A line of only tags cannot interrupt a paragraph, so the heading below is read.
    assert [s.path for s in detect_sections("para\n<span>\n# Next\n") if s.path] == [("Next",)]
    # A one-line <hN> is a heading, not the start of a block.
    assert [s.path for s in detect_sections("<h2>Setup</h2>\n\nx\n") if s.path] == [("Setup",)]


def test_an_autolink_over_a_rule_is_a_heading() -> None:
    assert [s.path for s in detect_sections("<https://example.com>\n---\n\nx\n")] == [
        ("https://example.com",)
    ]


def test_a_line_of_several_tags_is_a_paragraph_a_heading_can_interrupt() -> None:
    text = '<a href="https://x"><img src="logo.png"></a>\n# Project\n\nbody\n'
    assert [s.path for s in detect_sections(text) if s.path] == [("Project",)]


def test_one_tag_on_a_line_after_a_closed_block_opens_a_block() -> None:
    text = '<!-- toc -->\n<img src="x">\n# X\n'
    assert not any(s.path for s in detect_sections(text))
    rule = '---\n<img src="x">\n# X\n'  # a rule is no paragraph either
    assert not any(s.path for s in detect_sections(rule))


def test_an_atx_heading_may_be_indented_up_to_three_spaces() -> None:
    assert [s.path for s in detect_sections("   # Setup\n\nx\n") if s.path] == [("Setup",)]
    assert not any(s.path for s in detect_sections("    # code\n\nx\n")), "four spaces is code"


def test_a_one_line_hn_heading_opens_a_block_to_the_blank_line() -> None:
    assert [s.path for s in detect_sections("<h2>A</h2>\n# B\n") if s.path] == [("A",)]
    assert [s.path for s in detect_sections("<h2>A</h2>\n\n# B\n") if s.path] == [
        ("A",),
        ("B",),
    ]


def test_a_placeholder_in_angle_brackets_is_text_not_a_tag() -> None:
    text = "Set it:\n\n<YOUR_API_KEY>\n## Next\n\nbody\n"
    assert [s.path for s in detect_sections(text) if s.path] == [("Next",)]
    assert [s.path for s in detect_sections("<API_TOKEN>\n---\n\nx\n") if s.path] == [
        ("<API_TOKEN>",)
    ]


@pytest.mark.parametrize(
    ("heading", "title"),
    [
        ("## `max_rows`", "max_rows"),
        ("## Option<String> fields", "Option<String> fields"),
        ("## Map<a, b>", "Map<a, b>"),
        ("## Promise<T>", "Promise<T>"),
        ("## Into<S>", "Into<S>"),
        ("## <wbr>", "<wbr>"),  # a lowercase tag outside the inline list is text
        ("## <your token>", "<your token>"),
        ('## <Badge text="beta" />', '<Badge text="beta" />'),
        ("## Using C#", "Using C#"),
        ("## __init__", "__init__"),
        ("## _Note_", "_Note_"),
        ("## __Bold__", "__Bold__"),
        ("## 2 * 3", "2 * 3"),
        ("## a*b*c", "a*b*c"),
        ("## a<br/>b", "a b"),
        ("## a<img src=x>b", "a b"),
        ("## ``a`b``", "a`b"),
        ("## Don`t", "Don`t"),
        ("## **Note", "**Note"),
        ("## **The `foo` option**", "The foo option"),
        ("*Note*\n---", "Note"),
        ("*args\n---", "*args"),
        ("--force\n---", "--force"),
        ("-1 is negative\n===", "-1 is negative"),
    ],
)
def test_a_title_drops_only_inline_tags_code_backticks_and_matched_emphasis(
    heading: str, title: str
) -> None:
    assert [s.path for s in detect_sections(f"{heading}\n\nx\n") if s.path] == [(title,)]


def test_a_backtick_run_with_a_backtick_after_it_opens_no_fence() -> None:
    assert [s.path for s in detect_sections("```js``` is inline\n# B\n") if s.path] == [("B",)]


def test_an_underline_shorter_than_three_is_text() -> None:
    for text in ("Title\n--\n\nbody\n", "Title\n=\n\nbody\n"):
        assert not any(s.path for s in detect_sections(text)), text


def test_a_marker_line_leaves_the_chunk_text_and_its_offsets() -> None:
    text = "# Guide\n\n<!-- loom:covers src/a.py -->\nBody text.\n"
    (chunk,) = chunk_document(text, spec=window_spec(2_000))
    assert "loom:covers" not in chunk.text
    at = chunk.text.index("Body")
    assert text[chunk.char_start + at :].startswith("Body text.")


def test_a_frontmatter_stays_in_the_preamble_chunk() -> None:
    """Its closing `---` never underlines the line above it as a heading."""
    text = "---\ntitle: Guide\nowner: ada\n---\n# Guide\n\nBody.\n"
    preamble, body = chunk_document(text, spec=window_spec(2_000))
    assert (preamble.section_path, preamble.text) == ((), "---\ntitle: Guide\nowner: ada\n---")
    assert (body.section_path, body.text) == (("Guide",), "Body.")
