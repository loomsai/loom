"""Every case of `tests/fixtures/checkout_compare/cases.json` against
`loom._checkout.checkout_verdict`, the verdict `loom docs stale` prints its checkout
markers by, and `cited_name`: the file hook's copies
(`integrations/claude-code-plugin/lib/doc-context.mjs` `checkoutVerdict` and `citedName`,
`tests/checkout-compare.test.mjs`) read the same cases. CH-free."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom._checkout import FileCopy, checkout_verdict, cited_name
from loom._section_split import body_sha256

FIXTURE: dict[str, Any] = json.loads(
    (
        Path(__file__).resolve().parents[1] / "fixtures" / "checkout_compare" / "cases.json"
    ).read_text(encoding="utf-8")
)
CASES: list[dict[str, Any]] = FIXTURE["cases"]
CITED: list[dict[str, Any]] = FIXTURE["cited"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_each_case_gives_its_verdict(case: dict[str, Any]) -> None:
    verdict = checkout_verdict(
        local_sha=case["local_sha"],
        trunk_sha=case["trunk_sha"],
        marked=case["marked"],
        contains_marking=case["contains_marking"],
        base_sha=case["base_sha"],
        cites_gone=case["cites_gone"],
    )
    assert verdict == case["verdict"]


@pytest.mark.parametrize("case", CITED, ids=[c["name"] for c in CITED])
def test_each_text_cites_its_gone_name(case: dict[str, Any]) -> None:
    assert cited_name(case["text"], case["names"]) == case["cited"]


def test_the_cases_reach_every_verdict() -> None:
    verdicts = {c["verdict"] for c in CASES}
    assert verdicts == {"equal", "different", "predates", "changes", "still_names"}


def test_a_section_is_found_by_path_and_ordinal_and_hashed_by_its_text() -> None:
    copy = FileCopy("# Guide\n\n## Install\n\nRun it.\n\n# Guide\n\nAgain.\n")
    assert copy.section(["Guide"], 1) == (body_sha256("\n## Install\n\nRun it.\n\n"),
                                          "\n## Install\n\nRun it.\n\n")  # fmt: skip
    assert copy.section(["Guide"], 2) == (body_sha256("\nAgain.\n"), "\nAgain.\n")
    assert copy.section(["Guide", "Install"], 1) == (
        body_sha256("\nRun it.\n\n"),
        "\nRun it.\n\n",
    )
    assert copy.section(["Guide"], 3) is None
