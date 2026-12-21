"""The sync gate a served source's turn opens before it lists: an item past the source's
retention is kept out before any fetch, a Drive export recognized once is skipped while
its time is unchanged, an unreadable retention, hold, speaker suppression or attribution
opt-out state blocks the turn before any listing, and the ids kept out stay within their bounds."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.erasure.app import speaker_entries
from server.knowledge.app import attribution_optout, source_gate
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.source_gate import PER_REASON, TOTAL, Blocked, Gate, _iso
from server.knowledge.domain.attribution_optout import OptOut
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.domain.source_rules import (
    Fetched,
    Rule,
    RuleSet,
    RulesUnreadable,
    parse_rule,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource

NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"


def _src(kind: str = "recording") -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="legal", name="board-calls", kind=kind, source_id=SID
    )


def _gate(kind: str = "recording", days: int = 30, scope: str = "all", **over: Any) -> Gate:
    fields: dict[str, Any] = {"kept_before": {}, "known": {}, **over}
    return Gate(_src(kind), Controls(SID, days, scope), HeldSet({}, {}), NOW, **fields)


@pytest.fixture(autouse=True)
def readable_rules(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The source's rule rows and their version, as the store answers them; `fail` makes
    both reads raise. Each read is logged in `sent`."""
    world: dict[str, Any] = {"rules": [], "version": 0, "fail": False, "sent": []}

    async def rules_version(src: KnowledgeSource) -> int:
        world["sent"].append("version")
        if world["fail"]:
            raise RulesUnreadable("down")
        return int(world["version"])

    async def rules_of(src: KnowledgeSource) -> RuleSet:
        world["sent"].append("rules")
        if world["fail"]:
            raise RulesUnreadable("down")
        return RuleSet(tuple(world["rules"]), kind=src.kind)

    monkeypatch.setattr(source_gate.source_rules, "rules_version", rules_version)
    monkeypatch.setattr(source_gate.source_rules, "rules_of", rules_of)
    return world


def _rule(rule_id: str, kind: str, value: dict[str, str], source_kind: str = "recording") -> Rule:
    rule_kind, stored, keys = parse_rule(source_kind, kind, value, "")
    return Rule(rule_id, rule_kind, stored, keys, "", "", NOW)


def _ruled(kind: str, *rules: Rule, **over: Any) -> Gate:
    return _gate(kind, days=0, rules=RuleSet(rules, kind=kind), **over)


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

    def test_rule_keys_are_written_only_when_there_is_something_to_keep_or_clear(self) -> None:
        assert set(_gate().kind_state(whole=True)) == {"kept_out", "kept_cut"}
        title = _rule("r_1", "title_contains", {"text": "salary"})
        gate = _ruled("recording", title, stale_before={"zoom://gone": "r_9"})
        state = gate.kind_state(whole=True)
        # r_9 is no longer a rule: its stale entry is cleared, not kept.
        assert state["rule_stale"] == {} and state["kept_unchecked"] == {}

    def test_a_reason_no_longer_in_force_is_dropped(self) -> None:
        gate = _gate(days=0, kept_before={"retention": {"a": ""}})
        assert gate.kind_state(whole=False) == {"kept_out": {}, "kept_cut": []}

    def test_the_total_bound_holds(self) -> None:
        assert TOTAL >= PER_REASON


class TestRules:
    def test_an_occurrence_rule_keeps_out_that_instance_only(self) -> None:
        rule = _rule(
            "r_3",
            "occurrence",
            {"meeting_id": "84512345678", "date": "2026-12-20", "timezone": "America/Los_Angeles"},
        )
        gate = _ruled("recording", rule)
        starts = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)  # 18:00 in Los Angeles
        meta = ItemMeta(
            item_id="u1",
            address="https://x/u1",
            item_type="meeting_transcript",
            item_time=starts,
            title="",
            meeting_id="84512345678",
            starts_at=starts,
        )
        assert gate.check(meta) == "r_3"
        next_day = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
        other = dataclasses.replace(meta, item_id="u2", starts_at=next_day)
        assert gate.check(other) == ""

    @pytest.mark.parametrize("kind", ["gdrive", "notion", "linear"])
    def test_a_title_rule_keeps_out_a_listed_document(self, kind: str) -> None:
        gate = _ruled(kind, _rule("r_1", "title_contains", {"text": "[privileged]"}, kind))
        meta = ItemMeta(
            item_id="d1",
            address="https://x/d1",
            item_type="other_document",
            item_time=NOW,
            title="Board prep [privileged]",
        )
        assert gate.check(meta) == "r_1"
        gate.kept("r_1", meta)
        assert gate.kind_state(whole=True)["kept_out"]["r_1"] == {"d1": _iso(NOW)}

    def test_a_recording_title_rule_reads_the_topic_alone(self) -> None:
        gate = _ruled("recording", _rule("r_1", "title_contains", {"text": "1:1"}))
        listed = ItemMeta(
            item_id="u1",
            address="https://x/u1",
            item_type="meeting_transcript",
            item_time=NOW,
            title="Meeting 123456789 2026-11-04 11:15 UTC",
        )
        # The listing has no topic: nothing counted until describe answers.
        assert gate.check(listed, final=False) == "" and gate.unchecked_now == {}
        assert gate.check(dataclasses.replace(listed, topic="Board sync")) == ""
        assert gate.check(dataclasses.replace(listed, topic="Weekly 1:1")) == "r_1"
        no_topic = dataclasses.replace(listed, item_id="u2")
        assert gate.check(no_topic) == "" and gate.unchecked_now == {"r_1": 1}

    def test_an_item_without_participant_data_is_written_and_counted_once(self) -> None:
        gate = _ruled("recording", _rule("r_2", "participant", {"email": "ana@acme.com"}))
        meta = ItemMeta(
            item_id="u1",
            address="https://x/u1",
            item_type="meeting_transcript",
            item_time=NOW,
            title="",
            topic="Board sync",
            participants_known=False,
        )
        assert gate.check(meta) == "" and gate.check(meta) == ""
        assert gate.unchecked_now == {"r_2": 1}
        assert gate.kind_state(whole=True)["kept_unchecked"] == {"r_2": 1}

    def test_a_stale_copy_is_recorded_for_governance(self) -> None:
        gate = _ruled("gdrive", _rule("r_1", "title_contains", {"text": "salary"}, "gdrive"))
        meta = _meta("d1", 1, "other_document")
        gate.kept("r_1", meta, prior={"source_uri": "https://x/d1-old", "source_revision": "1"})
        assert gate.kind_state(whole=True)["rule_stale"] == {"https://x/d1-old": "r_1"}

    def test_a_copy_written_at_a_noted_address_takes_the_note_away(self) -> None:
        """Fails when governance is left a note at an address whose copy a later write
        replaced: it would remove a copy no rule kept out. A note made after the write,
        and one at another address, stay."""
        title = _rule("r_1", "title_contains", {"text": "salary"}, "gdrive")
        stored = {"https://x/d1": "r_1", "https://x/d2": "r_1"}
        gate = _ruled("gdrive", title, stale_before=stored)
        gate.kept("r_1", _meta("d3", 1), prior={"source_uri": "https://x/d3"})
        assert [gate.noted(f"https://x/d{n}") for n in (1, 3, 4)] == [True, True, False]
        gate.wrote("https://x/d1")
        gate.wrote("https://x/d3")
        gate.wrote("https://x/d4")
        gate.kept("r_1", _meta("d4", 1), prior={"source_uri": "https://x/d4"})
        # A noted copy is written again rather than skipped; once written, it is not noted.
        assert [gate.noted(f"https://x/d{n}") for n in (1, 2, 3, 4)] == [False, True, False, True]
        assert gate.kind_state(whole=True)["rule_stale"] == {
            "https://x/d2": "r_1",
            "https://x/d4": "r_1",
        }
        # The last note written away still clears the stored one.
        gate = _ruled("gdrive", title, stale_before={"https://x/d1": "r_1"})
        gate.wrote("https://x/d1")
        assert gate.kind_state(whole=False)["rule_stale"] == {}

    @pytest.mark.asyncio
    async def test_recheck_reads_the_rules_only_when_their_version_moved(
        self, readable_rules: dict[str, Any]
    ) -> None:
        gate = _ruled("gdrive", rules_version=4)
        meta = ItemMeta(
            item_id="d1",
            address="https://x/d1",
            item_type="other_document",
            item_time=NOW,
            title="Salary review",
        )
        readable_rules["version"] = 4
        assert await gate.recheck(meta) == "" and readable_rules["sent"] == ["version"]
        readable_rules["rules"] = [_rule("r_1", "title_contains", {"text": "salary"}, "gdrive")]
        readable_rules["version"] = 5
        assert await gate.recheck(meta) == "r_1"
        assert readable_rules["sent"] == ["version", "version", "rules"]
        readable_rules["fail"] = True
        with pytest.raises(RulesUnreadable):
            await gate.recheck(meta)


@pytest.fixture
def heads(monkeypatch: pytest.MonkeyPatch) -> dict[str, HeadFacts]:
    """The live heads a refused write reads for its stored copy, by address."""
    found: dict[str, HeadFacts] = {}

    async def head_facts(org: str, ns: str, keys: Any) -> dict[str, HeadFacts]:
        return {k: found[k] for k in keys if k in found}

    monkeypatch.setattr(source_gate.document_state, "head_facts", head_facts)
    return found


def _head(revision: str, tag: str = "source:board-calls") -> HeadFacts:
    return HeadFacts(1, False, None, "-", "d1", 1, {"source_revision": revision}, (tag,))


async def _at_write(gate: Gate, meta: ItemMeta, revision: str = "r2") -> str:
    """The sync's check before the write of `meta`, as `write_document` makes it."""
    with source_gate.bound(gate):
        f = {"id": meta.item_id, "modifiedTime": revision}
        return await source_gate.recheck(gate.src, f, meta.address, meta, fetched=True)


@pytest.mark.usefixtures("heads")
class TestFetched:
    """The rules a listing cannot decide, decided before the write on what the fetch
    read."""

    @pytest.mark.asyncio
    async def test_a_length_rule_waits_for_the_fetch_then_keeps_a_short_item_out(self) -> None:
        gate = _ruled("notion", _rule("r_1", "min_length", {"chars": "500"}, "notion"))
        listed = _meta("u1", 1, "other_document")
        assert gate.check(listed) == "" and gate.unchecked_now == {}
        assert gate.check_fetched(Fetched(chars=499).onto(listed)) == "r_1"
        assert gate.kept_now == {}  # the caller records it
        assert await _at_write(gate, Fetched(chars=499).onto(listed)) == "r_1"
        assert await _at_write(gate, Fetched(chars=500).onto(_meta("u2", 1))) == ""
        assert {r: list(ids) for r, ids in gate.kept_now.items()} == {"r_1": ["u1"]}
        assert gate.known_new == []

    def test_a_rule_the_fetch_still_cannot_decide_counts_once_per_item(self) -> None:
        gate = _ruled("recording", _rule("r_1", "min_length", {"chars": "500"}))
        unread = dataclasses.replace(_meta("u1", 1), fetched=True)  # its length not known
        assert gate.check_fetched(unread) == "" and gate.check_fetched(unread) == ""
        assert gate.unchecked_now == {"r_1": 1}
        # A rule decided on the listing is not counted again at write.
        person = _ruled("recording", _rule("r_2", "participant", {"email": "ana@acme.com"}))
        assert person.check(_meta("u1", 1)) == "" and person.unchecked_now == {"r_2": 1}
        assert person.check_fetched(Fetched(chars=10).onto(_meta("u1", 1))) == ""
        assert person.unchecked_now == {"r_2": 1}

    @pytest.mark.asyncio
    async def test_the_sync_s_recheck_applies_them_with_no_version_move(
        self, readable_rules: dict[str, Any]
    ) -> None:
        gate = _ruled("recording", _rule("r_1", "min_length", {"chars": "500"}), rules_version=3)
        readable_rules["version"] = 3
        token = source_gate._CURRENT.set(gate)
        try:
            src, f = _src(), {"id": "u1", "modifiedTime": NOW.isoformat()}
            short = Fetched(chars=20).onto(_meta("u1", 1))
            assert await source_gate.recheck(src, f, "https://x/u1", short) == ""
            assert await source_gate.recheck(src, f, "https://x/u1", short, fetched=True) == "r_1"
            assert readable_rules["sent"] == ["version", "version"]  # no rules read again
        finally:
            source_gate._CURRENT.reset(token)

    @pytest.mark.asyncio
    async def test_the_write_check_runs_on_the_rules_as_they_are_now(
        self, readable_rules: dict[str, Any]
    ) -> None:
        """Fails when a rule removed during the fetch still refuses the write, or when a
        rule saved during it refuses the write without a kept_out record."""
        length = _rule("r_1", "min_length", {"chars": "500"}, "notion")
        gate = _ruled("notion", length, rules_version=1)
        readable_rules["version"] = 2  # r_1 removed during the fetch
        short = Fetched(chars=20).onto(_meta("u1", 1, "other_document"))
        assert await _at_write(gate, short) == "" and gate.kept_now == {}
        readable_rules["rules"] = [_rule("r_2", "min_length", {"chars": "100"}, "notion")]
        readable_rules["version"] = 3  # r_2 saved during the next fetch
        assert await _at_write(gate, short) == "r_2"
        assert list(gate.kept_now["r_2"]) == ["u1"]

    @pytest.mark.asyncio
    async def test_a_refused_write_notes_the_source_s_live_copy_at_any_revision(
        self, heads: dict[str, HeadFacts]
    ) -> None:
        """Fails when an item a rule refuses at write keeps serving its stored copy: no
        write replaces it, so governance is told to remove it (`rule_stale`), at the
        item's own revision too, which an edited chat thread keeps. A deleted copy,
        another source's or none is not noted."""
        gate = _ruled("notion", _rule("r_1", "min_length", {"chars": "500"}, "notion"))
        heads["https://x/u1"] = _head("r1")
        heads["https://x/u2"] = _head("r2")
        heads["https://x/u3"] = _head("r1")._replace(deleted=True)
        heads["https://x/u4"] = _head("r1", "source:other")
        for n in range(1, 6):
            assert await _at_write(gate, Fetched(chars=5).onto(_meta(f"u{n}", 1))) == "r_1"
        assert gate.rule_stale == {"https://x/u1": "r_1", "https://x/u2": "r_1"}

    def test_a_listing_leaves_a_copy_at_the_listed_revision_to_the_sweep(self) -> None:
        """Fails when a listing's exclusion hands governance a copy at the listed revision,
        which the rule's sweep judges by itself, or keeps one at another revision."""
        f = {"id": "u1", "modifiedTime": "r2"}
        same = {"source_uri": "https://x/u1", "source_revision": "r2"}
        older = {**same, "source_revision": "r1"}
        assert source_gate.stale_copy(f, None) is None
        assert source_gate.stale_copy(f, same) is None
        assert source_gate.stale_copy(f, older) == older

    @pytest.mark.asyncio
    async def test_a_recording_refused_at_write_is_skipped_by_the_next_listing(self) -> None:
        """Fails when a short recording is described and downloaded again by every turn
        that lists it: its refusal is remembered at its item time, and a length rule makes
        the turn read kept items."""
        rules = RuleSet((_rule("r_1", "min_length", {"chars": "500"}),), kind="recording")
        gate = _gate(days=0, rules=rules)
        listed = _meta("u1", 1)
        assert await _at_write(gate, Fetched(chars=5).onto(listed)) == "r_1"
        assert [row["item_id"] for row in gate.known_new] == ["u1"]
        assert gate.check(listed) == "r_1"
        assert source_gate._known_since(_src(), gate.controls, rules, {})[0]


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
    async def test_unreadable_rules_block_the_turn(
        self, monkeypatch: pytest.MonkeyPatch, readable_rules: dict[str, Any]
    ) -> None:
        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        readable_rules["fail"] = True
        with pytest.raises(Blocked) as e:
            await source_gate.open_gate(_src(), {})
        assert e.value.found == ("exclusion_rules_unreadable",)
        assert "exclusion_rules_unreadable" in e.value.checked

    @pytest.mark.asyncio
    async def test_unreadable_speaker_suppressions_block_the_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A turn that cannot read the erased people of its namespace writes nothing: it
        would store their turns again."""

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def unreadable(org: str, ns: str) -> Any:
            raise RuntimeError("store down")

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(speaker_entries, "active_entries", unreadable)
        with pytest.raises(Blocked) as e:
            await source_gate.open_gate(_src(), {})
        assert e.value.found == ("suppression_unreadable",)
        assert e.value.reason == "suppression_unreadable"
        assert "suppression_unreadable" in e.value.checked

    @pytest.mark.asyncio
    async def test_an_open_gate_carries_the_namespaces_suppressor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        gate = await source_gate.open_gate(_src(), {"state_value": "s", "detail": "{}"})
        assert gate.suppressor is not None and gate.suppressor.entries == ()
        assert "suppression_unreadable" in gate.checked

    @pytest.mark.asyncio
    async def test_an_unreadable_attribution_opt_out_blocks_a_meeting_turn_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A turn that cannot read who opted out of attribution writes no meeting map, and
        one that writes none never reads the list; an open gate carries what it read."""
        read: list[str] = []
        listed = OptOut("acme", ())

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def unreadable(org: str, ns: str) -> OptOut:
            read.append(ns)
            raise attribution_optout.OptOutUnreadable("RuntimeError")

        async def readable(org: str, ns: str) -> OptOut:
            read.append(ns)
            return listed

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(attribution_optout, "read", unreadable)
        for kind in ("recording", "gdrive"):
            with pytest.raises(Blocked) as e:
                await source_gate.open_gate(_src(kind), {})
            assert e.value.found == ("optout_unreadable",)
            assert "optout_unreadable" in e.value.checked
        assert read == ["legal", "legal"]
        gate = await source_gate.open_gate(_src("notion"), {})
        assert gate.optout is None and "optout_unreadable" not in gate.checked
        assert read == ["legal", "legal"]
        monkeypatch.setattr(attribution_optout, "read", readable)
        assert (await source_gate.open_gate(_src(), {})).optout is listed

    @pytest.mark.asyncio
    async def test_a_mirrored_sources_gate_reads_the_held_set_of_its_mirror(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A mirrored source's documents live in its mirror, whose held set keeps the
        namespace's source targets and none of its document or repository targets."""
        read: list[str] = []

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            read.append(ns)
            return HeldSet({}, {})

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        mirror = "acl-" + "c3" * 12
        mirrored = dataclasses.replace(_src(), access=MIRRORED_ACCESS, mirror=mirror)
        await source_gate.open_gate(mirrored, {"state_value": "s", "detail": "{}"})
        await source_gate.open_gate(_src(), {"state_value": "s", "detail": "{}"})
        assert read == [mirror, "legal"]

    @pytest.mark.asyncio
    async def test_a_recording_title_rule_reads_kept_items_of_the_last_listing_window(
        self, monkeypatch: pytest.MonkeyPatch, readable_rules: dict[str, Any]
    ) -> None:
        since: list[Any] = []

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def kept(org: str, ns: str, name: str, source_id: str, **kw: Any) -> dict[str, Any]:
            since.append(kw.get("since"))
            return {}

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(source_gate.store, "read_kept_items", kept)
        monkeypatch.setattr(source_gate, "utc_now", lambda: NOW)
        await source_gate.open_gate(_src(), {"state_value": "s", "detail": "{}"})
        assert since == []  # no rule: nothing read
        readable_rules["rules"] = [_rule("r_1", "title_contains", {"text": "1:1"})]
        gate = await source_gate.open_gate(_src(), {"state_value": "s", "detail": "{}"})
        assert since == [NOW - timedelta(days=30)] and gate.rules is not None

    @pytest.mark.asyncio
    async def test_kept_items_are_read_only_for_a_drive_full_listing_under_discussions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reads: list[str] = []

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 30, "discussions")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def kept(org: str, ns: str, name: str, source_id: str, **_: Any) -> dict[str, Any]:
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
