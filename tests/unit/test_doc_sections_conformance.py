"""The section split's answer for every document of `tests/fixtures/doc_sections/`,
pinned in its `expected.json`: a copy of `section_split` outside the server reads the
same files and must give the same sections, offsets and hashes.

`LOOM_UPDATE_DOC_SECTIONS=1` writes the file again from this build. CH-free."""

from __future__ import annotations

import dataclasses
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from loom import _section_split as sdk_split

from scripts.codegen import sdk_section_split
from server.knowledge.domain.section_split import hashed_sections

CORPUS = Path(__file__).resolve().parents[1] / "fixtures" / "doc_sections"
EXPECTED = CORPUS / "expected.json"


def _answers(split: Callable[[str], Any] = hashed_sections) -> dict[str, list[dict[str, Any]]]:
    out = {}
    for path in sorted(CORPUS.glob("*.md")):
        # Bytes as stored: a CRLF document keeps its `\r`.
        text = path.read_bytes().decode("utf-8")
        out[path.name] = [{**dataclasses.asdict(s), "path": list(s.path)} for s in split(text)]
    return out


def test_every_corpus_document_splits_as_pinned() -> None:
    answers = _answers()
    if os.environ.get("LOOM_UPDATE_DOC_SECTIONS") == "1":
        EXPECTED.write_text(json.dumps(answers, indent=2, ensure_ascii=False) + "\n")
        pytest.skip("expected.json written")
    assert answers == json.loads(EXPECTED.read_text(encoding="utf-8"))


def test_the_corpus_covers_each_rule() -> None:
    answers = json.loads(EXPECTED.read_text(encoding="utf-8"))
    sections = [s for doc in answers.values() for s in doc]
    assert any(s["path"] == [] for s in sections)  # a preamble
    assert any(s["subtree_sha256"] for s in sections)  # an empty-bodied heading
    assert any(s["ordinal"] == 2 for s in sections)  # same-path siblings
    assert any(s["anchor_id"] for s in sections)  # an explicit {#id}
    assert all(s["path"] != ["title: Billing"] for s in sections)  # no frontmatter heading


def test_the_sdk_copy_is_the_servers_split_and_gives_the_pinned_answers() -> None:
    """`loom docs stale` hashes a checkout's sections with the SDK's copy, which
    `scripts/codegen/sdk_section_split.py` writes from the server's module."""
    assert sdk_section_split.TARGET.is_current(sdk_section_split.build())
    assert _answers(sdk_split.hashed_sections) == json.loads(EXPECTED.read_text(encoding="utf-8"))
