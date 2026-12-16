"""Heads read by id in one batch (`reads.heads_by_ids`): the two statements a batch of
ids costs on ClickHouse, the heads it answers, and the write paths that read through it
(`lifecycle.write_versions_by_ids`, `conflicts.mark_peers_conflicted`)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import pytest

from server.core.ch_params import chunks
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import conflicts
from server.memory.store import lifecycle, pg_memory, reads
from server.settings import settings
from tests.unit.memory_store import heads_from, sort_key

_COLUMNS = ("agent", "user_id", "session_id", "memory_key")


def _row(mid: str, key: str, version: int, **over: Any) -> dict[str, Any]:
    return {
        "memory_id": mid,
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": key,
        "confidence": 1.0,
        "version": version,
        "pinned": False,
        "created_at": datetime(2026, 1, 1),
        "status": "active",
        "conflict_with": [],
        "tombstoned_at": None,
        **over,
    }


class _Memory:
    """loom.memory's versions. Answers the locating read and the read of heads by key
    under FINAL (the later insert wins a version tie, and tombstoned heads are dropped
    only when the statement asks); a point read by id finds nothing. Records every
    statement. A locating read not scoped to the org and namespace fails."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.statements: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.statements.append(sql)
        p = params or {}
        self.params.append(p)
        if "SELECT DISTINCT agent, user_id, session_id, memory_key" in sql:
            assert "AND org = {org:String} AND namespace = {ns:String}" in sql, "unscoped"
            ids = set(p["ids"])
            located = {
                tuple(r[c] for c in _COLUMNS)
                for r in self.rows
                if r["memory_id"] in ids and (r["org"], r["namespace"]) == (p["org"], p["ns"])
            }
            return [dict(zip(_COLUMNS, t, strict=True)) for t in sorted(located)]
        if "FROM loom.memory FINAL" in sql and "keys" in p:
            keys = {tuple(k) for k in p["keys"]}
            heads: dict[Any, dict[str, Any]] = {}
            for r in self.rows:
                k = sort_key(r)
                if k in keys and (k not in heads or r["version"] >= heads[k]["version"]):
                    heads[k] = r
            live = "tombstoned_at IS NULL" in sql
            return [h for h in heads.values() if not live or h["tombstoned_at"] is None]
        raise AssertionError(f"unexpected read: {sql}")

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.statements.append(sql)
        return None


def _ids(n: int) -> list[str]:
    """Ordered ids with hex letters in them, so an upper-case spelling differs."""
    return [f"{i + 1:08x}-aaaa-4aaa-8aaa-aaaaaaaaaaaa" for i in range(n)]


@pytest.fixture(autouse=True)
def _clickhouse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.core.pg.enabled", lambda: False)
    monkeypatch.setattr(settings, "ch_read_your_writes", True)


async def test_a_batch_of_ids_is_two_statements_answered_by_the_id_given() -> None:
    ids = _ids(6)
    replaced, deleted = ids[4], ids[5]
    ch = _Memory(
        [
            *(_row(mid, f"k{i}", 1) for i, mid in enumerate(ids)),
            _row(ids[0], "k0", 3),  # the newer version is the head
            _row(str(uuid.uuid4()), "k4", 2),  # another id took the key over
            _row(deleted, "k5", 2, tombstoned_at=datetime(2026, 1, 2)),
            _row(ids[1], "k1", 9, namespace="other"),  # another namespace's row
        ]
    )
    asked = [ids[0].upper(), ids[0], ids[1], ids[1], ids[2], "x", ids[3], replaced, deleted]
    heads = await reads.heads_by_ids("o", "n", asked, ch=ch, strong=True)
    assert len(ch.statements) == 2
    assert all("select_sequential_consistency = 1" in sql for sql in ch.statements)
    assert {mid: (h.memory_key, h.version) for mid, h in heads.items()} == {
        ids[0].upper(): ("k0", 3),
        ids[0]: ("k0", 3),
        ids[1]: ("k1", 1),
        ids[2]: ("k2", 1),
        ids[3]: ("k3", 1),
    }


@pytest.mark.parametrize("newer_first", [True, False])
async def test_an_id_under_two_keys_answers_its_newer_head(newer_first: bool) -> None:
    (mid,) = _ids(1)
    rows = [_row(mid, "newer", 4), _row(mid, "older", 2, session_id="s")]
    ch = _Memory(rows if newer_first else rows[::-1])
    heads = await reads.heads_by_ids("o", "n", [mid], ch=ch)
    assert (heads[mid].memory_key, heads[mid].version) == ("newer", 4)
    assert not any("select_sequential_consistency" in sql for sql in ch.statements)


async def test_strong_reads_without_sequential_consistency_when_read_your_writes_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ch_read_your_writes", False)
    (mid,) = _ids(1)
    ch = _Memory([_row(mid, "k", 1)])
    heads = await reads.heads_by_ids("o", "n", [mid], ch=ch, strong=True)
    assert list(heads) == [mid] and len(ch.statements) == 2
    assert not any("select_sequential_consistency" in sql for sql in ch.statements)


async def test_more_ids_than_one_field_holds_are_read_a_slice_at_a_time() -> None:
    ids = _ids(4000)
    ch = _Memory([_row(mid, f"k{i}", 1) for i, mid in enumerate(ids)])
    heads = await reads.heads_by_ids("o", "n", ids, ch=ch)
    assert sorted(heads) == ids
    assert len(ch.statements) > 2
    for p in ch.params:
        bound = p["ids"] if "ids" in p else p["keys"]
        assert len(list(chunks(bound))) == 1


async def test_heads_from_reads_each_id_alone_over_the_whole_namespace() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    (mid, missing) = _ids(2)

    async def get_by_id(memory_id: str, **kw: Any) -> str | None:
        calls.append((memory_id, kw))
        return "head" if memory_id == mid else None

    heads = await heads_from(get_by_id)("o", "n", [mid, missing], ch="ch", strong=True)
    assert heads == {mid: "head"}
    want = {"org": "o", "namespace": "n", "ch": "ch", "scope": WHOLE_NAMESPACE, "strong": True}
    assert calls == [(mid, want), (missing, want)]


async def test_no_uuid_to_read_sends_no_statement() -> None:
    ch = _Memory([])
    assert await reads.heads_by_ids("o", "n", ["", "x"], ch=ch, strong=True) == {}
    assert ch.statements == []


async def test_ids_that_locate_no_key_send_only_the_locating_read() -> None:
    ch = _Memory([])
    assert await reads.heads_by_ids("o", "n", _ids(3), ch=ch) == {}
    assert len(ch.statements) == 1


async def test_writing_versions_of_ten_rows_reads_them_in_two_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = _ids(10)
    ch = _Memory([_row(mid, f"k{i}", 1) for i, mid in enumerate(ids)])
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], read: Any, **_: Any) -> int:
        assert [r.memory_id for r in read] == ids
        written.extend(rows)
        return len(rows)

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    n = await lifecycle.write_versions_by_ids(
        "o", ids, lambda row: {"status": "active"}, namespace="n", ch=ch, strong=True
    )
    assert n == 10 and [r["memory_id"] for r in written] == ids
    assert all(r["version"] > 1 for r in written)
    assert len(ch.statements) == 2


@pytest.mark.parametrize("guard_index", [0, 1], ids=["winner", "loser"])
@pytest.mark.parametrize("failure", ["missing", "mismatched"])
async def test_reviewed_heads_that_are_stale_or_missing_write_nothing(
    monkeypatch: pytest.MonkeyPatch, guard_index: int, failure: str
) -> None:
    winner, loser = _ids(2)
    ids = [winner, loser]
    rows = [_row(mid, f"k{i}", 1, content_sha256="reviewed") for i, mid in enumerate(ids)]
    if failure == "missing":
        rows.pop(guard_index)
    else:
        rows[guard_index]["content_sha256"] = "changed"
    ch = _Memory(rows)

    async def unexpected_write(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("stale heads must not be written")

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", unexpected_write)
    assert (
        await lifecycle.write_versions_by_ids(
            "o",
            [loser],
            lambda row: {"status": "deleted"},
            namespace="n",
            ch=ch,
            guard_sha256={winner: "reviewed", loser: "reviewed"},
            exact=True,
            whole=True,
        )
        == 0
    )


async def test_reviewed_heads_still_propagate_transient_admission_contention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    winner, loser = _ids(2)
    ch = _Memory(
        [_row(mid, f"k{i}", 1, content_sha256="reviewed") for i, mid in enumerate([winner, loser])]
    )

    async def contended(*args: Any, **kwargs: Any) -> None:
        raise pg_memory.AdmissionContendedError("head changed during admission")

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", contended)
    with pytest.raises(pg_memory.AdmissionContendedError):
        await lifecycle.write_versions_by_ids(
            "o",
            [loser],
            lambda row: {"status": "deleted"},
            namespace="n",
            ch=ch,
            guard_sha256={winner: "reviewed", loser: "reviewed"},
            exact=True,
            whole=True,
        )


@pytest.mark.parametrize("protected_index", [0, 1], ids=["winner", "loser"])
async def test_a_protected_head_prevents_the_whole_settlement_write(
    monkeypatch: pytest.MonkeyPatch, protected_index: int
) -> None:
    winner, loser = _ids(2)
    ids = [winner, loser]
    rows = [_row(mid, f"k{i}", 1, content_sha256="reviewed") for i, mid in enumerate(ids)]
    rows[protected_index]["sensitivity"] = "high"
    ch = _Memory(rows)

    async def unexpected_write(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a protected head must prevent the whole write")

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", unexpected_write)
    assert (
        await lifecycle.write_versions_by_ids(
            "o",
            ids,
            lambda row: {"status": "active"},
            namespace="n",
            ch=ch,
            skip=lambda row: row.sensitivity == "high",
            guard_sha256={winner: "reviewed", loser: "reviewed"},
            exact=True,
            whole=True,
        )
        == 0
    )


async def test_marking_ten_peers_conflicted_reads_heads_in_six_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    new, *peers = _ids(11)
    ch = _Memory([_row(mid, f"k{i}", 1) for i, mid in enumerate([new, *peers])])
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], read: Any, **_: Any) -> int:
        written.extend(rows)
        return len(rows)

    async def mirrored(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(lifecycle, "_default_client", lambda: ch)
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    monkeypatch.setattr(lifecycle, "_mirror_statuses", mirrored)
    landed = await conflicts.mark_peers_conflicted(
        org="o", namespace="n", new_memory_id=new, peer_ids=peers
    )
    assert landed == "conflict"
    # The peers, read once to judge them and once to write them, and the new row.
    assert len(ch.statements) == 6
    assert [(r["memory_id"], r["status"]) for r in written] == [
        (mid, "conflicted") for mid in [new, *peers]
    ]
    assert written[0]["conflict_with"] == peers
    assert all(r["conflict_with"] == [new] for r in written[1:])


async def test_an_id_given_in_two_spellings_is_written_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid, missing = _ids(2)
    ch = _Memory([_row(mid, "k", 1)])
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], read: Any, **_: Any) -> int:
        written.extend(rows)
        return len(rows)

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    given = [mid.upper(), mid]
    assert (
        await lifecycle.write_versions_by_ids("o", given, lambda row: {}, namespace="n", ch=ch) == 1
    )
    assert [r["memory_id"] for r in written] == [mid]
    written.clear()
    assert (
        await lifecycle.write_versions_by_ids(
            "o", [*given, missing], lambda row: {}, namespace="n", ch=ch, whole=True
        )
        == 0
    )
    assert written == []
