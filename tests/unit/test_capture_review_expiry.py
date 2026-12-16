"""The expiry pass of capture review: the statements it reads (`capture_queue`, and the
counts of `memory.proposals mine`), run on clickhouse-local, and `capture_review.expire`,
which rejects as the writer's own decider, audits as the server's process and never fails
the capture it runs before."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import capture_review, pipeline
from server.memory.app.pipeline_state import WorkflowState
from server.memory.app.proposals import Decider, DecideResult
from server.memory.domain.capture_review import (
    BACKLOG,
    DAY_SECONDS,
    EXPIRED,
    PROCESS_ACTOR,
    expiring_before,
)
from server.memory.domain.provenance import pipeline_actor
from server.memory.store import proposals as proposals_repo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

WRITER = "process:sa:agent"
OTHER = "process:sa:other"
NOW = 2_000_000_000
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _at(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M:%S")


def _row(n: int, *, at: int, **fields: Any) -> dict[str, Any]:
    """A waiting capture of WRITER written at `at`, with `fields` over it."""
    row = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "s1",
        "memory_key": f"k{n}",
        "memory_id": f"00000000-0000-0000-0000-{n:012d}",
        "version": 1,
        "value": f'"fact {n}"',
        "content_sha256": f"{n:064d}",
        "status": "proposed",
        "actor": WRITER,
        "source_class": "extracted",
        "created_at": _at(at),
        "updated_at": _at(at),
        "tombstoned_at": None,
    }
    return {**row, **fields}


async def _store(tmp_path: Path, rows: list[dict[str, Any]]) -> KeptCH:
    """A memory table holding `rows`, inserted in one statement."""
    ch = KeptCH(tmp_path, ddl("memory"))
    cols = list(rows[0])
    data = "\n".join(json.dumps({c: r.get(c) for c in cols}) for r in rows)
    names = ", ".join(cols)
    await ch.execute(
        f"INSERT INTO loom.memory ({names}) SELECT {names} FROM format(JSONEachRow, $${data}$$)"
    )
    return ch


def _waiting_and_others(now: int) -> list[dict[str, Any]]:
    """Four waiting captures of WRITER, a day apart, oldest first, and rows none of the
    expiry reads count as its waiting captures."""
    return [
        *(_row(n, at=now - (10 - n) * DAY_SECONDS) for n in range(4)),
        # A capture decided since: its newest version is rejected.
        _row(4, at=now - 20 * DAY_SECONDS),
        _row(4, at=now - 20 * DAY_SECONDS, version=2, status="rejected"),
        _row(5, at=now - 20 * DAY_SECONDS, actor=OTHER),
        _row(6, at=now - 20 * DAY_SECONDS, session_id="-"),
        _row(7, at=now - 20 * DAY_SECONDS, tombstoned_at=_at(now - DAY_SECONDS)),
    ]


@needs_clickhouse
async def test_the_capture_queue_counts_every_waiting_capture_past_its_limit(
    tmp_path: Path,
) -> None:
    """Fails when the queue lists anything but the writer's own waiting captures, oldest
    first, or when its total counts only the rows the LIMIT kept."""
    now = NOW
    ch = await _store(tmp_path, _waiting_and_others(now))
    rows, total = await proposals_repo.capture_queue(ch, "o", "n", WRITER, limit=2)
    assert total == 4
    assert [(r["memory_key"], r["at"]) for r in rows] == [
        ("k0", now - 10 * DAY_SECONDS),
        ("k1", now - 9 * DAY_SECONDS),
    ]
    assert await proposals_repo.capture_queue(ch, "o", "other", WRITER, limit=2) == ([], 0)


@needs_clickhouse
async def test_the_counts_agree_with_each_rows_expiring_flag(tmp_path: Path) -> None:
    """Fails when `expiring_3d` counts other rows than those a `mine` page marks
    `expiring` (`updated < expiring_before`), at the cutoff and on either side of it, or
    when the counts reach another writer's or a decided capture."""
    now = NOW
    ch = await _store(tmp_path, _waiting_and_others(now))
    rows, _ = await proposals_repo.capture_queue(ch, "o", "n", WRITER, limit=10)
    filters = {"prefix": "", "tags": [], "keys": [], "scope": WHOLE_NAMESPACE}
    for offered_days_ago in (0, 8, 9, 20):
        cut = expiring_before(now - offered_days_ago * DAY_SECONDS - 1, now=now, ttl_days=12)
        marked = sum(1 for r in rows if int(r["at"]) < cut)
        counts = await proposals_repo.count_captures(
            ch, "o", "n", **filters, captures_of=WRITER, expiring_before=cut
        )
        assert counts == (4, marked), offered_days_ago
    every = await proposals_repo.count_captures(
        ch, "o", "n", **filters, captures_of="", expiring_before=0
    )
    assert every == (5, 0), "every capture but the decided and deleted ones"


@needs_clickhouse
async def test_the_deleted_captures_of_the_last_seven_days_are_counted(tmp_path: Path) -> None:
    """Fails when a capture deleted more than 7 days ago, a deleted memory that is no
    capture, or another writer's capture is counted for the writer."""
    now = NOW
    gone = _at(now - DAY_SECONDS)
    ch = await _store(
        tmp_path,
        [
            _row(0, at=now - 30 * DAY_SECONDS, tombstoned_at=gone, status="active"),
            _row(1, at=now - 30 * DAY_SECONDS, tombstoned_at=gone),
            _row(2, at=now - 30 * DAY_SECONDS, tombstoned_at=_at(now - 8 * DAY_SECONDS)),
            _row(3, at=now - 30 * DAY_SECONDS, tombstoned_at=gone, session_id="-"),
            _row(4, at=now - 30 * DAY_SECONDS, tombstoned_at=gone, actor=OTHER),
            _row(5, at=now - 30 * DAY_SECONDS),
        ],
    )
    since = now - 7 * DAY_SECONDS
    mine = await proposals_repo.count_deleted_captures(
        ch, "o", "n", scope=WHOLE_NAMESPACE, captures_of=WRITER, since=since
    )
    every = await proposals_repo.count_deleted_captures(
        ch, "o", "n", scope=WHOLE_NAMESPACE, captures_of="", since=since
    )
    assert (mine, every) == (2, 3)


def _queued(monkeypatch: pytest.MonkeyPatch, rows: list[tuple[str, str, int]], total: int) -> None:
    async def capture_queue(
        ch: Any, org: str, namespace: str, actor: str, *, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        assert actor == WRITER
        return [{"memory_key": k, "content_sha256": s, "at": at} for k, s, at in rows], total

    monkeypatch.setattr(capture_review.proposals_repo, "capture_queue", capture_queue)


async def test_expire_audit_actor_is_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an expiry decides as anyone but the writer's own decider, which picks
    only that writer's captures, or is audited as the writer's drop instead of the
    server's process; when one call names a key twice; or when a rejection goes uncounted
    in the drops ledger."""
    from server.memory.app import conflicts_ops, drops, proposals

    old = NOW - 20 * DAY_SECONDS
    rows = [("a", "sha-a1", old), ("a", "sha-a2", old + 1), ("b", "sha-b", NOW - 2)]
    _queued(monkeypatch, [*rows, ("c", "sha-c", NOW - 1)], total=4)
    calls: list[dict[str, Any]] = []

    async def decide(org: str, ns: str, keys: list[str], decision: str, **kw: Any) -> list[Any]:
        calls.append({"keys": keys, "decision": decision, **kw})
        return [DecideResult(k, k != "b", "rejected") for k in keys]

    dropped: list[tuple[str, str]] = []
    forgotten: list[str] = []
    monkeypatch.setattr(proposals, "decide", decide)
    monkeypatch.setattr(
        drops, "record_drop", lambda o, n, stage, why, **kw: dropped.append((why, kw["item"]))
    )
    monkeypatch.setattr(conflicts_ops, "forget_review_counts", lambda o, n: forgotten.append(n))
    monkeypatch.setattr(capture_review, "now_seconds", lambda: NOW)
    monkeypatch.setattr(capture_review.settings, "memory_capture_proposal_cap", 1)
    monkeypatch.setattr(capture_review.settings, "memory_capture_proposal_ttl_days", 14)

    offer = datetime.fromtimestamp(NOW, UTC)
    with pipeline_actor(WRITER):
        await capture_review.expire("o", "n", offer, n_new=0)

    assert [(c["keys"], c["reason"], c["approved_sha256"]) for c in calls] == [
        (["a"], EXPIRED, {"a": "sha-a1"}),
        (["a"], EXPIRED, {"a": "sha-a2"}),
        (["b"], BACKLOG, {"b": "sha-b"}),
    ]
    for call in calls:
        assert call["decision"] == "reject"
        assert call["actor"] == PROCESS_ACTOR
        assert call["decider"] == Decider(own_actor=WRITER, internal=True)
        assert call["decider"].writer_only
    assert dropped == [(EXPIRED, "a"), (EXPIRED, "a")]
    assert forgotten == ["n"]


async def test_expire_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an unreadable queue fails the capture it runs before, or goes unnoted."""
    from server.observability import degradations

    async def down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("ClickHouse unavailable")

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(capture_review.proposals_repo, "capture_queue", down)
    monkeypatch.setattr(degradations, "partial", lambda op, effect, e: noted.append((op, effect)))
    with pipeline_actor(WRITER):
        await capture_review.expire("o", "n", None, n_new=3)
    assert noted == [("memory", "capture_expiry_skipped")]


async def test_expire_without_a_writer_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a batch with no writer behind it picks captures: a pick by key could
    then reach another writer's row."""

    async def no_read(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no writer, no queue read")

    monkeypatch.setattr(capture_review.proposals_repo, "capture_queue", no_read)
    await capture_review.expire("o", "n", datetime.now(UTC), n_new=1)


class _Stop(Exception):
    """Ends the bulk write right after the expiry pass."""


@pytest.mark.parametrize(
    ("propose", "offered", "facts", "want"),
    [
        (True, None, 2, [2]),
        (True, timedelta(days=1), 0, [0]),
        (False, timedelta(days=1), 2, [0]),
        (False, None, 2, []),
    ],
    ids=["held", "held, nothing extracted", "served with an offer", "neither"],
)
async def test_the_bulk_write_runs_the_expiry_pass_first(
    monkeypatch: pytest.MonkeyPatch,
    propose: bool,
    offered: timedelta | None,
    facts: int,
    want: list[int],
) -> None:
    """Fails when the expiry pass does not run once before a held capture writes, or
    before a served batch that sent an offer, also when nothing was extracted; when it
    runs for a batch that asked for neither; or when a served batch counts its facts as
    new waiting rows."""
    ran: list[int] = []
    offer = None if offered is None else datetime.now(UTC) - offered

    async def expire(org: str, ns: str, before: Any, *, n_new: int) -> None:
        assert (org, ns, before) == ("o", "n", offer)
        ran.append(n_new)

    async def stop(*_a: Any, **_k: Any) -> Any:
        raise _Stop

    monkeypatch.setattr(capture_review, "expire", expire)
    monkeypatch.setattr(pipeline, "_newest_wins", stop)
    state = WorkflowState(
        org="o",
        namespace="n",
        session_id="s1",
        propose=propose,
        expire_before=offer,
        extracted_facts=[{"key": f"k{n}", "value": f"fact {n}"} for n in range(facts)],
        operator_policy="no premise facts",
    )
    try:
        await pipeline._step_bulk_write(state, {})
    except _Stop:
        pass
    assert ran == want
