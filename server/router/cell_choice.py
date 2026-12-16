"""Which cell the router's org create places a new org on (docs/architecture/cells.md,
"Where new orgs go"). Pure rules over the cells' rows, with no I/O: `orgs.create` reads the
rows, judges each, and locks the chosen one."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any


def signs_in_through_idp(row: Mapping[str, Any]) -> bool:
    """Whether the cell's registered pair, current or next, names an OIDC issuer: its
    people sign in through its own IdP application, which admits only the people assigned
    to that cell. The router stores only a readable pair (`fingerprints.readable`)."""
    return any(
        value is not None and value["fields"].get("oidc_issuer")
        for value in (row["current_fp"], row["next_fp"])
    )


def eligible[R: Mapping[str, Any]](first: R, later: Sequence[R], *, any_cell: bool) -> list[R]:
    """The cells a create may place on: the first cell, and each later cell when the
    create says the first cell hands out the placed cell's host (`any_cell`) and neither
    the first cell nor that cell signs in through an IdP. The owner of a created org
    redeems its claim and signs in at the placed cell by that cell's method, which only a
    password sign-in on both cells admits."""
    if not any_cell or signs_in_through_idp(first):
        return [first]
    return [first, *(row for row in later if not signs_in_through_idp(row))]


def ranked(open_cells: Sequence[Mapping[str, Any]]) -> list[str]:
    """The names of `open_cells`, cells that may take one more org, best first: the lowest
    placed / limit, ties to the lowest name. A cell with no placements_max counts the
    largest limit among them, so it shares new orgs with the limited cells by room and
    takes the rest once they fill; with no limit anywhere the fewest placements win."""
    limits = [row["placements_max"] for row in open_cells if row["placements_max"] is not None]
    largest = max(limits, default=1)

    def room(row: Mapping[str, Any]) -> tuple[Fraction, str]:
        limit = row["placements_max"] if row["placements_max"] is not None else largest
        return Fraction(row["placed"], limit), row["cell"]

    return [row["cell"] for row in sorted(open_cells, key=room)]
