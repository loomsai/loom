"""A source's retirement records each page it retires: restorable `candidate` records
naming how the retirement was decided, in one insert before the deletes, then one insert
that settles them `removed` or `cancelled`. A crash between the two leaves candidates,
which no reader takes for a removal."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import pytest

from server.code.app.index.pass_budget import PassBudget
from server.core.errors import LegalHoldError
from server.knowledge.app import (
    document_removals,
    legal_holds,
    source_retirements,
    source_sync,
    speaker_documents,
)
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.removals import (
    Decided,
    listing_digest,
    restorable_removal,
    retirement_id,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import document_removals as store
from server.knowledge.store import source_retirements as queue
from server.workers import pass_context
from tests.unit.hold_deferral_fakes import Deletes, Records, retirement, run
from tests.unit.hold_deferral_fakes import records as records  # the fixture
from tests.unit.hold_deferral_fakes import sync as sync  # the fixture
from tests.unit.test_worker_source_copies import _DIGEST as WORKER_DIGEST
from tests.unit.test_worker_source_copies import _source as worker_source

pytestmark = pytest.mark.retirement_records

ORG, NS = "acme", "eng"
PROFILE = "ab" * 32
LISTING = Decided("listing", 2, listing_digest(["file-1", "file-2"]), PROFILE)


def _source() -> KnowledgeSource:
    return KnowledgeSource(org=ORG, namespace=NS, name="drive", kind="gdrive", source_id="id-d")


@pytest.fixture
def inserts(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    """Each insert into the removal records, in order, its rows as written."""
    written: list[list[dict[str, Any]]] = []

    async def head_facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        return {}

    async def insert(rows: Sequence[Mapping[str, Any]], **_: Any) -> None:
        written.append([dict(r) for r in rows])

    monkeypatch.setattr(document_removals.document_state, "head_facts", head_facts)
    monkeypatch.setattr(store, "insert", insert)
    return written


def _states(rows: list[dict[str, Any]]) -> dict[str, str]:
    return {r["source_uri"]: r["state"] for r in rows}


def test_a_page_is_recorded_before_its_deletes_and_settled_after(
    inserts: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def retire(src: KnowledgeSource, uri: str, *, decided: Decided) -> bool:
        assert decided == LISTING
        order.append(f"retire {uri} after {len(inserts)} insert")
        return uri != "doc://b"  # b is no longer the source's

    monkeypatch.setattr(source_sync, "retire", retire)
    done = asyncio.run(
        source_sync.retire_page(
            _source(),
            ["doc://a", "doc://b", "doc://a"],
            cause="store_retired",
            decided=LISTING,
            pass_id="p1",
        )
    )
    assert done == {"doc://a"}
    assert order == ["retire doc://a after 1 insert", "retire doc://b after 1 insert"]
    recorded, settled = inserts
    assert _states(recorded) == {"doc://a": "candidate", "doc://b": "candidate"}
    assert _states(settled) == {"doc://a": "removed", "doc://b": "cancelled"}
    for row in recorded:
        assert (row["kind"], row["cause"], row["actor"], row["pass_id"]) == (
            "restorable",
            "store_retired",
            SYNC_WORKER_ACTOR,
            "p1",
        )
        assert row["removal_id"] == retirement_id("p1", row["source_uri"])
        assert {k: row[k] for k in LISTING.columns()} == LISTING.columns()
    # The settling rows are new versions of the same records, the decision carried.
    assert [r["removal_id"] for r in settled] == [r["removal_id"] for r in recorded]
    assert all(r["listing_digest"] == LISTING.listing_digest for r in settled)


def test_a_page_s_guard_wraps_each_document_and_no_record_insert(
    inserts: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the guard, which can hold the namespace's sources lease, is held around
    the page's record inserts or around more than one document's retirement."""
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        events.append(f"enter after {len(inserts)} insert")
        yield
        events.append(f"exit after {len(inserts)} insert")

    async def retire(src: KnowledgeSource, uri: str, *, decided: Decided) -> bool:
        events.append(f"retire {uri}")
        return True

    monkeypatch.setattr(source_sync, "retire", retire)
    done = asyncio.run(
        source_sync.retire_page(
            _source(),
            ["doc://a", "doc://b"],
            cause="store_retired",
            decided=LISTING,
            pass_id="p1",
            guard=guard,
        )
    )
    assert done == {"doc://a", "doc://b"} and len(inserts) == 2
    assert events == [
        "enter after 1 insert",
        "retire doc://a",
        "exit after 1 insert",
        "enter after 1 insert",
        "retire doc://b",
        "exit after 1 insert",
    ]


def test_a_page_that_stops_part_way_settles_what_it_reached(
    inserts: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def retire(src: KnowledgeSource, uri: str, *, decided: Decided) -> bool:
        if uri == "doc://b":
            raise RuntimeError("stopped")
        return True

    monkeypatch.setattr(source_sync, "retire", retire)
    with pytest.raises(RuntimeError):
        asyncio.run(
            source_sync.retire_page(
                _source(),
                ["doc://a", "doc://b"],
                cause="store_retired",
                decided=LISTING,
                pass_id="p1",
            )
        )
    assert _states(inserts[-1]) == {"doc://a": "removed", "doc://b": "cancelled"}


def test_a_page_out_of_time_retires_nothing_more_and_cancels_the_rest(
    inserts: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `out_of_time` is not asked before each document, or when the documents
    it leaves keep a candidate record instead of a cancelled one."""
    retired: list[str] = []

    async def retire(src: KnowledgeSource, uri: str, *, decided: Decided) -> bool:
        retired.append(uri)
        return True

    monkeypatch.setattr(source_sync, "retire", retire)
    done = asyncio.run(
        source_sync.retire_page(
            _source(),
            ["doc://a", "doc://b", "doc://c"],
            cause="store_retired",
            decided=LISTING,
            pass_id="p1",
            out_of_time=lambda: len(retired) == 1,
        )
    )
    assert done == {"doc://a"} and retired == ["doc://a"]
    assert _states(inserts[-1]) == {
        "doc://a": "removed",
        "doc://b": "cancelled",
        "doc://c": "cancelled",
    }


def test_a_crash_between_the_inserts_leaves_no_removal(
    inserts: list[list[dict[str, Any]]],
) -> None:
    (row,) = asyncio.run(
        document_removals.record_retiring(
            ORG,
            NS,
            ["doc://a"],
            cause="store_retired",
            source_name="drive",
            pass_id="p1",
            actor=SYNC_WORKER_ACTOR,
            decided=LISTING,
        )
    )
    candidate = store.removal({**row, "address_sha256": str(row["address_sha256"])})
    assert candidate.state == "candidate"
    assert restorable_removal([candidate], candidate.doc_id or None) is None


def test_a_privacy_cause_and_an_empty_page_record_nothing(
    inserts: list[list[dict[str, Any]]],
) -> None:
    kw: dict[str, Any] = {
        "source_name": "drive",
        "pass_id": "p1",
        "actor": SYNC_WORKER_ACTOR,
        "decided": LISTING,
    }
    with pytest.raises(ValueError):
        asyncio.run(document_removals.record_retiring(ORG, NS, ["doc://a"], cause="erasure", **kw))
    rows = asyncio.run(document_removals.record_retiring(ORG, NS, [], cause="store_retired", **kw))
    assert rows == []
    asyncio.run(document_removals.settle_retiring(rows, ()))
    assert inserts == []


def test_retire_within_spends_one_document_an_address_and_stops_at_the_bound(
    inserts: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def retire(src: KnowledgeSource, uri: str, *, decided: Decided) -> bool:
        return True

    monkeypatch.setattr(source_sync, "retire", retire)
    bounded = run(left=2)
    uris = ["doc://a", "doc://b", "doc://c"]
    decided = Decided("source_removed", profile_digest=PROFILE)
    retired, bound = asyncio.run(
        source_sync.retire_within(
            _source(), uris, cause="source_retired", decided=decided, run=bounded
        )
    )
    assert (retired, bound, bounded.left) == (2, source_sync.CUT_DOCUMENTS, 0)
    (recorded, settled) = inserts
    assert [r["source_uri"] for r in recorded] == ["doc://a", "doc://b"]
    assert {r["mechanism"] for r in recorded} == {"source_removed"}


@pytest.fixture
def bulk(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The bulk delete and the audit row of a retirement of listed copies, in order."""
    state: dict[str, Any] = {"order": [], "refuse": False, "audits": []}

    async def held_documents(org: str, ns: str, uris: list[str]) -> dict[str, tuple[int, ...]]:
        return {}

    async def bulk_delete(input: Any, *, review_route: str = "") -> None:
        if state["refuse"]:
            raise LegalHoldError("held", held=list(input.source_uris)[:1], held_count=1)
        state["order"].append("delete")

    async def emit(event: str, **fields: Any) -> None:
        state["order"].append("audit")
        state["audits"].append(fields["subject"])

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(source_retirements.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(source_retirements.audit, "emit", emit)
    return state


@pytest.mark.parametrize(
    ("reason", "cause", "mechanism"),
    [
        (queue.REMOVED, "source_retired", "source_removed"),
        (queue.EXPIRED, "copy_expired", "revocation"),
        (queue.REVOKED, "copy_expired", "revocation"),
        (queue.REPORTED, "store_retired", "feed"),
        (queue.EXCLUDED, "store_retired", "privacy_exclusion"),
    ],
)
def test_a_listed_page_records_its_reasons_cause_and_mechanism(
    inserts: list[list[dict[str, Any]]],
    bulk: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    cause: str,
    mechanism: str,
) -> None:
    async def insert(rows: Sequence[Mapping[str, Any]], **_: Any) -> None:
        bulk["order"].append("insert " + "/".join(sorted({str(r["state"]) for r in rows})))
        inserts.append([dict(r) for r in rows])

    monkeypatch.setattr(store, "insert", insert)
    item = retirement(reason)
    decided = source_retirements.decided_of(item, None)
    uris = ["kb://eng/a.md", "kb://eng/b.md"]
    asyncio.run(source_retirements.retire_listed(item, uris, decided=decided))
    assert bulk["order"] == ["insert candidate", "delete", "audit", "insert removed"]
    recorded, settled = inserts
    assert {(r["cause"], r["mechanism"]) for r in recorded} == {(cause, mechanism)}
    assert _states(settled) == dict.fromkeys(uris, "removed")
    # The audit row names the pass the records carry, and the mechanism.
    (subject,) = bulk["audits"]
    assert subject["pass_id"] == recorded[0]["pass_id"]
    assert subject["mechanism"] == mechanism


def test_a_listed_page_a_hold_refuses_is_cancelled(
    inserts: list[list[dict[str, Any]]], bulk: dict[str, Any]
) -> None:
    bulk["refuse"] = True
    item = retirement(queue.REMOVED)
    decided = source_retirements.decided_of(item, None)
    asyncio.run(source_retirements.retire_listed(item, ["kb://eng/a.md"], decided=decided))
    recorded, settled = inserts
    assert _states(recorded) == {"kb://eng/a.md": "candidate"}
    assert _states(settled) == {"kb://eng/a.md": "cancelled"}
    assert bulk["audits"] == []


@pytest.mark.parametrize(("failing", "state"), [("delete", "cancelled"), ("audit", "removed")])
def test_a_listed_page_that_fails_leaves_no_candidate_open(
    inserts: list[list[dict[str, Any]]],
    bulk: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    state: str,
) -> None:
    """Fails when a failure other than a hold's leaves the page's candidates open, which
    nothing finishes, or settles them apart from whether the delete committed."""

    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("store down")

    target = "handle_knowledge_bulk_delete" if failing == "delete" else "emit"
    owner = source_retirements.writes if failing == "delete" else source_retirements.audit
    monkeypatch.setattr(owner, target, down)
    item = retirement(queue.REMOVED)
    decided = source_retirements.decided_of(item, None)
    with pytest.raises(RuntimeError):
        asyncio.run(source_retirements.retire_listed(item, ["kb://eng/a.md"], decided=decided))
    recorded, settled = inserts
    assert _states(recorded) == {"kb://eng/a.md": "candidate"}
    assert _states(settled) == {"kb://eng/a.md": state}


# ---- how each retirement of a full listing's turn was decided ----

GONE, MOVED, KEPT = "kb://eng/gone.md", "kb://eng/moved.md", "kb://eng/kept.md"
LISTED = {"f-kept": KEPT, "f-moved": "kb://eng/renamed.md", "f-new": "kb://eng/new.md"}


def _absent(
    monkeypatch: pytest.MonkeyPatch, gone: Any, bounded: source_sync.Pass | None = None
) -> tuple[source_sync.TurnResult, Deletes]:
    """`retire_absent` over three copies against LISTED: one its listing lacks (`gone`
    answers for it), one listed at another address, one listed where it is."""
    deletes = Deletes(set())
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    files = ((GONE, "f-gone"), (MOVED, "f-moved"), (KEPT, "f-kept"))
    turn = source_sync.TurnResult(copies=[{"source_uri": u, "file_id": f} for u, f in files])
    asyncio.run(source_sync.retire_absent(_source(), LISTED, gone, bounded or run(), turn))
    return turn, deletes


def _decided(row: Mapping[str, Any]) -> Decided:
    return Decided(
        row["mechanism"], row["listing_count"], row["listing_digest"], row["profile_digest"]
    )


def test_a_full_listing_records_its_size_and_digest_and_a_moved_item_its_lookup(
    inserts: list[list[dict[str, Any]]],
    sync: dict[str, Any],
    records: Records,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an item a complete listing lacks is recorded without the listing's size
    and its digest over the listed item ids (never their addresses), or an item listed at
    another address as anything but its lookup."""

    async def gone(file_id: str) -> bool:
        return True

    turn, deletes = _absent(monkeypatch, gone)
    assert sorted(deletes.deleted) == [GONE, MOVED] and turn.removed == 2
    recorded = {r["source_uri"]: _decided(r) for rows in inserts for r in rows}
    listing = Decided("listing", 3, listing_digest(["f-kept", "f-moved", "f-new"]))
    assert recorded == {GONE: listing, MOVED: Decided("lookup")}
    assert [r["state"] for rows in inserts for r in rows] == [
        "candidate",
        "removed",
        "candidate",
        "removed",
    ]


def test_a_lookup_that_fails_retires_nothing_and_writes_no_record(
    inserts: list[list[dict[str, Any]]],
    sync: dict[str, Any],
    records: Records,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def gone(file_id: str) -> bool:
        return False  # the store could not say: not gone

    turn, deletes = _absent(monkeypatch, gone)
    assert deletes.deleted == [MOVED] and turn.removed == 1  # only the moved one's lookup
    assert {r["source_uri"] for rows in inserts for r in rows} == {MOVED}


def test_lookups_that_outlast_the_pass_still_retire_what_they_confirmed(
    inserts: list[list[dict[str, Any]]],
    sync: dict[str, Any],
    records: Records,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn whose lookups spent the pass's time drops what they confirmed:
    the next turn looks the same items up first and can run out again, so a source whose
    lookups start late in its pass would never retire them."""
    bounded = run()

    async def gone(file_id: str) -> bool:
        bounded.budget = PassBudget(started=0.0, stop_after=0.0)  # spent while it asked
        return True

    turn, deletes = _absent(monkeypatch, gone, bounded)
    # The item asked about is retired; the one after it waits for a later turn.
    assert deletes.deleted == [GONE] and turn.removed == 1
    assert [_states(rows) for rows in inserts] == [{GONE: "candidate"}, {GONE: "removed"}]
    assert turn.pass_bound == source_sync.CUT_TIME and not turn.complete


def test_a_stop_asked_for_after_the_lookups_retires_nothing(
    inserts: list[list[dict[str, Any]]],
    sync: dict[str, Any],
    records: Records,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def gone(file_id: str) -> bool:
        monkeypatch.setattr(pass_context, "stop_requested", lambda: True)
        return True

    with pytest.raises(pass_context.PassStopped):
        _absent(monkeypatch, gone)
    assert inserts == []


def test_a_turn_that_must_stop_still_retires_what_was_decided_before(
    inserts: list[list[dict[str, Any]]],
    sync: dict[str, Any],
    records: Records,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the lookup that ends the turn (a rate limit, a refused credential) drops
    the retirement decided before it, or retires the item it asked about."""
    asked: list[str] = []

    async def gone(file_id: str) -> bool | None:
        asked.append(file_id)
        return None  # the turn's: it records why and must stop

    turn, deletes = _absent(monkeypatch, gone)
    # The moved item, ahead of the absent one, was decided by its own lookup.
    assert asked == ["f-gone"] and deletes.deleted == [] and inserts == []
    files = ((MOVED, "f-moved"), (GONE, "f-gone"))
    turn = source_sync.TurnResult(copies=[{"source_uri": u, "file_id": f} for u, f in files])
    asyncio.run(source_sync.retire_absent(_source(), LISTED, gone, run(), turn))
    assert deletes.deleted == [MOVED] and turn.removed == 1


def test_an_address_an_item_moved_away_from_is_recorded_by_its_lookup(
    inserts: list[list[dict[str, Any]]],
    sync: dict[str, Any],
    records: Records,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deletes = Deletes(set())
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    turn = source_sync.TurnResult()
    asyncio.run(source_sync._retire_moved(_source(), MOVED, run(), turn))
    assert deletes.deleted == [MOVED] and turn.removed == 1
    recorded, settled = inserts
    assert [(r["cause"], _decided(r)) for r in recorded] == [("store_retired", Decided("lookup"))]
    assert _states(settled) == {MOVED: "removed"}


def test_a_removed_or_paused_worker_source_still_names_its_profile() -> None:
    """Fails when the profile digest is read through the check of a current registration,
    which refuses a removed source: its `source_removed` records would name none."""
    src = worker_source()
    for row in (
        src,
        dataclasses.replace(src, active=False),
        dataclasses.replace(src, pending_delete=True),
    ):
        decided = document_removals.decided_for(row, "source_removed")
        assert decided == Decided("source_removed", profile_digest=WORKER_DIGEST)
    assert document_removals.decided_for(_source(), "lookup") == Decided("lookup")


def test_a_person_s_erasure_records_its_removals_as_the_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def privacy_remove(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        calls.append(kw)
        return document_removals.RemoveResult(removed=list(uris))

    monkeypatch.setattr(document_removals, "privacy_remove", privacy_remove)
    asyncio.run(
        speaker_documents.remove_deleted(
            ORG, NS, ["doc://a"], erasure_id="e_1", held=HeldSet({}, {})
        )
    )
    (call,) = calls
    assert (call["cause"], call["decided"]) == ("erasure", Decided("erasure"))
