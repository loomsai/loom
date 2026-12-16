"""The purge window of the vector indexes: automatic purges of a namespace share one
rebuild a window. The first windowed request after the last rebuild's start writes a
`purge_due` row whose `due_at` closes the window, later ones write nothing unless they
must close it sooner, and a pending `purge` request answers them all."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

ORG, NS = "acme", "team"
HOUR_MS = 3_600_000


def _state(
    *,
    started_ms: int | None = 7 * HOUR_MS,
    purge_ms: int | None = None,
    due_ms: int | None = None,
    past_ms: int | None = None,
) -> IndexState:
    return vi.index_state({"org": ORG, "namespace": NS})._replace(
        build=vi.READY,
        ages_ms={vi.STARTED_AT: started_ms} if started_ms is not None else {},
        purge_age_ms=purge_ms,
        purge_due_age_ms=due_ms,
        purge_due_past_ms=past_ms,
    )


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[IndexState]:
    states: list[IndexState] = [_state()]

    async def has_method(spec: Any, org: str, ns: str) -> bool:
        return True

    async def build_state(spec: Any, org: str, ns: str, *, ch: Any = None) -> IndexState:
        return states[-1]

    monkeypatch.setattr(index_state, "_has_method", has_method)
    monkeypatch.setattr(index_state, "build_state", build_state)
    return states


def _writes(ch: RecordingCH) -> list[Any]:
    return [s for s in ch.statements(kind="execute") if "'purge_due'" in s.sql]


def _purges(ch: RecordingCH) -> list[Any]:
    return [s for s in ch.statements(kind="execute") if "'purge'" in s.sql]


async def test_the_first_request_after_the_rebuild_opens_a_window(held: list[IndexState]) -> None:
    ch = RecordingCH()
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", ch=ch)
    (write,) = _writes(ch)
    assert write.params["window"] == vi.PURGE_WINDOW_SECONDS == 43_200
    assert write.params["due_by"] is None
    assert "least(now64(3, 'UTC') + toIntervalSecond({window:UInt32})" in write.sql


async def test_a_second_request_in_the_window_writes_nothing(held: list[IndexState]) -> None:
    held.append(_state(due_ms=HOUR_MS, past_ms=-11 * HOUR_MS))
    ch = RecordingCH()
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", ch=ch)
    assert _writes(ch) == []


@pytest.mark.parametrize("due_by_h", [None, 3])
async def test_a_closed_window_with_its_rebuild_owed_writes_nothing(
    held: list[IndexState], due_by_h: int | None
) -> None:
    """A window newer than the build's start that closed a minute ago, which no audit
    has answered yet: a request writes nothing, so the rebuild stays owed at the next
    audit instead of a window opened from now."""
    held.append(_state(due_ms=HOUR_MS, past_ms=60_000))
    ch = RecordingCH()
    due_by = None if due_by_h is None else utc_now() + timedelta(hours=due_by_h)
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", due_by=due_by, ch=ch)
    assert ch.calls == []


async def test_a_due_by_already_past_is_the_close_written(held: list[IndexState]) -> None:
    """A removal past its purge deadline over a window that closed after it: the row it
    writes closes at that `due_by` (the statement takes the least close; the
    clickhouse-local case below runs it), never a window from now."""
    held.append(_state(due_ms=HOUR_MS, past_ms=60_000))
    ch = RecordingCH()
    past = utc_now() - timedelta(hours=1)
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", due_by=past, ch=ch)
    (write,) = _writes(ch)
    assert write.params["due_by"] == past
    assert _purges(ch) == []


async def test_a_request_after_the_windows_rebuild_opens_a_new_one(held: list[IndexState]) -> None:
    # the windowed request is older than the build's start: answered already
    held.append(_state(started_ms=HOUR_MS, due_ms=13 * HOUR_MS, past_ms=HOUR_MS))
    ch = RecordingCH()
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", ch=ch)
    assert len(_writes(ch)) == 1


async def test_a_pending_purge_absorbs_a_windowed_request(held: list[IndexState]) -> None:
    held.append(_state(purge_ms=HOUR_MS))
    ch = RecordingCH()
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", ch=ch)
    await index_state.request_purge_within(
        DOCUMENT_INDEX, ORG, NS, actor="w", due_by=utc_now() + timedelta(hours=1), ch=ch
    )
    assert _writes(ch) == []


async def test_due_by_only_ever_pulls_a_window_in(held: list[IndexState]) -> None:
    ch = RecordingCH()
    soon = utc_now() + timedelta(hours=2)
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", due_by=soon, ch=ch)
    assert _writes(ch)[0].params["due_by"] == soon
    # a window pending for 11 more hours, and a removal that needs it closed in 3
    held.append(_state(due_ms=HOUR_MS, past_ms=-11 * HOUR_MS))
    await index_state.request_purge_within(
        DOCUMENT_INDEX, ORG, NS, actor="w", due_by=utc_now() + timedelta(hours=3), ch=ch
    )
    assert len(_writes(ch)) == 2
    # one that may wait 20 hours: the pending window closes sooner
    await index_state.request_purge_within(
        DOCUMENT_INDEX, ORG, NS, actor="w", due_by=utc_now() + timedelta(hours=20), ch=ch
    )
    assert len(_writes(ch)) == 2


async def test_a_naive_due_by_as_clickhouse_reads_one_is_compared(
    held: list[IndexState],
) -> None:
    """The purge worker's `due_by` is a removal's `changed_at` read from a DateTime64
    column, naive UTC."""
    held.append(_state(due_ms=HOUR_MS, past_ms=-11 * HOUR_MS))
    ch = RecordingCH()
    naive = (utc_now() + timedelta(hours=3)).replace(tzinfo=None)
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", due_by=naive, ch=ch)
    assert _writes(ch)[0].params["due_by"] == naive
    await index_state.request_purge_within(
        DOCUMENT_INDEX, ORG, NS, actor="w", due_by=naive + timedelta(hours=17), ch=ch
    )
    assert len(_writes(ch)) == 1


# A `purge_due` row whose window closes `ahead` seconds from now, written a second ago.
_HELD = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, detail, written_at) "
    "SELECT 'o', 'a', 'purge_due', toJSONString(map('due_at', "
    "toString(now64(3, 'UTC') + toIntervalSecond({ahead:Int32})))), "
    "now64(3) - toIntervalSecond(1)"
)
# Seconds from now to the close the slot's newest row holds.
_CLOSES_IN = (
    "SELECT dateDiff('millisecond', now64(3, 'UTC'), parseDateTime64BestEffort("
    "JSONExtractString(argMax(detail, written_at), 'due_at'), 3, 'UTC')) / 1000 AS s "
    "FROM loom.chunk_vector_state FINAL WHERE org = 'o' AND namespace = 'a' "
    "AND slot = 'purge_due'"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("held_s", "due_by_s", "closes_s"),
    [
        (3600, None, 3600),
        (None, None, vi.PURGE_WINDOW_SECONDS),
        (-3600, None, vi.PURGE_WINDOW_SECONDS),
        (7200, 1800, 1800),
        (3600, 7200, 3600),
        (-60, -3600, -3600),
    ],
    ids=[
        "a pending close stays",
        "an empty slot opens the window",
        "a close a rebuild answered opens the window",
        "a sooner due_by pulls it in",
        "a later due_by keeps the pending close",
        "a due_by already past is the close",
    ],
)
def test_the_write_keeps_a_pending_window_that_closes_sooner(
    tmp_path: Path, held_s: int | None, due_by_s: int | None, closes_s: int
) -> None:
    """Run on clickhouse-local: a writer that read the state before another wrote a
    sooner close never pushes that window later. The write keeps a held close still to
    come and opens the window from now for an empty slot or a past close, which a writer
    that read the state writes over only once a rebuild answered it; `due_by` only ever
    pulls it in."""
    run([ddl("chunk_vector_state")], "SELECT 1", path=tmp_path)
    if held_s is not None:
        run([], _HELD, {"ahead": held_s}, path=tmp_path)
    due_by = None if due_by_s is None else utc_now() + timedelta(seconds=due_by_s)
    run(
        [],
        index_state.sql(DOCUMENT_INDEX).write_purge_due,
        {
            "org": "o",
            "ns": "a",
            "window": vi.PURGE_WINDOW_SECONDS,
            "due_by": due_by,
            "actor": "w",
        },
        path=tmp_path,
    )
    (row,) = run([], _CLOSES_IN, path=tmp_path)
    assert float(row["s"]) == pytest.approx(closes_s, abs=60)


@pytest.mark.parametrize("due_by_h", [None, 3])
async def test_an_unreadable_state_asks_for_the_rebuild_now(
    monkeypatch: pytest.MonkeyPatch, due_by_h: int | None
) -> None:
    """The state it cannot read may hold a window that closed after the last build
    started, its rebuild still owed: a `purge_due` row would move that close out, a
    `purge` row has the next audit answer it and this request."""

    async def has_method(spec: Any, org: str, ns: str) -> bool:
        return True

    async def unreadable(*a: Any, **k: Any) -> IndexState:
        raise RuntimeError("state unreadable")

    monkeypatch.setattr(index_state, "_has_method", has_method)
    monkeypatch.setattr(index_state, "build_state", unreadable)
    ch = RecordingCH()
    due_by = None if due_by_h is None else utc_now() + timedelta(hours=due_by_h)
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", due_by=due_by, ch=ch)
    assert _writes(ch) == []
    (write,) = _purges(ch)
    assert write.sql == index_state.sql(DOCUMENT_INDEX).write_purge


async def test_an_index_turned_off_or_without_a_method_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_method(spec: Any, org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(index_state, "_has_method", no_method)
    ch = RecordingCH()
    await index_state.request_purge_within(DOCUMENT_INDEX, ORG, NS, actor="w", ch=ch)
    assert ch.calls == []


def test_the_audit_waits_for_due_at() -> None:
    assert not _state(due_ms=HOUR_MS, past_ms=-60_000).purge_due_since_start()
    assert _state(due_ms=HOUR_MS, past_ms=1).purge_due_since_start()
    # an unreadable due_at counts as passed
    assert _state(due_ms=HOUR_MS, past_ms=None).purge_due_since_start()
    # a request older than the build's start is answered
    assert not _state(started_ms=HOUR_MS, due_ms=2 * HOUR_MS, past_ms=1).purge_due_since_start()


def test_a_window_closing_within_a_minute_of_due_by_counts_as_no_later() -> None:
    pending = _state(due_ms=HOUR_MS, past_ms=-3 * HOUR_MS)
    assert pending.purge_due_by(3 * HOUR_MS - 30_000)
    assert not pending.purge_due_by(2 * HOUR_MS)


def test_the_state_read_fills_the_window_fields() -> None:
    state = vi.index_state(
        {"org": ORG, "namespace": NS, "purge_due_age_ms": 5, "purge_due_past_ms": -7}
    )
    assert (state.purge_due_age_ms, state.purge_due_past_ms) == (5, -7)
    assert "purge_due_past_ms" in index_state.sql(DOCUMENT_INDEX).build_state
