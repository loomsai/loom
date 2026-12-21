"""The mode ladder: what a data set's proven words, its terms and its admin's choice let it
serve (docs/architecture/source-contract.md#modes), and the state of each of its four
clocks. Pure: no I/O and no settings."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Literal

from server.knowledge.domain.source_contract import (
    WORDS,
    Capabilities,
    ClockName,
    DataSet,
    Terms,
    Word,
)

RungName = Literal["none", "live", "cache", "rolling", "index", "delegated"]
# The ladder, lowest first; `delegated` is reserved and on no rung of it.
ORDER: tuple[RungName, ...] = ("none", "live", "cache", "rolling", "index")
_RANK: Mapping[RungName, int] = MappingProxyType({name: i for i, name in enumerate(ORDER)})
COPY_RUNGS: frozenset[RungName] = frozenset({"cache", "rolling", "index"})  # rungs that keep copies


@dataclass(frozen=True, slots=True)
class Rung:
    name: RungName
    days: int | None = None  # rolling(N); None: no bound from this ceiling
    ttl_s: int | None = None  # cache(ttl); None: no bound from this ceiling

    def __str__(self) -> str:
        """`rolling(30)`, `cache(600s)` or the bare name."""
        if self.days is not None:
            return f"{self.name}({self.days})"
        if self.ttl_s is not None:
            return f"{self.name}({self.ttl_s}s)"
        return self.name


def _key(rung: Rung) -> tuple[int, float, float]:
    """Rank, then the tighter rolling window or cache TTL is lower."""
    return (_RANK[rung.name], rung.days or math.inf, rung.ttl_s or math.inf)


# The words each rung relies on; any one alternative set suffices.
REQUIRES: Mapping[RungName, tuple[frozenset[Word], ...]] = MappingProxyType(
    {
        "none": (frozenset(),),
        "live": (frozenset({"live_ops"}),),
        "cache": (frozenset({"live_ops"}),),
        "rolling": (frozenset({"listing"}),),
        "index": (
            frozenset({"listing", "list_changes", "removal_evidence"}),
            frozenset({"listing", "list_changes", "complete_enumeration"}),
        ),
    }
)


def required(
    rung: RungName, *, team_namespace: bool, permissioned: bool
) -> tuple[frozenset[Word], ...]:
    """REQUIRES[rung], each alternative with `service_auth` for index and rolling on a
    team credential and `document_permissions` for a copy rung over permissioned items."""
    extra: set[Word] = set()
    if team_namespace and rung in ("index", "rolling"):
        extra.add("service_auth")
    if permissioned and rung in COPY_RUNGS:
        extra.add("document_permissions")
    return tuple(alt | extra for alt in REQUIRES[rung])


def _held(caps: Capabilities, data_set: DataSet) -> frozenset[Word]:
    """The words the data set declares and the source proved."""
    return frozenset(word for word in data_set.declared if caps.proven(word))


def _missing(
    rung: RungName, held: frozenset[Word], *, team_namespace: bool, permissioned: bool
) -> tuple[Word, ...]:
    """The unproven words of the rung's cheapest alternative, in WORDS order; () when one
    alternative holds."""
    alternatives = required(rung, team_namespace=team_namespace, permissioned=permissioned)
    cheapest = min((alt - held for alt in alternatives), key=len)
    return tuple(word for word in WORDS if word in cheapest)


def provable(
    caps: Capabilities, data_set: DataSet, *, team_namespace: bool, permissioned: bool
) -> frozenset[RungName]:
    """The rungs whose words, in one alternative, are all declared by the data set and
    proven. `none` is always provable."""
    held = _held(caps, data_set)
    return frozenset(
        rung
        for rung in ORDER
        if any(
            alt <= held
            for alt in required(rung, team_namespace=team_namespace, permissioned=permissioned)
        )
    )


def _ceiling(rungs: Iterable[RungName]) -> Rung:
    """The highest of the rungs."""
    return Rung(max(rungs, key=_RANK.__getitem__))


@dataclass(frozen=True, slots=True)
class Mode:
    computed: Rung
    capability_ceiling: Rung
    terms_ceiling: Rung
    admin_choice: Rung | None
    # The unproven words of the cheapest way one rung above the capability ceiling;
    # () at `index`.
    missing: tuple[Word, ...]


class ModeNotBuilt(ValueError):
    """`delegated`: a reserved rung no build serves."""


class RungUnproven(ValueError):
    def __init__(self, rung: RungName, missing: tuple[Word, ...]) -> None:
        super().__init__(f"{rung} needs {', '.join(missing)} proven")
        self.rung, self.missing = rung, missing


class RungAboveCeiling(ValueError):
    def __init__(self, rung: Rung, ceiling: Rung) -> None:
        super().__init__(f"{rung} is above the source's ceiling, {ceiling}")
        self.rung, self.ceiling = rung, ceiling


def capability_ceiling(
    caps: Capabilities, data_set: DataSet, *, team_namespace: bool, permissioned: bool
) -> Rung:
    return _ceiling(
        provable(caps, data_set, team_namespace=team_namespace, permissioned=permissioned)
    )


def terms_ceiling(terms: Terms) -> Rung:
    if terms.storage == "forbidden":
        return Rung("live")
    if terms.storage == "bounded":
        return Rung("rolling", days=max(1, terms.bounded_days))
    return Rung("index")


def mode_for(
    capability: Rung,
    terms: Rung,
    admin: Rung | None,
    *,
    provable_rungs: frozenset[RungName],
) -> Rung:
    """The lowest of the three; when it is not provable, the highest provable rung below
    it, ending at `none`. Terms that forbid copies give `live`, which needs `live_ops`:
    without it the data set serves nothing rather than a copy the terms forbid. An admin's
    choice off the ladder, such as a stored `delegated`, cannot be ranked against the
    other two and reads as `none`, so it never serves more than the admin chose."""
    if admin is not None and admin.name not in _RANK:
        admin = Rung("none")
    lowest = min((r for r in (capability, terms, admin) if r is not None), key=_key)
    if lowest.name in provable_rungs:
        return lowest
    below = [n for n in ORDER if _RANK[n] < _RANK[lowest.name] and n in provable_rungs]
    return Rung(below[-1] if below else "none")


def mode(
    caps: Capabilities,
    data_set: DataSet,
    terms: Terms,
    admin: Rung | None,
    *,
    team_namespace: bool,
    permissioned: bool,
) -> Mode:
    """Every ceiling and the computed rung of one data set."""
    rungs = provable(caps, data_set, team_namespace=team_namespace, permissioned=permissioned)
    capability = _ceiling(rungs)
    by_terms = terms_ceiling(terms)
    above = _RANK[capability.name] + 1
    held = _held(caps, data_set)
    missing = (
        _missing(ORDER[above], held, team_namespace=team_namespace, permissioned=permissioned)
        if above < len(ORDER)
        else ()
    )
    return Mode(
        computed=mode_for(capability, by_terms, admin, provable_rungs=rungs),
        capability_ceiling=capability,
        terms_ceiling=by_terms,
        admin_choice=admin,
        missing=missing,
    )


def check_choice(
    choice: Rung,
    ceiling: Rung,
    caps: Capabilities,
    data_set: DataSet,
    *,
    team_namespace: bool,
    permissioned: bool,
) -> None:
    """ModeNotBuilt for `delegated`; RungUnproven naming the cheapest alternative's
    unproven words; RungAboveCeiling when the choice is above `ceiling` (the lower of the
    capability and terms ceilings) in the order `mode_for` uses: on the ceiling's rung, a
    longer rolling window or cache TTL than the ceiling's, or none, is above it. A kept
    choice is therefore always provable and computes as itself."""
    if choice.name not in _RANK:  # a reserved rung on no step of the ladder
        raise ModeNotBuilt(f"{choice.name} is not built")
    held = _held(caps, data_set)
    missing = _missing(choice.name, held, team_namespace=team_namespace, permissioned=permissioned)
    if missing:
        raise RungUnproven(choice.name, missing)
    if _key(choice) > _key(ceiling):
        raise RungAboveCeiling(choice, ceiling)


QualityTier = Literal[
    "indexed_mirrored", "indexed_namespace", "rolling", "cached", "live", "fetch_only"
]
_TIERS: Mapping[RungName, QualityTier] = MappingProxyType(
    {"rolling": "rolling", "cache": "cached", "live": "live"}
)


def quality_tier(mode: Rung, *, mirrored: bool, fetchable: bool) -> QualityTier | None:
    """index: indexed_mirrored or indexed_namespace; rolling, cache and live map to their
    tier; none: fetch_only when an address can be fetched, else None."""
    if mode.name == "index":
        return "indexed_mirrored" if mirrored else "indexed_namespace"
    if mode.name == "none":
        return "fetch_only" if fetchable else None
    return _TIERS.get(mode.name)


ClockState = Literal["current", "behind", "withheld", "not_applicable"]
DeletionAction = Literal["flag", "withhold"]
CLOCK_SKEW_S = 300  # not a setting: an `at` further ahead than this is unreadable


@dataclass(frozen=True, slots=True)
class Clock:
    at: datetime | None  # the evidence's time; None when it could not be read
    bound_s: int
    state: ClockState


@dataclass(frozen=True, slots=True)
class Clocks:
    content: Clock
    permissions: Clock
    discoverability: Clock
    deletion: Clock


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)  # ClickHouse reads naive UTC


def _within(at: datetime | None, bound_s: int, now: datetime) -> bool:
    if at is None or bound_s <= 0:
        return False  # unreadable, or no usable bound: fail closed
    age = (_utc(now) - _utc(at)).total_seconds()
    return -CLOCK_SKEW_S <= age <= bound_s


def clock_state(
    name: ClockName,
    at: datetime | None,
    bound_s: int,
    now: datetime,
    *,
    applies: bool,
    deletion_action: DeletionAction,
    always_withhold: bool,
) -> ClockState:
    """`current` within the bound. Past it, or unreadable: content is `behind`;
    permissions and discoverability are `withheld`; deletion is `withheld` for copies that
    always withhold (a mirror's, a worker's) or under `withhold`, else `behind`."""
    if not applies:
        return "not_applicable"
    if _within(at, bound_s, now):
        return "current"
    if name == "content":
        return "behind"
    if name in ("permissions", "discoverability"):
        return "withheld"
    return "withheld" if always_withhold or deletion_action == "withhold" else "behind"


def deletion_incident(at: datetime | None, bound_s: int, now: datetime) -> bool:
    """Past twice the deletion bound, or unreadable: a namespace-wide source's incident."""
    return not _within(at, 2 * bound_s, now)
