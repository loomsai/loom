"""The decision records a redaction deletes with the versions it scrubs.

`decision.record` writes a version's row and a typed record from one payload, and a
record carries no memory version. `records_of_versions` names the records of the
redacted versions by the stamp they were first written at and by the text they state,
and never the live head's record.
"""

from __future__ import annotations

import json

from server.core.hashing import sha256_value
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.redaction_lineage import RecordStamp, Version, records_of_versions


def _fields(outcome: str) -> dict[str, str]:
    return {
        "category": "storage",
        "scenario": "which store holds the sessions",
        "reasoning": "it fits the write rate",
        "outcome": outcome,
        "alternatives": "one file per session\na key-value store",
    }


def _sha(outcome: str, *, proposed: bool = False) -> str:
    """The content hash of the row `decision.record` writes for these fields."""
    return sha256_value(memory_value(_fields(outcome), proposed=proposed))


def _record(record_id: str, first_version: int, outcome: str) -> RecordStamp:
    fields = json.dumps(_fields(outcome), sort_keys=True)
    return RecordStamp(record_id, first_version, fields, "decision")


def test_serial_writes_map_one_record_to_each_version() -> None:
    """Three decisions under one key: each version's record is the one stamped between
    its row and the next write. A rule that took every older record of the key would
    return two for the middle version."""
    history = [Version(10, _sha("a")), Version(20, _sha("b")), Version(30, _sha("c"))]
    records = [_record("r1", 11, "a"), _record("r2", 21, "b"), _record("r3", 31, "c")]
    assert records_of_versions(history, [10], records, live=30) == ["r1"]
    assert records_of_versions(history, [20], records, live=30) == ["r2"]


def test_a_version_written_by_an_update_maps_no_record() -> None:
    """A version `memory.update_by_id` wrote has no record of its own, and no record
    states its text."""
    history = [Version(10, _sha("a")), Version(20, "e" * 64), Version(30, _sha("c"))]
    records = [_record("r1", 11, "a"), _record("r3", 31, "c")]
    assert records_of_versions(history, [20], records, live=30) == []


def test_the_record_written_before_an_update_goes_with_its_version() -> None:
    """The row was revised without a new record: the key's active record was written
    with the older version and is deleted with it."""
    history = [Version(10, _sha("a")), Version(20, "e" * 64)]
    assert records_of_versions(history, [10], [_record("r1", 11, "a")], live=20) == ["r1"]


def test_two_overlapping_writes_map_by_text() -> None:
    """Two calls wrote the key at once: the first call's record landed after the second
    call's row, outside its own version's span. Its statement still has its version's
    hash, whether a later write or the second call's row is the live head."""
    overlapping = [Version(10, _sha("a")), Version(12, _sha("b"))]
    records = [_record("rb", 13, "b"), _record("ra", 14, "a")]
    later = [*overlapping, Version(30, _sha("c"))]
    assert records_of_versions(later, [10], [*records, _record("r3", 31, "c")], live=30) == ["ra"]
    assert records_of_versions(overlapping, [10], records, live=12) == ["ra"]


def test_a_record_in_the_span_that_states_another_version_stays() -> None:
    """The other call's record of two overlapping writes sits in the redacted version's
    span and states a version nobody redacted: its stamp does not make it the redacted
    version's record."""
    history = [Version(10, _sha("a")), Version(12, _sha("b")), Version(30, _sha("c"))]
    records = [_record("rb", 13, "b"), _record("ra", 14, "a"), _record("r3", 31, "c")]
    assert records_of_versions(history, [12], records, live=30) == ["rb"]


def test_a_head_record_stamped_below_its_row_stays() -> None:
    """A row is stamped above the head it replaces, the record on the writer's own
    clock: after a head from a faster clock, the new head's record is stamped below its
    row and inside an older version's span. It states the head's text and stays."""
    history = [Version(100, _sha("a")), Version(1000, _sha("b")), Version(1002, _sha("c"))]
    records = [_record("r0", 101, "a"), _record("r1", 1001, "b"), _record("r2", 961, "c")]
    assert records_of_versions(history, [100], records, live=1002) == ["r0"]


def test_a_later_copys_record_goes_with_the_named_version() -> None:
    """A delete copies the text into a tombstone version, and a restatement of the same
    decision writes a copy with a record of its own: the copies are redacted with the
    named version, and so are their records."""
    deleted = [Version(10, _sha("a")), Version(20, _sha("a"))]
    assert records_of_versions(deleted, [10, 20], [_record("r1", 11, "a")], live=None) == ["r1"]
    restated = [*deleted, Version(30, _sha("c"))]
    records = [_record("r1", 11, "a"), _record("r2", 21, "a"), _record("r3", 31, "c")]
    assert records_of_versions(restated, [10, 20], records, live=30) == ["r1", "r2"]


def test_the_live_heads_record_is_never_returned() -> None:
    """The head is not redacted, whatever its record states: a head that states the
    redacted text again keeps its record, and so does a head that only differs from the
    redacted version by its stage (a record does not hold the stage)."""
    again = [Version(10, _sha("a")), Version(20, _sha("b")), Version(30, _sha("a"))]
    records = [_record("r1", 11, "a"), _record("r2", 21, "b"), _record("r3", 31, "a")]
    assert records_of_versions(again, [10], records, live=30) == ["r1"]
    staged = [Version(10, _sha("a", proposed=True)), Version(20, _sha("a"))]
    records = [_record("r1", 11, "a"), _record("r2", 21, "a")]
    assert records_of_versions(staged, [10], records, live=20) == ["r1"]


def test_a_head_that_copies_the_named_version_keeps_the_record() -> None:
    """A pin, a touch or an entity pass copies the head without a new record: the record
    written with the first version of that run is the live head's, so redacting a
    version of the run deletes none."""
    history = [Version(10, _sha("a")), Version(20, _sha("a")), Version(30, _sha("a"))]
    records = [_record("r1", 11, "a")]
    assert records_of_versions(history, [10], records, live=30) == []
    assert records_of_versions(history, [20], records, live=30) == []
    # Once the key is deleted there is no head, and the record goes with its version.
    assert records_of_versions(history, [10, 20, 30], records, live=None) == ["r1"]


def test_a_copy_a_racing_write_left_is_found_by_its_text() -> None:
    """A re-decision that copied the redacted record while it was purged leaves a row
    stamped after the new head's. It states the redacted text and not the head's, so a
    repeat of the redaction returns it."""
    history = [Version(10, _sha("a")), Version(20, "e" * 64), Version(30, _sha("c"))]
    records = [_record("r3", 31, "c"), _record("r1", 32, "a")]
    assert records_of_versions(history, [10], records, live=30) == ["r1"]


def test_a_head_without_a_hash_keeps_every_record_from_its_stamp_on() -> None:
    """A head row written before content hashes names no text to compare: a record
    first written at or after its stamp stays."""
    history = [Version(10, _sha("a")), Version(20, "0")]
    records = [_record("r1", 11, "a"), _record("late", 21, "a")]
    assert records_of_versions(history, [10], records, live=20) == ["r1"]


def test_a_record_that_is_not_an_object_is_matched_by_its_stamp_alone() -> None:
    history = [Version(10, _sha("a")), Version(20, _sha("b"))]
    records = [
        RecordStamp("r1", 11, "not json", "decision"),
        RecordStamp("r2", 21, "[]", "hypothesis"),
    ]
    assert records_of_versions(history, [10], records, live=20) == ["r1"]


def test_a_version_or_a_record_read_twice_counts_once() -> None:
    history = [Version(10, _sha("a")), Version(10, _sha("a")), Version(20, _sha("b"))]
    records = [_record("r1", 11, "a"), _record("r1", 11, "a")]
    assert records_of_versions(history, [10], records, live=20) == ["r1"]


def test_the_statement_of_a_record_is_the_rows_text() -> None:
    """The record stores its alternatives as lines and the payload as a list: both read
    as one statement, so a stored record hashes to the row written from its payload."""
    payload = {**_fields("a"), "alternatives": ["one file per session", "a key-value store"]}
    assert sha256_value(memory_value(payload)) == _sha("a")
