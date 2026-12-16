"""The release evaluator of a deferred removal of cause `retention`: a record is removed
while the source's retention still says so on the document's head, cancelled once it
does not, and kept while the controls or the head cannot be read. The release leg finds
it by the source's kind without importing governance at load time."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app import document_state, hold_release, source_controls, source_governance
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.domain.sources import KnowledgeSource

NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"
URI = "https://zoom.us/rec/1"
ROOT = Path(__file__).resolve().parents[2]


def _src(kind: str = "recording", **over: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="legal", name="board-calls", kind=kind, source_id=SID, **over
    )


def _removal() -> Removal:
    return Removal(
        removal_id="r1",
        kind="privacy",
        cause="retention",
        state="deferred",
        source_name="board-calls",
        item_type="meeting_transcript",
        item_time=NOW - timedelta(days=31),
        hold_ids=(3,),
        pass_id="p1",
        source_uri=URI,
    )


def _head(
    days_old: float = 31,
    *,
    deleted: bool = False,
    tags: tuple[str, ...] = ("source:board-calls",),
    item_type: str = "meeting_transcript",
) -> HeadFacts:
    at = (NOW - timedelta(days=days_old)).isoformat()
    md = {"source_modified_at": at, "source_item_type": item_type}
    return HeadFacts(1, deleted, None, "-", "d1", 1, md, tags)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"controls": Controls(SID, 30, "all"), "head": _head()}

    async def controls_of(src: KnowledgeSource) -> Controls:
        c = state["controls"]
        if isinstance(c, Exception):
            raise c
        return c

    async def head_facts(org: str, namespace: str, keys: Any) -> dict[str, HeadFacts]:
        h = state["head"]
        if isinstance(h, Exception):
            raise h
        return {} if h is None else {URI: h}

    monkeypatch.setattr(source_controls, "controls_of", controls_of)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(source_governance, "utc_now", lambda: NOW)
    return state


async def _verdict(src: KnowledgeSource | None) -> str:
    return (await source_governance.retention_verdicts(src, [_removal()]))["r1"]


async def test_no_source_or_an_inactive_one_cancels(world: dict[str, Any]) -> None:
    assert await _verdict(None) == "cancel"
    assert await _verdict(_src(active=False)) == "cancel"


async def test_unreadable_controls_keep_the_record(world: dict[str, Any]) -> None:
    world["controls"] = ControlsUnreadable("bad row")
    assert await _verdict(_src()) == "keep"


async def test_no_retention_cancels(world: dict[str, Any]) -> None:
    world["controls"] = Controls(SID, 0, "all")
    assert await _verdict(_src()) == "cancel"


async def test_a_deleted_head_is_removed(world: dict[str, Any]) -> None:
    world["head"] = _head(deleted=True)
    assert await _verdict(_src()) == "remove"


async def test_an_untagged_head_cancels(world: dict[str, Any]) -> None:
    world["head"] = _head(tags=("source:other",))
    assert await _verdict(_src()) == "cancel"


async def test_a_head_past_retention_in_scope_is_removed(world: dict[str, Any]) -> None:
    assert await _verdict(_src()) == "remove"


async def test_a_head_whose_time_moved_inside_retention_cancels(world: dict[str, Any]) -> None:
    world["head"] = _head(days_old=2)
    assert await _verdict(_src()) == "cancel"


async def test_a_drive_file_out_of_the_discussions_scope_cancels(world: dict[str, Any]) -> None:
    world["controls"] = Controls(SID, 30, "discussions")
    world["head"] = _head(item_type="other_document")
    assert await _verdict(_src("gdrive")) == "cancel"


async def test_a_failed_head_read_keeps_the_record(world: dict[str, Any]) -> None:
    world["head"] = RuntimeError("down")
    assert await _verdict(_src()) == "keep"


def test_the_release_leg_finds_the_retention_evaluator_by_kind() -> None:
    assert "server.knowledge.app.source_governance" in hold_release.EVALUATOR_MODULES
    hold_release.load_evaluators()
    found = hold_release.evaluator_for(_src(), "retention")
    assert found is source_governance.retention_verdicts


def _module_imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names |= {f"{node.module}.{a.name}" for a in node.names} | {node.module}
    return names


def test_hold_release_does_not_import_governance_at_load() -> None:
    names = _module_imports(ROOT / "server/knowledge/app/hold_release.py")
    assert not any("source_governance" in n for n in names)
