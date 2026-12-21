"""A namespace's open problem reports as other parts of the server read them: how many
wait, by kind and since when, and which memory rows and documents they are about.

Open is `OPEN_STATES`. Each function is one statement of `server/knowledge/store/reports.py`
and keeps nothing; the target read then asks the document store which of the reported
addresses the namespace holds a document at. Neither authorizes anybody: the caller has
authorized its own caller for the `(org, namespace)` it passes. Neither catches a failed
read: what the client raises reaches the caller, which then says the answer is
unavailable, never zero. The answers hold counts, a time, report ids, keys and identity
tuples, and no word of a report.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.ch_params import chunks
from server.knowledge.app import copy_freshness
from server.knowledge.store import documents as documents_store
from server.knowledge.store import reports as store


@dataclass(frozen=True, slots=True)
class OpenReportCounts:
    """The open reports of a namespace by kind, removal requests (`remove`) included, and
    when the oldest was filed: the stored time, a naive datetime in UTC, None when no
    report is open."""

    missing: int
    incorrect: int
    outdated: int
    remove: int
    oldest_at: datetime | None

    @property
    def total(self) -> int:
        return self.missing + self.incorrect + self.outdated + self.remove


@dataclass(frozen=True, slots=True)
class ReportedTarget:
    """A memory row or a document with an open `incorrect` or `outdated` report: how many
    (`reports`) and the newest one's id. A memory is one row identity; a document's three
    identity fields are ''. A document read in a mirrored copy is `mirrored` and has no
    `key`: its address is served only to a reader of that copy, and no reader is known here.
    The address of the namespace's own document is the stored one, and `held` says
    whether the namespace holds a document there that a read serves, a deleted one
    included: an address with `held` false is one a caller shows nobody. `held` is false
    for a memory and for a mirrored copy."""

    kind: str
    key: str
    agent: str
    user_id: str
    session_id: str
    reports: int
    newest_report_id: str
    mirrored: bool
    held: bool = False


@dataclass(frozen=True, slots=True)
class ReportedTargets:
    """The reported targets, most reports first, and whether the answer leaves some out."""

    targets: tuple[ReportedTarget, ...]
    filled: bool


async def open_report_counts(org: str, namespace: str) -> OpenReportCounts:
    """The namespace's open reports by kind. A namespace with no report, or one that does
    not exist, answers zeros and no time."""
    row = await store.open_counts(org, namespace)
    return OpenReportCounts(
        missing=int(row["missing"]),
        incorrect=int(row["incorrect"]),
        outdated=int(row["outdated"]),
        remove=int(row["remove"]),
        oldest_at=row["oldest_at"],
    )


def _target(row: dict[str, Any], held: set[str]) -> ReportedTarget:
    kind, key, mirrored = str(row["target_kind"]), str(row["shown_key"]), bool(row["mirrored"])
    return ReportedTarget(
        kind=kind,
        key=key,
        agent=str(row["at_agent"]),
        user_id=str(row["at_user"]),
        session_id=str(row["at_session"]),
        reports=int(row["reports"]),
        newest_report_id=str(row["newest"]),
        mirrored=mirrored,
        held=kind == "document" and not mirrored and key in held,
    )


async def _held(org: str, namespace: str, rows: list[dict[str, Any]]) -> set[str]:
    """The addresses among the own documents of `rows` at which the namespace holds a
    document, deleted ones included, less the copies a read of the namespace leaves
    out. The store is asked a slice of addresses at a time, and not at all when no row
    is an own document."""
    own = [
        str(r["shown_key"]) for r in rows if r["target_kind"] == "document" and not r["mirrored"]
    ]
    held: set[str] = set()
    for part in chunks(await copy_freshness.served(org, namespace, own)):
        held |= await documents_store.known_uris(org, namespace, part)
    return held


async def reported_targets(org: str, namespace: str, cap: int) -> ReportedTargets:
    """The first `cap` reported targets of the namespace, most open reports first, in an
    order two calls agree on. The read asks for one row over the cap: getting it means
    more targets are reported than the answer holds (`filled`). Under the Postgres
    authority a read that stopped at the reports' scan cap is `filled` too, since targets
    past it are left out. A target is listed while its report is open, whether or not its
    memory or document still exists; a document says whether the namespace holds it
    (`held`)."""
    if cap < 1:
        # `LIMIT 0` would answer "no target" for a namespace that has some.
        raise ValueError(f"cap must be at least 1, got {cap}")
    page = await store.open_on_targets(org, namespace, cap + 1)
    rows = page.rows[:cap]
    held = await _held(org, namespace, rows)
    filled = len(page.rows) > cap or page.capped
    return ReportedTargets(tuple(_target(r, held) for r in rows), filled=filled)
