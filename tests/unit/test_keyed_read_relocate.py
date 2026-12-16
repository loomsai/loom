"""A read of several keys returns a key that was written again between its two statements.

`get_many_by_keys` locates each key's head under FINAL and fetches the located rows by
`(memory_id, version)` without it. A write that lands after the locate, followed by a
merge that drops the located version, leaves the fetch one row short while the key is
live. `fetch_located` locates the keys the fetch left out again, a bounded number of
times, and the common read sends the two statements alone.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.store import Identity
from server.memory.store.relocate import RELOCATE_ROUNDS, fetch_located, missing_keys

_IDENT = Identity(org="o", namespace="n", agent="a", user_id="u", session_id="s")
_KEYS = ["a", "b", "c"]


def _mid(key: str) -> str:
    return f"00000000-0000-0000-0000-{ord(key):012x}"


def _located(key: str, version: int) -> dict[str, Any]:
    return {
        "memory_id": _mid(key),
        "version": version,
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "memory_key": key,
        "created_at": "2026-09-19 00:00:00",
    }


def _full(key: str, version: int) -> dict[str, Any]:
    return {
        **_located(key, version),
        "org": "o",
        "namespace": "n",
        "memory_type": "semantic",
        "value": f'{{"text": "{key}{version}"}}',
        "value_json": "",
        "confidence": 1.0,
        "pinned": False,
        "updated_at": None,
        "expires_at": None,
        "status": "active",
        "run_id": "-",
        "source_trace": "",
        "char_limit": 0,
        "tags": [],
        "entities": [],
        "content_sha256": "",
        "verified_by": None,
        "verified_at": None,
        "verified_sha256": None,
        "actor": "human:x",
        "source_class": "asserted",
    }


class _Table:
    """A table of one live version a key: the locate answers the heads of the keys it
    is asked for, the fetch the rows of the pairs it is asked for that the table still
    holds. `after_locate` runs once each locate has answered, before the fetch is sent."""

    def __init__(
        self, heads: dict[str, int], after_locate: Callable[[_Table], None] | None = None
    ) -> None:
        self.heads = dict(heads)
        self.after_locate = after_locate
        self.sqls: list[str] = []
        self.params: list[dict[str, Any]] = []

    def rewrite(self, key: str) -> None:
        """The key's next version, with the one before it merged away."""
        self.heads[key] += 1

    def delete(self, key: str) -> None:
        """A tombstone at the key's head: the locate leaves the key out."""
        del self.heads[key]

    def locate(self, keys: list[str]) -> list[dict[str, Any]]:
        rows = [_located(k, v) for k, v in self.heads.items() if k in keys]
        if self.after_locate is not None:
            self.after_locate(self)
        return rows

    def fetch(self, pairs: list[tuple[str, int]]) -> list[dict[str, Any]]:
        held = {(_mid(k), v): k for k, v in self.heads.items()}
        return [_full(held[p], p[1]) for p in pairs if p in held]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list:
        assert params is not None
        self.sqls.append(sql)
        self.params.append(params)
        if "FROM loom.memory FINAL" in sql:
            return self.locate(params["keys"])
        return self.fetch(params["pairs"])


def _once(change: Callable[[_Table], None]) -> Callable[[_Table], None]:
    """`change`, at the first locate alone."""
    done: list[bool] = []

    def after_locate(table: _Table) -> None:
        if not done:
            done.append(True)
            change(table)

    return after_locate


async def _read(table: _Table, located: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`fetch_located` over `table`, counting nothing itself: the table records calls."""

    async def fetch(heads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return await table.query_all(
            "fetch", {"pairs": [(h["memory_id"], h["version"]) for h in heads]}
        )

    async def relocate(keys: list[str]) -> list[dict[str, Any]]:
        return await table.query_all("FROM loom.memory FINAL", {"keys": keys})

    return await fetch_located(located, fetch=fetch, relocate=relocate)


def test_missing_keys_names_each_located_row_the_fetch_left_out_in_located_order() -> None:
    located = [_located("c", 3), _located("a", 1), _located("b", 2)]
    assert missing_keys(located, [_full("a", 1)]) == ["c", "b"]
    # A row of the same key at another version is not the located row.
    assert missing_keys(located, [_full("c", 4), _full("a", 1), _full("b", 2)]) == ["c"]
    assert missing_keys(located, [_full(k, v) for k, v in (("a", 1), ("b", 2), ("c", 3))]) == []


@pytest.mark.asyncio
async def test_a_fetch_that_returns_every_located_row_locates_nothing_again() -> None:
    """Fails when a read with no missing row sends a statement beyond its one fetch."""
    table = _Table({"a": 1, "b": 2})
    rows = await _read(table, table.locate(["a", "b"]))
    assert [(r["memory_key"], r["version"]) for r in rows] == [("a", 1), ("b", 2)]
    assert table.sqls == ["fetch"]


@pytest.mark.asyncio
async def test_a_key_the_fetch_left_out_is_located_again_and_fetched_at_its_new_version() -> None:
    """Fails when a key written again and merged between the two statements is missing
    from the answer, or when the re-locate names a key the fetch returned."""
    table = _Table({"a": 1, "b": 2, "c": 3})
    located = table.locate(_KEYS)
    table.rewrite("b")
    rows = await _read(table, located)
    assert sorted((r["memory_key"], r["version"]) for r in rows) == [("a", 1), ("b", 3), ("c", 3)]
    assert table.sqls == ["fetch", "FROM loom.memory FINAL", "fetch"]
    assert table.params[1] == {"keys": ["b"]}
    assert table.params[2] == {"pairs": [(_mid("b"), 3)]}


@pytest.mark.asyncio
async def test_a_key_deleted_between_the_statements_is_left_out_with_no_error() -> None:
    """Fails when a key whose head became a tombstone after the locate raises, or when
    a fetch of no pair is sent for it."""
    table = _Table({"a": 1, "b": 2})
    located = table.locate(["a", "b"])
    table.delete("b")
    rows = await _read(table, located)
    assert [(r["memory_key"], r["version"]) for r in rows] == [("a", 1)]
    assert table.sqls == ["fetch", "FROM loom.memory FINAL"]


@pytest.mark.asyncio
async def test_a_key_written_again_before_every_fetch_raises_the_retryable_error() -> None:
    """Fails when a key that moves on every round is silently left out of the answer, or
    when the read locates it more than `RELOCATE_ROUNDS` times."""
    table = _Table({"a": 1, "b": 2}, after_locate=lambda t: t.rewrite("b"))
    located = table.locate(["a", "b"])
    with pytest.raises(BackendUnavailableError) as refused:
        await _read(table, located)
    assert refused.value.status_code == 503 and refused.value.extra["retry_after_s"] == 1
    assert table.sqls.count("FROM loom.memory FINAL") == RELOCATE_ROUNDS == 3
    assert table.sqls.count("fetch") == 1 + RELOCATE_ROUNDS


@pytest.mark.asyncio
async def test_the_common_bulk_read_sends_its_locate_and_its_fetch_alone() -> None:
    """Fails when a bulk read whose fetch returns every located row costs a third
    statement."""
    table = _Table({"a": 1, "b": 2, "c": 3})
    rows = await memory_repo.get_many_by_keys(_IDENT, _KEYS, ch=table, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert [(r.memory_key, r.version) for r in rows] == [("a", 1), ("b", 2), ("c", 3)]
    locate, fetch = table.sqls
    assert "FROM loom.memory FINAL" in locate and "FINAL" not in fetch


@pytest.mark.asyncio
async def test_a_bulk_read_returns_a_key_rewritten_after_its_locate_at_the_new_version() -> None:
    """Fails when the bulk read returns two of three live keys, or the rewritten key out
    of the located order."""
    table = _Table({"a": 1, "b": 2, "c": 3}, after_locate=_once(lambda t: t.rewrite("b")))
    rows = await memory_repo.get_many_by_keys(_IDENT, _KEYS, ch=table, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert [(r.memory_key, r.version, r.value) for r in rows] == [
        ("a", 1, {"text": "a1"}),
        ("b", 3, {"text": "b3"}),
        ("c", 3, {"text": "c3"}),
    ]
    assert len(table.sqls) == 4


@pytest.mark.asyncio
async def test_a_bulk_read_leaves_out_a_key_deleted_after_its_locate() -> None:
    """Fails when a key deleted after the locate raises or stays in the answer, or when
    the read does not locate it again."""
    table = _Table({"a": 1, "b": 2, "c": 3}, after_locate=_once(lambda t: t.delete("b")))
    rows = await memory_repo.get_many_by_keys(_IDENT, _KEYS, ch=table, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert [(r.memory_key, r.version) for r in rows] == [("a", 1), ("c", 3)]
    # The locate, the short fetch, then the deleted key located again: no fetch of no pair.
    assert len(table.sqls) == 3 and table.params[2]["keys"] == ["b"]


@pytest.mark.asyncio
async def test_a_bulk_read_of_a_key_rewritten_on_every_round_raises() -> None:
    table = _Table({"a": 1, "b": 2}, after_locate=lambda t: t.rewrite("b"))
    with pytest.raises(BackendUnavailableError):
        await memory_repo.get_many_by_keys(_IDENT, ["a", "b"], ch=table, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("strong", [False, True])
async def test_the_relocate_is_the_first_locate_with_the_missing_keys_alone(strong: bool) -> None:
    """Fails when the re-locate is another statement than the first locate, so that an
    open axis, `one_per_key`, the scope or the sensitivity rule would read differently
    the second time, or when it is not sequentially consistent."""
    table = _Table({"a": 1, "b": 2, "c": 3}, after_locate=_once(lambda t: t.rewrite("c")))
    wide = Identity(org="o", namespace="n", agent="*")
    rows = await memory_repo.get_many_by_keys(
        wide,
        _KEYS,
        ch=table,  # type: ignore[arg-type]
        scope=WHOLE_NAMESPACE,
        strong=strong,
        exclude_high_sensitivity=True,
    )
    assert [(r.memory_key, r.version) for r in rows] == [("a", 1), ("b", 2), ("c", 4)]
    locate, fetch, relocate, refetch = table.sqls
    sequential = "SETTINGS select_sequential_consistency = 1"
    assert relocate.replace(sequential, "").rstrip() == locate.replace(sequential, "").rstrip()
    assert sequential in relocate and refetch == fetch
    assert "LIMIT 1 BY memory_key" in locate and "sensitivity != 'high'" in locate
    assert (sequential in locate) is strong
    assert table.params[2] == table.params[0] | {"keys": ["c"]}
    assert table.params[3]["pairs"] == [(_mid("c"), 4)]


class _Trailing(_Table):
    """A replica that trails the table: a locate without sequential consistency answers
    the heads as they were (`behind`), a sequentially consistent one the table's own.
    The first `current` plain locates land on a replica that holds every write."""

    def __init__(
        self,
        heads: dict[str, int],
        behind: dict[str, int],
        after_locate: Callable[[_Table], None] | None = None,
        current: int = 0,
    ) -> None:
        super().__init__(heads, after_locate)
        self.behind = behind
        self.current = current

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list:
        plain = "FROM loom.memory FINAL" in sql and "select_sequential_consistency" not in sql
        if plain and self.current:
            self.current -= 1
        elif plain:
            assert params is not None
            self.sqls.append(sql)
            self.params.append(params)
            return [_located(k, v) for k, v in self.behind.items() if k in params["keys"]]
        return await super().query_all(sql, params)


@pytest.mark.asyncio
async def test_the_relocate_reads_as_the_sequential_locate_that_named_the_rows() -> None:
    """Fails when the heads came from the sequentially consistent retry of a locate that
    answered fewer keys than asked for, and the re-locate goes back to the plain
    statement: a trailing replica then answers no head or an older one, and a live key is
    left out of the answer or returned at a version from before the caller's write."""
    table = _Trailing(
        {"a": 1, "b": 2, "c": 3},
        behind={"a": 1, "b": 1},
        after_locate=_once(lambda t: t.rewrite("c")),
    )
    rows = await memory_repo.get_many_by_keys(_IDENT, _KEYS, ch=table, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert [(r.memory_key, r.version) for r in rows] == [("a", 1), ("b", 2), ("c", 4)]
    plain, sequential, _, relocate, _ = table.sqls
    assert "select_sequential_consistency" not in plain
    assert relocate == sequential and table.params[3]["keys"] == ["c"]


@pytest.mark.asyncio
async def test_the_relocate_of_a_read_whose_plain_locate_named_every_key_is_sequential() -> None:
    """Fails when the plain locate ran on a replica that holds a write, the fetch came
    back short, and the re-locate goes back to a replica that trails: it names no head
    for the live key, which reads as deleted, and the read answers two of three keys."""
    table = _Trailing(
        {"a": 1, "b": 2, "c": 3},
        behind={"a": 1, "b": 2},
        after_locate=_once(lambda t: t.rewrite("c")),
        current=1,
    )
    rows = await memory_repo.get_many_by_keys(_IDENT, _KEYS, ch=table, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert [(r.memory_key, r.version) for r in rows] == [("a", 1), ("b", 2), ("c", 4)]
    plain, _, relocate, _ = table.sqls
    assert "select_sequential_consistency" not in plain
    assert "select_sequential_consistency" in relocate and table.params[2]["keys"] == ["c"]


@pytest.mark.asyncio
async def test_the_relocate_is_the_plain_locate_with_read_your_writes_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a deployment that turned read-your-writes off pays sequential
    consistency on a re-locate."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_read_your_writes", False)
    table = _Table({"a": 1, "b": 2, "c": 3}, after_locate=_once(lambda t: t.rewrite("c")))
    rows = await memory_repo.get_many_by_keys(_IDENT, _KEYS, ch=table, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert [(r.memory_key, r.version) for r in rows] == [("a", 1), ("b", 2), ("c", 4)]
    locate, _, relocate, _ = table.sqls
    assert relocate == locate and "select_sequential_consistency" not in relocate
