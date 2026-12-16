"""memory.stack counts the rows the head filter dropped from its pinned and recent-recall
sections (`stale_dropped`): rows ClickHouse returned that the memory authority no longer
serves at the revision read."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import usage_counters
from server.memory.api.models_lifecycle import MemoryStackInput
from server.memory.app import for_file, stack

_INPUT = MemoryStackInput(org="o", namespace="n", agent="a")


def _row(key: str, **over: Any) -> dict[str, Any]:
    return {
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": f"id-{key}",
        "version": 1,
        "content_sha256": "h",
        "value": f'"text of {key}"',
        "memory_type": "semantic",
        "status": "active",
    } | over


class _Mirror:
    """ClickHouse as the stack reads it: the pinned statement answers `pinned`, the
    recent-recall statement `recent`, and no row has usage beyond its own counters."""

    def __init__(self, pinned: list[dict[str, Any]], recent: list[dict[str, Any]]) -> None:
        self.pinned, self.recent = pinned, recent

    async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
        if sql == usage_counters.TOTALS_BY_ID:
            return []
        return [dict(r) for r in (self.pinned if "pinned = 1" in sql else self.recent)]


def _authority(monkeypatch: pytest.MonkeyPatch, later: set[str], gone: set[str]) -> None:
    """The Postgres authority on, serving every asked key at version 1 but those in
    `later` (their head is one version on) and those in `gone` (they have no head)."""

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        return {
            k: {
                "version": 2 if k[-1] in later else 1,
                "content_sha256": "h",
                "status": "active",
                "memory_id": f"id-{k[-1]}",
            }
            for k in keys
            if k[-1] not in gone
        }

    async def guidance(
        org: str, rows: list[dict[str, Any]]
    ) -> tuple[list[None], list[None], list[None], list[None]]:
        return [None] * len(rows), [None] * len(rows), [None] * len(rows), [None] * len(rows)

    monkeypatch.setattr(for_file.pg, "enabled", lambda: True)
    monkeypatch.setattr(for_file.memory_reads, "guidance_heads", heads)
    monkeypatch.setattr(stack, "recall_guidance_with_events", guidance)


async def _filled(mirror: _Mirror) -> stack._StackFill:
    fill = stack._StackFill(budget=1000)
    await stack._stack_pinned(mirror, _INPUT, fill)
    await stack._stack_recent(mirror, _INPUT, fill)
    return fill


@pytest.mark.asyncio
async def test_pinned_and_recent_drops_are_summed(monkeypatch: pytest.MonkeyPatch) -> None:
    """One pinned row behind its head and two recent rows the authority moved past (one
    rewritten, one with no head): the output counts all three, and serves the two rows
    that are current. The knowledge section adds entries and no count."""
    mirror = _Mirror(
        pinned=[_row("pin"), _row("pin-behind")],
        recent=[_row("recent"), _row("recent-behind"), _row("recent-gone")],
    )
    _authority(monkeypatch, later={"pin-behind", "recent-behind"}, gone={"recent-gone"})
    fill = await _filled(mirror)
    assert fill.stale_dropped == 3
    out = stack._render(fill, [])
    assert [(e.section, e.memory_key) for e in out.entries] == [
        ("pinned", "pin"),
        ("recent_recall", "recent"),
    ]
    assert out.stale_dropped == 3
    assert out.section_counts["pinned"] == 1 and out.section_counts["recent_recall"] == 1

    class _Hit:
        content, source_uri, source_class = "a passage", "doc://x", "external"

    with_knowledge = stack._render(fill, [_Hit()])
    assert with_knowledge.section_counts["knowledge"] == 1
    assert with_knowledge.stale_dropped == 3


@pytest.mark.asyncio
async def test_a_stack_with_nothing_dropped_reports_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every row at its head, then no row selected, then ClickHouse as the only
    authority: each reports 0."""
    mirror = _Mirror(pinned=[_row("pin")], recent=[_row("recent")])
    _authority(monkeypatch, later=set(), gone=set())
    out = stack._render(await _filled(mirror), [])
    assert [e.memory_key for e in out.entries] == ["pin", "recent"] and out.stale_dropped == 0
    assert stack._render(await _filled(_Mirror([], [])), []).stale_dropped == 0

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        raise AssertionError("no head is read with ClickHouse as the only authority")

    monkeypatch.setattr(for_file.pg, "enabled", lambda: False)
    monkeypatch.setattr(for_file.memory_reads, "guidance_heads", heads)
    out = stack._render(await _filled(mirror), [])
    assert [e.memory_key for e in out.entries] == ["pin", "recent"] and out.stale_dropped == 0
