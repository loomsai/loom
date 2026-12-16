"""`reads.namespaces_of_id`, `reads.live_heads` and `reads.get_by_id` on the ClickHouse
authority, against the production `loom.memory` on clickhouse-local."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

_ID = "00000000-0000-0000-0000-0000000000ff"


class _LocalCH:
    def __init__(self, *setup: str) -> None:
        self.setup = [ddl("memory"), *setup]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        rows = run(self.setup, sql, params)
        for row in rows:  # a DateTime as the driver answers it
            if isinstance(row.get("deleted_at"), str):
                row["deleted_at"] = datetime.fromisoformat(row["deleted_at"])
        return rows

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows = run(self.setup, sql, params)
        return rows[0] if rows else None


_DELETED_AT = "2026-02-03 04:05:06"


def _version(
    agent: str,
    version: int,
    *,
    deleted: bool = False,
    memory_id: str = _ID,
    user: str = "u1",
    namespace: str = "n",
    status: str = "active",
    redacted: bool = False,
) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, version, created_at, tombstoned_at, status, "
        f"redacted_at) VALUES ('o', '{namespace}', '{agent}', '{user}', '-', 'k', 'fact', 'v', "
        f"'{memory_id}', {version}, '2026-01-01 00:00:00', "
        f"{repr(_DELETED_AT) if deleted else 'NULL'}, '{status}', "
        f"{repr(_DELETED_AT) if redacted else 'NULL'})"
    )


def _head_row(namespace: str = "n", deleted_at: datetime | None = None) -> dict[str, Any]:
    """One row of the head statement, as the driver answers it."""
    return {
        "namespace": namespace,
        "id": _ID,
        "deleted_at": deleted_at,
        "head_status": "active",
        "redacted": 0,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_memory_id_held_under_two_keys_is_live_while_either_is() -> None:
    """A namespace restored into itself under another agent holds the id under two keys:
    deleting the newer one leaves the namespace holding the id live under the other."""
    from server.memory.store import reads

    ch = _LocalCH(_version("b", 1), _version("a", 2), _version("a", 3, deleted=True))
    assert await reads.namespaces_of_id("o", _ID, strong=False, ch=ch) == ["n"]  # type: ignore[arg-type]
    ch.setup.append(_version("b", 4, deleted=True))
    assert await reads.namespaces_of_id("o", _ID, strong=False, ch=ch) == []  # type: ignore[arg-type]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_key_restored_over_with_another_id_no_longer_holds_it() -> None:
    """A restore writes a snapshot's id over a key without a delete: the key's newest row
    names another memory, so the old id is held nowhere."""
    from server.memory.store import reads

    other = "00000000-0000-0000-0000-0000000000ee"
    ch = _LocalCH(_version("a", 1), _version("a", 2, memory_id=other))
    assert await reads.namespaces_of_id("o", _ID, strong=False, ch=ch) == []  # type: ignore[arg-type]
    assert await reads.namespaces_of_id("o", other, strong=False, ch=ch) == ["n"]  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_miss_is_read_again_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An id handed out moments ago may not be on the replica the first read reached: a
    miss is read again with sequential consistency."""
    from server.memory.store import reads

    asked: list[str] = []

    class _Lagging:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            asked.append(sql)
            return [_head_row()] if "select_sequential_consistency" in sql else []

    monkeypatch.setattr(reads, "read_your_writes_enabled", lambda: True)
    assert await reads.namespaces_of_id("o", _ID, strong=False, ch=_Lagging()) == ["n"]  # type: ignore[arg-type]
    assert len(asked) == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_an_id_live_under_two_keys_of_a_namespace_reads_the_newest() -> None:
    """A namespace restored into itself under another agent holds the id live under two
    keys with the same creation time: the newest row is read, as under Postgres."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    # The newer row written first, so storage order alone would pick the older.
    ch = _LocalCH(_version("b", 2), _version("a", 1))
    row = await reads.get_by_id(_ID, org="o", namespace="n", ch=ch, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert row is not None and (row.agent, row.version) == ("b", 2)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_newest_copy_read_stays_in_the_callers_scope() -> None:
    """A caller scoped to its own user reads its own copy of the id, not a newer copy
    another user's key holds in the namespace."""
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store import reads

    ch = _LocalCH(_version("b", 2, user="u2"), _version("a", 1))
    row = await reads.get_by_id(
        _ID,
        org="o",
        namespace="n",
        ch=ch,
        scope=ReadFilters("own_user", "u1", None),  # type: ignore[arg-type]
    )
    assert row is not None and (row.user_id, row.version) == ("u1", 1)


@pytest.mark.asyncio
async def test_a_writers_holder_lookup_reads_current_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write acts on the holder it finds: `strong` reads with sequential consistency
    at once, in one statement; a plain read does not."""
    from server.memory.store import reads

    asked: list[str] = []

    class _Recording:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            asked.append(sql)
            return [_head_row()]

    monkeypatch.setattr(reads, "read_your_writes_enabled", lambda: True)
    assert await reads.namespaces_of_id("o", _ID, strong=True, ch=_Recording()) == ["n"]  # type: ignore[arg-type]
    assert await reads.namespaces_of_id("o", _ID, strong=False, ch=_Recording()) == ["n"]  # type: ignore[arg-type]
    assert ["select_sequential_consistency" in sql for sql in asked] == [True, False]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_namespaces_of_id_answers_as_before() -> None:
    """Read through `live_heads`, the holders are the namespaces with a head that is not
    deleted, a rejected or redacted one included: an op addressed by a memory id admits
    whom it admitted."""
    from server.memory.store import reads

    other = "00000000-0000-0000-0000-0000000000ee"

    async def _holders(*setup: str, memory_id: str = _ID) -> list[str]:
        return await reads.namespaces_of_id("o", memory_id, strong=False, ch=_LocalCH(*setup))  # type: ignore[arg-type]

    assert await _holders() == []
    assert await _holders(_version("a", 1)) == ["n"]
    assert await _holders(_version("a", 1), _version("a", 2, deleted=True)) == []
    assert await _holders(_version("a", 1, status="rejected")) == ["n"]
    assert await _holders(_version("a", 1), _version("a", 2, redacted=True)) == ["n"]
    # two namespaces hold it, one of them deleted
    both = (_version("a", 1), _version("a", 1, namespace="m"))
    assert await _holders(*both) == ["m", "n"]
    assert await _holders(*both, _version("a", 2, namespace="m", deleted=True)) == ["n"]
    # held under two keys of one namespace, live while either is
    two_keys = (_version("b", 1), _version("a", 2), _version("a", 3, deleted=True))
    assert await _holders(*two_keys) == ["n"]
    assert await _holders(*two_keys, _version("b", 4, deleted=True)) == []
    # a restore wrote another id over the key
    restored_over = (_version("a", 1), _version("a", 2, memory_id=other))
    assert await _holders(*restored_over) == []
    assert await _holders(*restored_over, memory_id=other) == ["n"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_live_heads_answers_each_keys_head() -> None:
    """One entry a key whose newest row carries an id asked: its tombstone time (null on a
    live head, which `argMax` over the bare column would skip), its status and whether it
    is redacted, read from the newest version and not from an older one."""
    from server.memory.store import IdHead, reads

    other = "00000000-0000-0000-0000-0000000000ee"
    ch = _LocalCH(
        # the id under two keys of `n`: one deleted, one live over an older tombstone
        _version("a", 1),
        _version("a", 2, deleted=True),
        _version("b", 1, deleted=True),
        _version("b", 2),
        # another id in `m`: rejected and redacted at its head, neither before
        _version("a", 1, namespace="m", memory_id=other),
        _version("a", 2, namespace="m", memory_id=other, status="rejected", redacted=True),
        # a key whose newest row carries an id nobody asked for
        _version("c", 1),
        _version("c", 2, memory_id="00000000-0000-0000-0000-0000000000dd"),
    )
    deleted_at = datetime.fromisoformat(_DELETED_AT)
    heads = await reads.live_heads("o", [_ID, other], strong=False, ch=ch)  # type: ignore[arg-type]
    assert [(h.namespace, h.memory_id) for h in heads] == [("m", other), ("n", _ID), ("n", _ID)]
    # the two keys of `n` come in either order
    assert sorted(heads, key=lambda h: (h.namespace, h.tombstoned_at is None)) == [
        IdHead("m", other, None, "rejected", True),
        IdHead("n", _ID, deleted_at, "active", False),
        IdHead("n", _ID, None, "active", False),
    ]
    assert await reads.live_heads("o", [_ID, other], ["m"], strong=False, ch=ch) == [  # type: ignore[arg-type]
        IdHead("m", other, None, "rejected", True)
    ]
    assert await reads.live_heads("other-org", [_ID], strong=False, ch=ch) == []  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_live_heads_bounds_its_ids_and_reads_nothing_for_none() -> None:
    """A caller reads in batches: more ids than the bound is refused before a statement,
    and no id is no statement."""
    from server.memory.store import LIVE_HEADS_IDS_MAX, reads

    class _Unread:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            raise AssertionError("no statement is expected")

    assert await reads.live_heads("o", [], strong=False, ch=_Unread()) == []  # type: ignore[arg-type]
    # an empty namespace list is no namespace, not every one
    assert await reads.live_heads("o", [_ID], [], strong=False, ch=_Unread()) == []  # type: ignore[arg-type]
    assert await reads.live_heads("o", ["not-a-uuid"], strong=False, ch=_Unread()) == []  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at most 1000 ids"):
        await reads.live_heads("o", [_ID] * (LIVE_HEADS_IDS_MAX + 1), strong=False, ch=_Unread())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_live_heads_sends_long_namespace_names_a_form_field_at_a_time() -> None:
    """A bound list travels as one form field, which ClickHouse refuses past its
    `http_max_field_value_size`: a thousand namespaces of the longest name are read a
    field at a time, each statement with every id, and the heads keep their order. An id
    in another spelling or given twice is bound once."""
    from server.core.ch_params import FIELD_BYTES, format_bind_value
    from server.core.naming import NAMESPACE_MAX_LEN
    from server.memory.store import IdHead, reads

    namespaces = [f"{i:04d}".ljust(NAMESPACE_MAX_LEN, "n") for i in range(1000)]
    sent: list[dict[str, Any]] = []

    class _Recording:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            sent.append(params)
            head = {"id": _ID, "deleted_at": None, "head_status": "active", "redacted": 0}
            return [head | {"namespace": ns} for ns in params["namespaces"]]

    asked = [_ID.upper(), "not-a-uuid", _ID]
    heads = await reads.live_heads("o", asked, namespaces[::-1], strong=False, ch=_Recording())  # type: ignore[arg-type]
    parts = [params["namespaces"] for params in sent]
    assert len(parts) > 1
    assert all(len(format_bind_value(part).encode()) <= FIELD_BYTES for part in parts)
    assert [ns for part in parts for ns in part] == namespaces
    assert all(params["ids"] == [_ID] for params in sent)
    assert heads == [IdHead(ns, _ID, None, "active", False) for ns in namespaces]
    # every namespace of the org: one statement, with no namespace bound
    sent.clear()
    await reads.live_heads("o", [_ID], strong=False, ch=_Recording())  # type: ignore[arg-type]
    assert [params["namespaces"] for params in sent] == [[]]
