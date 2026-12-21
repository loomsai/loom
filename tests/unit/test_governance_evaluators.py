"""The release evaluators of a deferred removal. Cause `retention`: a record is removed
while the source's retention still says so on the document's head, cancelled once it
does not, and kept while the controls or the head cannot be read. Cause `store_deleted`
of a recording source: removed while the source follows the store, for a check an
applied `store_check` change confirmed, or when the head is gone; cancelled otherwise. The release leg finds
it by the source's kind without importing governance at load time."""

from __future__ import annotations

import ast
import dataclasses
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


# ---- ("recording", "store_deleted") ----


def _store_removal(change_id: str = "sc_1") -> Removal:
    return Removal(
        removal_id="r1",
        kind="privacy",
        cause="store_deleted",
        state="deferred",
        source_name="board-calls",
        item_type="meeting_transcript",
        item_time=NOW - timedelta(days=90),
        hold_ids=(3,),
        pass_id="p1",
        source_uri=URI,
        change_id=change_id,
    )


def _applied_check_row(check_id: str, source_id: str = SID) -> dict[str, Any]:
    from server.knowledge.domain.source_controls import Change, by_type_of
    from server.knowledge.store.source_controls import change_row

    change = Change(
        change_id="pc_7",
        source_id=source_id,
        cause="store_check",
        rule_id="",
        state="applied",
        deletes_at=NOW - timedelta(days=1),
        documents=1,
        by_type=by_type_of(["meeting_transcript"]),
        previous={"follow_store": False},
        next={"follow_store": True, "check_id": check_id},
        confirmed_by="human:ana@acme.com",
        created_at=NOW - timedelta(days=1, hours=1),
        changed_at=NOW - timedelta(days=1),
    )
    return change_row(_src(), change, version=1)


@pytest.fixture
def store_world(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.knowledge.store import source_controls as store_controls

    world["controls"] = Controls(SID, 0, "all")
    world["changes"] = []

    async def read_changes(org: str, ns: str, names: Any, **kw: Any) -> list[dict[str, Any]]:
        assert kw["states"] == ("applied",)
        found = world["changes"]
        if isinstance(found, Exception):
            raise found
        return list(found)

    monkeypatch.setattr(store_controls, "read_changes", read_changes)
    return world


async def _store_verdict(src: KnowledgeSource | None, change_id: str = "sc_1") -> str:
    out = await source_governance.store_deleted_verdicts(src, [_store_removal(change_id)])
    return out["r1"]


async def test_a_store_deletion_is_removed_while_the_source_follows(
    store_world: dict[str, Any],
) -> None:
    store_world["controls"] = Controls(SID, 0, "all", follow_store=True)
    assert await _store_verdict(_src()) == "remove"


async def test_a_store_deletion_a_confirmed_check_found_is_removed(
    store_world: dict[str, Any],
) -> None:
    store_world["changes"] = [_applied_check_row("sc_1")]
    assert await _store_verdict(_src()) == "remove"
    assert await _store_verdict(_src(), "sc_other") == "cancel"
    store_world["changes"] = [_applied_check_row("sc_1", source_id="0" * 8 + SID[8:])]
    assert await _store_verdict(_src()) == "cancel"  # another registration's change


async def test_a_store_deletion_whose_head_is_gone_is_removed(
    store_world: dict[str, Any],
) -> None:
    store_world["head"] = None
    assert await _store_verdict(_src(), "sc_other") == "remove"


async def test_a_store_deletion_waits_while_the_state_does_not_read(
    store_world: dict[str, Any],
) -> None:
    store_world["controls"] = ControlsUnreadable("bad row")
    assert await _store_verdict(_src()) == "keep"
    store_world["controls"] = Controls(SID, 0, "all")
    store_world["changes"] = RuntimeError("down")
    assert await _store_verdict(_src()) == "keep"


async def test_a_store_deletion_of_a_gone_source_cancels(store_world: dict[str, Any]) -> None:
    assert await _store_verdict(None) == "cancel"
    assert await _store_verdict(_src(active=False)) == "cancel"


def test_the_release_leg_finds_the_store_evaluator_for_recording_sources_only() -> None:
    hold_release.load_evaluators()
    found = hold_release.evaluator_for(_src(), "store_deleted")
    assert found is source_governance.store_deleted_verdicts
    assert hold_release.evaluator_for(_src("gdrive"), "store_deleted") is None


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


# ---- cause `rule` ----


def _rule_removal(rule_id: str = "r_14") -> Removal:
    return dataclasses.replace(_removal(), cause="rule", rule_id=rule_id)


@pytest.fixture
def ruled(monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]) -> dict[str, Any]:
    from server.knowledge.app import source_rules
    from server.knowledge.domain.source_rules import Rule, RuleSet, RulesUnreadable, parse_rule

    kind, value, keys = parse_rule("recording", "title_contains", {"text": "salary"}, "")
    world["rules"] = RuleSet((Rule("r_14", kind, value, keys, "", "", NOW),))

    async def rules_of(src: KnowledgeSource) -> RuleSet:
        r = world["rules"]
        if r is None:
            raise RulesUnreadable("down")
        return r

    monkeypatch.setattr(source_rules, "rules_of", rules_of)
    return world


async def _rule_verdict(src: KnowledgeSource | None, rule_id: str = "r_14") -> str:
    return (await source_governance.rule_verdicts(src, [_rule_removal(rule_id)]))["r1"]


async def test_a_rule_still_active_removes_its_deferred_record(ruled: dict[str, Any]) -> None:
    assert await _rule_verdict(_src()) == "remove"


async def test_a_removed_rule_cancels_its_deferred_record(ruled: dict[str, Any]) -> None:
    assert await _rule_verdict(_src(), "r_9") == "cancel"


async def test_a_failed_copies_read_keeps_a_record_whose_rule_is_gone(
    ruled: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_governance as gov_store

    async def down(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("down")

    monkeypatch.setattr(gov_store, "stored_copies", down)
    assert await _rule_verdict(_src(), "r_9") == "keep"


async def test_unreadable_rules_keep_the_record(ruled: dict[str, Any]) -> None:
    ruled["rules"] = None
    assert await _rule_verdict(_src()) == "keep"


async def test_an_inactive_source_cancels_a_rule_record(ruled: dict[str, Any]) -> None:
    assert await _rule_verdict(None) == "cancel"


async def test_a_deleted_head_marks_a_rule_record_removed(ruled: dict[str, Any]) -> None:
    ruled["head"] = _head(deleted=True)
    assert await _rule_verdict(_src()) == "remove"


def test_the_release_leg_finds_the_rule_evaluator() -> None:
    hold_release.load_evaluators()
    assert hold_release.evaluator_for(_src(), "rule") is source_governance.rule_verdicts
