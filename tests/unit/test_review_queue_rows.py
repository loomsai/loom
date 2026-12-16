"""The rows decision.review_queue serves (`server.memory.app.review_queue`). These tests
fail when a quote's spans are not counted in its stored text, when a quote with no turn
loses its section window, when the turns around a quote come from another revision's
text or from a namespace the caller cannot read, when more than five other quotes are
served or their count is off, when a participant viewer is not offered confirm or is
refused in words that name another's email, when a sensitive decision offers a review
its row has no hash for or serves the words of its quotes or check flags, when a
marked-wrong row is kept after its mark is withdrawn or its head reopened, or offers no
reopen to its marker or a namespace admin, when a recorded decision is given an item,
when another meeting's title or link reaches a caller who cannot read it, or when a
decision past the record limit takes its page with it."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest

from server.core.hashing import served_content_sha256
from server.core.paths import REPO_ROOT
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.memory.app import review_queue as rq
from server.memory.domain.lineage import CheckFlag, Quote
from server.memory.domain.review_copy import OPEN_TO_REVIEW
from server.memory.domain.review_state import SENSITIVE
from server.memory.store import review_queue as store
from server.memory.store.records import DecisionRecord
from tests.unit.test_review_queue import (
    ANA,
    CY,
    NOW,
    NS,
    TEXT,
    _facts,
    _list,
    _Queue,
    _quote,
    _record,
    _row,
    queued,
)

BEN_LINE = "Ben: We ship the export on Friday."
ANA_LINE = "Ana Ruiz: The customer demo is on Monday."


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    yield from queued(monkeypatch)


def _turn(turn_id: int, speaker: str, start: int, end: int) -> Turn:
    return Turn(
        turn_id=turn_id,
        speaker=speaker,
        speaker_ref=-1,
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=None,
        char_start=start,
        char_end=end,
        permalink="",
        asr_confidence=None,
        recording_file=1,
    )


def _map(low: tuple[tuple[int, int, float, int], ...] = ()) -> TurnMap:
    ana_at = TEXT.index(ANA_LINE)
    return TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=None,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="Export launch",
        participants=(Participant("Ana Ruiz", ANA, "z1"),),
        turns=(
            _turn(1, "Ben", 0, len(BEN_LINE)),
            _turn(2, "Ana Ruiz", ana_at, ana_at + len(ANA_LINE)),
        ),
        low_confidence=low,
        confidence_available=True,
        recording_files=1,
    )


def _ana_quote() -> Quote:
    at = TEXT.index(ANA_LINE)
    return _quote(
        ANA_LINE, turn_id=2, speaker="Ana Ruiz", char_start=at, char_end=at + len(ANA_LINE)
    )


async def test_a_quotes_spans_count_from_its_first_character(queue: _Queue) -> None:
    flag = CheckFlag("name", "Monday", "quote", 0, 28, 34, None, None, "Sunday")
    row = queue.add(1, quotes=(_ana_quote(),), check_flags=(flag,))
    ana_at = TEXT.index(ANA_LINE)
    low = ((ana_at + 10, ana_at + 18, 0.41, 760_500), (0, 3, 0.2, 754_000))
    queue.maps[(NS, "zoom://m1", 2)] = _map(low)
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    (served,) = (await _list()).rows
    assert served.memory_id == str(row.memory_id)
    quote = served.quote
    assert quote is not None and quote.check_spans == [(28, 34)]
    assert [(s.char_start, s.char_end, s.offset_ms) for s in quote.low_confidence_spans] == [
        (10, 18, 760_500)
    ]
    assert (quote.turn_before, quote.turn_after) == (BEN_LINE, "")


async def test_the_turns_around_the_quote_come_from_its_own_revision(queue: _Queue) -> None:
    queue.add(1)
    queue.maps[(NS, "zoom://m1", 2)] = _map()
    out = await _list()  # revised past the map's revision: no text at 2
    quote = out.rows[0].quote
    assert quote is not None and (quote.turn_before, quote.turn_after) == ("", "")
    assert quote.text == BEN_LINE
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    quote = (await _list()).rows[0].quote
    assert quote is not None and quote.turn_after == ANA_LINE


async def test_a_quote_without_a_turn_map_serves_no_context(queue: _Queue) -> None:
    queue.add(1, quotes=(_quote(turn_id=None, char_start=None, char_end=None),))
    quote = (await _list()).rows[0].quote
    assert quote is not None
    assert (quote.turn_before, quote.turn_after, quote.low_confidence_spans) == ("", "", [])


async def test_a_quote_without_a_turn_is_placed_by_its_section_window(queue: _Queue) -> None:
    unturned = _quote(turn_id=None, offset_start_ms=None, offset_end_ms=None, said_at=None)
    queue.add(1, section="10:00–15:00: Export launch", quotes=(unturned,))
    quote = (await _list()).rows[0].quote
    assert quote is not None
    assert (quote.time_precision, quote.section_window) == ("section", "10:00–15:00")
    assert (quote.offset_text, quote.turn_before, quote.turn_after) == ("", "", "")


async def test_spans_count_in_the_stored_quote_across_a_collapsed_blank_line(
    queue: _Queue,
) -> None:
    """A stored quote collapses each whitespace run of its document range to one space
    (`lineage.cut_quote`), so a span after a blank line sits that many characters earlier
    in its text than in the document."""
    start, end = 0, TEXT.index(" The customer")
    stored = " ".join(TEXT[start:end].split())  # "Ben: ... Friday. Ana Ruiz:"
    queue.add(1, quotes=(_quote(stored, char_start=start, char_end=end),))
    friday = TEXT.index("Friday")
    ana = TEXT.index("Ana Ruiz")
    low = ((friday, friday + 6, 0.3, 1), (ana, ana + 3, 0.4, 2))
    queue.maps[(NS, "zoom://m1", 2)] = _map(low)
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    quote = (await _list()).rows[0].quote
    assert quote is not None and quote.text == stored
    spans = [(s.char_start, s.char_end) for s in quote.low_confidence_spans]
    assert [stored[a:b] for a, b in spans] == ["Friday", "Ana"]
    # Revised past the map's revision: the range cannot be read again, so no span is
    # placed rather than one placed on other words.
    del queue.texts[(NS, "zoom://m1", 2)]
    quote = (await _list()).rows[0].quote
    assert quote is not None and quote.low_confidence_spans == []


async def test_a_long_turn_is_cut_to_the_context_length(queue: _Queue) -> None:
    long = "Ana Ruiz: " + "word " * 100
    text = f"{BEN_LINE}\n\n{long}\n"
    queue.add(1)
    queue.maps[(NS, "zoom://m1", 2)] = replace(
        _map(), turns=(_turn(1, "Ben", 0, len(BEN_LINE)), _turn(2, "Ana Ruiz", 36, len(text)))
    )
    queue.texts[(NS, "zoom://m1", 2)] = text
    quote = (await _list()).rows[0].quote
    assert quote is not None and len(quote.turn_after) == rq.CONTEXT_CHARS
    assert quote.turn_after.startswith("Ana Ruiz: word word") and quote.turn_after.endswith("…")


async def test_the_other_quotes_are_counted_and_served_only_when_asked(queue: _Queue) -> None:
    others = tuple(_quote(f"Point {i}.", turn_id=None) for i in range(7))
    queue.add(1, quotes=(_quote(), *others))
    queue.add(2, quotes=(_quote(), *others[:2]))
    queue.add(3)
    out = await _list()
    assert [r.more_quotes_count for r in out.rows] == [5, 2, 0]
    assert [r.more_quotes for r in out.rows] == [[], [], []]
    out = await _list(include_quotes=True)
    assert [len(r.more_quotes) for r in out.rows] == [5, 2, 0]
    assert [q.text for q in out.rows[0].more_quotes] == [f"Point {i}." for i in range(5)]


async def test_a_participant_viewer_is_offered_confirm_and_another_is_told_why(
    queue: _Queue,
) -> None:
    queue.add(1, caller_item=True)
    queue.add(2)
    queue.facts[(NS, "zoom://m2")] = _facts("zoom://m2", "dan@acme.com")
    mine, other = (await _list()).rows
    assert (mine.review_actions, mine.caller_participant, mine.caller_review) == (
        ["confirm"],
        True,
        "",
    )
    # A viewer who took part is sent to someone who can edit; one who did not is told why.
    fixing = {"correct": "writer_required", "reject": "writer_required"}
    assert mine.review_refusals == fixing
    assert "You attended this meeting" in mine.review_refusal_text["reject"]
    assert other.review_refusals == {"confirm": "not_participant", **fixing}
    said = other.review_refusal_text["confirm"]
    assert ANA in said and "dan@acme.com" not in said, said
    assert "You attended" not in other.review_refusal_text["reject"]


async def test_a_confirm_at_an_earlier_text_leaves_the_row_waiting_with_its_review(
    queue: _Queue,
) -> None:
    row = queue.add(1, caller_item=True)
    queue.records.append(_record(str(row.memory_id), "confirm", f"human:{ANA}", 1, "0" * 64))
    (served,) = (await _list()).rows
    assert served.confirmation.stale_review and served.caller_review == "confirm"
    assert served.review_actions == ["confirm", "withdraw"]


async def test_the_statement_parts_come_from_the_writers_decision_record(queue: _Queue) -> None:
    row = queue.add(1)
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json='{"outcome": "ship Friday", "category": "release", "scenario": "export"}',
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    (served,) = (await _list()).rows
    assert (served.outcome, served.category, served.scenario) == (
        "ship Friday",
        "release",
        "export",
    )
    high = row.model_copy(update={"sensitivity": "high"})
    queue.heads[str(row.memory_id)] = high
    (served,) = (await _list()).rows
    assert (served.outcome, served.scenario, served.content_sha256) == ("", "", "")
    assert (served.category, served.sensitivity) == ("release", "high")


async def test_a_sensitive_decision_offers_no_review_that_needs_its_hash(queue: _Queue) -> None:
    row = queue.add(1, caller_item=True)
    queue.writer = True
    sha = served_content_sha256(row.value)
    queue.records.append(_record(str(row.memory_id), "confirm", f"human:{ANA}", 1, "0" * 64))
    queue.heads[str(row.memory_id)] = row.model_copy(update={"sensitivity": "high"})
    (served,) = (await _list()).rows
    assert served.content_sha256 == "" and sha not in served.model_dump_json()
    # The withdraw names no hash; every review that does is sent to the decision's own read.
    assert served.review_actions == ["withdraw"]
    held = dict.fromkeys(("confirm", "correct", "reject"), SENSITIVE)
    assert served.review_refusals == held
    assert served.review_refusal_text == dict.fromkeys(held, OPEN_TO_REVIEW)


async def test_a_sensitive_decision_serves_who_said_its_quote_and_none_of_its_words(
    queue: _Queue,
) -> None:
    flag = CheckFlag("name", "Monday", "quote", 0, 28, 34, None, None, "Sunday")
    row = queue.add(1, quotes=(_ana_quote(), _quote("Point 1.")), check_flags=(flag,))
    ana_at = TEXT.index(ANA_LINE)
    queue.maps[(NS, "zoom://m1", 2)] = _map(((ana_at + 10, ana_at + 18, 0.41, 760_500),))
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    (plain,) = (await _list(include_quotes=True)).rows
    queue.heads[str(row.memory_id)] = row.model_copy(update={"sensitivity": "high"})
    queue.calls.clear()
    (served,) = (await _list(include_quotes=True)).rows
    assert plain.quote is not None and served.quote is not None
    kept = ("speaker", "turn_id", "said_at", "offset_text", "link", "link_kind")
    assert served.quote.model_dump(include=set(kept)) == plain.quote.model_dump(include=set(kept))
    assert served.quote.text == served.quote.turn_before == served.quote.turn_after == ""
    assert served.quote.check_spans == served.quote.low_confidence_spans == []
    assert served.check_flags == served.more_quotes == [] and served.more_quotes_count == 0
    served_json = served.model_dump_json()
    assert not [w for w in (ANA_LINE, BEN_LINE, "Point 1.", "Monday") if w in served_json]
    # Turns it would not serve are not read.
    assert not [c for c in queue.calls if c.startswith(("turn_maps", "turn_texts"))]


def _marked(queue: _Queue, n: int, *, sec: float = 1, **edge: object) -> tuple[str, str]:
    """A meeting decision marked wrong by Cy `sec` seconds into the hour: its id and the
    reject's review id."""
    row = queue.add(n, **edge)
    queue.keys.pop()
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(update={"status": "rejected"})
    sha = served_content_sha256(row.value)
    rec = _record(mid, "reject", f"human:{CY}", sec, sha, reason="never decided")
    queue.records.append(rec)
    queue.marks.append(store.MarkedKey(mid, rec.at))
    return mid, rec.review_id


async def test_a_standing_mark_lists_with_its_marker(queue: _Queue) -> None:
    first, _ = _marked(queue, 1, sec=1)
    second, _ = _marked(queue, 2, sec=2)
    out = await _list(marked_wrong=True)
    assert [r.memory_id for r in out.rows] == [second, first]
    mark = out.rows[0].confirmation.marked_wrong
    assert mark is not None and mark.actor == f"human:{CY}"
    assert out.rows[0].outcome == "Decided Ship item 2 on Friday."  # the head's statement
    assert "withdraw" not in out.rows[0].review_actions  # Cy's mark, and Ana administers nothing


async def test_the_marker_and_a_namespace_admin_may_reopen_a_marked_decision(
    queue: _Queue,
) -> None:
    _marked(queue, 1)
    queue.records[-1] = replace(queue.records[-1], actor=f"human:{ANA}")
    (mine,) = (await _list(marked_wrong=True)).rows
    assert "withdraw" in mine.review_actions and mine.caller_review == "reject"
    queue.records[-1] = replace(queue.records[-1], actor=f"human:{CY}")
    queue.admin = True
    (admins,) = (await _list(marked_wrong=True)).rows
    assert "withdraw" in admins.review_actions and admins.caller_review == ""


async def test_a_withdrawn_mark_or_a_reopened_head_is_dropped(queue: _Queue) -> None:
    withdrawn, review_id = _marked(queue, 1, sec=1)
    reopened, _ = _marked(queue, 2, sec=2)
    kept, _ = _marked(queue, 3, sec=3)
    queue.records.append(_record(withdrawn, "withdraw", f"human:{CY}", 9, "", withdraws=review_id))
    queue.heads[reopened] = queue.heads[reopened].model_copy(update={"status": "active"})
    out = await _list(marked_wrong=True)
    assert [r.memory_id for r in out.rows] == [kept]


async def test_a_recorded_decision_marked_wrong_has_no_item(queue: _Queue) -> None:
    row = _row(5, agent="planner", source_resource_id="", actor=f"human:{ANA}")
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(update={"status": "rejected"})
    rec = _record(mid, "reject", f"human:{CY}", 1, served_content_sha256(row.value))
    queue.records.append(rec)
    queue.marks.append(store.MarkedKey(mid, rec.at))
    (served,) = (await _list(marked_wrong=True)).rows
    assert (served.origin, served.item.title, served.item.source_uri) == ("recorded", "", "")
    assert served.quote is None and served.item.item_time is None


async def test_the_origin_filter_applies_to_the_marked_rows(queue: _Queue) -> None:
    _marked(queue, 1)
    assert (await _list(marked_wrong=True, origin="chat")).rows == []
    assert len((await _list(marked_wrong=True, origin="meeting")).rows) == 1


async def test_another_namespaces_meeting_serves_its_facts_only_to_its_readers(
    queue: _Queue,
) -> None:
    queue.add(1, caller_item=True, doc_namespace="x")
    queue.maps[("x", "zoom://m1", 2)] = _map()
    queue.texts[("x", "zoom://m1", 2)] = TEXT
    (row,) = (await _list()).rows
    assert (row.item.title, row.item.topic, row.item.link) == ("", "", "")
    assert row.quote is not None and row.quote.link == "" and row.quote.turn_after == ""
    assert row.quote.text == BEN_LINE and row.quote.speaker == "Ben"
    assert "facts x" in queue.calls  # the emails decide the participant, never served
    assert row.caller_participant is True and row.review_actions == ["confirm"]
    assert not [c for c in queue.calls if c.startswith(("turn_maps x", "turn_texts x"))]

    queue.readable.add("x")
    queue.calls.clear()
    (row,) = (await _list()).rows
    assert (row.item.title, row.item.link) == ("Weekly planning", "https://zoom.us/rec/share/x")
    assert row.quote is not None and row.quote.turn_after == ANA_LINE
    assert "turn_maps x" in queue.calls and "turn_texts x" in queue.calls


async def test_a_decision_past_the_record_limit_is_dropped_alone(queue: _Queue) -> None:
    over, kept = queue.add(1), queue.add(2)
    queue.over_cap.add(str(over.memory_id))
    out = await _list()
    assert [r.memory_id for r in out.rows] == [str(kept.memory_id)]
    assert "decision_trust: review_records_over_cap" in out.degraded


def test_the_handler_reads_no_store_of_another_plane() -> None:
    source = (REPO_ROOT / "server/memory/app/review_queue.py").read_text()
    assert "server.knowledge.store" not in source
