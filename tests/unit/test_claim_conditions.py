"""Claim conditions (`server.core.claim_conditions`): how a claim's value meets a condition,
the first unmet condition, and the limits `parse` holds a set of conditions to."""

from __future__ import annotations

import pytest

from server.core import claim_conditions as cc

# A value no error text may echo.
_MARKER = "zq-marker-7f3e"


@pytest.mark.parametrize(
    ("value", "want", "met"),
    [
        ("app-1", "app-1", True),
        (["x", "app-1"], "app-1", True),
        (["x", "y"], "app-1", False),
        ([], "app-1", False),
        ([{"app-1": 1}, None], "app-1", False),
        (True, "true", True),
        (False, "true", False),
        (1, "1", True),
        (1, "true", False),
        (10, "1*", True),
        (1.0, "1", False),
        ({"app-1": "app-1"}, "app-1", False),
        (None, "None", False),
    ],
)
def test_a_claim_meets_a_condition_by_its_json_spelling(
    value: object, want: str, met: bool
) -> None:
    assert cc.claim_meets(value, want) is met


def test_unmet_names_the_first_condition_in_name_order() -> None:
    conditions = cc.parse({"azp": "app-1", "aud": "loom", "tid": "t-*"}, what="x")
    assert conditions == (("aud", "loom"), ("azp", "app-1"), ("tid", "t-*"))
    assert cc.unmet(conditions, {"aud": ["a", "loom"], "azp": "app-1", "tid": "t-9"}) is None
    assert cc.unmet(conditions, {"aud": "loom", "tid": "t-9"}) == "azp"  # missing
    assert cc.unmet(conditions, {"aud": "x", "azp": "app-2"}) == "aud"
    assert cc.unmet(conditions, {"aud": "loom", "azp": "app-1", "tid": "u-1"}) == "tid"
    assert cc.unmet((), {}) is None


def test_parse_holds_at_most_sixteen_conditions() -> None:
    sixteen = {f"c{n}": "v" for n in range(cc.MAX_CONDITIONS)}
    assert len(cc.parse(sixteen, what="x")) == 16
    with pytest.raises(ValueError, match="at most 16"):
        cc.parse({**sixteen, "c16": "v"}, what="x")
    assert cc.parse({}, what="x") == ()


@pytest.mark.parametrize(
    "raw",
    [
        {"n" * 257: "v"},
        {"": "v"},
        {"a claim": "v"},
        {"café": "v"},
        {"azp": "v" * 257},
        {"azp": ""},
        {"azp": "app\n1"},
        {"azp": "*"},
        {"azp": 5},
        {"azp": ["app-1"]},
        {5: "app-1"},
        ["azp", "app-1"],
        "azp=app-1",
        None,
    ],
)
def test_parse_refuses_a_condition_outside_its_limits(raw: object) -> None:
    with pytest.raises(ValueError, match="^required_claims: "):
        cc.parse(raw, what="required_claims")


def test_parse_takes_names_and_values_up_to_their_limits() -> None:
    longest = {"n" * 256: "v" * 256, "azp": "app*", "x": "café à la carte", "y": "**"}
    assert dict(cc.parse(longest, what="x")) == longest


@pytest.mark.parametrize(
    "raw",
    [
        {"azp": _MARKER + "\n"},
        {"azp": _MARKER * 30},
        {_MARKER + " x": "v"},
        {"azp": 1, "x": _MARKER},
    ],
)
def test_a_refusal_names_the_claim_never_its_value(raw: dict[object, object]) -> None:
    with pytest.raises(ValueError) as refused:
        cc.parse(raw, what="required_claims")
    assert _MARKER not in str(refused.value)
