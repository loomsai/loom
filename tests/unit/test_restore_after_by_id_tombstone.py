"""A row a by-id tombstone removed (memory.dedup_resolve, a blacklist sweep, a resolve's
`contract`) comes back from memory.restore at the status it held before the delete.

The by-id tombstone (`tombstone_cascade_by_ids`) stamps `status='tombstoned'` as well as
`tombstoned_at`, where memory.delete keeps the row's status. A restore that copied the
tombstone's status forward left a row with no `tombstoned_at` and a status no served read
admits. The restore reads the status from the version below the tombstone instead, and
holds it to what reads can serve now: a duplicate whose canonical is gone, and a
conflicted row no peer in conflict lists back, come back `active`. Run through the real
handlers and store functions over the in-process store (`tests/unit/memory_store.py`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from server.core import leases
from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_value
from server.memory import store as mr
from server.memory.api.models_crud import MemoryRestoreInput
from server.memory.api.models_graph import MemoryDedupResolveInput
from server.memory.app import restore as restore_mod
from server.memory.app.dedup import handle_memory_dedup_resolve
from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX
from server.memory.store import conflicts, lifecycle
from server.memory.store import dedup as dedup_store
from server.memory.store import key_write_lock as kl
from tests.unit.claims_fake import fake_key_locks
from tests.unit.clock_fake import ManualClock
from tests.unit.memory_store import MemoryStore, heads_from, wire_memory_store

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("no_blacklisted_values")]

ORG, NS, KEY = "acme", "billing", "invoice-terms"
CANON = str(uuid.uuid4())
DUP = str(uuid.uuid4())
# What a restore writes anew; every other column is the row's own from before the delete.
_MOVED = {"version", "updated_at"}


@pytest.fixture(autouse=True)
def _key_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    # A restore holds the key's write lock, a Keeper lease: here over a fake lease table.
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(kl, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(leases, "time", SimpleNamespace(monotonic=clock.monotonic))
    table = fake_key_locks(monkeypatch)
    monkeypatch.setattr(table, "now", lambda: clock.monotonic() + table.offset)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    """The canonical (writer-1) and its duplicate (writer-2), one key under two writers."""
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    monkeypatch.setattr(lifecycle, "heads_by_ids", heads_from(store.get_by_id))
    monkeypatch.setattr(dedup_store, "get_by_id", store.get_by_id)  # clear_duplicate_tag

    async def key_head(input: MemoryRestoreInput, _ch: Any) -> dict[str, Any] | None:
        head = store.head(memory_key=input.memory_key, agent=input.agent)
        return None if head is None else dict(head)

    monkeypatch.setattr(restore_mod, "_key_head", key_head)
    _seed(store, CANON, "writer-1", "Invoices are due in 30 days.")
    _seed(
        store,
        DUP,
        "writer-2",
        "Invoices are due within 30 days.",
        status="duplicate",
        duplicate_of=CANON,
    )
    return store


def _seed(store: MemoryStore, memory_id: str, agent: str, value: str, **over: Any) -> None:
    row = mr.MemoryRow(
        memory_id=memory_id,
        org=ORG,
        namespace=NS,
        agent=agent,
        user_id="-",
        session_id="-",
        memory_key=KEY,
        memory_type="semantic",
        value=value,
        value_text=value,
        content_sha256=sha256_value(value),
        confidence=1.0,
        version=mr.next_version(),
        pinned=False,
        created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1),
        expires_at=None,
        tags=["billing"],
        **over,
    )
    store.insert("loom.memory", [mr.build_memory_version_row(row)])


def _head(store: MemoryStore, agent: str) -> dict[str, Any]:
    head = store.head(memory_key=KEY, agent=agent)
    assert head is not None
    return dict(head)


async def _resolve(decision: Literal["keep_canonical", "keep_duplicate"]) -> None:
    await handle_memory_dedup_resolve(
        MemoryDedupResolveInput(
            org=ORG,
            namespace=NS,
            canonical_id=CANON,
            duplicate_id=DUP,
            decision=decision,
            confirm_canonical_key=KEY,
        )
    )


async def _restore(store: MemoryStore, agent: str) -> dict[str, Any]:
    """Restore `agent`'s deleted row of the key, and return its head."""
    tombstone = _head(store, agent)
    assert tombstone["tombstoned_at"] is not None and tombstone["status"] == "tombstoned"
    out = await restore_mod.handle_memory_restore(
        MemoryRestoreInput(org=ORG, namespace=NS, agent=agent, memory_key=KEY)
    )
    assert out.restored and out.from_status == "tombstoned"
    head = _head(store, agent)
    assert head["version"] == out.version > tombstone["version"]
    assert head["tombstoned_at"] is None
    return head


def _unchanged(head: dict[str, Any], before: dict[str, Any], *also: str) -> None:
    """Every column of the restored head but those a restore writes anew (and `also`) is
    the row's own from before its delete."""
    skip = _MOVED | set(also)
    assert {c: v for c, v in head.items() if c not in skip} == {
        c: v for c, v in before.items() if c not in skip
    }


async def test_a_duplicate_dedup_resolve_deleted_is_restored_as_a_duplicate_of_its_canonical(
    store: MemoryStore,
) -> None:
    before = _head(store, "writer-2")
    await _resolve("keep_canonical")

    head = await _restore(store, "writer-2")

    assert (head["status"], head["duplicate_of"]) == ("duplicate", CANON)
    _unchanged(head, before)


async def test_a_canonical_dedup_resolve_deleted_is_restored_active(store: MemoryStore) -> None:
    before = _head(store, "writer-1")
    await _resolve("keep_duplicate")
    assert _head(store, "writer-2")["status"] == "active"  # its flag cleared

    head = await _restore(store, "writer-1")

    assert (head["status"], head["duplicate_of"]) == ("active", "")
    _unchanged(head, before)


async def test_a_restored_duplicate_whose_canonical_is_gone_comes_back_active(
    store: MemoryStore,
) -> None:
    """Reads stand the canonical in for a duplicate: one restored behind a deleted canonical
    would be served by nothing."""
    before = _head(store, "writer-2")
    await _resolve("keep_canonical")
    await mr.tombstone_by_id(ORG, CANON, namespace=NS)

    head = await _restore(store, "writer-2")

    assert (head["status"], head["duplicate_of"]) == ("active", "")
    _unchanged(head, before, "status", "duplicate_of")


@pytest.mark.parametrize("status", ["superseded", "proposed"])
async def test_a_swept_row_is_restored_at_the_status_it_held(
    store: MemoryStore, status: str
) -> None:
    """A blacklist sweep tombstones a live row of any status; a restore once the pattern is
    removed brings it back as it stood, a retired row still retired, with the stamp of its
    retirement even when the sweep came within the same second."""
    when = naive_utc_now()
    over: dict[str, Any] = {"status": status}
    if status == "superseded":
        over.update(superseded_by=CANON, invalid_at=when)
    _seed(store, str(uuid.uuid4()), "writer-3", "Invoices are due in 45 days.", **over)
    before = _head(store, "writer-3")
    await mr.tombstone_cascade_by_ids(
        ORG,
        [str(before["memory_id"])],
        when=when,
        update=lambda _e: {"expire_reason": f"{SWEEP_REASON_PREFIX}p1"},
        namespace=NS,
    )

    head = await _restore(store, "writer-3")

    assert head["status"] == status
    _unchanged(head, before)


async def test_an_undo_after_a_sweep_and_a_restore_brings_back_the_status_before_the_retirement(
    store: MemoryStore,
) -> None:
    """A retired duplicate swept, restored retired, then undone: the Undo reads the status
    below the retirement past the sweep's `tombstoned` version, so the row is a duplicate
    of its canonical again, not served beside it."""
    mid = str(uuid.uuid4())
    _seed(
        store,
        mid,
        "writer-3",
        "Invoices are due within thirty days.",
        status="duplicate",
        duplicate_of=CANON,
    )
    before = _head(store, "writer-3")
    retired = {**before, "status": "superseded", "superseded_by": CANON}
    retired["version"] = mr.version_over(store._hydrate(before))
    store.insert("loom.memory", [retired])
    await mr.tombstone_cascade_by_ids(ORG, [mid], when=naive_utc_now(), namespace=NS)
    assert (await _restore(store, "writer-3"))["status"] == "superseded"

    out = await restore_mod.handle_memory_restore(
        MemoryRestoreInput(
            org=ORG, namespace=NS, agent="writer-3", memory_key=KEY, if_superseded_by=CANON
        )
    )

    assert out.restored and out.from_status == "superseded"
    head = _head(store, "writer-3")
    assert (head["status"], head["duplicate_of"], head["superseded_by"]) == (
        "duplicate",
        CANON,
        "",
    )


async def test_a_duplicate_a_status_keeping_tombstone_removed_comes_back_active_behind_no_canonical(
    store: MemoryStore,
) -> None:
    """memory.delete, memory.move and a consolidation keep the row's status on their
    tombstone: a duplicate restored once its canonical is gone comes back `active` too."""
    before = _head(store, "writer-2")
    tombstone = {**before, "tombstoned_at": naive_utc_now()}
    tombstone["version"] = mr.version_over(store._hydrate(before))
    store.insert("loom.memory", [tombstone])
    await mr.tombstone_by_id(ORG, CANON, namespace=NS)

    out = await restore_mod.handle_memory_restore(
        MemoryRestoreInput(org=ORG, namespace=NS, agent="writer-2", memory_key=KEY)
    )

    assert out.restored
    head = _head(store, "writer-2")
    assert (head["status"], head["duplicate_of"], head["tombstoned_at"]) == ("active", "", None)
    _unchanged(head, before, "status", "duplicate_of")


@pytest.mark.parametrize("peer_status", ["conflicted", "active"])
async def test_a_conflicted_row_comes_back_conflicted_only_while_its_peer_lists_it_back(
    store: MemoryStore, peer_status: str
) -> None:
    """A swept conflicted row whose peer is still in conflict with it is under review again;
    the loser a resolve's `contract` tombstoned, whose peer the resolve set active, is not."""
    loser, winner = str(uuid.uuid4()), str(uuid.uuid4())
    _seed(store, winner, "writer-4", "Invoices are due in 60 days.", status="conflicted")
    _seed(
        store,
        loser,
        "writer-3",
        "Invoices are due in 45 days.",
        status="conflicted",
        conflict_with=[winner],
    )
    # The peer lists the loser back.
    head = _head(store, "writer-4")
    store.insert(
        "loom.memory",
        [{**head, "conflict_with": [loser], "version": mr.version_over(store._hydrate(head))}],
    )
    before = _head(store, "writer-3")
    noted: tuple[str, ...] = ()
    if peer_status == "conflicted":
        await mr.tombstone_cascade_by_ids(ORG, [loser], when=naive_utc_now(), namespace=NS)
    else:
        noted = ("source_trace",)  # the resolve's audit note, on the tombstone and after
        await conflicts.settle(
            ORG,
            namespace=NS,
            retire=[loser],
            activate=[winner],
            audit_note="resolved: contract",
            when=naive_utc_now(),
        )
    assert _head(store, "writer-4")["status"] == peer_status

    head = await _restore(store, "writer-3")

    assert head["status"] == peer_status
    _unchanged(head, before, "status", *noted)


@pytest.mark.parametrize("deleted_by", ["dedup", "sweep"])
async def test_a_row_an_earlier_restore_left_tombstoned_is_restored_at_its_status(
    store: MemoryStore, deleted_by: str
) -> None:
    """A build that copied a by-id tombstone's `tombstoned` forward left the row live with
    that status, which no served read admits, and its `duplicate_of` cleared: a restore
    brings it back at the status before the delete, a duplicate `active`, since the pointer
    to its canonical is gone."""
    if deleted_by == "dedup":
        agent, status = "writer-2", "active"
        before = _head(store, agent)
        await _resolve("keep_canonical")
    else:
        agent, status = "writer-3", "proposed"
        _seed(store, str(uuid.uuid4()), agent, "Invoices are due in 45 days.", status=status)
        before = _head(store, agent)
        await mr.tombstone_cascade_by_ids(
            ORG, [str(before["memory_id"])], when=naive_utc_now(), namespace=NS
        )
    tombstone = _head(store, agent)
    stranded = {**tombstone, "tombstoned_at": None, "duplicate_of": ""}
    stranded["version"] = mr.version_over(store._hydrate(tombstone))
    store.insert("loom.memory", [stranded])

    out = await restore_mod.handle_memory_restore(
        MemoryRestoreInput(org=ORG, namespace=NS, agent=agent, memory_key=KEY)
    )

    assert out.restored and out.from_status == "tombstoned"
    head = _head(store, agent)
    assert head["version"] == out.version > stranded["version"]
    assert (head["status"], head["duplicate_of"], head["tombstoned_at"]) == (status, "", None)
    _unchanged(head, before, "status", "duplicate_of")
