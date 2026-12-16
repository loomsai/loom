"""memory.reindex pages with a cursor, so `force` reaches every memory of a namespace
larger than a page, and a memory whose only vector row is a stub counts as missing."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

import pytest

from server.core import write_deadline
from server.core.errors import RequestDeadlineError, ValidationError
from tests.unit.test_memory_reindex_mirror import _CH, _at, _memory_mirror_row, _run


def _order(r: dict[str, Any]) -> tuple[Any, ...]:
    return (int(_at(r).timestamp()), r["agent"], r["user_id"], r["session_id"], r["memory_key"])


class _PagingCH(_CH):
    """Answers the page read as ClickHouse would: newest first, below the cursor, a page."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "AS created_at_s" not in sql:
            return await super().query_all(sql, params)
        self.sql.append(sql)
        p = params or {}
        rows = sorted(self.rows, key=_order, reverse=True)
        if "at" in p:
            bound = (p["at"], p["agent"], p["user"], p["session"], p["key"])
            rows = [r for r in rows if _order(r) < bound]
        return [{**r, "created_at_s": _order(r)[0]} for r in rows[: p["lim"]]]


def _memories(n: int) -> list[dict[str, Any]]:
    base = _memory_mirror_row()
    return [
        {**base, "memory_key": f"k{i}", "created_at": base["created_at"] + timedelta(seconds=i)}
        for i in range(n)
    ]


def _keys(ch: _CH) -> list[str]:
    return [r["memory_key"] for _table, rows in ch.inserted for r in rows]


def test_a_forced_reindex_follows_its_cursor_to_the_oldest_memory(monkeypatch: Any) -> None:
    ch = _PagingCH(_memories(5))
    pages, cursor = [], None
    for _ in range(5):
        out = _run(monkeypatch, ch, force=True, limit=2, **({"cursor": cursor} if cursor else {}))
        pages.append(out.processed)
        cursor = out.next_cursor
        if cursor is None:
            break
    assert pages == [2, 2, 1]
    assert _keys(ch) == ["k4", "k3", "k2", "k1", "k0"]  # each once, newest first


def test_a_page_short_of_the_limit_ends_the_walk(monkeypatch: Any) -> None:
    out = _run(monkeypatch, _PagingCH(_memories(1)), force=True, limit=2)
    assert out.processed == 1 and out.next_cursor is None


def test_a_cursor_of_another_namespace_or_force_or_edited_is_refused(monkeypatch: Any) -> None:
    from server.memory.app.ops import _reindex_position

    cursor = _run(monkeypatch, _PagingCH(_memories(3)), force=True, limit=2).next_cursor
    assert cursor
    assert _reindex_position(cursor, ("memory.reindex", "o", "n", "force")).key == "k1"
    with pytest.raises(ValidationError):
        _reindex_position(cursor, ("memory.reindex", "o", "other", "force"))
    with pytest.raises(ValidationError):  # a forced walk's cursor, read back without force
        _run(monkeypatch, _PagingCH(_memories(3)), cursor=cursor)
    with pytest.raises(ValidationError):
        _run(monkeypatch, _PagingCH(_memories(3)), cursor=cursor[:-4] + "AAAA")


def _walk(monkeypatch: Any, ch: _CH, **inp: Any) -> list[int]:
    pages, cursor = [], None
    for _ in range(10):
        out = _run(monkeypatch, ch, **inp, **({"cursor": cursor} if cursor else {}))
        pages.append(out.processed)
        cursor = out.next_cursor
        if cursor is None:
            return pages
    raise AssertionError("the walk did not end")


def test_memories_of_one_second_split_by_a_page_are_each_read_once(monkeypatch: Any) -> None:
    base = _memory_mirror_row()
    tied = [{**base, "memory_key": f"k{i}"} for i in range(5)]  # one created_at
    ch = _PagingCH(tied)
    assert _walk(monkeypatch, ch, force=True, limit=2) == [2, 2, 1]
    assert _keys(ch) == ["k4", "k3", "k2", "k1", "k0"]  # the identity breaks the tie


def test_a_page_whose_inserts_are_withheld_still_goes_on(monkeypatch: Any) -> None:
    from server.memory import store as mr

    async def withheld(rows: list[dict[str, Any]], **_k: Any) -> list[dict[str, Any]]:
        return []

    async def index(_rows: list[dict[str, Any]], **_k: Any) -> None:
        return None

    monkeypatch.setattr(mr, "insert_embedding_rows", withheld)
    monkeypatch.setattr(mr, "index_late_rows", index)
    ch = _PagingCH(_memories(3))
    assert _walk(monkeypatch, ch, force=True, limit=2) == [0, 0]
    pages = [s for s in ch.sql if "AS created_at_s" in s]
    assert len(pages) == 2 and "< ({at:Int64}" in pages[1]  # the second read is below


class _RefusesOneText:
    """A provider that refuses every batch holding a text that starts with "refused" and
    embeds each other batch, counting its calls."""

    model_name, dim = "fake-model", 3

    def __init__(self, error: Exception | None = None) -> None:
        from server.embedding._provider import EmbedderInputTooLarge

        self.error = error or EmbedderInputTooLarge("input is 9000 tokens")
        self.calls = 0

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if any(t.startswith("refused") for t in texts):
            raise self.error
        return [[0.1, 0.2, 0.3] for _ in texts]


def _refuse(rows: list[dict[str, Any]], *at: int) -> list[dict[str, Any]]:
    return [
        {**r, "content_excerpt": "refused " + r["content_excerpt"]} if i in at else r
        for i, r in enumerate(rows)
    ]


@pytest.mark.parametrize("kind", ["too long here", "400", "403", "413", "422"])
def test_a_refused_text_leaves_only_its_row_out(
    monkeypatch: Any, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """A 403 too: a proxy in front of the provider can answer one text's content 403."""
    from tests.unit.test_code_embed_credentials import _status
    from tests.unit.test_memory_reindex_mirror import _run_with

    error = None if kind == "too long here" else _status(int(kind))
    embedder = _RefusesOneText(error)
    ch = _PagingCH(_refuse(_memories(3), 1))
    with caplog.at_level(logging.WARNING, logger="server.memory.app.ops"):
        out = _run_with(monkeypatch, ch, embedder, force=True, limit=3)
    assert out.processed == 2 and out.left_out == 1 and sorted(_keys(ch)) == ["k0", "k2"]
    # the warning names the refusal by its status, or by its class when it has none
    why = "EmbedderInputTooLarge" if kind == "too long here" else kind
    assert f"memory.reindex: 1 of 3 rows left out ({why})" in caplog.messages
    # The page, [k2], [k1, k0], [k1], [k0]; a provider's refusal adds one probe a call.
    assert embedder.calls == (5 if kind == "too long here" else 6)


def test_a_refused_text_is_found_by_halves_not_by_a_call_per_row(monkeypatch: Any) -> None:
    from tests.unit.test_memory_reindex_mirror import _run_with

    embedder = _RefusesOneText()
    ch = _PagingCH(_refuse(_memories(16), 5))
    out = _run_with(monkeypatch, ch, embedder, force=True, limit=16)
    assert out.processed == 15 and out.left_out == 1
    assert embedder.calls == 9  # the page, then two halves at each of four levels; 17 one by one


@pytest.mark.parametrize("kind", ["too long here", "too long at the provider"])
def test_a_page_of_refused_texts_leaves_them_all_out_and_goes_on(
    monkeypatch: Any, kind: str
) -> None:
    """What a walk meets once every other memory has a vector: only refused ones. They are
    left out and the cursor goes on, so a later call is not stuck behind them."""
    from tests.unit.test_code_embed_credentials import _status
    from tests.unit.test_memory_reindex_mirror import _run_with

    error = None if kind == "too long here" else _status(400)
    ch = _PagingCH(_refuse(_memories(3), 0, 1, 2))
    out = _run_with(monkeypatch, ch, _RefusesOneText(error), force=True, limit=2)
    assert out.processed == 0 and out.left_out == 2 and out.next_cursor and _keys(ch) == []


class _SlowOnOneText(_RefusesOneText):
    """`_RefusesOneText` that, while `slow`, takes longer than any test waits to embed a
    batch holding a text that starts with "slow"."""

    slow = True

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        got = await super().embed_many(texts)
        if self.slow and any(t.startswith("slow") for t in texts):
            await asyncio.sleep(30)
        return got


def _slow(rows: list[dict[str, Any]], *at: int) -> list[dict[str, Any]]:
    return [
        {**r, "content_excerpt": "slow " + r["content_excerpt"]} if i in at else r
        for i, r in enumerate(rows)
    ]


@pytest.mark.parametrize(
    ("refused", "processed", "left_out", "written"),
    [
        # [k3, k2, k1, k0] refused, [k3, k2] embedded, [k1, k0] refused, [k1] outlasts it
        ((0,), 2, 0, ["k3", "k2"]),
        # [k3, k2, k1, k0] refused, [k3, k2] refused, [k3] embedded, [k2] left out,
        # [k1, k0] refused, [k1] outlasts it
        ((0, 2), 1, 1, ["k3"]),
    ],
)
def test_the_write_deadline_ends_a_page_at_the_last_row_decided(
    monkeypatch: Any, refused: tuple[int, ...], processed: int, left_out: int, written: list[str]
) -> None:
    """A page of refused texts on a slow provider can outlast the request's write deadline.
    The embedding stops in time for the writes: the rows decided are written and the cursor
    names the last of them, a row left out too, so the next call goes on from there instead
    of failing the same page again. The page is the walk's last (short of the limit), so
    the cursor comes from the early end alone."""
    from server.memory.app.ops import _reindex_position
    from tests.unit.test_memory_reindex_mirror import _run_with

    left = write_deadline.HANDOFF_BEFORE_DEADLINE_S + 0.5
    monkeypatch.setattr(write_deadline, "left_s", lambda: left)
    ch = _PagingCH(_slow(_refuse(_memories(4), *refused), 1))
    embedder = _SlowOnOneText()
    out = _run_with(monkeypatch, ch, embedder, force=True, limit=5)
    assert (out.processed, out.left_out, _keys(ch)) == (processed, left_out, written)
    assert out.next_cursor
    assert _reindex_position(out.next_cursor, ("memory.reindex", "o", "n", "force")).key == "k2"
    embedder.slow = False
    out = _run_with(monkeypatch, ch, embedder, force=True, limit=5, cursor=out.next_cursor)
    assert out.processed == 1 and out.left_out == 1 and out.next_cursor is None
    assert _keys(ch) == [*written, "k1"]


@pytest.mark.parametrize(
    ("over_handoff", "slow", "calls"),
    [(-1.0, False, 0), (0.3, True, 1)],
    ids=["a minute or less left", "nothing decided in time"],
)
def test_a_page_with_no_row_decided_before_the_deadline_is_refused(
    monkeypatch: Any, over_handoff: float, slow: bool, calls: int
) -> None:
    """A page that decides no row before the deadline writes nothing and answers 504. With
    a minute or less left it does not start: no embedder call, whose answer (a cached one
    comes back at once) could start the writes late. With more, the stop can still come
    before the first answer."""
    from tests.unit.test_memory_reindex_mirror import _run_with

    left = write_deadline.HANDOFF_BEFORE_DEADLINE_S + over_handoff
    monkeypatch.setattr(write_deadline, "left_s", lambda: left)
    ch = _PagingCH(_slow(_memories(2), 0, 1))
    embedder = _SlowOnOneText()
    embedder.slow = slow
    with pytest.raises(RequestDeadlineError, match="neither embedded nor left out"):
        _run_with(monkeypatch, ch, embedder, force=True)
    assert _keys(ch) == [] and embedder.calls == calls


class _RefusesEverything(_RefusesOneText):
    """A provider that refuses every request, except over-long texts, which the embedder
    refuses itself before any request."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.sent: list[list[str]] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        from server.embedding._provider import EmbedderInputTooLarge

        self.calls += 1
        self.sent.append(texts)
        if any(t.startswith("long") for t in texts):
            raise EmbedderInputTooLarge("input is 9000 tokens")
        raise self.error


@pytest.mark.parametrize("status", [400, 403])
def test_a_provider_that_refuses_every_request_fails_the_call_after_one_probe(
    monkeypatch: Any, status: int
) -> None:
    import httpx

    from tests.unit.test_code_embed_credentials import _status
    from tests.unit.test_memory_reindex_mirror import _run_with

    embedder = _RefusesEverything(_status(status))
    ch = _PagingCH(_memories(8))
    with pytest.raises(httpx.HTTPStatusError):
        _run_with(monkeypatch, ch, embedder, force=True)
    assert embedder.calls == 2 and _keys(ch) == []


def test_the_probe_runs_at_the_first_provider_refusal_after_a_refusal_of_its_own(
    monkeypatch: Any,
) -> None:
    """The page first fails on the embedder's own count; the half without the long text
    then meets the provider's refusal of every request, and the probe fails the call
    instead of splitting that half down to single rows."""
    import httpx

    from tests.unit.test_code_embed_credentials import _status
    from tests.unit.test_memory_reindex_mirror import _run_with

    rows = [
        {**r, "content_excerpt": "long " + r["content_excerpt"]} if i == 0 else r
        for i, r in enumerate(_memories(8))  # the oldest: last on the page
    ]
    embedder = _RefusesEverything(_status(400))
    with pytest.raises(httpx.HTTPStatusError):
        _run_with(monkeypatch, _PagingCH(rows), embedder, force=True)
    assert embedder.calls == 3  # the page, the half the provider refused, the probe


def test_each_probe_is_a_new_text_no_cache_can_answer(monkeypatch: Any) -> None:
    import httpx

    from tests.unit.test_code_embed_credentials import _status
    from tests.unit.test_memory_reindex_mirror import _run_with

    probes = []
    for _ in range(2):
        embedder = _RefusesEverything(_status(400))
        with pytest.raises(httpx.HTTPStatusError):  # the probe is refused too
            _run_with(monkeypatch, _PagingCH(_memories(2)), embedder, force=True)
        [probe] = embedder.sent[-1]
        probes.append(probe)
    assert probes[0] != probes[1]


def test_a_probe_that_meets_an_outage_fails_the_call(monkeypatch: Any) -> None:
    import httpx

    from tests.unit.test_code_embed_credentials import _status
    from tests.unit.test_memory_reindex_mirror import _run_with

    class _RefusedThenDown(_RefusesOneText):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            raise _status(400) if self.calls == 1 else _status(503)

    embedder = _RefusedThenDown()
    ch = _PagingCH(_memories(4))
    with pytest.raises(httpx.HTTPStatusError) as raised:
        _run_with(monkeypatch, ch, embedder, force=True)
    assert raised.value.response.status_code == 503 and embedder.calls == 2 and _keys(ch) == []


def test_a_cursor_carries_no_identity_in_clear(monkeypatch: Any) -> None:
    import base64

    # Values long enough that the sealed token's random characters cannot spell one.
    rows = [
        {**r, "agent": "agent-name", "user_id": "user-name", "memory_key": f"memory-key-{i}"}
        for i, r in enumerate(_memories(3))
    ]
    cursor = _run(monkeypatch, _PagingCH(rows), force=True, limit=2).next_cursor
    assert cursor
    text = base64.urlsafe_b64decode(cursor).decode()
    assert not any(v in text for v in ("agent-name", "user-name", "memory-key-1"))


@pytest.mark.parametrize(
    "kind",
    [
        "refused key",
        "gemini refused key",
        "gemini compatible refused key",
        "outage",
        "timeout",
        "asyncio timeout",
        "hold",
        "malformed answer",
        "missing credentials",
    ],
)
def test_a_failure_not_about_a_text_fails_the_call(monkeypatch: Any, kind: str) -> None:
    """Only a refused text is split out; anything else fails the call, so the caller runs
    the same cursor again instead of walking past rows nothing embedded. Under a write
    deadline, as a call runs: a provider's own timeout is not the deadline's."""
    import httpx

    from server.embedding._provider import MalformedEmbedding
    from server.llm import customer
    from tests.unit.test_code_embed_credentials import (
        _gemini_bad_key,
        _gemini_compatible_bad_key,
        _status,
    )
    from tests.unit.test_memory_reindex_mirror import _run_with

    error = {
        "refused key": _status(401),
        "gemini refused key": _gemini_bad_key(),  # a 400, but about the key: no split, no probe
        "gemini compatible refused key": _gemini_compatible_bad_key(),
        "outage": _status(503),
        "timeout": httpx.ReadTimeout("slow"),
        "asyncio timeout": TimeoutError(),
        "hold": customer.ModelCallsDisabled("held"),
        "malformed answer": MalformedEmbedding("provider returned 1 vectors for 2 inputs"),
        "missing credentials": RuntimeError("Unable to locate credentials"),
    }[kind]
    embedder = _RefusesOneText(error)
    ch = _PagingCH(_refuse(_memories(4), 1))
    monkeypatch.setattr(write_deadline, "left_s", lambda: write_deadline.DEADLINE_S)
    with pytest.raises(type(error)):
        _run_with(monkeypatch, ch, embedder, force=True)
    assert _keys(ch) == [] and embedder.calls == 1
