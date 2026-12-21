"""Whether an upstream lists each person only what that person may open: three probes and
a completeness flag over what each person's own credential listed and fetched, judged
against a ground truth stated from the upstream's own record of who may open each item.

The ground truth is never derived from a listing, which would prove a listing against
itself. An open under a person's credential never proves soundness either, because the
integration may open what another person exposed to it: an observation holds what was
listed and fetched, and nothing about what was opened before the revocation.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

PERSONS_MAX: Final = 8  # not a setting: the fixture persons one judgement compares
IDS_MAX: Final = 10_000  # not a setting: the ground-truth ids of one person
# A person's name, as a ground truth keys it and a recording names its directory.
PERSON_RE: Final = re.compile(r"^[a-z][a-z0-9_]{0,15}$")

Probe = Literal["soundness", "revocation", "content_invariance"]
Rule = Literal[
    "listed_exposed", "listed_denied", "revoked_listed", "revoked_opened", "content_differs"
]

_NONE: Final[frozenset[str]] = frozenset()


class TruthRefused(ValueError):
    """A ground truth, or a set of observations, that no verdict can be judged from. `rule`
    names what it breaks: `shape`, `observations` or a code of `GroundTruth.problems`."""

    def __init__(self, rule: str) -> None:
        super().__init__(rule)
        self.rule = rule


@dataclass(frozen=True, slots=True)
class Exposure:
    item: str  # exposed to the integration by `by`
    by: str
    denied: str  # a person the ground truth does not let open `item`


@dataclass(frozen=True, slots=True)
class Revocation:
    person: str
    item: str  # open to `person` before the revocation, removed before the second epoch


@dataclass(frozen=True, slots=True)
class Invariant:
    item: str
    persons: tuple[str, str]  # both open `item`; their ground truths differ


@dataclass(frozen=True, slots=True)
class GroundTruth:
    opens: Mapping[str, frozenset[str]]  # person -> the ids the upstream lets them open
    exposed: Exposure
    revoked: Revocation
    invariant: Invariant

    def problems(self) -> list[str]:
        """Each rule the ground truth breaks, as a code; empty when it is consistent."""
        opens, exposed, revoked = self.opens, self.exposed, self.revoked
        item, (first, second) = self.invariant.item, self.invariant.persons
        broken = {
            "persons": not 2 <= len(opens) <= PERSONS_MAX,
            "person_name": any(PERSON_RE.fullmatch(person) is None for person in opens),
            "too_many_ids": any(len(ids) > IDS_MAX for ids in opens.values()),
            "exposed_by": exposed.by == exposed.denied
            or exposed.item not in opens.get(exposed.by, _NONE),
            # The denied person is one of the persons, so their listing is observed.
            "exposed_denied": exposed.denied not in opens or exposed.item in opens[exposed.denied],
            "revoked": revoked.item not in opens.get(revoked.person, _NONE),
            "invariant": first == second
            or item not in opens.get(first, _NONE)
            or item not in opens.get(second, _NONE)
            or opens[first] == opens[second],
        }
        return [code for code, breaks in broken.items() if breaks]

    @classmethod
    def from_json(cls, obj: object) -> GroundTruth:
        """The ground truth `ground_truth.json` holds: `{"opens": {"<person>": ["<id>",
        ...]}, "exposed": {"item", "by", "denied"}, "revoked": {"person", "item"},
        "invariant": {"item", "persons": ["<a>", "<b>"]}}`. A missing or unknown key, or
        a value of another type, is `TruthRefused("shape")`."""
        top = _keys(obj, "opens", "exposed", "revoked", "invariant")
        opens = top["opens"]
        if not isinstance(opens, dict):
            raise TruthRefused("shape")
        exposed = _keys(top["exposed"], "item", "by", "denied")
        revoked = _keys(top["revoked"], "person", "item")
        invariant = _keys(top["invariant"], "item", "persons")
        persons = invariant["persons"]
        if not isinstance(persons, list) or len(persons) != 2:
            raise TruthRefused("shape")
        return cls(
            opens={person: frozenset(_texts(ids)) for person, ids in opens.items()},
            exposed=Exposure(
                _text(exposed["item"]), _text(exposed["by"]), _text(exposed["denied"])
            ),
            revoked=Revocation(_text(revoked["person"]), _text(revoked["item"])),
            invariant=Invariant(_text(invariant["item"]), (_text(persons[0]), _text(persons[1]))),
        )


@dataclass(frozen=True, slots=True)
class PersonObservation:
    person: str
    listed: frozenset[str]  # the full walk under the person's credential, before the revocation
    complete: bool  # the walk ended complete
    complete_after_error: bool  # a walk with a page error still ended complete
    listed_after: frozenset[str] | None = None  # after the revocation, the revoked person only
    opened_after: Literal["refused", "opened"] | None = None
    digests: Mapping[str, str] = field(default_factory=dict)  # item -> SHA-256 of its content


@dataclass(frozen=True, slots=True)
class Verdict:
    outcome: Literal["proven", "failed"]
    probe: Probe | None
    rule: Rule | None
    enumeration_complete: bool

    @property
    def reason(self) -> str:
        """`<probe>:<rule>` of a failure, empty when proven."""
        return f"{self.probe}:{self.rule}" if self.probe else ""


def judge(truth: GroundTruth, observations: Sequence[PersonObservation]) -> Verdict:
    """The verdict of soundness, revocation and content invariance, in that order, the first
    failure winning. `enumeration_complete` is computed whatever the outcome: every walk
    ended complete, none only after a page error, and each listing equals its person's
    ground truth.

    Raises `TruthRefused` for the first problem of the ground truth, and with
    `observations` unless each person has exactly one observation, the revoked person's
    holds what was listed and opened after the revocation, and both invariant persons'
    hold the item's digest."""
    if problems := truth.problems():
        raise TruthRefused(problems[0])
    seen = {observation.person: observation for observation in observations}
    revoked = seen.get(truth.revoked.person)
    item = truth.invariant.item
    if (
        len(seen) != len(observations)
        or seen.keys() != truth.opens.keys()
        or revoked is None
        or revoked.listed_after is None
        or revoked.opened_after is None
        or any(item not in seen[person].digests for person in truth.invariant.persons)
    ):
        raise TruthRefused("observations")
    complete = all(
        o.complete and not o.complete_after_error and o.listed == truth.opens[o.person]
        for o in observations
    )
    exposed = truth.exposed
    first, second = (seen[person].digests[item] for person in truth.invariant.persons)
    failure: tuple[Probe, Rule] | None = None
    if exposed.item in seen[exposed.denied].listed:
        failure = ("soundness", "listed_exposed")
    elif any(o.listed - truth.opens[o.person] for o in observations):
        failure = ("soundness", "listed_denied")
    elif truth.revoked.item in revoked.listed_after:
        failure = ("revocation", "revoked_listed")
    elif revoked.opened_after == "opened":
        failure = ("revocation", "revoked_opened")
    elif first != second:
        # A part only one person opens that the kind composes as its own item leaves the
        # item's own content equal, so composition passes.
        failure = ("content_invariance", "content_differs")
    if failure is None:
        return Verdict("proven", None, None, complete)
    return Verdict("failed", *failure, complete)


def _keys(value: object, *keys: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise TruthRefused("shape")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TruthRefused("shape")
    return value


def _texts(value: object) -> list[str]:
    if not isinstance(value, list):
        raise TruthRefused("shape")
    return [_text(item) for item in value]
