"""A report as the curator's `assist` pass reads it: a missing-knowledge report as a
question, and the words of a report about a fact.

A `missing` report with no target says the namespace holds no answer to its writer's
question. While it is `open` or `taken` the pass may draft an answer to it from a shared
document. An `incorrect` or `outdated` report names a fact, and while it is open the
pass may prepare a correction of that fact. The pass reads the reports through the
functions here and nothing else of the report plane: one statement a pass for the
questions, one point read before a draft is stored, and one statement a pass for the
words of the reports about facts (docs/architecture/knowledge-reports.md).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from server.knowledge.domain.reports import OPEN_STATES
from server.knowledge.store import reports as store

# What `still_open` answers of a report.
OPEN = "open"
CLOSED = "closed"
GONE = "gone"
# The states a report can still get a drafted answer in. `needs_evidence` waits for its
# reporter, and a final state is decided.
_DRAFTABLE_STATES = ("open", "taken")


@dataclass(frozen=True, slots=True)
class ReportQuestion:
    """One open missing-knowledge report, as the pass reads it."""

    report_id: str
    # The reporter's words, whole.
    problem: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ReportWords:
    """One open report, as the correction step reads it."""

    report_id: str
    kind: str
    # The reporter's words, whole.
    problem: str
    version: int
    created_at: datetime


async def report_words(org: str, namespace: str, report_ids: list[str]) -> dict[str, ReportWords]:
    """The reports among `report_ids` that are still open (`OPEN_STATES`), by id, from
    one statement. A report that is gone, or closed since its id was listed, is absent."""
    rows = await store.latest_many(org, namespace, report_ids)
    return {
        str(r["report_id"]): ReportWords(
            str(r["report_id"]),
            str(r["kind"]),
            str(r["problem"]),
            int(r["version"]),
            r["created_at"],
        )
        for r in rows
        if r["state"] in OPEN_STATES
    }


async def open_missing_questions(
    org: str, namespace: str, day: date, limit: int
) -> list[ReportQuestion]:
    """Up to `limit` of the namespace's open missing-knowledge reports, oldest filed
    first. Which ones a namespace with more than `limit` gives changes with `day`
    (`store.open_missing`)."""
    rows = await store.open_missing(org, namespace, day, limit)
    return [ReportQuestion(str(r["report_id"]), str(r["problem"]), r["created_at"]) for r in rows]


async def still_open(org: str, namespace: str, report_id: str) -> str:
    """Whether the report can still get a drafted answer: `gone` when no row is held,
    `open` for a `missing` report with no target that is `open` or `taken`, else
    `closed`."""
    row = await store.latest(org, namespace, report_id)
    if row is None:
        return GONE
    waiting = row["kind"] == "missing" and not row["target_kind"]
    return OPEN if waiting and row["state"] in _DRAFTABLE_STATES else CLOSED
