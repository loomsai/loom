"""The sync gate a served source's turn opens before it lists: an item past the source's
retention is kept out before any fetch, a Drive export recognized once is skipped while
its time is unchanged, an unreadable retention or hold state blocks the turn before any
listing, and the ids kept out stay within their bounds."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import source_gate
from server.knowledge.app.source_gate import PER_REASON, TOTAL, Blocked, Gate
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.domain.sources import KnowledgeSource

NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"


def _src(kind: str = "recording") -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="legal", name="board-calls", kind=kind, source_id=SID
    )


def _gate(kind: str = "recording", days: int = 30, scope: str = "all", **over: Any) -> Gate:
    fields: dict[str, Any] = {"kept_before": {}, "known": {}, **over}
    return Gate(_src(kind), Controls(SID, days, scope), HeldSet({}, {}), NOW, **fields)


def _meta(item_id: str, days_old: float | None, item_type: str = "meeting_transcript") -> ItemMeta:
    at = None if days_old is None else NOW - timedelta(days=days_old)
    return ItemMeta(
        item_id=item_id, address=f"https://x/{item_id}", item_type=item_type, item_time=at, title=""
    )


class TestCheck:
    def test_a_recording_past_retention_is_kept_out_and_a_younger_one_fetched(self) -> None:
        gate = _gate()
        assert gate.check(_meta("old", 31)) == "retention"
        assert gate.check(_meta("young", 29)) == ""
        assert gate.check(_meta("undated", None)) == ""
        assert _gate(days=0).check(_meta("old", 31)) == ""

    def test_a_drive_file_is_judged_by_its_scope(self) -> None:
        discussions = _gate("gdrive", scope="discussions")
        # A PDF under `discussions` is fetched; a Google Doc's type is known only later.
        assert discussions.check(_meta("pdf", 31, "other_document")) == ""
        assert discussions.check(_meta("doc", 31, "")) == ""
        assert _gate("gdrive", scope="all").check(_meta("pdf", 31, "other_document")) == "retention"

    def test_a_recognized_export_is_skipped_while_its_time_is_unchanged(self) -> None:
        at = NOW - timedelta(days=40)
        # A kept row's time comes back naive from the column; the listing's is aware.
        gate = _gate(
            "gdrive", scope="discussions", known={"doc": (at.replace(tzinfo=None), "retention")}
        )
        gate.known = {"doc": (at, "retention")}
        same = ItemMeta(
            item_id="doc", address="https://x/doc", item_type="", item_time=at, title=""
        )
        assert gate.check(same) == "retention"
        moved = ItemMeta(
            item_id="doc",
            address="https://x/doc",
            item_type="",
            item_time=at + timedelta(milliseconds=1),
            title="",
        )
        assert gate.check(moved) == ""

    def test_remember_records_a_kept_item_once_and_keeps_it_out(self) -> None:
        gate = _gate("gdrive", scope="discussions")
        meta = _meta("doc", 40, "meeting_transcript")
        gate.remember("retention", meta)
        assert len(gate.known_new) == 1 and gate.known_new[0]["item_id"] == "doc"
        assert gate.check(
            ItemMeta(item_id="doc", address="", item_type="", item_time=meta.item_time, title="")
        )
        assert list(gate.kept_now["retention"]) == ["doc"]


class TestKindState:
    def test_ids_past_the_per_reason_bound_name_the_reason_cut(self) -> None:
        gate = _gate()
        for n in range(PER_REASON + 1):
            gate.kept("retention", _meta(f"i{n}", 40))
        state = gate.kind_state(whole=True)
        assert len(state["kept_out"]["retention"]) == PER_REASON
        assert state["kept_cut"] == ["retention"]

    def test_a_whole_listing_drops_ids_no_longer_listed_and_clears_the_cut(self) -> None:
        stored = {"retention": {"gone": "2026-01-01T00:00:00Z", "kept": "2026-01-02T00:00:00Z"}}
        gate = _gate(kept_before=stored, cut_before=("retention",))
        gate.kept("retention", _meta("kept", 40))
        whole = gate.kind_state(whole=True)
        assert list(whole["kept_out"]["retention"]) == ["kept"] and whole["kept_cut"] == []
        part = gate.kind_state(whole=False)
        assert set(part["kept_out"]["retention"]) == {"gone", "kept"}
        assert part["kept_cut"] == ["retention"]

    def test_a_reason_no_longer_in_force_is_dropped(self) -> None:
        gate = _gate(days=0, kept_before={"retention": {"a": ""}})
        assert gate.kind_state(whole=False) == {"kept_out": {}, "kept_cut": []}

    def test_the_total_bound_holds(self) -> None:
        assert TOTAL >= PER_REASON


class TestMeta:
    def test_listing_meta_by_kind(self) -> None:
        f = {"id": "f1", "name": "Weekly", "modifiedTime": "2026-11-04T11:15:00Z"}
        rec = source_gate.meta_of(_src("recording"), f, "https://x/f1")
        assert (rec.item_type, rec.title, rec.item_time) == (
            "meeting_transcript",
            "Weekly",
            datetime(2026, 11, 4, 11, 15, tzinfo=UTC),
        )
        doc = source_gate.meta_of(
            _src("gdrive"), {**f, "mimeType": "application/vnd.google-apps.document"}, "u"
        )
        assert doc.item_type == ""
        assert source_gate.meta_of(_src("notion"), {"id": "p"}, "u").title == ""
        assert source_gate.meta_of(_src("notion"), {"id": "p"}, "u").item_type == "other_document"


class TestOpen:
    @pytest.mark.asyncio
    async def test_unreadable_retention_and_holds_block_with_both_reasons(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def unreadable_controls(src: KnowledgeSource) -> Controls:
            raise ControlsUnreadable("no")

        async def unreadable_holds(org: str, ns: str) -> HeldSet:
            raise HoldsUnreadable("no")

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", unreadable_controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", unreadable_holds)
        with pytest.raises(Blocked) as e:
            await source_gate.open_gate(_src(), {})
        assert e.value.found == ("retention_unreadable", "holds_unreadable")
        assert e.value.reason == "retention_unreadable"

    @pytest.mark.asyncio
    async def test_kept_items_are_read_only_for_a_drive_full_listing_under_discussions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reads: list[str] = []

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 30, "discussions")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def kept(org: str, ns: str, name: str, source_id: str) -> dict[str, Any]:
            reads.append(name)
            return {}

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(source_gate.store, "read_kept_items", kept)
        full = {"state_value": "", "detail": json.dumps({})}
        await source_gate.open_gate(_src("gdrive"), full)
        assert reads == ["board-calls"]
        await source_gate.open_gate(_src("recording"), full)
        assert reads == ["board-calls"]

    @pytest.mark.asyncio
    async def test_a_failed_kept_items_read_is_no_block(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 30, "discussions")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def broken(*a: Any) -> dict[str, Any]:
            raise RuntimeError("store down")

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(source_gate.store, "read_kept_items", broken)
        gate = await source_gate.open_gate(_src("gdrive"), {"state_value": "", "detail": "{}"})
        assert gate.known == {}
