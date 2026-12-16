"""The audit verifier walks closed windows in sort-key order under its progress row,
reports each break once across passes and restarts, and never skips a row: past the
row budget, at its deadline, across identical rows and after a failed write."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.insights.domain import audit_verify as v
from server.insights.store.audit import TAMPER_EVENT
from server.insights.workers import audit_verifier as mod
from server.settings import settings
from server.workers import pass_context

L = 3600
LAST = 48 * L
NOW = LAST + L + 600  # the window at LAST ended the verifier's default grace ago


def _row(
    i: int,
    *,
    at: int = LAST,
    org: str = "o",
    bad: bool = False,
    rid: str | None = None,
    row_hash: str | None = None,
) -> dict[str, Any]:
    ts = datetime.fromtimestamp(at + i % L, tz=UTC).replace(tzinfo=None)
    return {
        "partition": int(ts.strftime("%Y%m")),
        "ts": ts,
        "event_type": "memory.set",
        "org": org,
        "namespace": "n",
        "actor": "a",
        "subject": "{}",
        "request_id": rid if rid is not None else f"r{i}",
        "row_hash": row_hash if row_hash is not None else f"{i:064d}",
        "bad": bad,
    }


class _Log:
    """The audit log as the verifier sees it: tenant rows, and its own rows under '-'."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.system: list[tuple[str, float, str, str]] = []
        self.pages: list[tuple[tuple[int, int], Any]] = []
        self.fail_writes: set[str] = set()
        self.fail_progress_read = False

    async def verify_page(self, span, *, after=None, limit=10_000, ch=None):
        assert sequential_reads_active()
        self.pages.append((span, after))
        a, b = span
        rows = sorted((r for r in self.rows if a <= mod._epoch(r["ts"]) < b), key=mod._row_key)
        if after is not None:
            rows = [r for r in rows if mod._row_key(r) > list(after)]
        page = rows[:limit]
        # WITH TIES
        while len(page) < len(rows) and mod._row_key(rows[len(page)]) == mod._row_key(page[-1]):
            page.append(rows[len(page)])
        return page

    async def latest_progress(self, event_type, *, ch=None):
        assert sequential_reads_active()
        if self.fail_progress_read:
            raise RuntimeError("replica down")
        mine = [s for et, _, _, s in self.system if et == event_type]
        return mine[-1] if mine else None

    async def system_rows_since(self, event_type, since, *, ch=None):
        assert sequential_reads_active()
        return [
            (ts, h, s)
            for et, ts, h, s in self.system
            if et == event_type and (since is None or ts > since)
        ]

    async def reported_tamper_keys(self, since_seconds, *, ch=None):
        return {
            k
            for et, _, _, s in self.system
            if et == TAMPER_EVENT
            for k in json.loads(s)["break_keys"]
        }

    async def emit_strict(self, event_type, **kw):
        if event_type in self.fail_writes:
            raise RuntimeError("insert refused")
        h = f"h{len(self.system)}"
        self.system.append((event_type, NOW, h, json.dumps(kw["subject"])))
        return h

    def progress(self) -> v.Progress | None:
        mine = [s for et, _, _, s in self.system if et == v.PROGRESS_EVENT]
        return v.decode(mine[-1]) if mine else None

    def tamper(self) -> list[dict[str, Any]]:
        return [json.loads(s) for et, _, _, s in self.system if et == TAMPER_EVENT]


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> _Log:
    from server.insights.store import audit as audit_repo

    lg = _Log()
    for name in ("verify_page", "latest_progress", "system_rows_since", "reported_tamper_keys"):
        monkeypatch.setattr(audit_repo, name, getattr(lg, name))
    monkeypatch.setattr(mod.audit, "emit_strict", lg.emit_strict)
    monkeypatch.setattr(mod, "row_matches_hash", lambda r: not r["bad"])
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")

    async def _no_checkpoints(cfg: Any, result: Any, **_: Any) -> None:
        return None  # the checkpoint leg has its own tests; these pin the walk

    monkeypatch.setattr(mod, "run_checkpoints", _no_checkpoints)
    return lg


async def _pass(cfg: mod.AuditVerifierConfig | None = None) -> tuple[Any, pass_context.PassContext]:
    with pass_context.ensure_pass("audit_verifier") as ctx:
        res = await mod.run_pass(cfg or mod.AuditVerifierConfig(), now=NOW)
    return res, ctx


def _seed(log: _Log, p: v.Progress) -> None:
    log.system.append((v.PROGRESS_EVENT, NOW - 1, "seed", json.dumps(v.encode(p))))


@pytest.mark.asyncio
async def test_a_first_pass_starts_at_the_last_closed_window(log: _Log, caplog) -> None:
    log.rows = [_row(i) for i in range(3)] + [_row(0, at=LAST - L)]
    with caplog.at_level("INFO"):
        res, ctx = await _pass()
    assert res.rows_checked == 3 and ctx.count == 0 and not ctx.behind
    p = log.progress()
    assert p is not None and p.through == LAST + L and p.counts == {LAST: 3}
    assert "no progress row; starting at" in caplog.text
    assert log.pages[0] == ((LAST, LAST + L), None)


@pytest.mark.asyncio
async def test_rows_are_paged_by_keyset_and_identical_rows_are_hashed_once(
    log: _Log, monkeypatch
) -> None:
    monkeypatch.setattr(mod, "VERIFY_PAGE_ROWS", 3)
    # Five identical rows (one request, one millisecond, one hash) across a page boundary.
    same = _row(7, rid="dup", row_hash="d" * 64)
    log.rows = [_row(1), _row(2), *[dict(same) for _ in range(5)], _row(9)]
    res, _ = await _pass()
    assert res.rows_checked == 8
    p = log.progress()
    assert p is not None and p.counts == {LAST: 8}
    afters = [a for _, a in log.pages]
    assert afters[0] is None and afters[1][4] == "dup"  # the page ran past its limit


@pytest.mark.asyncio
async def test_every_org_is_walked_once_across_passes_past_the_budget(
    log: _Log, monkeypatch
) -> None:
    monkeypatch.setattr(mod, "VERIFY_PAGE_ROWS", 10)
    monkeypatch.setattr(settings, "audit_verify_max_rows_per_pass", 25)
    log.rows = (
        [_row(i, org="-") for i in range(5)]
        + [_row(i, org="big-a") for i in range(30)]
        + [_row(i, org="big-b") for i in range(30)]
    )
    _seed(log, v.Progress(through=LAST, checkpoints_at=NOW))
    seen: list[tuple[str, str]] = []
    real = log.verify_page

    async def _recording(span, **kw):
        page = await real(span, **kw)
        seen.extend((r["org"], r["request_id"]) for r in page)
        return page

    from server.insights.store import audit as audit_repo

    monkeypatch.setattr(audit_repo, "verify_page", _recording)
    behind = []
    for _ in range(4):
        res, ctx = await _pass()
        behind.append(ctx.behind)
    assert sorted(seen) == sorted({(r["org"], r["request_id"]) for r in log.rows})
    assert behind == [True, True, False, False]
    p = log.progress()
    assert p is not None and p.through == LAST + L and p.counts[LAST] == 65


@pytest.mark.asyncio
async def test_a_late_pass_walks_the_missed_windows_in_one_span(log: _Log) -> None:
    log.rows = [_row(i, at=LAST - k * L) for k in range(3) for i in range(k + 1)]
    _seed(log, v.Progress(through=LAST - 2 * L, checkpoints_at=NOW))
    res, _ = await _pass()
    assert [span for span, _ in log.pages] == [(LAST - 2 * L, LAST + L)]
    p = log.progress()
    assert p is not None and p.through == LAST + L
    assert p.counts == {LAST - 2 * L: 3, LAST - L: 2, LAST: 1}
    assert res.windows_closed == 3 and res.lag_seconds == NOW - (LAST + L)


@pytest.mark.asyncio
async def test_audit_verify_span_windows_caps_the_windows_one_span_walks(
    log: _Log, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "audit_verify_span_windows", 2)
    log.rows = [_row(i, at=LAST - k * L) for k in range(3) for i in range(k + 1)]
    _seed(log, v.Progress(through=LAST - 2 * L))
    with pass_context.ensure_pass("audit_verifier"):
        res = await mod.run_pass(now=NOW)
    assert [span for span, _ in log.pages] == [(LAST - 2 * L, LAST), (LAST, LAST + L)]
    assert res.windows_closed == 3


@pytest.mark.asyncio
async def test_a_progress_row_that_does_not_decode_starts_afresh_and_is_partial(
    log: _Log,
) -> None:
    log.system.append((v.PROGRESS_EVENT, NOW, "x", '{"no": "through"}'))
    log.rows = [_row(1)]
    res, ctx = await _pass()
    assert ctx.count == 1 and ctx.first()[0] == "audit progress decode"
    assert res.rows_checked == 1 and log.progress().through == LAST + L  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_failed_progress_read_verifies_nothing_and_writes_nothing(log: _Log) -> None:
    log.fail_progress_read = True
    log.rows = [_row(1)]
    res, ctx = await _pass()
    assert ctx.count == 1 and res.rows_checked == 0 and log.pages == [] and log.system == []


@pytest.mark.asyncio
async def test_a_pass_past_half_its_deadline_writes_where_it_stopped(
    log: _Log, monkeypatch
) -> None:
    import server.workers.registry as registry

    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: 0.0)
    log.rows = [_row(1)]
    _seed(log, v.Progress(through=LAST, checkpoints_at=NOW))
    res, ctx = await _pass()
    assert res.rows_checked == 0 and ctx.behind
    p = log.progress()
    assert p is not None and p.through == LAST and p.span == (LAST, LAST + L)


@pytest.mark.asyncio
async def test_a_stopped_pass_writes_no_progress_row(log: _Log) -> None:
    log.rows = [_row(1)]
    with pytest.raises(pass_context.PassStopped):
        with pass_context.ensure_pass("audit_verifier") as ctx:
            ctx.stopped.set()
            await mod.run_pass(mod.AuditVerifierConfig(), now=NOW)
    assert log.progress() is None


@pytest.mark.asyncio
async def test_the_hold_keeps_owed_windows_open(log: _Log, monkeypatch) -> None:
    from server.memory.app import pg_delivery

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    owed = datetime.fromtimestamp(LAST - L + 5, tz=UTC)

    async def _oldest() -> datetime:
        return owed

    monkeypatch.setattr(pg_delivery, "oldest_owed_audit_ts", _oldest)
    log.rows = [_row(1, at=LAST - 2 * L), _row(1, at=LAST - L), _row(1)]
    _seed(log, v.Progress(through=LAST - 2 * L, checkpoints_at=NOW))
    res, _ = await _pass()
    assert res.rows_checked == 1 and log.progress().through == LAST - L  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_failed_hold_read_closes_no_window_and_keeps_the_position(
    log: _Log, monkeypatch
) -> None:
    from server.memory.app import pg_delivery

    monkeypatch.setattr(settings, "storage_authority", "postgres")

    async def _fails() -> None:
        raise RuntimeError("postgres down")

    monkeypatch.setattr(pg_delivery, "oldest_owed_audit_ts", _fails)
    log.rows = [_row(1)]
    at = ["o", "n", "memory.set", 1, "r", "h"]
    _seed(log, v.Progress(through=LAST, span=(LAST, LAST + L), at=at, checkpoints_at=0.0))
    ran = []

    async def _leg(cfg: Any, result: Any, **kw: Any) -> None:
        ran.append(kw.get("now"))

    monkeypatch.setattr(mod, "run_checkpoints", _leg)
    res, ctx = await _pass()
    assert ctx.first()[0] == "audit hold read" and log.pages == []
    # The leg seals by the pass's clock.
    assert ran == [datetime.fromtimestamp(NOW, UTC)]
    p = log.progress()
    assert p is not None and (p.through, p.span, p.at) == (LAST, (LAST, LAST + L), at)
    assert p.checkpoints_at == NOW


@pytest.mark.asyncio
async def test_a_break_names_its_org_and_is_reported_once(log: _Log) -> None:
    log.rows = [_row(0), _row(1, org="org-b", bad=True)]
    first, _ = await _pass()
    (brk,) = first.breaks
    assert brk["org"] == "org-b"
    assert mod.break_key(brk) == f"row:{brk['ts']}:r1:{1:064d}"
    # Re-scanned (a requeue), the same break is not reported again.
    log.system.append((v.REQUEUE_EVENT, NOW, "q", json.dumps({"starts": [LAST]})))
    again, _ = await _pass()
    assert len(again.breaks) == 1 and again.new_breaks == 0 and len(log.tamper()) == 1
    assert log.tamper()[0]["first_breaks"][0]["org"] == "org-b"


@pytest.mark.asyncio
async def test_a_failed_tamper_write_keeps_the_watermark_and_the_break(log: _Log) -> None:
    log.rows = [_row(1, bad=True)]
    _seed(log, v.Progress(through=LAST, checkpoints_at=NOW))
    log.fail_writes = {"audit.tamper_detected"}
    _, ctx = await _pass()
    assert ctx.first()[0] == "audit tamper write" and log.progress().through == LAST  # type: ignore[union-attr]
    assert ctx.public_counts == {}  # no lag a progress row does not record
    log.fail_writes = set()
    res, ctx = await _pass()
    assert res.new_breaks == 1 and log.progress().through == LAST + L  # type: ignore[union-attr]
    assert ctx.public_counts["windows_closed"] == 1


@pytest.mark.asyncio
async def test_breaks_past_one_tamper_row_are_reported_by_the_next_pass(log: _Log) -> None:
    # An org that sorts first holds more breaks than one tamper row names.
    n = mod.MAX_BREAK_KEYS + 5
    log.rows = [_row(i, org="a-decoy", bad=True) for i in range(n)]
    log.rows.append(_row(1, org="z-victim", bad=True, rid="victim"))
    _seed(log, v.Progress(through=LAST, checkpoints_at=NOW))
    first, ctx = await _pass()
    assert first.new_breaks == mod.MAX_BREAK_KEYS and ctx.behind
    second, ctx = await _pass()
    assert second.new_breaks == 6 and not ctx.behind
    keys = [k for t in log.tamper() for k in t["break_keys"]]
    assert len(set(keys)) == len(keys) == n + 1
    assert any(":victim:" in k for k in log.tamper()[1]["break_keys"])
    assert log.progress().counts == {LAST: n + 1}  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_walk_cut_at_the_break_cap_keeps_the_rows_identical_to_its_last(
    log: _Log, monkeypatch
) -> None:
    monkeypatch.setattr(mod, "MAX_BREAK_KEYS", 2)
    same = _row(5, rid="dup", row_hash="d" * 64, bad=True)
    log.rows = [_row(1, bad=True), *[dict(same) for _ in range(3)], _row(9)]
    _seed(log, v.Progress(through=LAST, checkpoints_at=NOW))
    first, _ = await _pass()
    assert first.rows_checked == 4 and log.progress().at[4] == "dup"  # type: ignore[union-attr]
    second, _ = await _pass()
    assert second.rows_checked == 1 and log.progress().counts == {LAST: 5}  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_requeued_window_is_verified_again_once(log: _Log) -> None:
    log.rows = [_row(1, at=LAST - 30 * L), _row(1)]
    _seed(log, v.Progress(through=LAST + L, checkpoints_at=NOW))
    log.system.append((v.REQUEUE_EVENT, NOW, "q", json.dumps({"starts": [LAST - 30 * L]})))
    res, _ = await _pass()
    assert res.rows_checked == 1 and log.progress().pending == []  # type: ignore[union-attr]
    res, _ = await _pass()
    assert res.rows_checked == 0


@pytest.mark.asyncio
async def test_a_recount_above_the_verified_count_queues_the_window_once(
    log: _Log, monkeypatch
) -> None:
    log.rows = [_row(1, at=LAST - L), _row(2, at=LAST - L)]
    _seed(log, v.Progress(through=LAST, counts={LAST - L: 1}))

    async def _leg(cfg: Any, result: Any, **_: Any) -> None:
        result.recounts = {LAST - L: 2}

    monkeypatch.setattr(mod, "run_checkpoints", _leg)
    res, _ = await _pass()
    assert res.rows_checked == 2  # the re-scan of LAST - L
    p = log.progress()
    assert p is not None and p.counts[LAST - L] == 2 and p.pending == []


@pytest.mark.asyncio
async def test_the_checkpoint_leg_runs_once_per_interval_across_catch_up_passes(
    log: _Log, monkeypatch
) -> None:
    ran = []

    async def _leg(cfg: Any, result: Any, **_: Any) -> None:
        ran.append(1)

    monkeypatch.setattr(mod, "run_checkpoints", _leg)
    monkeypatch.setattr(settings, "audit_verify_max_rows_per_pass", 1)
    monkeypatch.setattr(mod, "VERIFY_PAGE_ROWS", 1)
    log.rows = [_row(i) for i in range(3)]
    for _ in range(3):
        await _pass()
    assert ran == [1]


def test_worker_status_keeps_the_verifier_counts() -> None:
    from server.workers.status import public_counts_of

    ctx = pass_context.PassContext(worker="audit_verifier")
    ctx.public_counts.update(lag_seconds=5, pending_windows=2, windows_closed=3, other=1)
    assert public_counts_of(ctx) == {"lag_seconds": 5, "pending_windows": 2, "windows_closed": 3}


def test_the_history_read_uses_the_sort_key_prefix() -> None:
    import inspect

    from server.insights.store import audit as audit_repo

    src = inspect.getsource(audit_repo.reported_tamper_keys)
    assert "org = '-' AND namespace = '-' AND event_type = {et:String}" in src
