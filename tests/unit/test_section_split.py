"""`section_split`: where a document's sections are, and the hashes that say whether one
changed. CH-free."""

from __future__ import annotations

import ast
from pathlib import Path

from server.knowledge.domain import section_split as split
from server.knowledge.domain.section_split import (
    EMPTY_BODY_SHA256,
    blank_markers,
    body_sha256,
    detect_sections,
    frontmatter_block,
    frontmatter_end,
    hashed_sections,
    heading_anchor,
    normalize_body,
    text_sha256,
    token_sha256,
)
from server.memory.domain.okf_bundle import split_frontmatter

_MODULE = Path(split.__file__)


def test_imports_only_the_standard_library() -> None:
    # The SDK and the plugin port copy the module: it may need nothing of the server.
    tree = ast.parse(_MODULE.read_text(encoding="utf-8"))
    imported = {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    } | {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert imported <= {"__future__", "hashlib", "re", "unicodedata", "collections", "dataclasses"}


def test_a_frontmatter_is_never_a_heading() -> None:
    text = "---\ntitle: x\n---\nintro words\n\n# One\nbody\n"
    sections = hashed_sections(text)
    assert [s.path for s in sections] == [(), ("One",)]
    # The preamble starts where the frontmatter ends.
    assert sections[0].start == frontmatter_end(text)
    # A `---` under the frontmatter's text is a setext underline of nothing it holds.
    assert all("title: x" not in "".join(s.path) for s in detect_sections(text))


def test_frontmatter_block_offsets() -> None:
    text = "﻿---\r\na: 1\r\n---\r\nbody"
    yaml_start, yaml_end, body_start = frontmatter_block(text)
    assert text[yaml_start:yaml_end].strip() == "a: 1"
    assert text[body_start:] == "body"
    assert frontmatter_block("no frontmatter\n---\n") == (0, 0, 0)
    assert frontmatter_block("---\nnever closed\n") == (0, 0, 0)
    empty = "---\n---\nbody"
    assert frontmatter_block(empty)[2] == empty.index("body")


def test_split_frontmatter_reads_as_before() -> None:
    assert split_frontmatter("---\na: 1\n---\nbody\n") == ("a: 1", "body\n", True)
    assert split_frontmatter("---\r\na: 1\r\n---\r\nbody") == ("a: 1\r", "body", True)
    assert split_frontmatter("\ufeff---\n---\n") == ("", "", True)
    assert split_frontmatter("plain\n") == ("", "plain\n", False)
    assert split_frontmatter("---\nnever closed") == ("", "---\nnever closed", False)


def test_blank_markers_keeps_every_offset() -> None:
    text = "# A\n<!-- loom:covers src/a.py -->\nbody\n```\n<!-- loom:covers kept -->\n```\n"
    blanked = blank_markers(text)
    assert len(blanked) == len(text)
    assert "loom:covers src/a.py" not in blanked
    # Inside a fence the marker is code, shown as written.
    assert "<!-- loom:covers kept -->" in blanked


def test_blank_markers_leaves_the_frontmatter_alone() -> None:
    text = "---\nnote: <!-- loom:x -->\n---\nbody\n"
    assert blank_markers(text) == text


def test_normalize_drops_markers_and_folds_whitespace() -> None:
    body = "  Some\t\ttext\n<!-- loom:covers a.py -->\n\nmore  "
    assert normalize_body(body) == "Some text more"
    assert body_sha256(body) == body_sha256("Some text more")
    # NFC: a decomposed é hashes as the composed one.
    assert body_sha256("café") == body_sha256("café")


def test_token_hash_ignores_formatting_only() -> None:
    assert token_sha256("- **Bold** item, here.") == token_sha256("Bold item here")
    assert token_sha256("one two") != token_sha256("one three")
    assert len(token_sha256("x")) == 16


def test_preamble_is_listed_only_with_a_word() -> None:
    assert [s.path for s in hashed_sections("\n\n# A\nx\n")] == [("A",)]
    assert [s.path for s in hashed_sections("words\n# A\nx\n")] == [(), ("A",)]
    assert hashed_sections("   \n") == []
    only = hashed_sections("just text")
    assert [s.path for s in only] == [()] and only[0].end == len("just text")


def test_an_empty_bodied_heading_takes_its_subtree_hash() -> None:
    text = "# Guide\n\n## Install\nrun it\n\n## Use\ncall it\n# Next\nother\n"
    guide, install, use, nxt = hashed_sections(text)
    assert guide.body_sha256 == EMPTY_BODY_SHA256
    assert guide.subtree_sha256 == body_sha256(text[guide.start : nxt.start - len("# Next\n")])
    assert text_sha256(guide) == guide.subtree_sha256
    assert install.subtree_sha256 == "" and text_sha256(install) == install.body_sha256
    # A change under a subsection changes the parent's text hash.
    edited = text.replace("call it", "call it twice")
    assert text_sha256(hashed_sections(edited)[0]) != text_sha256(guide)


def test_duplicate_paths_take_ordinals() -> None:
    sections = hashed_sections("# A\nx\n# A\ny\n# B\nz\n")
    assert [(s.path, s.ordinal) for s in sections] == [(("A",), 1), (("A",), 2), (("B",), 1)]


def test_explicit_heading_ids() -> None:
    sections = hashed_sections("# Install {#setup}\nrun\n")
    assert sections[0].path == ("Install",)
    assert sections[0].anchor_id == "setup"
    assert heading_anchor("Plain") == ""


def test_shape_finds_headings_and_text_gives_bodies() -> None:
    text = "# A\nsecret words\n# B\nb\n"
    shape = text.replace("secret words", " " * len("secret words"))
    a, _ = hashed_sections(text, shape=shape)
    assert a.body_sha256 == body_sha256("secret words\n")
    assert a.token_sha256 == token_sha256("")
