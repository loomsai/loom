"""The Python SDK's search hit carries a decision's origin, confirmation and check flags
as the server serves them, and leaves them None on a row that is no decision."""

from loom.memory import _parse_search_hit

from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.memory.domain.review_state import Confirmation


def _wire(**trust: object) -> dict:
    hit = _MemorySearchHit(
        memory_key="ship_day",
        memory_type="decision" if trust else "semantic",
        content_excerpt="Ship on Tuesday.",
        distance=0.2,
        similarity=0.8,
        **trust,
    )
    return MemorySearchOutput(results=[hit], embedding_model="test").model_dump(mode="json")[
        "results"
    ][0]


def test_an_unconfirmed_meeting_hit_reads_as_one() -> None:
    hit = _parse_search_hit(
        _wire(origin="meeting", confirmation=Confirmation(state="unconfirmed"), check_flags=[])
    )
    assert hit.origin == "meeting"
    assert hit.confirmation is not None and hit.confirmation["state"] == "unconfirmed"
    assert hit.check_flags == []


def test_a_row_that_is_no_decision_carries_no_trust_fields() -> None:
    hit = _parse_search_hit(_wire())
    assert (hit.origin, hit.confirmation, hit.check_flags) == (None, None, None)
