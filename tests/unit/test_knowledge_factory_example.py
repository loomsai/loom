"""The helper the unit and the integration tests of the knowledge factory example share:
the example as a module, and the form in which two result documents are compared."""

from __future__ import annotations

import copy
import json
import sys
from typing import Any

import pytest

from tests.knowledge_factory_example import (
    EXAMPLE,
    EXPECTED,
    OVERLAYS,
    STAGE_VOLATILE,
    VOLATILE,
    comparable,
    load_example,
    overlaid,
)

RESULT: dict[str, Any] = {
    "status": "passed",
    "run": {"id": "0a1b2c3d", "org": "an-org", "subjects": {"reviewer": "kf-reviewer"}},
    "stages": [
        {
            "stage": "setup",
            "request_ids": ["a", "b"],
            "revision": {"version": "17", "sha256": "ab"},
        },
        {
            "stage": "run_1",
            "served": {"waited_ms": 0, "governed": True},
            "revision": "not_recorded",
        },
    ],
    "checks": [
        {"name": "refused", "detail": "403", "request_id": "r-1"},
        {"name": "read", "detail": "", "request_id": ""},
    ],
    "links": [{"name": "review", "ref": {"kind": "correction", "correction_id": "cor-1"}}],
    "ids": {"doc_id": None, "promotion_events": ["e-1", "e-2"], "correction_ids": ["cor-1"]},
}


def test_comparable_names_each_volatile_value_and_keeps_the_rest() -> None:
    before = copy.deepcopy(RESULT)
    assert comparable(RESULT) == {
        "status": "passed",
        "run": {"id": "<id>", "org": "<org>", "subjects": {"reviewer": "kf-reviewer"}},
        "stages": [
            # A stage's request ids are dropped: their count grows with every repeated read.
            {"stage": "setup", "revision": {"version": "<version>", "sha256": "<sha256>"}},
            {
                "stage": "run_1",
                "served": {"waited_ms": "<waited_ms>", "governed": True},
                "revision": "not_recorded",
            },
        ],
        "checks": [
            {"name": "refused", "detail": "403", "request_id": "<request_id>"},
            # An empty value stays empty: this check names no request.
            {"name": "read", "detail": "", "request_id": ""},
        ],
        "links": [
            {"name": "review", "ref": {"kind": "correction", "correction_id": "<correction_id>"}}
        ],
        # A value that is absent stays absent, and the promotions and the corrections
        # are counted.
        "ids": {
            "doc_id": None,
            "promotion_events": ["<promotion_events>"] * 2,
            "correction_ids": ["<correction_ids>"],
        },
    }
    assert before == RESULT


def test_two_results_compare_equal_when_only_volatile_values_differ() -> None:
    other = copy.deepcopy(RESULT)
    other["run"].update(id="ffffffff", org="another-org")
    other["stages"][0].update(request_ids=["c"], revision={"version": "18", "sha256": "cd"})
    other["checks"][0]["request_id"] = "r-2"
    assert other != RESULT and comparable(other) == comparable(RESULT)
    assert comparable(comparable(RESULT)) == comparable(RESULT)

    for change in (
        lambda found: found.update(status="failed"),
        lambda found: found["checks"][1].update(request_id="r-3"),
        lambda found: found["ids"]["promotion_events"].append("e-3"),
        lambda found: found["stages"][1].update(revision={"version": "19"}),
    ):
        changed = copy.deepcopy(RESULT)
        change(changed)
        assert comparable(changed) != comparable(RESULT)


@pytest.mark.parametrize("case", sorted(VOLATILE))
def test_every_volatile_name_is_a_field_of_its_cases_expected_result(case: str) -> None:
    assert set(VOLATILE) == set(EXPECTED) == set(OVERLAYS) == set(load_example().CASES)
    fixture = EXAMPLE.parent / "knowledge_factory_fixture"
    expected = json.loads((fixture / EXPECTED[case]).read_text())
    # A name is a field of the case's expected result or of what a flag adds to it.
    files = OVERLAYS[case].values()
    added = [json.loads((fixture / name).read_text())["result"] for name in files]
    whole = [expected["result"]]
    kf = load_example()
    if case == kf.DEFAULT_CASE:
        # A run of the loop with an agent command has an expected result of its own:
        # its checks differ from a default run's, so it is no overlay.
        name = load_example(kf.AGENT_MODULE).FIXTURE_FILES[1]
        whole.append(json.loads((fixture / name).read_text())["result"])
    text = json.dumps([*whole, *added])
    assert {name for name in VOLATILE[case] if f'"{name}": ' in text} == VOLATILE[case]
    for result in whole:
        assert comparable(result, case) == result and result["case"] == case
    for over in added:
        assert comparable(over, case) == over and "case" not in over


def test_a_stages_volatile_names_are_replaced_inside_that_stages_entry_alone() -> None:
    usage = [{"revision": 1, "subjects": 3, "last_at": "2020-01-01T00:00:00"}]
    result = {
        "run": {"subjects": {"reviewer": "kf-reviewer"}},
        "stages": [{"stage": "run_1", "subjects": 3}, {"stage": "skill", "usage": usage}],
    }
    named = [{"revision": 1, "subjects": "<subjects>", "last_at": "<last_at>"}]
    # The run's subjects and another stage's field of the same name are compared.
    assert comparable(result) == {
        "run": {"subjects": {"reviewer": "kf-reviewer"}},
        "stages": [{"stage": "run_1", "subjects": 3}, {"stage": "skill", "usage": named}],
    }
    # Every stage that has volatile names of its own is an opt-in stage of the default
    # loop, and each name is a field of that stage's expected entry.
    fixture = EXAMPLE.parent / "knowledge_factory_fixture"
    assert STAGE_VOLATILE
    for stage, names in STAGE_VOLATILE.items():
        over = json.loads((fixture / OVERLAYS["correction"][f"--stage {stage}"]).read_text())
        (entry,) = [found for found in over["result"]["stages"] if found["stage"] == stage]
        text = json.dumps(entry)
        assert {name for name in names if f'"{name}": "<{name}>"' in text} == names
        assert comparable(over["result"]) == over["result"]


def test_an_overlay_adds_to_a_list_and_to_an_object_and_replaces_any_other_value() -> None:
    base = {"transport": "http", "stages": [{"stage": "a"}], "runs": {"one": 1}, "kept": [1]}
    over = {"transport": "mcp", "stages": [{"stage": "b"}], "runs": {"two": 2}, "new": {"x": 1}}
    assert overlaid(base, over) == {
        "transport": "mcp",
        "stages": [{"stage": "a"}, {"stage": "b"}],
        "runs": {"one": 1, "two": 2},
        "kept": [1],
        "new": {"x": 1},
    }
    # The base is left as it was, and an entry of an object is replaced whole.
    assert base["stages"] == [{"stage": "a"}] and base["runs"] == {"one": 1}
    assert overlaid(
        {"coverage": {"a": {"exercised": False, "needs": "x"}}},
        {"coverage": {"a": {"exercised": True}}},
    ) == {"coverage": {"a": {"exercised": True}}}


def test_a_list_of_names_is_compared_by_its_length() -> None:
    run = {"id": "0a1b2c3d", "collections": ["col-kf-0a1b2c3d-a", "col-kf-0a1b2c3d-b"]}
    assert comparable({"run": run}, "two-source") == {
        "run": {"id": "<id>", "collections": ["<collections>"] * 2}
    }
    # The default loop creates none, so the name is no volatile name of it.
    assert comparable({"run": run})["run"]["collections"] == run["collections"]


def test_the_example_loads_as_a_module_that_stays_registered() -> None:
    example = load_example()
    assert example.__file__ == str(EXAMPLE) and callable(example.main)
    assert sys.modules[example.__name__] is example
