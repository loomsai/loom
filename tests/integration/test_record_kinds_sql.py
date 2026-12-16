"""The SQL twins of a row's kind state, run in ClickHouse over the cases the Python twins
are checked against (`tests/unit/kinds_rows.TAG_CASES`): a statement that filters or
reports by state answers as the served `kind_state` reads it.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from server.memory.domain import record_kinds
from tests.unit.kinds_rows import TAG_CASES

pytestmark = pytest.mark.asyncio

_ROW = "(SELECT {mt:String} AS memory_type, {tags:Array(String)} AS tags)"


@pytest.fixture
async def ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


async def _read(ch: Any, expression: str, memory_type: str, tags: list[str]) -> Any:
    row = await ch.query_one(
        f"SELECT {expression} AS v FROM {_ROW}", params={"mt": memory_type, "tags": tags}
    )
    assert row is not None
    return row["v"]


@pytest.mark.parametrize(("memory_type", "tags", "state", "cause"), TAG_CASES)
async def test_state_sql_matches_python_on_every_case(
    ch: Any, memory_type: str, tags: list[str], state: str, cause: str
) -> None:
    assert record_kinds.state_value(memory_type, tags) == state
    assert await _read(ch, record_kinds.state_sql(), memory_type, tags) == state


@pytest.mark.parametrize(("memory_type", "tags", "state", "cause"), TAG_CASES)
async def test_cause_sql_matches_python_on_every_case(
    ch: Any, memory_type: str, tags: list[str], state: str, cause: str
) -> None:
    assert record_kinds.cause_value(memory_type, tags) == cause
    assert await _read(ch, record_kinds.cause_sql(), memory_type, tags) == cause


async def test_not_current_sql_is_state_sql_not_empty(ch: Any) -> None:
    for memory_type, tags, state, _ in TAG_CASES:
        current = await _read(ch, record_kinds.NOT_CURRENT_SQL, memory_type, tags)
        assert bool(current) is (state != ""), (memory_type, tags)


async def test_an_aliased_twin_reads_the_aliased_row(ch: Any) -> None:
    memory_type, tags, state, cause = TAG_CASES[4]
    row = await ch.query_one(
        f"SELECT {record_kinds.state_sql('m')} AS s, {record_kinds.cause_sql('m')} AS c "
        f"FROM {_ROW} AS m",
        params={"mt": memory_type, "tags": tags},
    )
    assert row == {"s": state, "c": cause}
