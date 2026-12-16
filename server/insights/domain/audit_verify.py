"""The audit verifier's walk over closed windows: its durable progress and the rules
that move it. Pure: the worker reads and writes the progress row
(`audit.verify_progress`) and runs the walk; docs/features/observability/audit.md
has the whole story.

Windows are the checkpoint leg's (`audit_checkpoints.floor_window`), held here as
epoch seconds. A window is closed under a pass's close point C when it ends at or
before C; `closed_end` is the start of the first window that is not.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

PROGRESS_EVENT = "audit.verify_progress"
REQUEUE_EVENT = "audit.verify_requeue"


@dataclass
class Progress:
    # W: every closed window before it was verified once.
    through: int
    # Windows before W queued for a re-scan, oldest first.
    pending: list[int] = field(default_factory=list)
    # [a, b) of the span in progress, and the key of the last row verified in it:
    # [org, namespace, event_type, ts_ms, request_id, row_hash]; None for its start.
    span: tuple[int, int] | None = None
    at: list[Any] | None = None
    # Rows verified so far in each window of the span.
    span_counts: dict[int, int] = field(default_factory=dict)
    # Rows verified in each of the last windows a span finished.
    counts: dict[int, int] = field(default_factory=dict)
    # Epoch seconds the checkpoint leg last ran.
    checkpoints_at: float | None = None
    # The newest requeue row merged (epoch seconds) and the row hashes of those merged
    # within the grace before it.
    requeued_through: float | None = None
    requeue_seen: list[str] = field(default_factory=list)


def encode(p: Progress) -> dict[str, Any]:
    return {
        "through": p.through,
        "pending": p.pending,
        "span": list(p.span) if p.span else None,
        "at": p.at,
        "span_counts": {str(k): v for k, v in sorted(p.span_counts.items())},
        "counts": {str(k): v for k, v in sorted(p.counts.items())},
        "checkpoints_at": p.checkpoints_at,
        "requeued_through": p.requeued_through,
        "requeue_seen": p.requeue_seen,
    }


def decode(subject: str) -> Progress:
    """A progress row's subject; ValueError when it is not one."""
    try:
        d = json.loads(subject)
        span = d.get("span")
        at = d.get("at")
        return Progress(
            through=int(d["through"]),
            pending=sorted(int(s) for s in d.get("pending") or []),
            span=(int(span[0]), int(span[1])) if span else None,
            at=list(at) if at else None,
            span_counts={int(k): int(v) for k, v in (d.get("span_counts") or {}).items()},
            counts={int(k): int(v) for k, v in (d.get("counts") or {}).items()},
            checkpoints_at=_float_or_none(d.get("checkpoints_at")),
            requeued_through=_float_or_none(d.get("requeued_through")),
            requeue_seen=[str(h) for h in d.get("requeue_seen") or []],
        )
    except (TypeError, KeyError, IndexError, AttributeError) as e:
        raise ValueError("not an audit verify progress row") from e


def _float_or_none(v: Any) -> float | None:
    return None if v is None else float(v)


def first_progress(closed_end: int, window_seconds: int) -> Progress:
    """The progress of a deployment with none: the last closed window is the first one
    verified."""
    return Progress(through=closed_end - window_seconds)


def oldest_open(p: Progress) -> int:
    """The start of the oldest window still to verify: what the lag is measured from."""
    starts = [p.through, *p.pending[:1]]
    if p.span:
        starts.append(p.span[0])
    return min(starts)


def merge(p: Progress, starts: list[int], window_seconds: int) -> None:
    """Queue windows for a re-scan. One before W joins `pending`; one inside the span in
    progress restarts the span, so a row that sorts before its position is hashed; one at
    or after W is walked anyway. A start before the span in progress makes the span no
    longer the oldest work, and `start_span` drops it."""
    for start in sorted({s - s % window_seconds for s in starts}):
        if p.span and p.span[0] <= start < p.span[1]:
            p.at = None
            p.span_counts = {}
        elif start < p.through and start not in p.pending:
            p.pending.append(start)
    p.pending.sort()


def _first_to_work(p: Progress, closed_end: int) -> int | None:
    """The start of the oldest closed window left to work, or None."""
    return min(
        [s for s in p.pending[:1] if s < closed_end]
        + ([p.through] if p.through < closed_end else []),
        default=None,
    )


def has_work(p: Progress, closed_end: int) -> bool:
    """A closed window is left to work."""
    return _first_to_work(p, closed_end) is not None


def start_span(p: Progress, closed_end: int, window_seconds: int, max_windows: int) -> bool:
    """Set `p.span` to the span to walk now, keeping a recorded span (and its position)
    while it still starts at the oldest window to work; False when no closed window is
    left to work. Every span ends at `closed_end` or before: a window that is not closed
    may still gain a row a re-scan would miss."""
    first = _first_to_work(p, closed_end)
    if p.span and p.span[0] != first:
        # A pending window is older now, or C fell back below the span's start.
        p.span, p.at, p.span_counts = None, None, {}
    if first is None:
        return False
    if p.span:
        end = min(p.span[1], closed_end)
        p.span = (p.span[0], end)
        p.span_counts = {w: n for w, n in p.span_counts.items() if w < end}
        return True
    end = first
    while (
        (end - first) // window_seconds < max_windows
        and end < closed_end
        and (end in p.pending or end >= p.through)
    ):
        end += window_seconds
    p.span, p.at, p.span_counts = (first, end), None, {}
    return True


def finish_span(p: Progress, window_seconds: int, keep_counts: int) -> int:
    """The span in progress was walked to its end: its windows leave `pending`, each
    one's count replaces its entry, and W moves past it. Returns how many windows it
    closed."""
    assert p.span is not None
    a, b = p.span
    windows = list(range(a, b, window_seconds))
    p.pending = [s for s in p.pending if not a <= s < b]
    for w in windows:
        p.counts[w] = p.span_counts.get(w, 0)
    p.counts = dict(sorted(p.counts.items())[-keep_counts:])
    p.through = max(p.through, b)
    p.span, p.at, p.span_counts = None, None, {}
    return len(windows)


def recounted(p: Progress, observed: dict[int, int]) -> list[int]:
    """The windows the checkpoint leg's recount says gained rows since they were
    verified: a count above the window's entry. A window before W with no entry (one
    verified before the first progress row) takes the observed count as its entry."""
    queued = []
    for start, n in observed.items():
        if start in p.counts:
            if n > p.counts[start]:
                queued.append(start)
        elif start < p.through and not (p.span and p.span[0] <= start < p.span[1]):
            p.counts[start] = n
    return queued


def requeue_starts(
    p: Progress, rows: list[tuple[float, str, list[int]]], grace_seconds: int
) -> list[int]:
    """The starts of the requeue rows (ts, row_hash, starts) not merged yet; moves
    `requeued_through` and `requeue_seen` past them. `rows` are every requeue row newer
    than `requeued_through` less the grace: a row still in flight when a later one
    landed carries an older ts, and is merged once, by the next pass."""
    seen = set(p.requeue_seen)
    starts = [s for ts, h, ss in rows if h not in seen for s in ss]
    if rows:
        p.requeued_through = max([ts for ts, _, _ in rows] + [p.requeued_through or 0.0])
        cut = p.requeued_through - grace_seconds
        p.requeue_seen = sorted({h for ts, h, _ in rows if ts > cut})
    return starts
