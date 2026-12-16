"""knowledge.restore answers `purged`, with its cause and time, for a document a privacy
removal deleted for good, and restores as before what a hold deferred or a later write
replaced."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.removals import NIL_DOC_ID, Removal
from tests.unit.test_knowledge_restore import _doc, _restore, _World

_REMOVED_AT = datetime(2030, 5, 31, 13, 0, tzinfo=UTC)


def _record(doc_id: str = "d1", *, state: str = "removed", **over: Any) -> Removal:
    fields: dict[str, Any] = {
        "removal_id": "r1",
        "kind": "privacy",
        "cause": "retention",
        "state": state,
        "source_name": "tracker",
        "item_type": "other_document",
        "item_time": None,
        "hold_ids": (),
        "pass_id": "p1",
        "source_uri": "doc://a",
        "doc_id": doc_id,
        "changed_at": _REMOVED_AT,
    }
    return Removal(**{**fields, **over})


def test_a_tombstone_a_privacy_removal_left_answers_purged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _World(monkeypatch, _doc())
    w.removal_reads = [[_record(cause="optout")]]
    out = _restore()
    assert (out.restored, out.reason, out.purge_cause) == (False, "purged", "optout")
    assert (out.purged_at, out.doc_id) == (_REMOVED_AT, "d1")
    assert (w.unretired, w.inserted, w.records) == ([], [], [])
    assert w.notes[0]["reason"] == "purged"


def test_a_purged_address_with_no_row_answers_purged(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _World(monkeypatch, None)
    w.removal_reads = [[_record(state="purged", cause="erasure")]]
    out = _restore()
    assert (out.reason, out.purge_cause) == ("purged", "erasure")


def test_an_address_never_removed_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _World(monkeypatch, None)
    assert _restore().reason == "not_found"


def test_a_document_written_again_is_live_without_a_read_of_the_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _World(monkeypatch, _doc(doc_id="d2", superseded_at=None))
    w.removal_reads = [[_record("d1")]]
    assert _restore().reason == "live"
    assert w.removal_calls == 0


def test_a_later_document_deleted_again_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _World(monkeypatch, _doc(doc_id="d2"))
    w.removal_reads = [[_record("d1", state="purged")]]
    out = _restore()
    assert (out.restored, out.doc_id) == (True, "d2")


@pytest.mark.parametrize(
    "record",
    [
        _record(state="deferred", hold_ids=(3,)),
        _record(state="candidate"),
        _record(kind="restorable", cause="source_retired"),
    ],
)
def test_a_record_that_is_no_privacy_removal_restores(
    monkeypatch: pytest.MonkeyPatch, record: Removal
) -> None:
    w = _World(monkeypatch, _doc())
    w.removal_reads = [[record]]
    assert _restore().restored is True


def test_a_document_without_an_id_matches_its_record(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _World(monkeypatch, _doc(doc_id=NIL_DOC_ID))
    w.removal_reads = [[_record("")]]
    out = _restore()
    assert (out.reason, out.doc_id) == ("purged", "")


def test_a_removal_recorded_under_the_claim_answers_purged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the re-read under the claim checks the version first: the removal's
    tombstone changed it, and the restore would answer a retry instead of `purged`."""
    w = _World(monkeypatch, _doc())
    w.reads = [_doc(), _doc(version=8)]
    w.removal_reads = [[], [_record()]]
    out = _restore()
    assert (out.restored, out.reason) == (False, "purged")
    assert (w.unretired, w.inserted, w.records) == ([], [], [])
    assert w.removal_calls == 2
