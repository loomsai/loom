"""A tracker item's edges are read under every id an edge row may name it by, on a live
tracker database: a moved item's under its earlier ids, an item made public under its
private and public ids, and never under an earlier ref another row holds now or another
item moved from later. The source check counts the edges of a sample with an end that
matches no item row."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._tracker_contract_db import (
    MOVED,
    REUSED,
    SHARED_FROM,
    VISIBLE,
    TrackerContractDb,
    doc_id,
)

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]


async def _edges(db: TrackerContractDb, ref: str) -> list[tuple[str, str, str]]:
    from server.tracker.store.source import TrackerSource

    rows = await TrackerSource(db.org, db.public).edges_from(db.org, db.public, [ref])
    return [(e["rel_type"], e["direction"], e["dst_ref"]) for e in rows]


async def _tracker_record(db: TrackerContractDb, number: int) -> dict[str, Any]:
    """What `tracker.item` says of a public widgets issue."""
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers

    out = await handlers.handle_tracker_item(
        TrackerItemInput(org=db.org, namespace=db.public, numbers=[number])
    )
    (item,) = out.model_dump(mode="json")["items"]
    return item["tracker"]


async def test_a_moved_item_keeps_the_edges_written_under_its_earlier_id(
    tracker_contract_db,
) -> None:
    db = tracker_contract_db
    # its eight newest earlier refs are read, the last and the eighth among them
    assert await _edges(db, MOVED) == [
        ("caused_by", "in", "acme/widgets#1"),
        ("duplicate_of", "in", VISIBLE),
        ("references", "in", "acme/widgets#1"),
        ("references", "in", VISIBLE),
    ]
    # from the other end, each earlier id resolves to the item's current ref; the edges to
    # the private id of issue 12 and to the PR the source does not hold are dropped
    assert await _edges(db, "acme/widgets#1") == [
        ("caused_by", "out", MOVED),
        ("references", "out", MOVED),
    ]
    assert (await _tracker_record(db, 11))["caused"] == [1]


async def test_an_earlier_ref_a_row_holds_now_stays_that_rows(tracker_contract_db) -> None:
    """Widgets issue 1 moved from a ref that billing issue 21, outside the namespace, holds
    now: billing issue 21's edge to issue 11 is not issue 1's, and from issue 11's side its
    far end does not resolve to issue 1."""
    db = tracker_contract_db
    assert REUSED.split("#")[0] not in db.namespaces()[db.public]["repos"]
    assert ("duplicate_of", "out", MOVED) not in await _edges(db, "acme/widgets#1")
    assert ("duplicate_of", "in", "acme/widgets#1") not in await _edges(db, MOVED)


async def test_a_ref_two_items_moved_from_is_the_later_movers(
    tracker_contract_db, ch_client
) -> None:
    """Widgets issue 1 and then billing issue 8, outside the namespace, moved from a ref no
    row holds: billing issue 8's edge under that ref to issue 12 is not issue 1's, and from
    issue 12's side its far end does not resolve to issue 1. Both answers equal those
    without the edge."""
    from server.tracker.store.source import reset_cache_for_tests

    db = tracker_contract_db
    refs = ("acme/widgets#1", VISIBLE)
    with_edge = [await _edges(db, ref) for ref in refs]
    ch_client.command(
        f"ALTER TABLE {db.database}.edges DELETE WHERE from_id = {{id:UUID}}"
        " SETTINGS mutations_sync = 2",
        parameters={"id": str(doc_id("github_issue_private", SHARED_FROM))},
    )
    reset_cache_for_tests()
    assert with_edge == [await _edges(db, ref) for ref in refs]


async def test_an_item_made_public_keeps_the_edges_of_both_ids(tracker_contract_db) -> None:
    db = tracker_contract_db
    # `caused_by` was written under the private id, `duplicate_of` under the public one,
    # and `related_to` (a `references` spelling) under both is one link
    assert await _edges(db, VISIBLE) == [
        ("caused_by", "out", "acme/widgets#1"),
        ("duplicate_of", "out", MOVED),
        ("references", "out", MOVED),
    ]
    assert (await _tracker_record(db, 12))["caused_by"] == [1]


async def test_duplicates_answer_an_issue_linked_under_both_ids_once(tracker_contract_db) -> None:
    from server.tracker.store.source import TrackerSource

    db = tracker_contract_db
    rows = await TrackerSource(db.org, db.public).duplicates_of(db.org, db.public, number=12)
    assert [(r["rel_type"], r["direction"], r["source_id"]) for r in rows] == [
        ("duplicate_of", "out", MOVED),
        ("references", "out", MOVED),
    ]


async def test_the_source_check_counts_the_dangling_edges(tracker_contract_db) -> None:
    from server.auth.context import set_current_auth
    from server.tracker.api.models import TrackerSourceCheckInput
    from server.tracker.app.sources import handle_tracker_source_check

    db = tracker_contract_db
    set_current_auth(None)  # auth off: the caller administers every namespace
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=db.org, name=db.source))
    # no row holds an `upstream_id`, so the sample leaves `stable_ids` off
    assert out.reachable and out.id_basis == "source_id"
    dangling: Any = out.dangling_edges
    # the PR issue 1 names, and the two edges under issue 12's private id: an end stored
    # under the other visibility form of a current row matches no row
    assert (dangling.sampled, dangling.dangling) == (14, 3)
    assert dangling.by_reason == {"change": 1, "issue": 2} and dangling.note == ""
