"""memory.link refuses an edge whose two ends are one key, before any read or write, with
422 SELF_LINK, and counts the refusal; a re-point whose successor is the edge's `from_key`
is refused the same way. A tombstone of such an edge is accepted, so a self link stored
before the refusal can still be retracted. A link between two keys is written as before,
and its tombstone answers how many other authors still hold the edge."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from server.core.errors import SelfLinkError, ValidationError
from server.memory.api.models_graph import MemoryLinkInput


class _FakeCH:
    """Keeps the edge rows inserted; `other` answers the count of other live authors."""

    def __init__(self, *, reads: bool = True, other: int = 0) -> None:
        self.rows: list[dict[str, Any]] = []
        self.sql: list[str] = []
        self.reads = reads
        self.other = other

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        assert table == "loom.operator_edges"
        self.rows.extend(rows)

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if not self.reads:
            pytest.fail(f"a refused link reads nothing: {sql}")
        self.sql.append(sql)
        return [{"n": self.other}] if "count() AS n" in sql else []


def _link(fake: _FakeCH, **kw: Any) -> Any:
    from server.memory.app import ops

    base: dict[str, Any] = {"org": "o", "namespace": "n", "from_key": "a", "to_key": "b"}
    base.update(kw)
    with patch("server.core.ch.get_client", return_value=fake):
        return asyncio.run(ops.handle_memory_link(MemoryLinkInput(**base)))


def _refused(**kw: Any) -> tuple[SelfLinkError, list[dict[str, int]]]:
    from server.memory.app import ops

    counted: list[dict[str, int]] = []

    async def no_write(*rows: dict[str, Any]) -> None:
        pytest.fail("a refused link writes nothing")

    with (
        patch.object(ops, "link_edge", no_write),
        patch.object(ops.metrics, "record_links_refused", counted.append),
        pytest.raises(SelfLinkError) as e,
    ):
        _link(_FakeCH(reads=False), **kw)
    return e.value, counted


@pytest.mark.parametrize(
    "kw",
    [
        {"from_key": "a", "to_key": "a"},
        {"from_key": "a", "to_key": "a", "relation": "depends_on"},
        {"from_key": "a", "to_key": "a", "relation": "contradicts"},
        {"from_key": "a", "to_key": "a", "relation": "supports"},
    ],
    ids=["related_to", "watched", "contradicts", "evidence"],
)
def test_equal_ends_are_refused_before_any_read_or_write(kw: dict[str, Any]) -> None:
    err, counted = _refused(**kw)
    assert err.status_code == 422 and err.code == "SELF_LINK"
    assert isinstance(err, ValidationError) and err.extra["field"] == "to_key"
    assert counted == [{"self_link": 1}]


def test_a_reaffirm_with_equal_ends_is_refused_before_any_read() -> None:
    err, _ = _refused(from_key="a", to_key="a", relation="depends_on", reaffirm=True)
    assert err.extra["field"] == "to_key"


def test_a_repoint_whose_successor_is_the_from_key_is_refused() -> None:
    err, counted = _refused(relation="depends_on", reaffirm=True, successor_key="a")
    assert err.code == "SELF_LINK" and err.extra["field"] == "successor_key"
    assert counted == [{"self_link": 1}]


def test_a_tombstone_with_equal_ends_is_accepted() -> None:
    fake = _FakeCH()
    out = _link(fake, from_key="a", to_key="a", tombstone=True)
    assert out.linked is False and out.other_authors == 0
    (row,) = fake.rows
    assert (row["from_key"], row["to_key"]) == ("a", "a") and row["tombstoned_at"] is not None


def test_a_tombstone_answers_the_other_authors_still_holding_the_edge() -> None:
    fake = _FakeCH(other=2)
    out = _link(fake, relation="supports", tombstone=True)
    assert out.linked is False and out.other_authors == 2
    assert any("author != {a:String}" in s for s in fake.sql)


def test_a_watched_tombstone_answers_the_other_authors_too() -> None:
    fake = _FakeCH(other=1)
    out = _link(fake, relation="depends_on", tombstone=True)
    assert out.linked is False and out.other_authors == 1


def test_a_link_answers_no_other_authors_and_reads_no_count() -> None:
    fake = _FakeCH(other=3)
    out = _link(fake, relation="supports")
    assert out.linked is True and out.other_authors == 0
    assert not any("count() AS n" in s for s in fake.sql)


def test_contradicts_between_two_keys_still_opens_the_conflict() -> None:
    from server.memory import store as memory_repo
    from server.memory.app import conflicts

    calls: list[dict[str, Any]] = []

    async def get_by_key(ident: Any, key: str, **kw: Any) -> Any:
        return SimpleNamespace(memory_id="id-" + key)

    async def mark(**kw: Any) -> str:
        calls.append(kw)
        return "conflict"

    with (
        patch.object(memory_repo, "get_by_key", get_by_key),
        patch.object(conflicts, "mark_peers_conflicted", mark),
    ):
        out = _link(_FakeCH(), relation="contradicts")
    assert out.conflict_opened is True
    assert calls == [{"org": "o", "new_memory_id": "id-a", "peer_ids": ["id-b"], "namespace": "n"}]
