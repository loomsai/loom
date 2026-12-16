"""The contradicted mark: a served memory a user said is wrong carries `(contradicted by
the user on <date>; confirm first)` for that user, and for everyone once two people said
it, while it holds the revision they saw. The namespace's map is one load at a time and
no reader waits past its own bound for it. CH-free."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.search import user_contradicted as uc_mark
from server.memory.domain.served_label import CONTRADICTED_PART, LEGEND_PARTS, LegendPart, label
from server.memory.store import user_corrections as store

DANA = "human:dana@example.com"
EVE = "human:eve@example.com"
SHA = "a" * 64
AT = datetime(2026, 11, 18, 10)
REQ = SimpleNamespace(org="o", namespace="n")


@pytest.fixture(autouse=True)
def cold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts with no map cached and no load in flight, as `dana`."""
    uc_mark._CONTRADICTED.clear()
    uc_mark._LOADING.clear()
    monkeypatch.setattr(uc_mark, "session_owner", lambda: DANA)
    monkeypatch.setattr(uc_mark, "request_narrowed", lambda: False)


class _Q8:
    """Q8 as the store answers it: `rows`, after `delay_s`, or `error` raised; each call
    counted."""

    def __init__(
        self, rows: list[dict[str, Any]], delay_s: float = 0.0, error: Exception | None = None
    ):
        self.rows, self.delay_s, self.error, self.calls = rows, delay_s, error, 0

    async def __call__(self, org: str, namespace: str) -> list[dict[str, Any]]:
        self.calls += 1
        await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return list(self.rows)


def _said(
    author: str, key: str = "package_manager", sha: str = SHA, at: datetime = AT
) -> dict[str, Any]:
    return {
        "memory_key": key,
        "memory_sha256": sha,
        "author": author,
        "last_at": at,
        "first_at": at,
    }


def _q8(monkeypatch: pytest.MonkeyPatch, *rows: dict[str, Any], **kw: Any) -> _Q8:
    q8 = _Q8(list(rows), **kw)
    monkeypatch.setattr(store, "contradicted", q8)
    return q8


def _hit(key: str = "package_manager", sha: str = SHA, version: int = 0) -> _MemorySearchHit:
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="Install with npm.",
        distance=0.2,
        similarity=0.9,
    )
    hit._row_content_sha256 = sha
    hit._row_version = version
    return hit


async def test_author_sees_mark_other_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    _q8(monkeypatch, _said(DANA))
    by_key = await uc_mark.read_contradicted(REQ, 1.0)
    mine, theirs = _hit(), _hit()
    uc_mark.apply_user_contradicted([mine], by_key, "n")
    uc_mark.apply_user_contradicted([theirs], by_key, "n", viewer=EVE)
    assert (mine.contradicted_by_user, theirs.contradicted_by_user) == ("2026-11-18", "")
    assert label("", "", not_current="", contradicted_on=mine.contradicted_by_user) == (
        "(contradicted by the user on 2026-11-18; confirm first)"
    )


async def test_second_author_marks_for_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    _q8(monkeypatch, _said(DANA, at=AT), _said(EVE, at=AT.replace(day=20)))
    by_key = await uc_mark.read_contradicted(REQ, 1.0)
    hit = _hit()
    uc_mark.apply_user_contradicted([hit], by_key, "n", viewer="human:fay@example.com")
    assert hit.contradicted_by_user == "2026-11-20", "the newest correction's day"


async def test_revision_clears_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    _q8(monkeypatch, _said(DANA), _said(EVE))
    by_key = await uc_mark.read_contradicted(REQ, 1.0)
    revised = _hit(sha="b" * 64)
    uc_mark.apply_user_contradicted([revised], by_key, "n")
    assert revised.contradicted_by_user == ""


async def test_a_hit_of_another_namespace_is_not_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under `all_mine` the hits of the caller's other namespaces are served beside the
    home ones; the map is the home namespace's, so they carry no mark, even with no
    stored hash and written before the correction."""
    _q8(monkeypatch, _said(DANA))
    by_key = await uc_mark.read_contradicted(REQ, 1.0)
    home, elsewhere, unhashed = _hit(), _hit(), _hit(sha="", version=1)
    elsewhere.namespace = unhashed.namespace = "other"
    uc_mark.apply_user_contradicted([home, elsewhere, unhashed], by_key, "n")
    assert [h.contradicted_by_user for h in (home, elsewhere, unhashed)] == ["2026-11-18", "", ""]


async def test_search_guidance_marks_the_hits_it_keeps(monkeypatch: pytest.MonkeyPatch) -> None:
    """`attach_search_guidance` reads the map beside its other reads and marks the kept
    hits of the request's namespace."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import guidance
    from tests.unit.test_search_use_guidance import _head
    from tests.unit.test_search_use_guidance import _hit as _guided

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {key: _head() for key in keys}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    _q8(monkeypatch, _said(DANA, key="notes/deploy"))
    home, elsewhere = _guided(), _guided()
    elsewhere.namespace = "other"
    kept = await guidance.attach_search_guidance(
        MemorySearchInput(org="o", namespace="n", query="deploy"), [home, elsewhere]
    )
    assert kept == [home, elsewhere]
    assert (home.contradicted_by_user, elsewhere.contradicted_by_user) == ("2026-11-18", "")


def test_a_row_without_a_stored_hash_is_marked_by_when_it_was_written() -> None:
    by_key = {"k": [(DANA, "", AT)]}
    before = int((AT.replace(day=1) - datetime(1970, 1, 1)).total_seconds() * 1e9)
    after = int((AT.replace(day=25) - datetime(1970, 1, 1)).total_seconds() * 1e9)
    assert uc_mark.contradicted_date("k", "", before, by_key, DANA) == "2026-11-18"
    assert uc_mark.contradicted_date("k", "", after, by_key, DANA) == "", (
        "revised after the correction"
    )
    assert uc_mark.contradicted_date("k", "", 0, by_key, DANA) == ""
    # The column's default, '0', is no stored hash either.
    assert uc_mark.contradicted_date("k", "0", before, by_key, DANA) == "2026-11-18"


async def test_dismiss_clears_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    q8 = _q8(monkeypatch, _said(DANA))
    assert await uc_mark.read_contradicted(REQ, 1.0)
    # The dismissed correction is gone from Q8; the dismiss drops this replica's map.
    q8.rows = []
    uc_mark.forget_namespace("o", "n")
    hit = _hit()
    uc_mark.apply_user_contradicted([hit], await uc_mark.read_contradicted(REQ, 1.0), "n")
    assert hit.contradicted_by_user == "" and q8.calls == 2


async def test_a_load_that_read_before_a_dismiss_neither_serves_nor_fills_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load still reading when a dismiss drops the map answers only the reads that
    joined it before: the next read starts its own load, and the earlier load, ending
    later, never puts back the map it read."""
    release = asyncio.Event()
    answers = [[_said(DANA)], [_said(EVE)]]

    async def q8(org: str, namespace: str) -> list[dict[str, Any]]:
        rows = answers.pop(0)
        if rows[0]["author"] == DANA:
            await release.wait()
        return rows

    monkeypatch.setattr(store, "contradicted", q8)
    before = uc_mark.launch_contradicted(REQ)
    await asyncio.sleep(0)
    uc_mark.forget_namespace("o", "n")
    after = await uc_mark.read_contradicted(REQ, 0.5)
    release.set()
    assert [author for author, _, _ in (await before)["package_manager"]] == [DANA]
    cached = await uc_mark.read_contradicted(REQ, 0.5)
    assert after == cached == {"package_manager": [(EVE, SHA, AT)]} and answers == []


async def test_narrowed_scope_no_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    q8 = _q8(monkeypatch, _said(DANA))
    monkeypatch.setattr(uc_mark, "request_narrowed", lambda: True)
    assert await uc_mark.read_contradicted(REQ, 1.0) == {} and q8.calls == 0


async def test_one_load_per_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    q8 = _q8(monkeypatch, _said(DANA), delay_s=0.05)
    maps = await asyncio.gather(*(uc_mark.read_contradicted(REQ, 1.0) for _ in range(10)))
    assert q8.calls == 1 and all(m == maps[0] for m in maps) and maps[0]
    # Cached: the next read makes no load.
    await uc_mark.read_contradicted(REQ, 1.0)
    assert q8.calls == 1 and uc_mark._LOADING == {}


async def test_mark_timeout_no_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    q8 = _q8(monkeypatch, _said(DANA), delay_s=0.1)
    started = time.monotonic()
    assert await uc_mark.read_contradicted(REQ, 0.01) == {}
    assert time.monotonic() - started < 0.08
    # The load was not cancelled: it fills the cache for the next read.
    await asyncio.sleep(0.15)
    assert await uc_mark.read_contradicted(REQ, 0.01) and q8.calls == 1


async def test_a_failed_load_marks_nothing_and_caches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q8 = _q8(monkeypatch, error=RuntimeError("store away"))
    assert await uc_mark.read_contradicted(REQ, 1.0) == {}
    assert await uc_mark.read_contradicted(REQ, 1.0) == {} and q8.calls == 2
    # A row the map cannot read fails the load the same way: the reader never sees it raise.
    q8 = _q8(monkeypatch, {"memory_key": "package_manager"})
    assert await uc_mark.read_contradicted(REQ, 1.0) == {}
    assert await uc_mark.read_contradicted(REQ, 1.0) == {} and q8.calls == 2


def test_launch_ignores_task_of_other_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A load left by another event loop (a test's, or a worker's) is never awaited from
    this one: a new load starts."""
    q8 = _q8(monkeypatch, _said(DANA), delay_s=0.5)

    async def start() -> None:
        uc_mark.launch_contradicted(REQ)

    first = asyncio.new_event_loop()
    try:
        first.run_until_complete(start())
        assert q8.calls in (0, 1) and ("o", "n") in uc_mark._LOADING

        async def read() -> tuple[Any, bool]:
            got = await uc_mark.read_contradicted(REQ, 0.01)
            return got, uc_mark._LOADING[("o", "n")].get_loop() is asyncio.get_running_loop()

        assert asyncio.run(read()) == ({}, True)
    finally:
        for task in asyncio.all_tasks(first):
            task.cancel()
        first.run_until_complete(asyncio.sleep(0))
        first.close()


# --- memory.for_file ---------------------------------------------------------------


def _file_row(sha: str = SHA, namespace: str = "n") -> dict[str, Any]:
    return {
        "memory_key": "package_manager",
        "content_sha256": sha,
        "version": 1,
        "namespace": namespace,
    }


async def test_for_file_row_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import for_file

    _q8(monkeypatch, _said(DANA))
    rows = [_file_row(), _file_row(namespace="other")]
    await uc_mark.mark_rows(REQ, rows, uc_mark.launch_contradicted(REQ))
    assert rows[0]["contradicted_by_user"] == "2026-11-18"
    assert "contradicted_by_user" not in rows[1], "a row of another namespace carries no mark"
    hit = for_file._MemoryForFileHit.model_construct(memory_key="package_manager")
    row = for_file._with_ids(hit, rows[0])
    assert row["contradicted_by_user"] == "2026-11-18"
    assert (
        for_file._stage_of(row).printed == "(contradicted by the user on 2026-11-18; confirm first)"
    )


async def test_for_file_handler_prints_the_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """`memory.for_file` marks its selected rows before it lays them out, so the printed
    line carries the label and the legend explains it."""
    from tests.unit.test_memory_for_file import _flags_by_key, _for_file, _row

    _q8(monkeypatch, _said(DANA, key="auth"))
    # Cached, as after an earlier lookup: the handler's launch is done at once.
    assert await uc_mark.read_contradicted(SimpleNamespace(org="o", namespace="ns"), 1.0)
    _flags_by_key(monkeypatch, {})
    rows = [
        _row("auth", json.dumps("Auth uses the legacy token."), content_sha256=SHA, version=1),
        _row("plain", json.dumps("Deploys are Tue/Thu."), content_sha256="b" * 64, version=1),
    ]
    lines = (await _for_file(monkeypatch, rows)).rendered.splitlines()
    marked = "(contradicted by the user on 2026-11-18; confirm first)"
    assert f"- auth: {marked} Auth uses the legacy token." in lines
    assert "- plain: Deploys are Tue/Thu." in lines
    assert f"{CONTRADICTED_PART}." in lines


async def test_for_file_revision_clears_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    _q8(monkeypatch, _said(DANA))
    rows = [_file_row(sha="b" * 64)]
    await uc_mark.mark_rows(REQ, rows, uc_mark.launch_contradicted(REQ))
    assert rows[0]["contradicted_by_user"] == ""


async def test_for_file_cold_cache_waits_at_most_20ms(monkeypatch: pytest.MonkeyPatch) -> None:
    q8 = _q8(monkeypatch, _said(DANA), delay_s=0.3)
    launched = uc_mark.launch_contradicted(REQ)
    rows = [_file_row()]
    started = time.monotonic()
    await uc_mark.mark_rows(REQ, rows, launched)
    assert time.monotonic() - started <= uc_mark.FOR_FILE_MARK_WAIT_S + 0.05
    assert "contradicted_by_user" not in rows[0]
    await launched
    marked = [_file_row()]
    await uc_mark.mark_rows(REQ, marked, uc_mark.launch_contradicted(REQ))
    assert marked[0]["contradicted_by_user"] == "2026-11-18" and q8.calls == 1


async def test_for_file_error_leaves_load_to_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """A handler that fails after the launch never waits on the load, which finishes on
    its own, raises nothing and fills the cache."""
    q8 = _q8(monkeypatch, _said(DANA), delay_s=0.05)

    async def handler() -> None:
        uc_mark.launch_contradicted(REQ)
        raise RuntimeError("the row read failed")

    with pytest.raises(RuntimeError):
        await handler()
    await asyncio.sleep(0.1)
    assert uc_mark._CONTRADICTED.get(("o", "n")) and q8.calls == 1


def test_legend_part_names_its_label_and_holds_no_separator() -> None:
    assert LegendPart("(contradicted", CONTRADICTED_PART) in LEGEND_PARTS
    assert "; " not in CONTRADICTED_PART and not CONTRADICTED_PART.endswith(".")
    assert "memory.user_corrections.dismiss" in CONTRADICTED_PART
    # An out-of-date phrase wins over the mark, and the mark over a scope label.
    on = "2026-11-18"
    assert label("", "", not_current="", out_of_date="x", contradicted_on=on).startswith(
        "(out of date"
    )
    assert label(
        "", "", not_current="", contradicted_on=on, scope="(this session only)"
    ).startswith("(contradicted")
