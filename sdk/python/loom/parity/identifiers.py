"""The whole-identifier rule, the decoy test and the identifier verdict: one copy, which the
parity replay and every other identifier gate read.

An identifier matches a text when it occurs there, in any letter case, with no identifier
character touching it on either side. A text holds it as a decoy when it occurs only
inside a longer identifier (`x-ab-12` inside `x-ab-123`). A query is reduced to an
`IdentifierCase` of addresses and ranks as soon as it is measured, so no text outlives
its query; the verdict reads only cases.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from loom.parity.measures import mean
from loom.parity.thresholds import DECOYS_MAX, IDENTIFIER_RECALL_MIN

Outcome = Literal["pass", "fail", "not_applicable"]


def _ident_char(text: str, i: int) -> bool:
    """ASCII letters, digits, `_` and `-`; `.` and `:` only when a letter or digit follows."""
    c = text[i]
    if c.isascii() and (c.isalnum() or c in "_-"):
        return True
    if c in ".:" and i + 1 < len(text):
        n = text[i + 1]
        return n.isascii() and n.isalnum()
    return False


def whole_identifier_match(text: str, identifier: str) -> bool:
    """Case-insensitive; an occurrence counts when no identifier character touches it."""
    t, ident = text.lower(), identifier.lower()
    if not ident:
        return False
    at = t.find(ident)
    while at != -1:
        end = at + len(ident)
        if (at == 0 or not _ident_char(t, at - 1)) and (end == len(t) or not _ident_char(t, end)):
            return True
        at = t.find(ident, at + 1)
    return False


def is_decoy(text: str, identifier: str) -> bool:
    """The text holds the identifier only inside a longer identifier."""
    return (
        bool(identifier)
        and identifier.lower() in text.lower()
        and not whole_identifier_match(text, identifier)
    )


@dataclass(frozen=True, slots=True)
class IdentifierCase:
    """One query's identifier outcome. It holds addresses and ranks, never text."""

    query_id: str
    # |E ∩ G| / |E|; None when E is empty.
    recall: float | None
    # (rank in E, address) of each expected document not found.
    misses: tuple[tuple[int, str], ...]
    # (rank in G, or 0 for a citation, address, index of the identifier).
    decoys: tuple[tuple[int, str, int], ...]


@dataclass(frozen=True, slots=True)
class CellVerdict:
    # "<principal>/<class>" in the replay.
    cell: str
    # Cases with a recall.
    measured: int
    # The mean recall over the measured cases.
    recall: float | None
    verdict: Outcome


@dataclass(frozen=True, slots=True)
class IdentifierVerdict:
    verdict: Outcome
    # Sorted by cell.
    cells: tuple[CellVerdict, ...]
    # Every decoy of every case, gated or not.
    decoys: int
    decoys_gated: bool


def identifier_case(
    query_id: str,
    identifiers: Sequence[str],
    expected: Sequence[str],
    got: Sequence[tuple[str, str]],
    *,
    cited: Sequence[tuple[str, str]] = (),
) -> IdentifierCase:
    """`expected` (E): the baseline's documents still upstream, in rank order, already cut
    at k. `got` (G): Loom's documents in rank order, cut at k, each with the text it
    returned. `cited`: texts the decoy test also reads (an answer's citations); they never
    count as found. A decoy is an entry of G or `cited` outside E whose text holds an
    identifier only inside a longer one (`is_decoy`). The texts are read here and kept
    nowhere."""
    wanted = set(expected)
    found = {address for address, _ in got}
    misses = tuple((rank, a) for rank, a in enumerate(expected, 1) if a not in found)
    ranked = [(rank, a, text) for rank, (a, text) in enumerate(got, 1)]
    decoys = tuple(
        (rank, address, i)
        for rank, address, text in (*ranked, *((0, a, text) for a, text in cited))
        if address not in wanted
        for i, identifier in enumerate(identifiers)
        if is_decoy(text, identifier)
    )
    recall = (len(expected) - len(misses)) / len(expected) if expected else None
    return IdentifierCase(query_id, recall, misses, decoys)


def identifier_verdict(
    cells: Mapping[str, Sequence[IdentifierCase]], *, gate_decoys: bool
) -> IdentifierVerdict:
    """A cell with no measured case is not_applicable. A measured cell passes when its mean
    recall is at least IDENTIFIER_RECALL_MIN. Decoys are always counted and listed; they fail
    the verdict only when `gate_decoys` and their number is over DECOYS_MAX. The verdict fails
    when a cell or the decoy gate fails, is not_applicable when every cell is and the decoy
    gate did not fail, and passes otherwise."""
    judged = []
    for cell in sorted(cells):
        recalls = [c.recall for c in cells[cell] if c.recall is not None]
        recall = mean(recalls)
        outcome: Outcome = (
            "not_applicable"
            if recall is None
            else "pass"
            if recall >= IDENTIFIER_RECALL_MIN
            else "fail"
        )
        judged.append(CellVerdict(cell, len(recalls), recall, outcome))
    decoys = sum(len(c.decoys) for cases in cells.values() for c in cases)
    outcomes = {c.verdict for c in judged}
    verdict: Outcome
    if "fail" in outcomes or (gate_decoys and decoys > DECOYS_MAX):
        verdict = "fail"
    elif outcomes <= {"not_applicable"}:
        verdict = "not_applicable"
    else:
        verdict = "pass"
    return IdentifierVerdict(verdict, tuple(judged), decoys, gate_decoys)
