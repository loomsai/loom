"""The link pattern's rules and how it maps a link to an id, held to the shared vector
file every copy of the rules is held to."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.link_pattern import check, link_id
from loom_source_worker.mapping import load
from test_mapping_v2 import v2

_CASES = json.loads((Path(__file__).parent / "fixtures" / "link_pattern_cases.json").read_text())


@pytest.mark.parametrize("case", _CASES["refused"], ids=lambda case: case["rule"])
def test_a_pattern_is_refused_by_the_first_rule_it_breaks(case: dict[str, Any]) -> None:
    assert check(case["pattern"]) == case["rule"]


@pytest.mark.parametrize("case", _CASES["resolved"], ids=lambda case: case["link"])
def test_a_link_resolves_to_the_id_the_vector_names(case: dict[str, Any]) -> None:
    assert check(case["pattern"]) is None
    assert link_id(case["pattern"], case["link"]) == case["id"]


def test_a_mapping_holds_only_a_pattern_the_rules_admit() -> None:
    raw = v2()
    raw["link_pattern"] = "https://docs.example.test/{id}"
    assert load(json.dumps(raw).encode()).link_pattern == raw["link_pattern"]
    for case in _CASES["refused"]:
        raw["link_pattern"] = case["pattern"]
        with pytest.raises(ValueError):
            load(json.dumps(raw).encode())
