"""The person listing probes: soundness, revocation and content invariance in order, the
completeness flag, and the ground truth's shape and rules."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from loom_source_worker.person_listing import (
    IDS_MAX,
    PERSONS_MAX,
    Exposure,
    GroundTruth,
    Invariant,
    PersonObservation,
    Revocation,
    TruthRefused,
    judge,
)

# Who may open what: a opens its own page, the shared page and the page it loses; b opens
# the page it exposed to the integration and the shared page.
_RAW: dict[str, Any] = {
    "opens": {"a": ["own", "shared", "lost"], "b": ["exposed", "shared"]},
    "exposed": {"item": "exposed", "by": "b", "denied": "a"},
    "revoked": {"person": "a", "item": "lost"},
    "invariant": {"item": "shared", "persons": ["a", "b"]},
}
TRUTH = GroundTruth.from_json(_RAW)


def _observations(**changes: Any) -> list[PersonObservation]:
    """Observations that meet every probe and list exactly the ground truth, each person's
    field replaced as `<person>_<field>=value` says."""
    a = PersonObservation(
        "a",
        frozenset({"own", "shared", "lost"}),
        complete=True,
        complete_after_error=False,
        listed_after=frozenset({"own", "shared"}),
        opened_after="refused",
        digests={"shared": "d1"},
    )
    b = PersonObservation(
        "b",
        frozenset({"exposed", "shared"}),
        complete=True,
        complete_after_error=False,
        digests={"shared": "d1"},
    )
    out = {"a": a, "b": b}
    for key, value in changes.items():
        person, _, name = key.partition("_")
        out[person] = dataclasses.replace(out[person], **{name: value})
    return list(out.values())


def _reason(**changes: Any) -> str:
    return judge(TRUTH, _observations(**changes)).reason


def test_observations_that_meet_every_probe_are_proven_and_complete() -> None:
    verdict = judge(TRUTH, _observations())
    assert (verdict.outcome, verdict.probe, verdict.rule, verdict.reason) == (
        "proven",
        None,
        None,
        "",
    )
    assert verdict.enumeration_complete


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"a_listed": frozenset({"own", "shared", "lost", "exposed"})}, "soundness:listed_exposed"),
        ({"b_listed": frozenset({"exposed", "shared", "own"})}, "soundness:listed_denied"),
        ({"a_listed_after": frozenset({"own", "lost"})}, "revocation:revoked_listed"),
        ({"a_opened_after": "opened"}, "revocation:revoked_opened"),
        ({"b_digests": {"shared": "d2"}}, "content_invariance:content_differs"),
    ],
)
def test_each_rule_fails_its_probe(changes: dict[str, Any], reason: str) -> None:
    verdict = judge(TRUTH, _observations(**changes))
    assert (verdict.outcome, verdict.reason) == ("failed", reason)


def test_the_first_failing_probe_wins() -> None:
    # Soundness and revocation both fail: soundness is reported.
    assert (
        _reason(a_listed=frozenset({"own", "shared", "lost", "x"}), a_opened_after="opened")
        == "soundness:listed_denied"
    )
    # The exposed item listed to the denied person is reported before another person's
    # denied item.
    assert (
        _reason(
            a_listed=frozenset({"own", "shared", "lost", "exposed"}),
            b_listed=frozenset({"exposed", "shared", "own"}),
        )
        == "soundness:listed_exposed"
    )
    assert (
        _reason(a_listed_after=frozenset({"lost"}), b_digests={"shared": "d2"})
        == "revocation:revoked_listed"
    )


def test_a_denied_listing_fails_whatever_else_the_observation_holds() -> None:
    """Nothing about an open enters an observation, so no field can prove soundness for an
    item the ground truth denies."""
    assert {field.name for field in dataclasses.fields(PersonObservation)} == {
        "person",
        "listed",
        "complete",
        "complete_after_error",
        "listed_after",
        "opened_after",
        "digests",
    }
    assert (
        _reason(b_listed=frozenset({"exposed", "shared", "lost"}), b_digests={"shared": "d1"})
        == "soundness:listed_denied"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"a_complete": False},
        {"b_complete_after_error": True},
        {"b_listed": frozenset({"shared"})},
    ],
)
def test_enumeration_is_complete_only_when_every_walk_ended_complete_and_equal(
    changes: dict[str, Any],
) -> None:
    assert not judge(TRUTH, _observations(**changes)).enumeration_complete


def test_enumeration_completeness_is_computed_on_a_failed_verdict_too() -> None:
    complete = judge(TRUTH, _observations(a_opened_after="opened"))
    assert (complete.outcome, complete.enumeration_complete) == ("failed", True)
    incomplete = judge(TRUTH, _observations(a_opened_after="opened", a_complete=False))
    assert (incomplete.outcome, incomplete.enumeration_complete) == ("failed", False)


def _truth(**changes: Any) -> GroundTruth:
    return dataclasses.replace(TRUTH, **changes)


@pytest.mark.parametrize(
    ("truth", "code"),
    [
        (_truth(opens={"a": frozenset({"own"})}), "persons"),
        (_truth(opens={f"p{n}": frozenset({str(n)}) for n in range(PERSONS_MAX + 1)}), "persons"),
        (_truth(opens={**TRUTH.opens, "Bea": frozenset()}), "person_name"),
        (
            _truth(opens={**TRUTH.opens, "c": frozenset(map(str, range(IDS_MAX + 1)))}),
            "too_many_ids",
        ),
        (_truth(exposed=Exposure("exposed", "a", "a")), "exposed_by"),
        (_truth(exposed=Exposure("own", "b", "a")), "exposed_by"),
        (_truth(exposed=Exposure("shared", "b", "a")), "exposed_denied"),
        (_truth(exposed=Exposure("exposed", "b", "c")), "exposed_denied"),
        (_truth(revoked=Revocation("b", "own")), "revoked"),
        (_truth(invariant=Invariant("shared", ("a", "a"))), "invariant"),
        (_truth(invariant=Invariant("own", ("a", "b"))), "invariant"),
    ],
)
def test_each_problem_is_named_and_refuses_a_judgement(truth: GroundTruth, code: str) -> None:
    assert code in truth.problems()
    with pytest.raises(TruthRefused) as refused:
        judge(truth, _observations())
    assert refused.value.rule == truth.problems()[0]


def test_equal_ground_truths_cannot_prove_content_invariance() -> None:
    truth = _truth(opens={"a": TRUTH.opens["a"], "b": TRUTH.opens["a"]})
    assert "invariant" in truth.problems()
    assert TRUTH.problems() == []


@pytest.mark.parametrize(
    "observations",
    [
        _observations()[:1],
        _observations() + _observations()[1:],
        [*_observations(), dataclasses.replace(_observations()[1], person="c")],
        _observations(a_listed_after=None),
        _observations(a_opened_after=None),
        _observations(b_digests={}),
    ],
)
def test_observations_without_one_for_each_person_are_refused(
    observations: list[PersonObservation],
) -> None:
    with pytest.raises(TruthRefused) as refused:
        judge(TRUTH, observations)
    assert refused.value.rule == "observations"


def test_from_json_reads_the_ground_truth_shape() -> None:
    assert TRUTH.opens == {
        "a": frozenset({"own", "shared", "lost"}),
        "b": frozenset({"exposed", "shared"}),
    }
    assert TRUTH.exposed == Exposure("exposed", "b", "a")
    assert TRUTH.revoked == Revocation("a", "lost")
    assert TRUTH.invariant == Invariant("shared", ("a", "b"))


@pytest.mark.parametrize(
    "raw",
    [
        {key: value for key, value in _RAW.items() if key != "revoked"},
        _RAW | {"notes": "unknown key"},
        _RAW | {"opens": "a,b"},
        _RAW | {"opens": {"a": "own"}},
        _RAW | {"opens": {"a": [1]}},
        _RAW | {"exposed": {"item": "exposed", "by": "b"}},
        _RAW | {"revoked": {"person": "a", "item": ["lost"]}},
        _RAW | {"invariant": {"item": "shared", "persons": ["a"]}},
        _RAW | {"invariant": {"item": "shared", "persons": "ab"}},
        ["opens"],
    ],
)
def test_from_json_refuses_any_other_shape(raw: object) -> None:
    with pytest.raises(TruthRefused) as refused:
        GroundTruth.from_json(raw)
    assert refused.value.rule == "shape"
