"""Audit tamper-detection worker.

Recomputes `row_hash` for every `loom.audit_log` row once its window has closed and
compares it against the stored hash (per-row tamper evidence, not a hash chain).
Mismatches are emitted as an `audit.tamper_detected` row, so a verifier alarm itself
lands in the audit trail being verified. Each break is reported once: the row lists
the keys of the breaks it reports (`break_keys`), and a later pass leaves out a key an
earlier row named.

The walk goes through closed windows oldest first, a span of contiguous windows at a
time in sort-key order, under a durable watermark (`audit.verify_progress`, the rules in
insights/domain/audit_verify.py). A window is closed once it ended `grace` ago, and,
under the Postgres authority, before the oldest audit row Postgres still owes
ClickHouse. Every read runs with sequential consistency, so a replica that has not
fetched an acknowledged part answers none of them. A pass verifies at most
`audit_verify_max_rows_per_pass` rows; one that leaves closed windows unverified runs
again after `audit_verifier_behind_interval_seconds`.

Second leg: checkpoints over closed windows. It seals windows whose end is past the
grace period — row count plus an order-independent digest of their row hashes, chained
to the previous checkpoint — and recounts the most recent sealed windows. A recount
that comes up short is a deletion, which no per-row hash can show; one above the rows
the walk verified in that window queues it to be verified again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from server.core import pg
from server.core.ch import sequential_reads
from server.core.hashing import hash_text
from server.insights.domain import audit_verify as verify
from server.observability import audit
from server.observability.audit import row_matches_hash
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# Rows read per page of a span walk.
VERIFY_PAGE_ROWS = 10_000
# Row breaks one pass reports: the walk stops at the row of the last one, so a break
# past it is found and reported by the next pass.
MAX_BREAK_KEYS = 1000


@dataclass(frozen=True)
class AuditVerifierConfig:
    window_seconds: int = 3600
    grace_seconds: int = 600
    verify_windows: int = 24
    max_seal_per_pass: int = 48
    span_windows: int = 24
    # How often the checkpoint leg runs; a catch-up pass between does not repeat it.
    checkpoint_interval_seconds: int = 3600


@dataclass
class AuditVerifierResult:
    rows_checked: int = 0
    breaks: list[dict[str, Any]] = field(default_factory=list)
    windows_sealed: int = 0
    windows_verified: int = 0
    # Windows the walk finished this pass.
    windows_closed: int = 0
    # Closed windows are left for the next pass.
    behind: bool = False
    # Seconds from the oldest window still to verify to now, and the windows queued
    # for a re-scan, as the progress row this pass wrote says.
    lag_seconds: int = 0
    pending_windows: int = 0
    # The progress row was written.
    saved: bool = False
    # Breaks this pass found that no earlier tamper row reported.
    new_breaks: int = 0
    # Checkpoint findings: {"window_start", "kind", ...}. 'deletion' and
    # 'modification' are tamper evidence; 'late_insert' is reported but is
    # not by itself tampering (a backfill or a very late async insert).
    checkpoint_breaks: list[dict[str, Any]] = field(default_factory=list)
    # The rows the checkpoint leg counted in each sealed window it recounted, by start.
    recounts: dict[int, int] = field(default_factory=dict)
    # Start of the oldest window the walk verified rows of.
    oldest_verified: int | None = None


def _config_from_settings() -> AuditVerifierConfig:
    return AuditVerifierConfig(
        window_seconds=int(settings.audit_checkpoint_window_seconds),
        grace_seconds=int(settings.audit_checkpoint_grace_seconds),
        verify_windows=int(settings.audit_checkpoint_verify_windows),
        max_seal_per_pass=int(settings.audit_checkpoint_max_seal_per_pass),
        span_windows=int(settings.audit_verify_span_windows),
        checkpoint_interval_seconds=int(settings.audit_verifier_interval_seconds),
    )


def _epoch(ts: datetime) -> float:
    return (ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts).timestamp()


async def run_checkpoints(
    cfg: AuditVerifierConfig, result: AuditVerifierResult, *, ch: Any = None, now: Any = None
) -> None:
    """Seal closed windows, then recount the recent sealed ones. Fail-open:
    a checkpoint error never blocks the per-row leg (logged, counted)."""
    from server.insights.domain import audit_checkpoints as svc
    from server.insights.store import audit as audit_repo

    now = (now or datetime.now(UTC)).replace(tzinfo=None)
    kw = {"ch": ch} if ch is not None else {}
    chain = await audit_repo.latest_checkpoints(max(cfg.verify_windows, 1), **kw)
    # --- verify what is already sealed -----------------------------------
    for brk in svc.chain_breaks(chain):
        result.checkpoint_breaks.append({**brk, "kind": "chain"})
    for cp in chain:
        n, digest = await audit_repo.window_stats(cp.window_start, cp.window_end, **kw)
        result.windows_verified += 1
        result.recounts[int(_epoch(cp.window_start))] = n
        kind = svc.classify(cp, n, digest)
        if kind:
            result.checkpoint_breaks.append(
                {
                    "window_start": cp.window_start.isoformat(),
                    "kind": kind,
                    "sealed_count": cp.row_count,
                    "observed_count": n,
                }
            )
    # --- seal what has closed since ---------------------------------------
    last_end = chain[-1].window_end if chain else None
    prev_hash = chain[-1].checkpoint_hash if chain else ""
    first_ts = None if chain else await audit_repo.earliest_audit_ts(**kw)
    for ws, we in svc.windows_to_seal(
        last_end,
        first_ts,
        now,
        window_seconds=cfg.window_seconds,
        grace_seconds=cfg.grace_seconds,
        max_windows=cfg.max_seal_per_pass,
    ):
        n, digest = await audit_repo.window_stats(ws, we, **kw)
        cp = svc.seal(ws, we, n, digest, prev_hash)
        await audit_repo.insert_checkpoint(
            {
                "window_start": cp.window_start,
                "window_end": cp.window_end,
                "row_count": cp.row_count,
                "rows_digest": cp.rows_digest,
                "prev_checkpoint_hash": cp.prev_checkpoint_hash,
                "checkpoint_hash": cp.checkpoint_hash,
                "created_at": now,
            },
            **kw,
        )
        prev_hash = cp.checkpoint_hash
        result.windows_sealed += 1


def break_key(b: dict[str, Any]) -> str:
    """A break's identity: a row break by the row (its ts, request_id and
    the stored hash, which a second edit changes), a checkpoint break by its
    kind and window."""
    if "kind" in b:
        return f"{b['kind']}:{b.get('window_start', '')}"
    return f"row:{b['ts']}:{b['request_id']}:{b.get('row_hash', '')}"


def _row_key(r: dict[str, Any]) -> list[Any]:
    """A row's place in the walk: the sort key, then request_id and row_hash."""
    return [
        str(r["org"]),
        str(r["namespace"]),
        str(r["event_type"]),
        round(_epoch(r["ts"]) * 1000),
        str(r["request_id"]),
        hash_text(r["row_hash"]).rstrip("\x00"),
    ]


def _check_page(
    page: list[dict[str, Any]], window_seconds: int, room: int
) -> tuple[list[dict[str, Any]], dict[int, int], int]:
    """The breaks of one page, its rows per window and how many rows it checked: it stops
    after the row of the `room`th break and the rows identical to it, so the walk can
    resume after that row. CPU-bound: run off the loop."""
    breaks: list[dict[str, Any]] = []
    per_window: dict[int, int] = {}
    used = 0
    last = None  # the key of the `room`th break's row, once it is found
    for r in page:
        if last is not None and _row_key(r) != last:
            break
        used += 1
        epoch = int(_epoch(r["ts"]))
        start = epoch - epoch % window_seconds
        per_window[start] = per_window.get(start, 0) + 1
        if last is not None or row_matches_hash(r):
            continue
        breaks.append(
            {
                "partition": int(r["partition"]),
                "org": str(r["org"]),
                "ts": r["ts"].isoformat(),
                "request_id": r["request_id"],
                "row_hash": hash_text(r.get("row_hash")).rstrip("\x00"),
                "reason": "row_hash mismatch",
            }
        )
        if len(breaks) >= room:
            last = _row_key(r)
    return breaks, per_window, used


async def _walk(
    cfg: AuditVerifierConfig,
    p: verify.Progress,
    closed_end: int,
    result: AuditVerifierResult,
    stop_at: float,
) -> None:
    """Walk spans of closed windows from `p` until none is left, the row budget is
    spent or `stop_at` (monotonic) passed; `p` keeps where the walk stopped."""
    from server.insights.store import audit as audit_repo

    budget = settings.audit_verify_max_rows_per_pass
    while verify.start_span(p, closed_end, cfg.window_seconds, cfg.span_windows):
        assert p.span is not None
        a = p.span[0]
        while True:
            if result.rows_checked >= budget or time.monotonic() >= stop_at:
                return
            pass_context.check_stop()
            limit = min(VERIFY_PAGE_ROWS, budget - result.rows_checked)
            page = await audit_repo.verify_page(p.span, after=p.at, limit=limit)
            if page:
                room = MAX_BREAK_KEYS - len(result.breaks)
                breaks, per_window, used = await asyncio.to_thread(
                    _check_page, page, cfg.window_seconds, room
                )
                result.rows_checked += used
                result.breaks += breaks
                for w, n in per_window.items():
                    p.span_counts[w] = p.span_counts.get(w, 0) + n
                p.at = _row_key(page[used - 1])
                if result.oldest_verified is None or a < result.oldest_verified:
                    result.oldest_verified = a
                if len(result.breaks) >= MAX_BREAK_KEYS:
                    return
            if len(page) < limit:
                break
        result.windows_closed += verify.finish_span(p, cfg.window_seconds, cfg.verify_windows)


async def _report_new_breaks(
    cfg: AuditVerifierConfig, result: AuditVerifierResult, now: float
) -> None:
    """One `audit.tamper_detected` row for the breaks no earlier row reported; raises
    when it is not written. A break stays within reach (a re-scan, the recounted
    windows) for many passes; re-alarming on it every pass would bury a new break among
    repeats."""
    from server.insights.store import audit as audit_repo

    tamper_kinds = ("deletion", "modification", "chain")
    tamper = [b for b in result.checkpoint_breaks if b.get("kind") in tamper_kinds]
    found = result.breaks + tamper
    if not found:
        return
    # Everything a pass can still find: the windows it walked and the recounted ones.
    oldest = result.oldest_verified if result.oldest_verified is not None else now
    horizon = int(now - oldest) + (cfg.verify_windows + 1) * cfg.window_seconds + cfg.grace_seconds
    try:
        reported = await audit_repo.reported_tamper_keys(horizon)
    except Exception as e:  # noqa: BLE001 — unknown history reports every break (fail loud)
        log.warning("audit verifier: reported-break read failed; reporting all: %s", e)
        reported = set()
    new = [b for b in found if break_key(b) not in reported]
    result.new_breaks = len(new)
    if not new:
        return
    new_rows = [b for b in new if "kind" not in b]
    new_windows = [b for b in new if "kind" in b]
    await audit.emit_strict(
        audit_repo.TAMPER_EVENT,
        org="-",
        namespace="-",
        actor="audit-verifier-worker",
        subject={
            "rows_checked": result.rows_checked,
            "break_count": len(new_rows),
            "first_breaks": new_rows[:5],
            "checkpoint_break_count": len(new_windows),
            "first_checkpoint_breaks": new_windows[:5],
            "break_keys": [break_key(b) for b in new],
        },
    )


async def _read_progress(cfg: AuditVerifierConfig) -> tuple[verify.Progress | None, list[Any]]:
    """The newest progress row (None: none, or one that does not decode, which is
    logged and noted) and the requeue rows newer than its last merge; raises when
    either cannot be read."""
    from server.insights.store import audit as audit_repo

    p = None
    subject = await audit_repo.latest_progress(verify.PROGRESS_EVENT)
    if subject is not None:
        try:
            p = verify.decode(subject)
        except ValueError as e:
            log.error("audit verifier: the progress row does not decode; starting afresh: %s", e)
            pass_context.note_failure(e, "audit progress decode")
    since = None if p is None or p.requeued_through is None else p.requeued_through
    if since is not None:
        since -= cfg.grace_seconds
    requeued = []
    for ts, row_hash, body in await audit_repo.system_rows_since(verify.REQUEUE_EVENT, since):
        try:
            starts = [int(s) for s in json.loads(body).get("starts") or []]
        except (ValueError, TypeError, AttributeError):
            log.error("audit verifier: a requeue row does not decode: %s", row_hash)
            starts = []
        requeued.append((ts, row_hash, starts))
    return p, requeued


async def _close_point(cfg: AuditVerifierConfig, now: float) -> float | None:
    """C: windows that end at or before it are closed. The grace, and under the Postgres
    authority the oldest audit row Postgres still owes; None when that cannot be read."""
    close = now - cfg.grace_seconds
    if not pg.enabled():
        return close
    from server.memory.app import pg_delivery

    try:
        owed = await pg_delivery.oldest_owed_audit_ts()
    except Exception as e:  # noqa: BLE001 — a pass that cannot read it closes no window
        log.warning("audit verifier: the audit hold read failed; no window closes: %s", e)
        pass_context.note_failure(e, "audit hold read")
        return None
    return close if owed is None else min(close, owed.timestamp())


async def _run(cfg: AuditVerifierConfig, result: AuditVerifierResult, now: float) -> None:
    from server.workers.registry import pass_deadline_seconds

    stop_at = time.monotonic() + pass_deadline_seconds("audit_verifier") / 2
    window = cfg.window_seconds
    try:
        p, requeued = await _read_progress(cfg)
    except Exception as e:  # noqa: BLE001 — without the watermark the pass verifies nothing
        log.warning("audit verifier: the progress read failed: %s", e)
        pass_context.note_failure(e, "audit progress read")
        return
    close = await _close_point(cfg, now)
    closed_end = None if close is None else int(close) - int(close) % window
    if p is None:
        if closed_end is None:
            return
        p = verify.first_progress(closed_end, window)
        start = datetime.fromtimestamp(p.through, tz=UTC).isoformat()
        log.info("audit verifier: no progress row; starting at %s", start)
    verify.merge(p, verify.requeue_starts(p, requeued, cfg.grace_seconds), window)

    if p.checkpoints_at is None or now - p.checkpoints_at >= cfg.checkpoint_interval_seconds:
        try:
            await run_checkpoints(cfg, result, now=datetime.fromtimestamp(now, UTC))
            verify.merge(p, verify.recounted(p, result.recounts), window)
            p.checkpoints_at = now
        except Exception as e:  # noqa: BLE001 — additive leg, never blocks the row check
            log.warning("audit verifier: checkpoint leg failed (fail-open): %s", e)
            pass_context.note_failure(e, "checkpoints")

    if closed_end is not None:
        await _walk(cfg, p, closed_end, result, stop_at)
        # Work left that this pass could have done: the next pass comes soon.
        result.behind = verify.has_work(p, closed_end)

    try:
        await _report_new_breaks(cfg, result, now)
    except Exception as e:  # noqa: BLE001 — no progress row: the next pass finds them again
        log.warning("audit verifier: the tamper row was not written: %s", e)
        pass_context.note_failure(e, "audit tamper write")
        return
    pass_context.check_stop()
    try:
        await audit.emit_strict(
            verify.PROGRESS_EVENT,
            org="-",
            namespace="-",
            actor="audit-verifier-worker",
            subject=verify.encode(p),
        )
    except Exception as e:  # noqa: BLE001 — the next pass repeats this one's work
        log.warning("audit verifier: the progress row was not written: %s", e)
        pass_context.note_failure(e, "audit progress write")
        return
    result.saved = True
    result.lag_seconds = max(int(now - verify.oldest_open(p)), 0)
    result.pending_windows = len(p.pending)


async def run_pass(
    cfg: AuditVerifierConfig | None = None, *, now: float | None = None
) -> AuditVerifierResult:
    """One pass; `now` (epoch seconds) is the wall clock it closes windows by."""
    cfg = cfg or _config_from_settings()
    result = AuditVerifierResult()

    with record_pass("audit_verifier") as rec, sequential_reads():
        await _run(cfg, result, time.time() if now is None else now)
        if result.behind:
            pass_context.mark_behind()
        # Only a pass that saved its progress: the counts describe that row.
        if result.saved:
            pass_context.public_counts(
                lag_seconds=result.lag_seconds,
                pending_windows=result.pending_windows,
                windows_closed=result.windows_closed,
            )
        rec.outcome = {
            "rows_checked": result.rows_checked,
            "breaks": len(result.breaks),
            "windows_sealed": result.windows_sealed,
            "windows_verified": result.windows_verified,
            "windows_closed": result.windows_closed,
            "checkpoint_breaks": len(result.checkpoint_breaks),
            "new_breaks": result.new_breaks,
            "behind": result.behind,
        }

    if result.breaks:
        log.warning(
            "audit verifier: %d break(s) in %d rows",
            len(result.breaks),
            result.rows_checked,
        )
    return result


__all__ = ["AuditVerifierConfig", "AuditVerifierResult", "run_checkpoints", "run_pass"]
