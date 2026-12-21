"""The version reader's mapping of one key: which version is current, which lineage edges
support each version, and which memory versions hold each version's text."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core.hashing import sha256_value
from server.memory.app.decision_versions_read import key_versions
from server.memory.domain import decision_versions as dv
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, Quote
from server.memory.domain.redaction_lineage import RecordStamp, Version, versions_of_records
from server.memory.store.records import KindRecord

T0 = datetime(2031, 1, 6, 9, 0)
WRITER = (EXTRACTOR_AGENT, "-", "-")


def _payload(outcome: str) -> dict[str, Any]:
    return {
        "category": "storage",
        "scenario": "Which queue backs the jobs",
        "outcome": outcome,
        "reasoning": "it is already deployed",
    }


def _record(
    rid: str,
    outcome: str,
    *,
    status: str = "superseded",
    said: datetime | None = None,
    at: datetime = T0,
    **extra: Any,
) -> KindRecord:
    return KindRecord(
        "decision:" + "a" * 32,
        WRITER,
        rid,
        json.dumps(_payload(outcome) | extra),
        at,
        status,
        said,
    )


def _edge(
    uri: str, *, record_ids: tuple[str, ...] = (), quote_ids: tuple[str, ...] = ()
) -> LineageEdge:
    quotes = tuple(
        Quote(f"said {n}", n, "", None, None, None, "", record_id=rid)
        for n, rid in enumerate(quote_ids)
    )
    return LineageEdge(
        org="acme",
        key=("team", *WRITER, "decision:" + "a" * 32),
        doc_namespace="docs",
        source_uri=uri,
        memory_id="00000000-0000-0000-0000-000000000001",
        section="",
        doc_revision=1,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=quotes,
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        record_ids=record_ids,
    )


def _sha(outcome: str) -> str:
    return sha256_value(memory_value(_payload(outcome)))


def test_versions_order_by_said_time_then_ingest_time_and_the_active_one_is_current() -> None:
    later = datetime(2031, 1, 1, tzinfo=UTC)
    stamps = [
        # No said time: its ingest time stands in, as the record history reads it.
        dv.VersionStamp("unsaid", None, later + timedelta(hours=2)),
        dv.VersionStamp("a", later, later),
        dv.VersionStamp("b", later, later + timedelta(hours=1)),
        dv.VersionStamp("c", later - timedelta(days=1), later + timedelta(days=2)),
    ]
    assert [s.record_id for s in dv.oldest_first(stamps)] == ["c", "a", "b", "unsaid"]
    assert dv.current(stamps, active_id=None) == "unsaid"
    assert dv.current(stamps, active_id="a") == "a"
    assert dv.current([], active_id=None) is None


def test_an_edge_supports_the_versions_it_names_and_an_untagged_one_the_active() -> None:
    tagged = _edge("a.md", record_ids=("r1",), quote_ids=("r2",))
    untagged = _edge("b.md")
    assert dv.supports(tagged, "r1", active_id="r3")
    assert dv.supports(tagged, "r2", active_id="r3")
    assert not dv.supports(tagged, "r3", active_id="r3")
    assert dv.supports(untagged, "r3", active_id="r3")
    assert not dv.supports(untagged, "r1", active_id="r3")
    assert not dv.supports(untagged, "r3", active_id=None)


def test_a_shipped_single_version_reads_as_one_current_version_with_its_edges() -> None:
    record = _record(
        "r1", "Use the queue", status="active", owner="Ana", decision_maker=EXTRACTOR_AGENT
    )
    edges = [_edge("a.md"), _edge("b.md")]
    history = [Version(100, _sha("Use the queue"))]
    (only,) = key_versions(EXTRACTOR_AGENT, [record], edges, history, {"r1": 150})
    assert (only.version_id, only.status, only.current) == ("r1", "active", True)
    assert [e.source_uri for e in only.edges] == ["a.md", "b.md"]
    assert only.memory_versions == (100,)
    assert only.texts["outcome"] == "Use the queue"
    assert only.people.owner is not None and only.people.owner.name == "Ana"
    # The extractor's own name as decision maker reads as no one.
    assert only.people.decision_maker is None
    assert (only.source_gone, only.scrubbed, only.proposal) == (False, False, False)


def test_versions_map_to_their_edges_and_the_current_one_by_said_time() -> None:
    v1 = _record("r1", "Use the queue", said=T0, at=T0)
    # Written later, but said before v1: a history version.
    v0 = _record("r0", "Use cron", said=T0 - timedelta(days=3), at=T0 + timedelta(hours=1))
    v2 = _record("r2", "Use the stream", status="active", said=T0 + timedelta(days=1), at=T0)
    edges = [
        _edge("a.md", record_ids=("r0",)),
        _edge("b.md", record_ids=("r1",), quote_ids=("r1", "r2")),
        _edge("c.md"),
    ]
    out = key_versions(EXTRACTOR_AGENT, [v1, v0, v2], edges, [], {})
    assert [v.version_id for v in out] == ["r0", "r1", "r2"]
    assert [v.current for v in out] == [False, False, True]
    by_id = {v.version_id: [e.source_uri for e in v.edges] for v in out}
    assert by_id == {"r0": ["a.md"], "r1": ["b.md"], "r2": ["b.md", "c.md"]}
    assert all(v.said_at is not None and v.said_at.tzinfo is UTC for v in out)


def test_an_active_record_with_no_said_time_stays_current_beside_a_dated_one() -> None:
    """Fails when a superseded version said after the active record's write reads as
    current while the record history answers the active record."""
    active = _record("r1", "Use the queue", status="active", at=T0)
    dated = _record("r0", "Use cron", said=T0 + timedelta(days=2), at=T0 + timedelta(days=3))
    out = key_versions(EXTRACTOR_AGENT, [dated, active], [], [], {})
    assert [(v.version_id, v.current) for v in out] == [("r1", True), ("r0", False)]


def test_memory_versions_are_those_written_with_a_record_or_stating_it() -> None:
    a, b = _sha("Use cron"), _sha("Use the queue")
    history = [
        Version(100, a),  # written with r1
        Version(110, a),  # a pin copies r1's text
        Version(200, b),  # written with r2
        Version(300, b),  # a delete copies r2's text
    ]
    records = [
        RecordStamp("r1", 105, json.dumps(_payload("Use cron")), "decision"),
        RecordStamp("r2", 205, json.dumps(_payload("Use the queue")), "decision"),
        # A history version written after r2, with no row of its own.
        RecordStamp("h", 250, json.dumps(_payload("Use files")), "decision"),
    ]
    assert versions_of_records(history, records) == {
        "r1": (100, 110),
        "r2": (200, 300),
        "h": (),
    }


def test_a_copy_of_a_record_s_text_is_that_record_s_whatever_is_stamped_after_it() -> None:
    """Fails when a version that copies r1's text is given by its stamp to a record stamped
    after it: a closed record written with no row of its own, after a pin of the head."""
    a = _sha("Use cron")
    history = [
        Version(100, a),  # written with r1
        Version(110, a),  # a pin copies r1's text
    ]
    records = [
        RecordStamp("r1", 105, json.dumps(_payload("Use cron")), "decision"),
        # A history version written after the pin, with no row of its own.
        RecordStamp("h", 115, json.dumps(_payload("Use files")), "decision"),
    ]
    assert versions_of_records(history, records) == {"r1": (100, 110), "h": ()}


def test_a_record_whose_first_version_moved_past_a_copy_takes_none_of_its_versions() -> None:
    """Fails when a record rewritten above the key's versions, so its first stamp is now
    past r2's copies, takes the latest of them by its stamp."""
    a, b = _sha("Use cron"), _sha("Use the queue")
    history = [
        Version(100, a),  # written with r1, whose text was emptied since
        Version(200, b),  # written with r2
        Version(300, b),  # a pin copies r2's text
    ]
    records = [
        RecordStamp("r1", 350, json.dumps(_payload("")), "decision"),
        RecordStamp("r2", 205, json.dumps(_payload("Use the queue")), "decision"),
    ]
    assert versions_of_records(history, records) == {"r1": (), "r2": (200, 300)}


def test_a_version_without_a_content_hash_maps_by_its_stamp_only() -> None:
    history = [Version(100, ""), Version(200, "")]
    records = [RecordStamp("r1", 150, "{}", "decision"), RecordStamp("r2", 210, "not json", "x")]
    assert versions_of_records(history, records) == {"r1": (100,), "r2": (200,)}
