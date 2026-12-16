"""`use_guidance` on a decision read alone (memory.get, memory.get_by_id) and on the review
queue's rows: `decision_trust.decision_guidance` and `row_trust(..., guidance_op=...)` decide
it from the code, source and event reads, side by side, and the decision's trust fields; a
row read alone decides it with its upstream state too."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.app import decision_trust
from server.memory.app.decision_trust import TrustFields, decision_guidance, row_trust
from server.memory.domain.review_state import Confirmation
from server.memory.store import MemoryRow
from server.observability import degradations

ORG = "o"
MID = str(uuid.UUID(int=7))


def _row(memory_type: str = "decision", **over: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": MID,
        "org": ORG,
        "namespace": "team",
        "agent": "loom-decisions",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "store",
        "memory_type": memory_type,
        "value": "pick a store => ClickHouse",
        "confidence": 1.0,
        "version": 3,
        "pinned": False,
        "created_at": datetime(2026, 11, 3, tzinfo=UTC),
        "expires_at": None,
        "source_class": "extracted",
        "status": "active",
    }
    return MemoryRow(**(base | over))


class _Reads:
    """The three guidance reads and the trust read, each counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, trust: TrustFields | None) -> None:
        self.calls: list[str] = []
        self.code_delay = 0.0

        async def code(org: str, heads: list[Any]) -> list[str]:
            self.calls.append("code")
            await asyncio.sleep(self.code_delay)
            return ["fresh"] * len(heads)

        async def source(org: str, heads: list[Any]) -> list[str]:
            self.calls.append("source")
            return ["not_applicable"] * len(heads)

        async def events(org: str, heads: list[Any], *, timeout_s: float) -> list[Any]:
            self.calls.append("events")
            return [None] * len(heads)

        async def fields(org: str, rows: list[Any], **_: Any) -> dict[str, TrustFields]:
            self.calls.append("trust")
            return {str(_id(r)): trust for r in rows} if trust is not None else {}

        monkeypatch.setattr(decision_trust, "guidance_code_states", code)
        monkeypatch.setattr(decision_trust, "guidance_source_states", source)
        monkeypatch.setattr(decision_trust, "guidance_event_flags", events)
        monkeypatch.setattr(decision_trust, "trust_fields", fields)


def _id(r: Any) -> Any:
    return r["memory_id"] if isinstance(r, dict) else r.memory_id


def _read(row: MemoryRow, op: str = "memory.get_by_id") -> Any:
    return asyncio.run(row_trust(ORG, row, None, guidance_op=op))


def test_an_unconfirmed_meeting_decision_read_by_id_is_a_lead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-T9: fails when a meeting decision no person confirmed reads as one to follow."""
    _Reads(monkeypatch, TrustFields(origin="meeting"))
    g = _read(_row()).guidance()
    assert g is not None and (g.next_step, g.review) == ("validate_lead", "none")
    named = [r for r in g.reasons if r in ("no_attestation", "discussion_unconfirmed")]
    assert named == ["no_attestation", "discussion_unconfirmed"]


def test_a_confirmed_decision_is_followed_with_no_lead_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Reads(monkeypatch, TrustFields(origin="meeting", confirmation=Confirmation(state="confirmed")))
    sha = "c" * 64
    row = _row(verified_by="human:ana", verified_sha256=sha, content_sha256=sha)
    monkeypatch.setattr(decision_trust.trust, "row_content_sha256", lambda r: sha)
    g = _read(row).guidance()
    assert g is not None and g.review == "human"
    assert "discussion_unconfirmed" not in g.reasons


def test_a_kept_confirmed_decision_whose_document_left_reads_source_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Reads(
        monkeypatch,
        TrustFields(
            origin="meeting", source_gone=True, confirmation=Confirmation(state="confirmed")
        ),
    )
    sha = "c" * 64
    row = _row(pinned=True, verified_by="human:ana", verified_sha256=sha, content_sha256=sha)
    monkeypatch.setattr(decision_trust.trust, "row_content_sha256", lambda r: sha)
    g = _read(row).guidance()
    assert g is not None and g.next_step == "follow_if_applicable"
    assert g.reasons[:2] == ["human_review_current", "source_removed"]
    assert "source_recheck_needed" not in g.reasons


def test_a_code_read_past_its_bound_reads_unknown_and_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, TrustFields(origin="meeting"))
    reads.code_delay = 1.0
    monkeypatch.setattr(decision_trust, "ROW_GUIDANCE_TIMEOUT_S", 0.01)

    async def go() -> tuple[Any, list[str]]:
        degradations.begin()
        out = await row_trust(ORG, _row(), None, guidance_op="memory.get_by_id")
        return out, degradations.current()

    out, notes = asyncio.run(go())
    g = out.guidance()
    assert g is not None and g.freshness.code == "unknown"
    assert g.next_step == "validate_lead"
    assert any("guidance_unread" in n for n in notes), notes


def test_a_row_that_is_no_decision_reads_no_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _Reads(monkeypatch, TrustFields(origin="meeting"))
    out = _read(_row("semantic"), op="memory.get")
    assert (out.fields, out.guidance()) == (None, None)
    assert reads.calls == []
    # a read that does not want the guidance makes none of its reads
    plain = asyncio.run(row_trust(ORG, _row(), None))
    assert plain.guidance() is None and "code" not in reads.calls


def test_a_decision_whose_upstream_changed_is_guided_to_recheck_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision read alone, whose answer lists upstream changes, is guided
    with no `upstream_recheck_needed`, which its search hit names."""
    _Reads(monkeypatch, TrustFields(origin="meeting"))
    read = _read(_row())
    changed, plain = read.guidance("changed"), read.guidance()
    assert changed is not None and changed.freshness.upstream == "changed"
    assert "upstream_recheck_needed" in changed.reasons
    assert plain is not None and "upstream_recheck_needed" not in plain.reasons


def test_a_page_of_queue_rows_is_guided_with_each_rows_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Reads(monkeypatch, None)
    other = str(uuid.UUID(int=8))
    rows = [_row(), _row(memory_id=other, memory_key="db"), _row("semantic")]
    trust = {
        MID: TrustFields(origin="chat"),
        other: TrustFields(origin="chat", confirmation=Confirmation(state="corrected")),
    }
    out = asyncio.run(decision_guidance(ORG, rows, trust, timeout_s=0.2, op="q"))
    assert set(out) == {MID, other}
    assert "discussion_unconfirmed" in out[MID].reasons
    assert "discussion_unconfirmed" not in out[other].reasons
