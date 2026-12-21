"""Why a deleted document was deleted (`server.knowledge.domain.deleted_reasons`): the
precedence of the facts a page of `knowledge.list deleted_only` reads, and the retirement
row a deletion matches by its source and time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain.deleted_reasons import (
    DELETED_REASONS,
    RETIREMENT_MATCH,
    Retirement,
    deleted_reason,
    matched_retirement,
)
from server.knowledge.domain.removals import Removal

SYNC = "worker:knowledge-source-sync"
AT = datetime(2026, 12, 3, 14, 12, tzinfo=UTC)


def record(cause: str, source: str = "board-calls") -> Removal:
    return Removal(
        removal_id="r1",
        kind="restorable",
        cause=cause,
        state="removed",
        source_name=source,
        item_type="",
        item_time=None,
        hold_ids=(),
        pass_id="",
        doc_id="d1",
    )


def reason(**over: Any) -> tuple[str, str]:
    base: dict[str, Any] = dict(
        sources=["board-calls"],
        active=["board-calls"],
        listed_by="",
        event_type="",
        event_actor="",
        sync_actor=SYNC,
        record=None,
        retirement=None,
    )
    base.update(over)
    return deleted_reason(**base)


def test_the_reasons_are_the_wire_literal() -> None:
    assert DELETED_REASONS == (
        "",
        "person",
        "moved",
        "excluded",
        "source_retired",
        "store_retired",
        "copy_expired",
    )


@pytest.mark.parametrize(
    ("over", "want"),
    [
        # 1. an active source's exclusion list wins over everything
        (
            {"listed_by": "board-calls", "event_type": "knowledge.delete", "event_actor": "ana"},
            ("excluded", "board-calls"),
        ),
        # 2. a move
        ({"event_type": "knowledge.move", "event_actor": "ana"}, ("moved", "")),
        # 3. a person's delete or bulk delete
        ({"event_type": "knowledge.delete", "event_actor": "human:ana"}, ("person", "")),
        ({"event_type": "knowledge.bulk_delete", "event_actor": "human:ana"}, ("person", "")),
        # 4. none of its sources is active any more
        ({"active": []}, ("source_retired", "board-calls")),
        # 5. a restorable record of its id
        ({"record": record("copy_expired")}, ("copy_expired", "board-calls")),
        ({"record": record("store_retired", source="")}, ("store_retired", "board-calls")),
        # a sync retirement's own record names its cause over the sync's delete row
        (
            {
                "record": record("copy_expired"),
                "event_type": "knowledge.delete",
                "event_actor": SYNC,
            },
            ("copy_expired", "board-calls"),
        ),
        # 6. a retirement row of its source, matched by time
        (
            {"retirement": Retirement("board-calls", "reported", SYNC, AT)},
            ("store_retired", "board-calls"),
        ),
        (
            {"retirement": Retirement("board-calls", "expired", SYNC, AT)},
            ("copy_expired", "board-calls"),
        ),
        # 7. the sync's own delete
        ({"event_type": "knowledge.delete", "event_actor": SYNC}, ("store_retired", "board-calls")),
        # 8. nothing says
        ({}, ("", "")),
        ({"sources": [], "active": []}, ("", "")),
    ],
)
def test_the_first_fact_that_says_names_the_reason(
    over: dict[str, Any], want: tuple[str, str]
) -> None:
    assert reason(**over) == want


def test_a_privacy_record_names_no_reason() -> None:
    # A privacy-removed document is never listed; its record is no restorable cause.
    assert reason(record=record("retention")) == ("", "")


def test_a_retirement_matches_one_of_its_sources_within_the_bound() -> None:
    rows = [
        Retirement("other", "removed", SYNC, AT + timedelta(seconds=5)),
        Retirement("board-calls", "removed", SYNC, AT + timedelta(seconds=30)),
        Retirement("board-calls", "expired", SYNC, AT + timedelta(seconds=10)),
        Retirement("board-calls", "reported", SYNC, AT - timedelta(seconds=1)),
    ]
    got = matched_retirement(rows, ["board-calls"], AT)
    assert got is not None and got.reason == "expired"
    late = [
        Retirement("board-calls", "removed", SYNC, AT + RETIREMENT_MATCH + timedelta(seconds=1))
    ]
    assert matched_retirement(late, ["board-calls"], AT) is None
