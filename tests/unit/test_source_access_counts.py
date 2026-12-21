"""The access counts `knowledge.source.list` and `inspect` answer a namespace admin of
each source assigned to a worker subject (`sources._fill_access_counts`): from the last
turn's counts, and for a mirrored source the copies whose list is past its bound now,
counted in the namespace's mirror. Any other caller costs no statement and is answered
none of the three keys."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import request_work
from server.knowledge.api.models_sources import KnowledgeSourceEntry
from server.knowledge.app import mirrors
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS, KnowledgeSource
from server.observability import degradations

NOW = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
MIRROR = "acl-0123456789abcdef01234567"
OP = "knowledge.source.list"
# A source's stored sync state, whose detail holds its last turn's counts.
TURN = {"detail": json.dumps({"counts": {"access_missing": 2, "withheld_n1": 1, "listed": 9}})}


def _assigned(name: str, source_id: str, access: str, bound: int | None = None) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="pages",
        ref="notes-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="selected",
        changed_since=False,
        max_documents=2000,
        paused=False,
        permission_lag_bound_s=bound,
    )
    return encode_assigned_source(
        org="acme",
        namespace="docs",
        name=name,
        source_id=source_id,
        worker_subject="sa:docs-sync",
        registrant="sa:host-control",
        access=access,
        config=config,
        items=(AssignedItem(id="page-1"),),
    )


NOTES = _assigned("notes", "11111111-1111-4111-8111-111111111111", NAMESPACE_ACCESS)
WIKI = _assigned("wiki", "22222222-2222-4222-8222-222222222222", MIRRORED_ACCESS, 7200)


class _Viewer:
    def __init__(self, admin: bool) -> None:
        self.is_admin = admin

    async def admin(self, src: KnowledgeSource) -> bool:
        return self.is_admin


class _Mirror:
    """The namespace's mirror and the stale copies counted there; `fails` raises."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, datetime]]] = []
        self.fails = False

    async def live_mirror(self, org: str, namespace: str) -> str:
        return MIRROR

    async def count_stale_lists(
        self, org: str, mirror: str, cutoffs: dict[str, datetime], **_: Any
    ) -> dict[str, int]:
        self.asked.append((mirror, dict(cutoffs)))
        if self.fails:
            raise RuntimeError("the store did not answer")
        return {WIKI.source_id: 4}


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> _Mirror:
    fake = _Mirror()
    monkeypatch.setattr(mirrors, "live_mirror", fake.live_mirror)
    monkeypatch.setattr(source_ops.store, "count_stale_lists", fake.count_stale_lists)
    return fake


def _filled(admin: bool) -> tuple[KnowledgeSourceEntry, KnowledgeSourceEntry, bool]:
    """The two entries after the fill, and whether the request was marked as reading a
    mirror."""
    entries = (
        KnowledgeSourceEntry(name="notes", kind="mcp"),
        KnowledgeSourceEntry(name="wiki", kind="mcp"),
    )

    async def call() -> bool:
        request_work.begin()
        degradations.begin()
        await source_ops._fill_access_counts(
            "acme",
            "docs",
            [NOTES, WIKI],
            entries,
            {"notes": TURN},
            _Viewer(admin),  # type: ignore[arg-type]
            NOW,
            op=OP,
        )
        return request_work.mirror_marked()

    marked = asyncio.run(call())
    return entries[0], entries[1], marked


def test_an_admin_is_answered_each_count(mirror: _Mirror) -> None:
    """Fails when the last turn's counts are not answered, a namespace source's stale
    count is not 0, or a mirrored source's is not counted against its own bound in the
    mirror, on a request marked as reading one."""
    notes, wiki, marked = _filled(admin=True)
    assert (notes.access_missing, notes.withheld_n1, notes.access_stale) == (2, 1, 0)
    assert (wiki.access_missing, wiki.withheld_n1, wiki.access_stale) == (0, 0, 4)
    assert mirror.asked == [(MIRROR, {WIKI.source_id: NOW - timedelta(seconds=7200)})]
    assert marked


def test_any_other_caller_is_answered_no_key_and_costs_no_statement(mirror: _Mirror) -> None:
    """Fails when a caller who is not the namespace's admin is answered a count, even 0,
    or the mirror is read for them."""
    notes, wiki, marked = _filled(admin=False)
    for entry in (notes, wiki):
        shown = entry.model_dump()
        assert {"access_missing", "access_stale", "withheld_n1"}.isdisjoint(shown)
    assert mirror.asked == [] and not marked


def test_a_stale_count_that_cannot_be_read_is_null_and_noted(mirror: _Mirror) -> None:
    """Fails when a failed count fails the read, is answered as 0, or is not noted."""
    mirror.fails = True

    async def call() -> tuple[KnowledgeSourceEntry, list[str]]:
        request_work.begin()
        degradations.begin()
        entry = KnowledgeSourceEntry(name="wiki", kind="mcp")
        await source_ops._fill_access_counts(
            "acme",
            "docs",
            [WIKI],
            [entry],
            {"wiki": TURN},
            _Viewer(True),  # type: ignore[arg-type]
            NOW,
            op=OP,
        )
        return entry, degradations.current()

    entry, notes = asyncio.run(call())
    assert entry.access_stale is None and entry.access_missing == 2
    assert "access_stale" not in entry.model_dump()
    assert any("access_counts_unread" in note for note in notes)
