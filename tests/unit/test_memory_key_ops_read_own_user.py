"""memory.unpin, memory.lock, memory.unlock and memory.touch change the caller's user's row
of a key.

A call that names no agent (`*`) looks the key up across agents. Two users can hold the
same key, and the newest row of the namespace may be the other user's: the lookup keeps
to the caller's user, as memory.delete's does, so that row is neither the one changed
nor a reason to answer `not_found`. The rows live in the in-process loom.memory
(`tests.unit.memory_store`) and are read back after each call.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_crud import (
    MemoryDeleteInput,
    MemoryGetInput,
    MemorySetInput,
    MemoryTouchInput,
    MemoryUnpinInput,
)
from server.memory.api.models_lock import MemoryLockInput, MemoryUnlockInput
from server.memory.app import handlers as mem
from server.memory.app import lock as lock_mod
from tests.unit.memory_store import MemoryStore, wire_memory_store

ORG, NS, KEY = "acme", "shop", "coffee_type"
# The caller names no user; the other user's row of the key is written after the caller's.
MINE = {"agent": "claude-code", "user_id": "-"}
THEIRS = {"agent": "claude-desktop", "user_id": "alice"}


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    monkeypatch.setattr(lock_mod, "get_client", mem.get_client)
    for who in (MINE, THEIRS):
        await mem.handle_memory_pin(
            MemorySetInput(
                org=ORG, namespace=NS, memory_key=KEY, value="oat", classify=False, **who
            )
        )
    return store


def _row(store: MemoryStore, who: dict[str, str]) -> dict[str, Any]:
    row = store.head(memory_key=KEY, **who)
    assert row is not None
    return row


@pytest.mark.parametrize("agent", ["claude-cli", "*"])
async def test_unpin_unpins_the_callers_row_and_not_a_newer_one_of_another_user(
    store: MemoryStore, agent: str
) -> None:
    """Fails when the lookup reads the namespace's newest row of the key: under a named
    agent with no row of its own the other user's row hides the caller's (`not_found`);
    under `*` it is the row unpinned."""
    out = await mem.handle_memory_unpin(
        MemoryUnpinInput(org=ORG, namespace=NS, agent=agent, memory_key=KEY)
    )
    assert (out.unpinned, out.memory_id) == (True, str(_row(store, MINE)["memory_id"]))
    assert (bool(_row(store, MINE)["pinned"]), bool(_row(store, THEIRS)["pinned"])) == (
        False,
        True,
    )


async def test_lock_and_unlock_change_the_callers_row_and_not_a_newer_one_of_another_user(
    store: MemoryStore,
) -> None:
    """Fails when a lock or unlock under `*` reads the namespace's newest row of the key:
    the other user's row is the one locked, and then the one unlocked."""
    ident = {"org": ORG, "namespace": NS, "agent": "*", "memory_key": KEY}
    await lock_mod.handle_memory_lock(MemoryLockInput(**ident, mode="read_only", reason="mine"))
    assert (_row(store, MINE)["lock_mode"], _row(store, THEIRS)["lock_mode"]) == ("read_only", "")

    await lock_mod.handle_memory_lock(
        MemoryLockInput(
            org=ORG, namespace=NS, memory_key=KEY, mode="no_delete", reason="theirs", **THEIRS
        )
    )
    out = await lock_mod.handle_memory_unlock(MemoryUnlockInput(**ident))
    assert (out.unlocked, out.memory_id) == (True, str(_row(store, MINE)["memory_id"]))
    assert (_row(store, MINE)["lock_mode"], _row(store, THEIRS)["lock_mode"]) == ("", "no_delete")


@pytest.mark.parametrize("many", [False, True], ids=["memory_key", "memory_keys"])
async def test_touch_sets_the_expiry_of_the_callers_row_and_not_a_newer_one_of_another_user(
    store: MemoryStore, many: bool
) -> None:
    """Fails when a touch under `*`, of one key or of several, reads the namespace's
    newest row of the key: a short expiry then lands on the other user's row."""
    keys = {"memory_keys": [KEY]} if many else {"memory_key": KEY}
    out = await mem.handle_memory_touch(
        MemoryTouchInput(org=ORG, namespace=NS, agent="*", ttl_seconds=60, **keys)
    )
    assert out.touched
    assert _row(store, MINE)["expires_at"] is not None
    assert _row(store, THEIRS)["expires_at"] is None


async def test_a_read_scope_bound_to_another_user_changes_no_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when unpin, lock, unlock, touch or delete, in a request whose read scope is
    narrowed to one user, changes the row of another user the body names (here none, `-`):
    the lookup's scope replaced the request's user instead of narrowing it. Fails too when
    a read by key under an agent with no row of its own falls back to that user's row."""
    bound = ReadFilters(scope="own_user", user_id=THEIRS["user_id"], session_id=None)
    monkeypatch.setattr(mem, "request_scope", lambda: bound)
    asked = MemoryGetInput(org=ORG, namespace=NS, agent="claude-cli", memory_key=KEY)
    assert await mem.readable_version(asked) is None
    ident = {"org": ORG, "namespace": NS, "agent": "*", "memory_key": KEY}
    unpinned = await mem.handle_memory_unpin(MemoryUnpinInput(**ident))
    locked = await lock_mod.handle_memory_lock(MemoryLockInput(**ident, reason="r"))
    unlocked = await lock_mod.handle_memory_unlock(MemoryUnlockInput(**ident))
    touched = await mem.handle_memory_touch(MemoryTouchInput(**ident, ttl_seconds=60))
    many = {**ident, "memory_key": "", "memory_keys": [KEY]}
    touched_many = await mem.handle_memory_touch(MemoryTouchInput(**many, ttl_seconds=60))
    deleted = await mem.handle_memory_delete(MemoryDeleteInput(**ident))
    assert (unpinned.unpinned, locked.locked, touched.touched, deleted.tombstoned) == (
        False,
        False,
        False,
        False,
    )
    assert (unlocked.unlocked, unlocked.reason, touched_many.touched_count) == (
        False,
        "not_found",
        0,
    )
    mine = _row(store, MINE)
    assert (bool(mine["pinned"]), mine["lock_mode"], mine["expires_at"], mine["tombstoned_at"]) == (
        True,
        "",
        None,
        None,
    )
