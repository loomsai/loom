"""The statement that reads the text of ranked shared copies, run as real SQL on
clickhouse-local: it returns the first copies of the order asked that the history of
shared copies serves, so a copy it no longer holds, or one a redaction scrubbed, takes
no place."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import past_time as store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _version(key: str, version: int, value: str = '"the plan ships in May"') -> str:
    return (
        f"('o', 'ns', '{key}', '{value}', 'semantic', ['o/ns/a/u1/-/k'], 'human:pat',"
        f" now(), {version})"
    )


_ROWS = (
    "INSERT INTO loom.shared_versions (org, namespace, memory_key, value, memory_type,"
    " promoted_from, promoted_by, reversible_until, version) VALUES "
    + ", ".join(
        [
            _version("a", 300),
            _version("b", 300, REDACTED_VALUE),
            _version("c", 300),
            _version("c", 400, '"a later text"'),
            _version("d", 300),
            _version("e", 300),
        ]
    )
)
# In rank order: `b` is scrubbed and the history holds no row of `gone`.
_RANKED = [("d", 300), ("b", 300), ("gone", 300), ("a", 300), ("c", 300), ("e", 300)]


class _Counting(LocalCH):
    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[list[tuple[str, int]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append(list((params or {})["pairs"]))
        return await super().query_all(sql, params)


async def test_the_first_copies_the_history_serves_are_read_in_the_order_asked() -> None:
    """Three of six ranked copies are asked for: the scrubbed copy and the one the
    history no longer holds are passed, and the copies after them take their places,
    in rank order, each whole and at the version asked. Fails when a pair the statement
    passes takes one of the three places: fewer rows come back."""
    ch = _Counting(ddl("shared_versions"), _ROWS)
    rows = await store.shared_rows("o", "ns", _RANKED, 3, ch=ch)
    assert list(rows) == [("d", 300), ("a", 300), ("c", 300)]
    assert rows["c", 300]["value"] == '"the plan ships in May"'
    assert rows["c", 300]["promoted_by"] == "human:pat"
    assert rows["c", 300]["promoted_from"] == ["o/ns/a/u1/-/k"]
    assert ch.sent == [_RANKED]
    every = await store.shared_rows("o", "ns", _RANKED, 10, ch=ch)
    assert list(every) == [("d", 300), ("a", 300), ("c", 300), ("e", 300)]
    assert await store.shared_rows("o", "ns", [], 3, ch=ch) == {}


async def test_the_pairs_are_read_a_slice_at_a_time_until_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pairs that fill more than one parameter are bound in rank order, and a slice is
    not sent once the rows asked for are read."""
    monkeypatch.setattr(
        store, "chunks", lambda pairs: (pairs[at : at + 2] for at in range(0, len(pairs), 2))
    )
    ch = _Counting(ddl("shared_versions"), _ROWS)
    assert list(await store.shared_rows("o", "ns", _RANKED, 3, ch=ch)) == [
        ("d", 300),
        ("a", 300),
        ("c", 300),
    ]
    assert len(ch.sent) == 3
    ch.sent.clear()
    assert list(await store.shared_rows("o", "ns", _RANKED, 2, ch=ch)) == [("d", 300), ("a", 300)]
    assert ch.sent == [_RANKED[:2], _RANKED[2:4]]
