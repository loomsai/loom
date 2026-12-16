"""The rule against an independent model, over seeded random histories of one key.

`decide` walks the counted versions newest first and stops at the first that decides.
The model here replays them oldest first and keeps, for the one world instant asked,
whatever the last version to speak about that instant said. The two share no code: the
model converts times with `calendar.timegm` and reads the rows on its own."""

from __future__ import annotations

import calendar
import random
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest

from server.memory.domain.past_time import decide

LIVE = frozenset({"active", "duplicate", "conflicted"})
BASE = datetime(2026, 1, 1)
DAY_NS = 86_400 * 1_000_000_000
HISTORIES = 2_000
QUESTIONS = 12

# verdict, deciding version, cut, date_not_stated, valid_basis, status_dated, last delete
Shape = tuple[str, int | None, bool, bool, str | None, bool, int | None]


@dataclass(frozen=True)
class Row:
    version: int
    value: str
    created_at: datetime
    valid_at: datetime | None = None
    valid_to: datetime | None = None
    temporal_anchor: datetime | None = None
    invalid_at: datetime | None = None
    tombstoned_at: datetime | None = None
    expires_at: datetime | None = None
    status: str = "active"
    redacted_at: datetime | None = None
    redaction_reason: str = ""
    source_trace: str = ""


def _ns(at: datetime) -> int:
    """Epoch nanoseconds of the start of `at`'s second (naive UTC)."""
    return calendar.timegm(at.timetuple()) * 1_000_000_000


def _second(ns: int) -> datetime:
    return datetime.fromtimestamp(ns // 1_000_000_000, tz=UTC).replace(tzinfo=None)


def _date(rng: random.Random) -> datetime:
    return BASE + timedelta(days=rng.randrange(-3, 45), hours=rng.choice((0, 0, 0, 12)))


def _history(rng: random.Random) -> list[Row]:
    """Writes, edits, deletes, restores, redactions, bounded corrections and judged
    marks of one key, stamped by a clock that only moves forward."""
    rows: list[Row] = []
    clock = _ns(BASE) + rng.randrange(1, 5 * DAY_NS)
    head: Row | None = None
    before_delete: Row | None = None
    for n in range(rng.randrange(1, 13)):
        clock += rng.randrange(100, 4 * DAY_NS)
        if head is None:
            op = rng.choice(("write", "restore") if before_delete else ("write",))
        else:
            op = rng.choice(
                ("edit", "edit", "edit", "delete", "redact", "correct", "retire", "mark")
            )
        if op == "write":
            start = rng.choice((None, None, _date(rng)))
            head = Row(
                clock,
                f"v{n}",
                _second(clock),
                valid_at=start,
                valid_to=rng.choice((None, None, (start or _date(rng)) + timedelta(days=6))),
                temporal_anchor=rng.choice((None, None, _date(rng))),
                expires_at=rng.choice((None, None, None, _second(clock + 7 * DAY_NS))),
                status=rng.choice(("active", "active", "active", "proposed", "rejected")),
            )
        elif op == "restore":
            assert before_delete is not None
            head = replace(before_delete, version=clock)
        elif op == "edit":
            assert head is not None
            start = rng.choice((head.valid_at, head.valid_at, _date(rng), None))
            head = replace(
                head,
                version=clock,
                value=f"v{n}",
                valid_at=start,
                valid_to=rng.choice((None, None, (start or _date(rng)) + timedelta(days=4))),
                status=rng.choice(("active", "active", "duplicate", "proposed")),
                invalid_at=rng.choice((None, head.invalid_at)),
                redacted_at=None,
                redaction_reason="",
                source_trace="",
            )
        elif op == "delete":
            assert head is not None
            rows.append(replace(head, version=clock, tombstoned_at=_second(clock)))
            before_delete, head = head, None
            continue
        elif op == "redact":
            assert head is not None
            head = replace(
                head,
                version=clock,
                value="",
                redacted_at=_second(clock),
                redaction_reason=rng.choice(("requested", "expired:anonymize")),
            )
        elif op == "correct":
            assert head is not None
            start = _date(rng)
            end = start + timedelta(days=rng.randrange(1, 9))
            rows.append(
                replace(
                    head,
                    version=clock,
                    value=f"v{n}",
                    valid_at=start,
                    valid_to=end,
                    source_trace=f"amend:{n}",
                )
            )
            clock += rng.randrange(2, 50)
            # The copy's start moves to the span's end, or stays as an older build left it.
            moved = rng.choice((end, end, head.valid_at))
            head = replace(head, version=clock, valid_at=moved, source_trace="")
        else:
            assert head is not None
            # Stamped from the row it marks, whenever it is written.
            retired = _second(clock + rng.randrange(0, 6 * DAY_NS))
            head = replace(
                head,
                version=head.version + 1,
                status="superseded" if op == "retire" else "conflicted",
                invalid_at=retired if op == "retire" else None,
            )
        rows.append(head)
    assert len({r.version for r in rows}) == len(rows)
    return rows


def _model(
    rows: list[Row],
    record_ns: int,
    world: datetime | None,
    *,
    served: frozenset[str] | None,
    ends_apply: bool,
    expiry_applies: bool,
    stated_dates_only: bool,
    anonymized_through: int | None,
    first_write: datetime | None,
    settled: bool,
    exact_version: int | None,
    truncated: bool,
) -> Shape:
    """The answer by replay: oldest first, one world instant."""
    versions = sorted(r.version for r in rows)

    def removed(row: Row) -> bool:
        return row.redacted_at is not None or (
            anonymized_through is not None and row.version <= anonymized_through
        )

    def start_of(row: Row) -> tuple[datetime, str]:
        # The stated start; else the first stand-in before the end; else none known.
        if row.valid_at is not None:
            return row.valid_at, "stated"
        stand_ins = [(row.temporal_anchor, "anchor"), (row.created_at, "first_write")]
        known = [(t, b) for t, b in stand_ins if t is not None]
        for t, b in known:
            if row.valid_to is None or t < row.valid_to:
                return t, b
        return datetime.min, known[0][1]

    def basis(row: Row) -> str:
        return start_of(row)[1]

    def with_row(verdict: str, row: Row, last_delete: int | None) -> Shape:
        at = versions.index(row.version)
        # The version below the oldest row of a bounded read is unread: the row may be
        # stamped from it.
        stamped_from_below = versions[at - 1] + 1 == row.version if at else truncated
        dated = not (stamped_from_below and row.invalid_at is None)
        return (verdict, row.version, False, False, basis(row), dated, last_delete)

    def nothing(cut: bool = False, last_delete: int | None = None) -> Shape:
        return ("no_recorded_assertion", None, cut, False, None, True, last_delete)

    if exact_version is not None:
        exact = next((r for r in rows if r.version == exact_version), None)
        if exact is None or exact.tombstoned_at is not None:
            return nothing()
        return with_row("redacted" if removed(exact) else "value", exact, None)

    seen = [
        r
        for r in sorted(rows, key=lambda r: r.version)
        if r.version <= record_ns and (r.invalid_at is None or _ns(r.invalid_at) <= record_ns)
    ]
    if not seen:
        if not settled:
            return ("pending", None, False, False, None, True, None)
        if truncated:
            return nothing(cut=True)
        if first_write is not None and _ns(first_write + timedelta(seconds=1)) <= record_ns:
            return ("not_retained", None, False, False, None, True, None)
        return nothing()

    asked = None if world is None else world.astimezone(UTC).replace(tzinfo=None)
    head: Row | None = None
    said: tuple[str, Row] | None = None  # what the key says about `asked` so far
    last_delete: int | None = None
    below: Row | None = None  # the version under this one, since the last delete
    for row in seen:
        if row.tombstoned_at is not None:
            head, said, last_delete, below = None, None, row.version, None
            continue
        head = row
        if asked is None:
            continue
        start = start_of(row)[0]
        amend = row.source_trace.startswith("amend:")
        if not amend and below is not None and below.source_trace.startswith("amend:"):
            # The head's copy over a correction: from the span's end at the earliest.
            start = max(start, below.valid_to or start)
        below = row
        if row.source_trace.startswith("amend:"):
            if row.valid_to is not None and start <= asked < row.valid_to:
                said = ("holds", row)
        elif start <= asked:
            holds = row.valid_to is None or asked < row.valid_to
            said = ("holds" if holds else "ended", row)

    if head is None:
        return nothing(last_delete=last_delete)
    if expiry_applies and head.expires_at is not None and _ns(head.expires_at) <= record_ns:
        return with_row("ended", head, last_delete)
    if asked is None:
        if ends_apply and head.valid_to is not None and _ns(head.valid_to) <= record_ns:
            return with_row("ended", head, last_delete)
        decided = head
    else:
        if said is None:
            return nothing(cut=truncated and last_delete is None, last_delete=last_delete)
        if said[0] == "ended":
            return with_row("ended", said[1], last_delete)
        decided = said[1]

    if served is not None and decided.status not in served:
        return with_row("withdrawn", decided, last_delete)
    if removed(decided):
        return with_row("redacted", decided, last_delete)
    if stated_dates_only and decided.valid_at is None:
        return ("no_recorded_assertion", None, False, True, basis(decided), True, last_delete)
    return with_row("value", decided, last_delete)


def _questions(rng: random.Random, rows: list[Row]) -> list[tuple[int, datetime | None]]:
    """Record and world instants at and beside every boundary the history holds."""
    stamps: set[int] = set()
    for row in rows:
        stamps.update((row.version - 1, row.version, row.version + 1))
        for at in (row.invalid_at, row.expires_at, row.valid_to, row.tombstoned_at):
            if at is not None:
                stamps.update((_ns(at) - 1, _ns(at)))
        stamps.update((_ns(row.created_at) + 999_999_999, _ns(row.created_at) + 1_000_000_000))
    lo, hi = min(stamps), max(stamps)
    stamps.update(rng.randrange(lo - DAY_NS, hi + DAY_NS) for _ in range(4))
    dates: set[datetime] = {_date(rng), _date(rng)}
    for row in rows:
        for at in (row.valid_at, row.valid_to, row.temporal_anchor, row.created_at):
            if at is not None:
                dates.update((at, at - timedelta(microseconds=1)))
    worlds: list[datetime | None] = [None, *sorted(dates)]
    pool = sorted(stamps)
    return [(rng.choice(pool), rng.choice(worlds)) for _ in range(QUESTIONS)]


def test_reference_model_agrees() -> None:
    """2,000 seeded histories, twelve questions each: any answer the rule and the
    replay model give differently fails, with the seed that rebuilds the history."""
    for seed in range(HISTORIES):
        rng = random.Random(seed)
        history = _history(rng)
        anonymized = [
            r.version for r in history if r.redaction_reason.startswith("expired:anonymize")
        ]
        for record_ns, world in _questions(rng, history):
            rows = list(history)
            rng.shuffle(rows)
            truncated = rng.random() < 0.15
            if truncated:
                newest = sorted(rows, key=lambda r: r.version, reverse=True)
                rows = newest[: rng.randrange(1, len(newest) + 1)]
            if world is not None and rng.random() < 0.5:
                world = world.replace(tzinfo=UTC)
            flags = {
                "served": rng.choice((None, LIVE)),
                "ends_apply": rng.random() < 0.5,
                "expiry_applies": rng.random() < 0.7,
                "stated_dates_only": rng.random() < 0.2,
                "anonymized_through": max(anonymized) if anonymized else None,
                "first_write": rng.choice((None, min(r.created_at for r in history))),
                "settled": rng.random() < 0.85,
                "exact_version": (
                    rng.choice([r.version for r in history] + [record_ns])
                    if rng.random() < 0.1
                    else None
                ),
                "truncated": truncated,
            }
            got = decide(rows, record_ns, world, **flags)  # type: ignore[arg-type]
            shape: Shape = (
                got.verdict,
                None if got.row is None else got.row.version,
                got.cut,
                got.date_not_stated,
                got.valid_basis,
                got.status_dated,
                None if got.last_delete is None else got.last_delete.version,
            )
            aware = (
                None if world is None else (world if world.tzinfo else world.replace(tzinfo=UTC))
            )
            expected = _model(rows, record_ns, aware, **flags)  # type: ignore[arg-type]
            if shape != expected:
                pytest.fail(
                    f"seed {seed}: K={record_ns} V={world} flags={flags}\n"
                    f"rule  {shape}\nmodel {expected}\nrows  {sorted(rows, key=lambda r: r.version)}"
                )
