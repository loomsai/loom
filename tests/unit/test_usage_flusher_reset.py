"""The usage-event flusher is process state a test must put back:
`_reset_for_tests` empties the buffer and stops the detached flush
task without touching any client, and the next recorder starts afresh."""

from __future__ import annotations

import asyncio
import math
from typing import Any

import pytest

from server.memory.store import usage as usage


class _CH:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
    ) -> None:
        self.inserted.append((table, rows))


@pytest.mark.asyncio
async def test_reset_empties_the_buffer_and_stops_the_flusher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    await usage.record_usage_event(memory_id="m1", org="o", namespace="n", event_type="harm")
    assert len(usage._USAGE_BUFFER) == 1
    task = usage._USAGE_FLUSH_TASK
    assert task is not None and not task.done()

    usage._reset_for_tests()
    assert usage._USAGE_BUFFER == [] and usage._USAGE_FLUSH_TASK is None
    assert usage._USAGE_BUFFER_LOCK is None
    # Let the cancelled task unwind: its drain finds an empty buffer.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()
    await asyncio.sleep(0.7)
    assert ch.inserted == [], "a reset flusher must never write the dropped rows"


@pytest.mark.asyncio
async def test_next_recorder_starts_a_fresh_flusher(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    usage._reset_for_tests()
    await usage.record_usage_event(memory_id="m2", org="o", namespace="n", event_type="recall")
    assert usage._USAGE_FLUSH_TASK is not None and not usage._USAGE_FLUSH_TASK.done()
    await usage._flush_once(background=True)
    assert [r["memory_id"] for _, rows in ch.inserted for r in rows] == ["m2"]
    usage._reset_for_tests()


@pytest.mark.asyncio
async def test_the_flush_loop_tags_its_inserts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop is started by whichever request records first, in a detached
    context; its inserts carry the flusher's own tag, not that request's and
    not the `untagged:` fallback."""
    from server.core.ch import current_query_tag, set_query_tag

    tags: list[str] = []

    class _TagCH(_CH):
        async def insert(self, table, rows, settings=None, **_):
            tags.append(current_query_tag())

    monkeypatch.setattr("server.core.ch.get_client", lambda: _TagCH())
    monkeypatch.setattr(usage, "_USAGE_FLUSH_INTERVAL_S", 0.01)
    usage._reset_for_tests()
    set_query_tag("memory.search")
    await usage.record_usage_event(memory_id="m3", org="o", namespace="n", event_type="recall")
    await asyncio.sleep(0.1)
    usage._reset_for_tests()
    assert tags == [usage.USAGE_FLUSH_QUERY_TAG]


@pytest.mark.asyncio
async def test_failed_labels_retry_outside_the_bound_a_request_waits_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label insert that keeps failing (a table without the label columns) never fills
    the buffer a request flushes: the server's events still flush once per 100, and each
    flush retries the labels."""
    calls: list[tuple[str, int]] = []

    class _LabelsFail(_CH):
        async def insert(self, table, rows, settings=None, **_):
            labels = bool(rows[0]["actor"])
            calls.append(("labels" if labels else "events", len(rows)))
            if labels:
                raise RuntimeError("no such column actor")

    ch = _LabelsFail()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    usage._reset_for_tests()
    try:
        for _ in range(usage._USAGE_BUFFER_MAX):
            await usage.record_usage_event(
                memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=ch
            )
        assert calls == [("labels", 100)]
        for _ in range(usage._USAGE_BUFFER_MAX - 1):
            await usage.record_usage_event(
                memory_id="m", org="o", namespace="n", event_type="recall", ch=ch
            )
        assert calls == [("labels", 100)]
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="recall", ch=ch
        )
        assert calls[1:] == [("events", 100), ("labels", 100)]
    finally:
        usage._reset_for_tests()


# The labels a flush may hold for retry: ten times the buffer.
_RETRY_BOUND = usage._USAGE_BUFFER_MAX * 10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retried, kept", [(_RETRY_BOUND - 1, _RETRY_BOUND), (_RETRY_BOUND, 0)], ids=["at", "past"]
)
async def test_failed_labels_past_ten_times_the_buffer_are_dropped_and_counted(
    monkeypatch: pytest.MonkeyPatch, retried: int, kept: int
) -> None:
    """The labels a flush retries are bounded at 10x the buffer: a failed label insert that
    stays within it requeues every label, and one that would pass it drops them. Either
    way the failure is counted, so a retraction's label check refuses."""

    class _LabelsFail(_CH):
        async def insert(self, table, rows, settings=None, **_):
            raise RuntimeError("no such column actor")

    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=_CH()
        )
        usage._LABEL_RETRY = [dict(usage._USAGE_BUFFER[0]) for _ in range(retried)]
        failures = usage._LABEL_FAILURES
        await usage._flush_once(_LabelsFail(), background=True)
        assert len(usage._LABEL_RETRY) == kept
        assert usage._LABEL_FAILURES == failures + 1
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
async def test_the_label_check_waits_for_the_flush_already_sending_its_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flush loop has taken the buffer and its insert is in flight: a label check
    started then (a retraction about to read) answers only once that insert has landed."""
    sent = asyncio.Event()
    answer = asyncio.Event()

    class _Slow(_CH):
        async def insert(self, table, rows, settings=None, **_):
            sent.set()
            await answer.wait()
            await super().insert(table, rows, settings)

    ch = _Slow()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=ch
        )
        loop_flush = asyncio.create_task(usage._flush_once(background=True))
        await sent.wait()
        check = asyncio.create_task(usage.labels_landed(math.inf))
        await asyncio.sleep(0)
        assert not check.done()
        answer.set()
        assert await check is True
        await loop_flush
        assert [len(rows) for _, rows in ch.inserted] == [1]
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
async def test_a_full_buffer_flushes_beside_a_flush_already_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flush loop's insert is in flight: the request whose event fills the buffer
    sends its own batch at once instead of waiting behind it."""
    sent = asyncio.Event()
    answer = asyncio.Event()

    class _Slow(_CH):
        async def insert(self, table, rows, settings=None, **_):
            if not sent.is_set():
                sent.set()
                await answer.wait()
            await super().insert(table, rows, settings)

    ch = _Slow()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(memory_id="m", org="o", namespace="n", event_type="recall")
        loop_flush = asyncio.create_task(usage._flush_once(background=True))
        await sent.wait()

        async def fill() -> None:
            for _ in range(usage._USAGE_BUFFER_MAX):
                await usage.record_usage_event(
                    memory_id="m", org="o", namespace="n", event_type="recall", ch=ch
                )

        await asyncio.wait_for(fill(), timeout=5)
        assert not loop_flush.done()
        assert [len(rows) for _, rows in ch.inserted] == [usage._USAGE_BUFFER_MAX]
        answer.set()
        await loop_flush
        assert [len(rows) for _, rows in ch.inserted] == [usage._USAGE_BUFFER_MAX, 1]
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
async def test_the_label_check_refuses_when_a_later_flush_holds_the_labels_an_earlier_one_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flush in flight at the check's swap fails its label insert and requeues it; a
    second flush takes the requeued label before the check wakes. The check finds the
    retry list empty and the first flush done, but the label is still on its way: it
    answers False, and the retraction refuses rather than read without it."""
    first_sent, fail_first = asyncio.Event(), asyncio.Event()
    second_sent, answer_second = asyncio.Event(), asyncio.Event()

    class _CHs(_CH):
        async def insert(self, table, rows, settings=None, **_):
            if not first_sent.is_set():
                first_sent.set()
                await fail_first.wait()
                raise RuntimeError("ClickHouse did not answer")
            second_sent.set()
            await answer_second.wait()
            await super().insert(table, rows, settings)

    ch = _CHs()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=ch
        )
        first = asyncio.create_task(usage._flush_once(background=True))
        await first_sent.wait()
        check = asyncio.create_task(usage.labels_landed(math.inf))
        for _ in range(3):
            await asyncio.sleep(0)
        assert not check.done()  # waiting on the first flush
        # The second flush is queued on the buffer's lock before the first one requeues,
        # so it takes the requeued label ahead of the check's wake-up.
        lock = usage._buffer_lock()
        await lock.acquire()
        fail_first.set()
        for _ in range(3):
            await asyncio.sleep(0)
        second = asyncio.create_task(usage._flush_once(background=True))
        await asyncio.sleep(0)
        lock.release()
        await second_sent.wait()
        await first
        assert await check is False and usage._LABEL_RETRY == []
        answer_second.set()
        await second
        assert [len(rows) for _, rows in ch.inserted] == [1]
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("lands", [True, False])
async def test_a_cancelled_requests_flush_still_lands_or_requeues_its_labels(
    monkeypatch: pytest.MonkeyPatch, lands: bool
) -> None:
    """The request whose event filled the buffer is cancelled while its flush's insert is
    in flight. The insert goes on and the cancel waits for it: a label check waiting on
    that flush answers True once the label landed, False once it was requeued, and no
    flush is left in flight."""
    sent, answer = asyncio.Event(), asyncio.Event()

    class _Slow(_CH):
        async def insert(self, table, rows, settings=None, **_):
            sent.set()
            await answer.wait()
            if not lands:
                raise RuntimeError("ClickHouse did not answer")
            await super().insert(table, rows, settings)

    ch = _Slow()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=ch
        )
        request = asyncio.create_task(usage._flush_once(ch, background=False))
        await sent.wait()
        check = asyncio.create_task(usage.labels_landed(math.inf))
        await asyncio.sleep(0)
        request.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert not request.done() and not check.done()
        answer.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert await check is lands
        assert usage._IN_FLIGHT == set()
        assert [len(rows) for _, rows in ch.inserted] == ([1] if lands else [])
        assert len(usage._LABEL_RETRY) == (0 if lands else 1)
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", ["request", "flush"])
async def test_a_flush_cancelled_twice_in_its_cleanup_leaves_no_label_check_waiting(
    monkeypatch: pytest.MonkeyPatch, cancelled: str
) -> None:
    """The flush's insert has answered and its cleanup waits for the buffer's lock when
    the request, or the flush's own task (a shutdown), is cancelled twice. The flush left
    the in-flight set before that wait, so a later label check answers at once."""
    from server.core import shielded

    sent, answer = asyncio.Event(), asyncio.Event()

    class _Slow(_CH):
        async def insert(self, table, rows, settings=None, **_):
            sent.set()
            await answer.wait()
            await super().insert(table, rows, settings)

    ch = _Slow()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=ch
        )
        request = asyncio.create_task(usage._flush_once(ch, background=False))
        await sent.wait()
        target = request
        if cancelled == "flush":
            (target,) = [t for t in shielded._running if t.get_name() == "memory_usage.flush"]
        lock = usage._buffer_lock()
        await lock.acquire()
        answer.set()
        for _ in range(3):
            await asyncio.sleep(0)
        for _ in range(2):
            target.cancel()
            await asyncio.sleep(0)
        lock.release()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert usage._IN_FLIGHT == set()
        assert await asyncio.wait_for(usage.labels_landed(math.inf), timeout=1) is True
        assert [len(rows) for _, rows in ch.inserted] == [1]
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
async def test_the_label_check_answers_false_once_its_wait_runs_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flush in flight at the check's swap has not answered within `wait_s` (what is
    left of the retraction's budget): the check answers False, the retraction's 503,
    rather than wait on."""
    sent, answer = asyncio.Event(), asyncio.Event()

    class _Slow(_CH):
        async def insert(self, table, rows, settings=None, **_):
            sent.set()
            await answer.wait()
            await super().insert(table, rows, settings)

    ch = _Slow()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=ch
        )
        loop_flush = asyncio.create_task(usage._flush_once(background=True))
        await sent.wait()
        check = usage.labels_landed(0.05)
        assert await asyncio.wait_for(check, timeout=1) is False
        answer.set()
        await loop_flush
        assert [len(rows) for _, rows in ch.inserted] == [1]
        assert usage._IN_FLIGHT == set()
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
async def test_the_shutdown_drain_waits_for_a_tick_still_sending(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A loop tick has taken the buffer and its insert is in flight when the shutdown
    drain starts: the drain answers once that insert lands, and when its wait runs out
    first it says how many flushes it left sending."""
    sent, answer = asyncio.Event(), asyncio.Event()

    class _Slow(_CH):
        async def insert(self, table, rows, settings=None, **_):
            sent.set()
            await answer.wait()
            await super().insert(table, rows, settings)

    ch = _Slow()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(memory_id="m", org="o", namespace="n", event_type="recall")
        tick = asyncio.create_task(usage._flush_once(background=True))
        await sent.wait()
        with caplog.at_level("WARNING", logger=usage.log.name):
            assert await usage.drain(wait_s=0.05) is False
        assert "1 flushes still sending" in caplog.text
        drain = asyncio.create_task(usage.drain(wait_s=5.0))
        for _ in range(3):
            await asyncio.sleep(0)
        assert not drain.done()
        answer.set()
        assert await drain is True
        await tick
        assert [len(rows) for _, rows in ch.inserted] == [1]
    finally:
        usage._reset_for_tests()
