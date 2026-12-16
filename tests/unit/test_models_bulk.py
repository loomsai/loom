"""The capture review fields of memory.set_from_messages: `proposed` holds one session's
facts for their writer's review, and `expire_offered_before` expires the writer's waiting
ones that were offered."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_bulk import (
    REFUSED,
    REJECTED_BEFORE,
    MemorySetFromMessagesInput,
    _BulkSetResult,
    refused_facts,
)


def _capture(**fields: Any) -> MemorySetFromMessagesInput:
    body: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "messages": [{"role": "user", "content": "Deploys run on Tuesdays."}],
    }
    return MemorySetFromMessagesInput(**body, **fields)


def test_proposed_needs_session() -> None:
    """Fails when a capture with no session can be held: rule (c) and the `mine` listing
    reach a session memory only, so such a row would wait with no one to decide it."""
    with pytest.raises(ValidationError, match="send session_id"):
        _capture(proposed=True)
    assert _capture(proposed=True, session_id="s1").proposed


@pytest.mark.parametrize(
    "review",
    [{"proposed": True}, {"expire_offered_before": "2026-01-02T03:04:05Z"}],
    ids=["proposed", "expire_offered_before"],
)
def test_capture_review_not_with_a_typed_record(review: dict[str, Any]) -> None:
    """Fails when a typed record, which writes one row outside the extraction pipeline,
    takes a field it would silently ignore."""
    with pytest.raises(ValidationError, match="do not apply to record_schema"):
        _capture(record_schema={"city": "string"}, memory_key="home", session_id="s1", **review)


def test_expire_alone_accepted() -> None:
    """Fails when a capture sent with an offer time and no `proposed` is refused: after
    review is turned off, the memories still waiting expire from served batches."""
    capture = _capture(expire_offered_before="2026-01-02T03:04:05Z")
    assert capture.expire_offered_before is not None and not capture.proposed


def test_a_text_dropped_before_is_a_refusal() -> None:
    """Fails when an entry refused as `rejected_before` is reported as written, so its
    evidence and chunks would attach to a row that does not exist."""
    assert REJECTED_BEFORE in REFUSED
    result = _BulkSetResult(memory_key="k", version=0, conflict_verdict=REJECTED_BEFORE)
    assert [f.verdict for f in refused_facts([result])] == [REJECTED_BEFORE]
