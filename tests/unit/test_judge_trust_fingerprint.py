"""server/observability/judge_trust.py: every input of a judge moves its fingerprint, and
nothing else does."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from server.observability.judge_trust import (
    JudgeConfig,
    file_digest,
    fingerprint,
    json_digest,
    text_digest,
)

A, B, C, D = (text_digest(x) for x in "abcd")
BASE = JudgeConfig(
    models=("model-a", "model-b"),
    prompt_sha256=A,
    rubric_sha256=B,
    budgets=(("max_input_tokens", 32000), ("max_output_tokens", 400)),
    scoring_sha256=C,
)


@pytest.mark.parametrize(
    "change",
    [
        {"models": ("model-c", "model-b")},
        {"models": ("model-b", "model-a")},
        {"models": ("model-a", "model-b", "model-c")},
        {"prompt_sha256": D},
        {"rubric_sha256": D},
        {"scoring_sha256": D},
        {"budgets": (("max_input_tokens", 32001), ("max_output_tokens", 400))},
        {"budgets": (("max_input", 32000), ("max_output_tokens", 400))},
        {"verifier_toolset_sha256": D},
        {"grounding_checker": "checker-1"},
    ],
    ids=lambda change: next(iter(change)),
)
def test_each_input_moves_the_fingerprint(change: dict[str, Any]) -> None:
    assert fingerprint(dataclasses.replace(BASE, **change)) != fingerprint(BASE)


def test_budget_order_does_not_count() -> None:
    swapped = dataclasses.replace(BASE, budgets=tuple(reversed(BASE.budgets)))
    assert fingerprint(swapped) == fingerprint(BASE)


@pytest.mark.parametrize(
    "change",
    [
        {"budgets": (("max_input_tokens", 1), ("max_input_tokens", 2))},
        {"budgets": (("", 1),)},
        {"budgets": (("max_input_tokens", True),)},
        {"budgets": (("max_input_tokens", 1.0),)},
        {"prompt_sha256": A.upper()},
        {"rubric_sha256": A[:63]},
        {"scoring_sha256": ""},
        {"verifier_toolset_sha256": "x" * 64},
        {"models": ("model-a", "")},
    ],
)
def test_an_unusable_input_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        fingerprint(dataclasses.replace(BASE, **change))


def test_the_format_and_a_judge_with_no_pinned_model() -> None:
    assert re.fullmatch(r"jf1:[0-9a-f]{32}", fingerprint(BASE))
    assert re.fullmatch(r"jf1:[0-9a-f]{32}", fingerprint(dataclasses.replace(BASE, models=())))


def test_text_digest_keeps_part_boundaries() -> None:
    assert text_digest("ab", "c") != text_digest("a", "bc")
    assert text_digest() != text_digest("")
    assert re.fullmatch(r"[0-9a-f]{64}", text_digest("é"))


def test_json_digest_reads_the_value_not_its_layout() -> None:
    assert json_digest({"b": [1, 2], "a": "x"}) == json_digest({"a": "x", "b": [1, 2]})
    assert json_digest({"a": [1, 2]}) != json_digest({"a": [2, 1]})


def test_file_digest_is_the_bytes(tmp_path: Path) -> None:
    path = tmp_path / "prompt.md"
    path.write_bytes(b"grade it\n")
    first = file_digest(path)
    path.write_bytes(b"grade it \n")
    assert file_digest(path) != first
