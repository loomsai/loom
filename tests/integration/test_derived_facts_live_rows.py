"""The search's aggregate over `loom.derived_facts` counts an operand only while the
memory at its key is live: a deleted memory's operands leave the count, the sum and the
item list, and a restored memory's count again. Each test calls the aggregate read
itself (`fetch_derived_aggregate`): `memory.search` reaches it only when the query is
read as a count or a sum. Runs on the configured ClickHouse; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import secrets
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

ORG = unique_org("derived-live")
_AGENT = "bot"


@pytest.fixture
def ns() -> str:
    return f"agg-{secrets.token_hex(3)}"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    client = get_client()  # the client the write handlers use
    connected_here = not client.connected
    if connected_here:
        await client.connect()
    yield client
    if connected_here:
        await client.disconnect()


def _spent(amount: float, on: str) -> dict[str, Any]:
    return {"predicate": "spent", "object": on, "category": "gear", "numeric_value": amount}


async def _write(ns: str, facts: dict[str, tuple[str, list[dict[str, Any]]]]) -> None:
    """memory.bulk_set of `{key: (value, operands)}`."""
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.app.bulk_set import handle_memory_bulk_set

    await handle_memory_bulk_set(
        MemoryBulkSetInput(
            org=ORG,
            namespace=ns,
            agent=_AGENT,
            entries=[
                _BulkSetEntry(memory_key=key, value=value, derived=operands)
                for key, (value, operands) in facts.items()
            ],
        )
    )


async def _operands_stored(ch: Any, ns: str, n: int) -> None:
    """The operand rows are inserted without waiting for their flush."""

    async def stored() -> bool:
        row = await ch.query_one(
            "SELECT count() AS n FROM loom.derived_facts "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": ORG, "ns": ns},
        )
        return int(row["n"]) == n

    await eventually(stored, description=f"{n} operand rows in {ns}")


async def _aggregate(ch: Any, ns: str) -> dict[str, Any] | None:
    from server.memory.app.retrieval import fetch_derived_aggregate

    return await fetch_derived_aggregate(
        ch, org=ORG, namespace=ns, subject="user", predicate="spent"
    )


def _ident(ns: str, key: str) -> dict[str, str]:
    return {"org": ORG, "namespace": ns, "agent": _AGENT, "memory_key": key}


async def _two_purchases(ch: Any, ns: str) -> None:
    await _write(
        ns,
        {
            "purchase/helmet": ("I spent 40 on a helmet.", [_spent(40, "helmet")]),
            "purchase/pump": ("I spent 25 on a pump.", [_spent(25, "pump")]),
        },
    )
    await _operands_stored(ch, ns, 2)
    both = await _aggregate(ch, ns)
    assert both is not None
    assert (both["count"], both["sum"]) == (2, 65.0)
    assert [i["object"] for i in both["items"]] == ["helmet", "pump"]


async def test_an_aggregate_does_not_count_a_deleted_memorys_operands(ch: Any, ns: str) -> None:
    """Fails when the aggregate reads `loom.derived_facts` alone: the deleted
    memory's amount stays in the sum and its object in the item list."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await _two_purchases(ch, ns)
    deleted = await handle_memory_delete(MemoryDeleteInput(**_ident(ns, "purchase/helmet")))
    assert deleted.tombstoned

    left = await _aggregate(ch, ns)
    assert left is not None
    assert (left["count"], left["sum"], left["avg"]) == (1, 25.0, 25.0)
    assert [(i["object"], i["numeric_value"]) for i in left["items"]] == [("pump", 25.0)]
    # The read hides: the deleted memory's operand row is still stored.
    await _operands_stored(ch, ns, 2)


async def test_an_aggregate_counts_them_again_after_a_restore(ch: Any, ns: str) -> None:
    """Fails when retirement removes or marks the operand rows instead of the read
    judging the memory: a restore writes nothing to `loom.derived_facts`."""
    from server.memory.api.models_crud import MemoryDeleteInput, MemoryRestoreInput
    from server.memory.app.restore import handle_memory_restore
    from tests.integration._memory import retire_reversibly

    await _two_purchases(ch, ns)
    await retire_reversibly(MemoryDeleteInput(**_ident(ns, "purchase/helmet")))
    retired = await _aggregate(ch, ns)
    assert retired is not None
    assert (retired["count"], retired["sum"]) == (1, 25.0)

    restored = await handle_memory_restore(MemoryRestoreInput(**_ident(ns, "purchase/helmet")))
    assert restored.restored
    again = await _aggregate(ch, ns)
    assert again is not None
    assert (again["count"], again["sum"]) == (2, 65.0)
    assert [i["object"] for i in again["items"]] == ["helmet", "pump"]


async def test_an_aggregate_of_only_retired_rows_returns_none(ch: Any, ns: str) -> None:
    """Fails when an aggregate of zero live operands is served as a count of 0 with
    the retired memories' items, instead of leaving the search to its other legs."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await _two_purchases(ch, ns)
    for key in ("purchase/helmet", "purchase/pump"):
        await handle_memory_delete(MemoryDeleteInput(**_ident(ns, key)))
    assert await _aggregate(ch, ns) is None


class _NoMemoryRead:
    """The client with every statement that reads `loom.memory` failing."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.statements: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> Any:
        self.statements.append(sql)
        if "loom.memory" in sql:
            raise RuntimeError("the liveness read failed")
        return await self.real.query_all(sql, params=params)


async def test_a_failed_liveness_read_returns_no_aggregate(ch: Any, ns: str) -> None:
    """Fails when the aggregate falls back to the operands alone once it cannot read
    which memories are live: that count may include deleted memories."""
    await _two_purchases(ch, ns)
    failing = _NoMemoryRead(ch)
    from server.memory.app.retrieval import fetch_derived_aggregate

    out = await fetch_derived_aggregate(
        failing, org=ORG, namespace=ns, subject="user", predicate="spent"
    )
    assert out is None
    assert failing.statements, "the aggregate issued no statement"
    unchecked = [s for s in failing.statements if "loom.memory" not in s]
    assert unchecked == [], "a statement read the operands without the liveness test"


async def test_what_a_revision_leaves_of_the_replaced_values_operands(ch: Any, ns: str) -> None:
    """A revised memory is live, so the operands of the value it replaced still count
    beside those of its current value: an operand row does not say which value of its
    memory it was written for. This records that; it fails when a revision starts to
    retract the replaced value's operands, and is then rewritten to say so."""
    await _write(ns, {"purchase/helmet": ("I spent 40 on a helmet.", [_spent(40, "helmet")])})
    await _operands_stored(ch, ns, 1)
    await _write(ns, {"purchase/helmet": ("I spent 55 on a helmet.", [_spent(55, "helmet")])})
    await _operands_stored(ch, ns, 2)

    out = await _aggregate(ch, ns)
    assert out is not None
    assert (out["count"], out["sum"]) == (2, 95.0)
    assert sorted(i["numeric_value"] for i in out["items"]) == [40.0, 55.0]


# The stress case: one user's operands, one per memory, a tenth of the memories
# deleted, in a namespace whose other users hold three times as many memories.
_OPERANDS = 100_000
_DELETED_EVERY = 10
_OTHER_ROWS = 300_000
# What the reads round up to: whole granules of both tables, and the granules the
# item list reads again for the rows it serves.
_ROUNDING = 50_000


async def test_the_liveness_read_is_bounded_by_the_matched_keys(ch: Any) -> None:
    """Fails when the liveness test reads the namespace's memories instead of the rows
    at the matched operands' keys: `read_rows` then grows by the other users' rows.
    The operand rows carry the predicate as a write stores it (`spend`)."""
    from server.core.ch import set_query_tag

    org, ns = unique_org("derived-cost"), "cost"
    key = "concat('purchase/', leftPad(toString(number), 6, '0'))"
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version)
        SELECT '{org}', '{ns}', '{_AGENT}', 'u1', '-', {key}, 'semantic',
               concat('I spent 2 on item ', toString(number)), 1
        FROM numbers({_OPERANDS})
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, value,
             version, status, tombstoned_at)
        SELECT '{org}', '{ns}', '{_AGENT}', 'u1', '-', {key}, 'semantic',
               concat('I spent 2 on item ', toString(number)), 2, 'tombstoned', now()
        FROM numbers({_OPERANDS}) WHERE number % {_DELETED_EVERY} = 0
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version)
        SELECT '{org}', '{ns}', '{_AGENT}', concat('v', toString(number % 50)), '-',
               concat('note/', toString(number)), 'semantic', 'a note', 1
        FROM numbers({_OTHER_ROWS})
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.derived_facts
            (org, namespace, agent, user_id, session_id, memory_key, subject, predicate,
             object, category, numeric_value)
        SELECT '{org}', '{ns}', '{_AGENT}', 'u1', '-', {key}, 'user', 'spend',
               concat('item ', toString(number)), 'gear', 2
        FROM numbers({_OPERANDS})
        """
    )
    from server.memory.app.retrieval import fetch_derived_aggregate

    tag = f"it.derived_live.{secrets.token_hex(4)}"
    set_query_tag(tag)
    try:
        out = await fetch_derived_aggregate(
            ch, org=org, namespace=ns, subject="user", predicate="spent"
        )
    finally:
        set_query_tag("")
    live = _OPERANDS - _OPERANDS // _DELETED_EVERY
    assert out is not None
    assert (out["count"], out["sum"]) == (live, 2.0 * live)

    await ch.execute("SYSTEM FLUSH LOGS query_log")
    logged = await ch.query_all(
        """
        SELECT read_rows, read_bytes
        FROM system.query_log
        WHERE type = 'QueryFinish'
          AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
        ORDER BY event_time_microseconds
        """,
        params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
    )
    assert len(logged) == 2, logged  # the scalars, then the items
    # Each statement reads the matched operands twice (to aggregate them and to name
    # their keys) and the versions of the memories at those keys.
    versions = _OPERANDS + _OPERANDS // _DELETED_EVERY
    bound = 2 * _OPERANDS + versions + _ROUNDING
    assert bound < 2 * _OPERANDS + _OTHER_ROWS  # a read of the namespace is over it
    for statement in logged:
        assert int(statement["read_rows"]) <= bound, (statement, bound)
