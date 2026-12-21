"""Extraction code holds no reference literal: no URL scheme, host, `owner/name`
reference, issue number, or organisation and label word of the profile fixtures. Hosts,
templates and words live in data (the shipped rule file, a source's profile), so the
code extracts the same way for every deployment. Data files are not scanned."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULES = ("server/knowledge/domain/reference_rules.py",)
SAMPLES = ROOT / "tests" / "fixtures" / "links" / "profile_samples"
FORMS = {
    "a URL scheme": re.compile(r"://"),
    "a host": re.compile(r"\w\.\w+/"),
    "an owner/name reference": re.compile(r"\b[\w-]+/[\w.-]+(?:#\d|@[0-9a-f]{7})"),
    "an issue number": re.compile(r"#\d"),
}


def _fixture_words() -> frozenset[str]:
    """The organisation, repository and label words the profile samples use."""
    words: set[str] = set()
    for path in SAMPLES.glob("*.json"):
        sample = json.loads(path.read_text(encoding="utf-8"))
        words.update(sample["container"].values())
        for extractor in sample["profile"]["extractors"]:
            for validator in extractor.get("validators", []):
                words.update(validator.get("values", []))
        for case in sample["cases"]:
            for _, address in case["expect"]:
                parts = address.split("://", 1)[-1].split("/")
                if len(parts) > 2:
                    words.update(parts[:2])
    return frozenset(w.casefold() for w in words if w.isalpha())


WORDS = _fixture_words()


def _findings(source: str) -> list[str]:
    word = re.compile(rf"\b(?:{'|'.join(map(re.escape, sorted(WORDS)))})\b", re.IGNORECASE)
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for what, pattern in FORMS.items():
                if pattern.search(node.value):
                    found.append(f"line {node.lineno}: {what} in {node.value!r}")
            if m := word.search(node.value):
                found.append(f"line {node.lineno}: fixture word {m.group()!r}")
    return found


def test_the_fixture_words_are_read() -> None:
    assert {"acme", "widgets", "ops"} <= WORDS


@pytest.mark.parametrize(
    "line",
    [
        'X = "ref://{n}"',
        'X = "git.example.com/acme"',
        'X = "see acme/widgets#4"',
        'X = "in acme/widgets@0123abc"',
        'X = "closes #12"',
        'X = "the OPS board"',
    ],
)
def test_the_scan_finds_each_form(line: str) -> None:
    assert _findings(line)


@pytest.mark.parametrize("module", MODULES)
def test_extraction_code_holds_no_reference_literal(module: str) -> None:
    assert _findings((ROOT / module).read_text(encoding="utf-8")) == []
