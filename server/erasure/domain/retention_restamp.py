"""Which retention changes a restamp run takes, and in what order.

A change is pending on a table until a restamp has written it onto the rows written
before it. A run takes the changes past the eligibility delay (no row stamped from an
older value can still land), round-robin across orgs ordered by each org's oldest
change, and within one org strictly in change order up to its share, so one org's
backlog delays only itself and an org default is never restamped before an earlier
change of one of its namespaces.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta

from server.core.retention_stamps import EPOCH


@dataclass(frozen=True)
class Entry:
    """A namespace's own retention, or an org's default (`namespace` ''), and where one
    table stands on it: a row of the ledger `loom.retention_restamps`
    (`server/erasure/store/retention_recalc.py`) with the directory values it follows.
    The change the last finished restamp applied (`done_changed_at`) and the one in
    flight (`issued_*`); the lowering the last finished recalculation covered
    (`recalc_lowered_at`) and the one in flight (`recalc_issued_*`)."""

    org: str
    namespace: str
    changed_at: datetime
    days: int
    warm: int = 0
    lowered_at: datetime = EPOCH
    lengthened_at: datetime = EPOCH
    done_changed_at: datetime = EPOCH
    issued_changed_at: datetime = EPOCH
    issued_tag: str = ""
    issued_at: datetime = EPOCH
    recalc_lowered_at: datetime = EPOCH
    recalc_issued_lowered_at: datetime = EPOCH
    recalc_issued_at: datetime = EPOCH

    @property
    def is_org(self) -> bool:
        return self.namespace == ""

    @property
    def held(self) -> bool:
        """Lengthened since the last finished restamp: the clause holds its rows."""
        return self.lengthened_at > self.done_changed_at

    @property
    def issued(self) -> bool:
        """Sent and not known to be finished."""
        return self.issued_changed_at > self.done_changed_at or bool(self.issued_tag)

    @property
    def in_flight(self) -> bool:
        """A recalculation of its lowering has started and not finished."""
        return self.recalc_issued_lowered_at > self.recalc_lowered_at


def eligible(entries: list[Entry], now: datetime, delay_s: int) -> list[Entry]:
    """The entries whose change is at least `delay_s` old."""
    cutoff = now - timedelta(seconds=delay_s)
    return [e for e in entries if e.changed_at <= cutoff]


def take(entries: list[Entry], per_org: int | None) -> list[Entry]:
    """`entries` in the order a run sends them: one from each org in turn, orgs ordered
    by their oldest change, each org's in change order and at most `per_org` of them
    (no cap when None)."""
    by_org: OrderedDict[str, list[Entry]] = OrderedDict()
    for e in sorted(entries, key=lambda e: (e.changed_at, e.org, e.namespace)):
        by_org.setdefault(e.org, []).append(e)
    queues = [q[:per_org] if per_org is not None else q for q in by_org.values()]
    out: list[Entry] = []
    while queues:
        out.extend(q.pop(0) for q in queues)
        queues = [q for q in queues if q]
    return out


def key(org: str, namespace: str) -> str:
    """The value a restamp's transform() reads for a row: its org and namespace joined
    by a byte neither can hold."""
    return f"{org}\0{namespace}"


@dataclass(frozen=True)
class Statement:
    """The entries one restamp statement writes: namespaces' own values, or org
    defaults."""

    entries: tuple[Entry, ...]

    @property
    def orgs(self) -> bool:
        return self.entries[0].is_org


def halves(statement: Statement) -> list[Statement]:
    """A statement that timed out, as two of half its entries each."""
    mid = len(statement.entries) // 2
    return [Statement(statement.entries[:mid]), Statement(statement.entries[mid:])]
