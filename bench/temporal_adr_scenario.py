"""The decision-timeline scenario of `temporal_adr_e2e.py`, and every expectation
its checks assert. No I/O: importing this module reads nothing.

Two architecture decision records define the same metric, one after the other:

  * ADR-01: `conversion_rate` is counted per session. Valid from 2026-09-01.
  * ADR-02: `conversion_rate` is counted per visitor. Approved 2026-10-28 and
    valid from 2026-11-01, the instant ADR-01 ends.

Three clocks meet here. The approval date is text in ADR-02's value. World time
is `valid_at` / `valid_to`, half-open `[valid_at, valid_to)`. Record time is the
server's clock: a write's `version` is its record stamp and a writer cannot set
it. So the two repository ingestions are modelled by their order, not by their
calendar dates: ingestion A writes ADR-01 open-ended, ingestion B (later) closes
ADR-01 at the handoff (in a text that says it ended) and writes ADR-02. A read
with `known_as_of` between the two stamps sees what Loom knew after A.

`CHECKS` is derived from `memory_version_as_of` and `triple_visible_as_of`
(`bench/temporal_assertions.py`), never written per surface;
`bench/test_temporal_adr_scenario.py` pins the table to the four axes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from bench.temporal_assertions import MemoryVersion, memory_version_as_of, triple_visible_as_of

AGENT = "adr-writer"
HANDOFF = "2026-11-01T00:00:00Z"
# `_status` makes a relation single-valued (`is_single_valued_relation`), so an
# ADR that opens its fact closes the previous one.
RELATION = "definition_status"
SUBJECT = "conversion_rate"
# The entity the co-occurrence (untyped) edges hang from.
UNTYPED_SEED = "conversion"
SEARCH_QUERY = "conversion_rate decision counted per"
# What a harness must wait between ingestions so the second one's stamp is later
# than the `between` instant, which is the first one's stamp plus one second.
INGESTION_GAP_S = 3.0


@dataclass(frozen=True)
class Adr:
    id: str
    key: str
    obj: str
    valid_at: str
    # The end after ingestion B; None while the record is open-ended.
    valid_to: str | None
    source_trace: str
    # The first ingestion that records it.
    ingestion: Literal["A", "B"]
    note: str = ""

    @property
    def value(self) -> str:
        return f"{self.id} decision{self.note}: {SUBJECT} is counted per {self.obj}"

    @property
    def closed_value(self) -> str:
        """The text once its end is recorded. `memory.bulk_set` skips a re-send of
        unchanged text as a restatement, so the record that ends a decision
        also says it ended."""
        if self.valid_to is None:
            return self.value
        return (
            f"{self.id} decision (ended {self.valid_to[:10]}): {SUBJECT} was counted per {self.obj}"
        )


ADRS: tuple[Adr, ...] = (
    Adr(
        id="ADR-01",
        key="adr-01",
        obj="session",
        valid_at="2026-09-01T00:00:00Z",
        valid_to=HANDOFF,
        source_trace="git:acme/analytics@3f9a1c2d4b6e:docs/adr/ADR-01.md",
        ingestion="A",
    ),
    Adr(
        id="ADR-02",
        key="adr-02",
        obj="visitor",
        valid_at=HANDOFF,
        valid_to=None,
        source_trace="git:acme/analytics@8c01e7a95f23:docs/adr/ADR-02.md",
        ingestion="B",
        note=" (approved 2026-10-28)",
    ),
)
BY_ID = {a.id: a for a in ADRS}
ADR_BY_KEY = {a.key: a.id for a in ADRS}
ADR_BY_OBJECT = {a.obj: a.id for a in ADRS}

MEMORY_SURFACES = ("memory.get", "memory.search", "memory.list")
FACTS_SURFACES = (
    "facts.list",
    "facts.traverse.typed",
    "facts.traverse.untyped",
    "facts.path.typed",
    "facts.path.untyped",
)
SURFACES = MEMORY_SURFACES + FACTS_SURFACES
# Surfaces whose items resolve to a source (the provenance axis).
SOURCE_SURFACES = ("memory.get", "memory.search", "facts.list")
# The facts ops refuse `known_as_of`; one per op is enough.
FACTS_REFUSALS = ("facts.list", "facts.traverse.typed", "facts.path.typed")

Knowledge = Literal["current", "between"]

FUTURE_EFFECTIVE = "future_effective"
DELAYED_INGESTION = "delayed_ingestion"
BOUNDARY = "half_open_boundary"
PROVENANCE = "provenance"
AXES = (FUTURE_EFFECTIVE, DELAYED_INGESTION, BOUNDARY, PROVENANCE)

# World instants, in reading order.
BEFORE_ANY_DECISION = "2026-08-31T23:59:59Z"
APPROVED_NOT_EFFECTIVE = "2026-10-30T12:00:00Z"
ONE_SECOND_BEFORE_HANDOFF = "2026-10-31T23:59:59Z"
AFTER_HANDOFF = "2026-11-02T00:00:00Z"


@dataclass(frozen=True)
class Check:
    axis: str
    surface: str
    as_of: str
    knowledge: Knowledge
    # ADR ids the surface returns, or, on the provenance axis, their source traces.
    expected: frozenset[str]
    # The surface must refuse the request; passing means it did.
    refused: bool = False
    # `expected` holds source traces, read from each answer's resolved source.
    by_source: bool = False


def ingestion_entries(ingestion: Literal["A", "B"]) -> list[dict[str, object]]:
    """The `memory.bulk_set` entries of one ingestion.

    Ingestion A holds ADR-01 open-ended. B re-sends ADR-01 in full with its
    `valid_to` (a re-send without `valid_at` or `source_trace` clears them) and
    adds ADR-02. `entities` give the untyped co-occurrence edges; `relations`
    give the typed facts."""
    return [
        _entry(a, closed=ingestion == "B") for a in ADRS if ingestion == "B" or a.ingestion == "A"
    ]


def final_entries() -> list[dict[str, object]]:
    """Both ADRs as one write, the state after ingestion B."""
    return [_entry(a, closed=True) for a in ADRS]


def _entry(adr: Adr, *, closed: bool) -> dict[str, object]:
    entry: dict[str, object] = {
        "memory_key": adr.key,
        "value": adr.closed_value if closed else adr.value,
        "valid_at": adr.valid_at,
        "entities": [UNTYPED_SEED, adr.obj],
        "relations": [[SUBJECT, RELATION, adr.obj]],
        "source_trace": adr.source_trace,
    }
    if closed and adr.valid_to is not None:
        entry["valid_to"] = adr.valid_to
    return entry


# Record stamps, symbolic: the order of the ingestions is all the oracle needs.
STAMP = {"A": 1, "B": 2}


def memory_versions(adr: Adr) -> list[MemoryVersion]:
    """Every version of `adr`'s key, as the two ingestions record them."""
    versions = [MemoryVersion(STAMP["A"], adr.valid_at, None)] if adr.ingestion == "A" else []
    versions.append(MemoryVersion(STAMP["B"], adr.valid_at, adr.valid_to))
    return versions


def expected_adrs(surface: str, as_of: str, knowledge: Knowledge) -> frozenset[str]:
    """The ADR ids `surface` returns at `as_of` for `knowledge`.

    The memory plane reads versions at the knowledge time; the facts plane holds
    the final interval of each fact and has no record time."""
    if surface in MEMORY_SURFACES:
        known = STAMP["A"] if knowledge == "between" else None
        return frozenset(
            a.id for a in ADRS if memory_version_as_of(memory_versions(a), as_of, known)
        )
    assert knowledge == "current", f"{surface} has no record time"
    return frozenset(a.id for a in ADRS if triple_visible_as_of(a.valid_at, a.valid_to, as_of))


def expected_sources(surface: str, as_of: str, knowledge: Knowledge) -> frozenset[str]:
    """The source traces of the ADRs `surface` returns: each ADR resolves to the
    file and commit of its own decision."""
    return frozenset(BY_ID[i].source_trace for i in expected_adrs(surface, as_of, knowledge))


def _checks() -> tuple[Check, ...]:
    rows: list[Check] = []

    def add(axis: str, surfaces: tuple[str, ...], as_of: str, knowledge: Knowledge) -> None:
        rows.extend(
            Check(axis, s, as_of, knowledge, expected_adrs(s, as_of, knowledge)) for s in surfaces
        )

    add(FUTURE_EFFECTIVE, SURFACES, APPROVED_NOT_EFFECTIVE, "current")
    add(DELAYED_INGESTION, MEMORY_SURFACES, AFTER_HANDOFF, "between")
    add(DELAYED_INGESTION, SURFACES, AFTER_HANDOFF, "current")
    rows.extend(
        Check(DELAYED_INGESTION, s, AFTER_HANDOFF, "between", frozenset(), refused=True)
        for s in FACTS_REFUSALS
    )
    for at in (ONE_SECOND_BEFORE_HANDOFF, HANDOFF):
        add(BOUNDARY, SURFACES, at, "current")
        rows.extend(
            Check(PROVENANCE, s, at, "current", expected_sources(s, at, "current"), by_source=True)
            for s in SOURCE_SURFACES
        )
    add(PROVENANCE, SURFACES, BEFORE_ANY_DECISION, "current")
    return tuple(rows)


CHECKS: tuple[Check, ...] = _checks()
