"""The figures of the labelled proposal set (`tests/fixtures/proposal_triage_set.json`),
computed from its labels, and the same figures read back from
docs/benchmarks/proposal-triage-set.md.

`table` counts what `tests/integration/test_proposal_triage_set.py` counts for the plan
and the first decision of a run. The calls sent again and the calls after a correction are
not counted, and neither is a listing read to check what another person is served. The
unit test compares the page with the table of the fixture; the integration test compares
a run with the table of the cases it ran.

`recommendation_rows` is the table of the set's `recommendations`, the cases of a
recommendation that follows its inputs: one row a case, read back from the same page by
`read_recommendations`."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

BATCH, ONE_KEY = "batch", "one key per call"
HEADINGS = (
    "## Calls per route",
    "## Keys decided per decide call",
    "## Undecided keys by code",
)

RECOMMENDATIONS = "## A recommendation follows its inputs"
# What each `change` of a recommendation case is, in the words of the page.
CHANGES = {
    "edit": "the writer proposes other text under the key",
    "guide": "the namespace's guide gets a new revision",
    "none": "nothing",
    "reader": "a person who cannot read the cited conversation lists the proposal",
}

Route = tuple[str, int, int, int, int, int]  # name, calls, list, read, decide, keys decided
Decide = tuple[str, str, int, int]  # sent by, decision, keys decided, keys sent
# Case, what changes, what the answer says, model calls after the change.
Recommendation = tuple[str, str, str, int]


@dataclass(frozen=True)
class Table:
    # The batch route, then one key per call.
    routes: tuple[Route, ...]
    # Each decide call of the batch route, in the order the calls are sent.
    decides: tuple[Decide, ...]
    # Each code an undecided key answers, with the number of keys, sorted by code.
    undecided: dict[str, int]


def _decided(case: Mapping[str, Any]) -> bool:
    return "http" not in case and case["code"] == ""


def table(cases: Sequence[Mapping[str, Any]]) -> Table:
    """The table of `cases`.

    A route makes one listing (the batch route: the whole queue) or one a case, one full
    read of each case whose `hash` is `read`, and its decide calls. The batch route sends
    one decide call for each distinct `(by, decision)`, in the order the pairs first
    appear; the other route sends one a case. A case is decided when it carries no `http`
    and an empty `code`. A batch call any of whose cases carries `http` is refused whole
    and decides none of its keys. A case with `http` counts as undecided under its
    `code`, the code of the refusal."""
    calls: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for case in cases:
        calls.setdefault((case["by"], case["decision"]), []).append(case)
    decides = tuple(
        (
            by,
            decision,
            0 if any("http" in case for case in sent) else sum(map(_decided, sent)),
            len(sent),
        )
        for (by, decision), sent in calls.items()
    )
    read = sum(case["hash"] == "read" for case in cases)

    def route(name: str, listed: int, decide: int, decided: int) -> Route:
        return (name, listed + read + decide, listed, read, decide, decided)

    return Table(
        routes=(
            route(BATCH, 1, len(decides), sum(done for _, _, done, _ in decides)),
            route(ONE_KEY, len(cases), len(cases), sum(map(_decided, cases))),
        ),
        decides=decides,
        undecided=dict(sorted(Counter(case["code"] for case in cases if case["code"]).items())),
    )


def _rows(text: str, heading: str, columns: int) -> list[list[str]]:
    """The cells of each row of the table under the heading line `heading`, up to the
    next heading, with the code marks around a cell removed."""
    marker = f"\n{heading}\n"
    if marker not in text:
        raise ValueError(f"no {heading!r} heading")
    section = re.split(r"\n#{2,} ", text.split(marker, 1)[1], maxsplit=1)[0]
    lines = [line.strip() for line in section.splitlines() if line.strip().startswith("|")]
    rows = [[cell.strip().strip("`") for cell in line.strip("|").split("|")] for line in lines[2:]]
    if not rows:
        raise ValueError(f"no rows under {heading!r}")
    for row in rows:
        if len(row) != columns:
            raise ValueError(f"not a row of {columns} cells under {heading!r}: {row}")
    return rows


def _counts(cells: Sequence[str], heading: str) -> tuple[int, ...]:
    for cell in cells:
        if not re.fullmatch(r"\d+", cell):
            raise ValueError(f"not a count under {heading!r}: {cell!r}")
    return tuple(int(cell) for cell in cells)


def _unique(rows: list[list[str]], width: int, heading: str) -> None:
    """Refuses two rows with one key, the first `width` cells."""
    keys = [tuple(row[:width]) for row in rows]
    if len(set(keys)) != len(keys):
        raise ValueError(f"a repeated row under {heading!r}")


def read_page(text: str) -> Table:
    """The three tables of the results page. A missing heading, a row with another number
    of cells, a count that is not an integer or a repeated key is a ValueError: a row
    skipped would go unchecked while the page still shows it."""
    by_route, by_call, by_code = HEADINGS
    routes: list[Route] = []
    for row in (found := _rows(text, by_route, 6)):
        calls, listed, read, decide, decided = _counts(row[1:], by_route)
        routes.append((row[0], calls, listed, read, decide, decided))
    _unique(found, 1, by_route)
    decides: list[Decide] = []
    for row in (found := _rows(text, by_call, 4)):
        done, sent = _counts(row[2:], by_call)
        decides.append((row[0], row[1], done, sent))
    _unique(found, 2, by_call)
    undecided: dict[str, int] = {}
    for row in (found := _rows(text, by_code, 2)):
        (undecided[row[0]],) = _counts(row[1:], by_code)
    _unique(found, 1, by_code)
    return Table(routes=tuple(routes), decides=tuple(decides), undecided=undecided)


def _says(expect: Mapping[str, Any]) -> str:
    """What a recommendation case's `expect` says of the answer, without `calls`."""
    said = []
    if "withheld" in expect:
        said.append(f"no verdict, withheld as {expect['withheld']}")
    if expect.get("served"):
        said.append("the stored verdict")
    if "source_state" in expect:
        said.append(f"source {expect['source_state']} with {expect['refs']} references")
    if "advice" in expect:
        said.append(f"advice {expect['advice'] or 'empty'}")
    if "advice_reason" in expect:
        said.append(f"reason {expect['advice_reason']}")
    if "set_aside" in expect:
        said.append(f"{expect['set_aside']} graded runs set aside")
    return "; ".join(said)


def recommendation_rows(labelled: Mapping[str, Any]) -> list[Recommendation]:
    """One row for each case of the set's `recommendations`, in the set's order: its id,
    what changes, what the answer says after the change and the model calls made after
    it. A `change` the page has no words for is a KeyError."""
    return [
        (case["id"], CHANGES[case["change"]], _says(case["expect"]), case["expect"]["calls"])
        for case in labelled["recommendations"]
    ]


def read_recommendations(text: str) -> list[Recommendation]:
    """The rows of the results page under `RECOMMENDATIONS`, with the code marks of a
    cell removed. A missing heading, a row with another number of cells, a count that is
    not an integer or a repeated case is a ValueError."""
    found = _rows(text, RECOMMENDATIONS, 4)
    _unique(found, 1, RECOMMENDATIONS)
    return [
        (row[0], row[1], row[2].replace("`", ""), *_counts(row[3:], RECOMMENDATIONS))
        for row in found
    ]
