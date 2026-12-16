"""Serialize ClickHouse head checks and memory inserts across serving processes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from server.core import lease_writes
from server.core.ch import write_limit_s
from server.core.leases import SlotGroup
from server.core.repo_base import _CHClient
from server.memory.domain.admission import admit
from server.memory.store import review_gate, suite_gate
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import IdentityKey, MemoryRow, identity_key, memory_head_state


def _lease_client(ch: _CHClient) -> _CHClient:
    return ch


def _admission_wait_s() -> float:
    return write_limit_s()


def _deletion_wait_s() -> float:
    """A forget's ordered take always waits: one that may not wait refuses at once."""
    return write_limit_s()


def lease_name(key: IdentityKey) -> str:
    encoded = json.dumps(key, ensure_ascii=True, separators=(",", ":")).encode()
    return "memory_insert/" + hashlib.sha256(encoded).hexdigest()


@asynccontextmanager
async def checked_write(
    rows: Sequence[Mapping[str, Any]],
    *,
    expected_heads: Mapping[IdentityKey, MemoryRow | None] | None,
    ch: _CHClient,
    refuse_values: bool = False,
) -> AsyncIterator[None]:
    """Every value writer takes these fences too, closing the check/insert window.

    A failed send retains its Keeper holders until all admitted inserts expire;
    an old process cannot send an insert after another holder starts its check.
    An expected head no row writes is a guard: fenced and checked, not written.
    """
    keys = {identity_key(r) for r in rows}
    if expected_heads is not None and not keys.issubset(expected_heads):
        raise ValueError("expected heads must include every inserted key")
    fenced_keys = set(expected_heads) if expected_heads is not None else keys
    from server.memory.store import refusals

    names = {lease_name(key) for key in fenced_keys}
    gates: Sequence[str] = ()
    slots: Sequence[SlotGroup]
    if refuse_values:
        # A forget: the gate and every stripe of the scope its refusal binds, taken in
        # order and held while it waits for the writes in flight there.
        forget = refusals.forget_fence(rows)
        names.update(forget.names)
        gates, slots, wait_s = forget.gates, forget.slots, _deletion_wait_s()
    else:
        # A value write: its key fences and one free stripe of each scope of its rows.
        slots, wait_s = refusals.fence_slots(rows), _admission_wait_s()
    # Before the fences: no fence is held across the read of the review rule or the suites.
    writer = review_gate.writer()
    rules = await review_gate.rules_for(rows, writer=writer, ch=ch)
    required = await suite_gate.read(rows, ch)
    async with lease_writes.fenced_many(
        sorted(names), gates=gates, slots=slots, ch=_lease_client(ch), wait_s=wait_s
    ) as mark:
        current = await memory_rows_by_identity_keys(
            list(fenced_keys), ch=ch, sequential=True, include_tombstoned=True
        )
        admit(rows, current, writer=writer, rules=rules, suite=required)
        if expected_heads is not None:
            # Clock skew lets independent writers choose the same head+2 version.
            if any(
                memory_head_state(current.get(key)) != memory_head_state(head)
                for key, head in expected_heads.items()
            ):
                raise AdmissionContendedError("the memory changed while it was read")
        await refusals.check_clickhouse(ch, rows)
        mark(True)
        if refuse_values:
            await refusals.record_clickhouse(ch, rows)
        yield
        mark(False)
