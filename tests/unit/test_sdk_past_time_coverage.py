"""A request that asks an op for another time is answered with a coverage block, or the
client raises: a server that did not read the time field served today's state."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom import PastTimeNotAnswered
from loom.ops import PAST_TIME_OPS
from loom.transport import Transport

COVERAGE = {"clock": "record", "complete": True, "summary": "As recorded."}


def _post(op: str, payload: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    async def call() -> dict[str, Any]:
        t = Transport("http://loom.test", retry={"max_attempts": 1})
        t._client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, json=answer, headers={"X-Request-Id": "rid-1"})
            ),
            base_url="http://loom.test",
        )
        try:
            return await t.post(f"/v1/{op}", payload)
        finally:
            await t.close()

    return asyncio.run(call())


@pytest.mark.parametrize(
    ("op", "field", "value"),
    [
        ("memory.get", "known_as_of", "2030-01-01T00:00:00Z"),
        ("memory.get", "as_of", "2030-01-01T00:00:00Z"),
        ("memory.get", "version", 7),
        ("memory.get_by_id", "known_as_of", "2030-01-01T00:00:00Z"),
        ("memory.bulk_get", "as_of", "2030-01-01T00:00:00Z"),
        ("memory.search", "known_as_of", "2030-01-01T00:00:00Z"),
        ("memory.search", "as_of", "2030-01-01T00:00:00Z"),
        ("memory.ask", "known_as_of", "2030-01-01T00:00:00Z"),
        ("search.query", "as_of", "2030-01-01T00:00:00Z"),
        ("knowledge.search", "known_as_of", "2030-01-01T00:00:00Z"),
        ("knowledge.get", "known_as_of", "2030-01-01T00:00:00Z"),
        ("knowledge.get", "revision", 2),
    ],
)
def test_client_raises_when_coverage_missing(op: str, field: str, value: Any) -> None:
    """An older build serves today's row for a request with a time field and names the
    field in `ignored_args`. The client does not hand that answer to the caller."""
    today = {"found": True, "value": "today's text", "ignored_args": [field]}
    with pytest.raises(PastTimeNotAnswered) as raised:
        _post(op, {"memory_key": "k", field: value}, today)
    assert raised.value.fields == (field,)
    assert raised.value.request_id == "rid-1"
    assert raised.value.retryable is True and raised.value.category == "dependency"
    assert field in str(raised.value) and "coverage" in str(raised.value)


def test_knowledge_get_is_checked_by_its_history_block() -> None:
    """`knowledge.get` answers `coverage` on every read: how much of the text came back.
    Its past-time block is `history_coverage`. Fails when the client takes the first for
    the second and returns today's document."""
    asked = {"source_uri": "doc://a", "known_as_of": "2030-01-01T00:00:00Z"}
    today = {"found": True, "content": "today's text", "coverage": {"complete": True}}
    with pytest.raises(PastTimeNotAnswered):
        _post("knowledge.get", asked, today)
    then = {**today, "history_coverage": COVERAGE}
    assert _post("knowledge.get", asked, then) == then


def test_a_present_time_block_does_not_answer_a_time_field() -> None:
    """`search.query` answers a coverage block on every request. Fails when the client
    takes a block without `clock` for the answer at the time it asked."""
    present = {"memory": {"results": []}, "coverage": {"complete": True, "summary": "x"}}
    with pytest.raises(PastTimeNotAnswered) as raised:
        _post("search.query", {"query": "q", "known_as_of": "2030-01-01T00:00:00Z"}, present)
    assert raised.value.fields == ("known_as_of",)
    then = {**present, "coverage": COVERAGE}
    assert _post("search.query", {"query": "q", "known_as_of": "2030-01-01T00:00:00Z"}, then)
    assert _post("search.query", {"query": "q"}, present) == present


def test_an_answer_with_coverage_is_returned() -> None:
    answer = {"found": False, "verdict": "no_recorded_assertion", "coverage": COVERAGE}
    asked = {"memory_key": "k", "known_as_of": "2030-01-01T00:00:00Z"}
    assert _post("memory.get", asked, answer) == answer


@pytest.mark.parametrize(
    ("op", "payload"),
    [
        # no time field: today's read carries no coverage
        ("memory.get", {"memory_key": "k"}),
        ("memory.get", {"memory_key": "k", "known_as_of": None, "version": None}),
        ("memory.list", {"prefix": "k"}),
        ("memory.search", {"query": "q"}),
        # an op whose answer has no coverage block keeps its `as_of`
        ("memory.search_trace", {"query": "q", "as_of": "2030-01-01T00:00:00Z"}),
    ],
)
def test_op_without_coverage_does_not_raise(op: str, payload: dict[str, Any]) -> None:
    assert _post(op, payload, {"found": True}) == {"found": True}


def test_the_table_lists_the_ops_whose_answer_carries_the_block() -> None:
    """The block is found by its type: `code.search` and `code.grep` answer a field
    named `coverage` of another type and are not checked, and `knowledge.get` is checked
    by `history_coverage`. Its `revision` asks for another state as a time does."""
    from scripts.codegen.common import past_time_ops

    assert past_time_ops() == PAST_TIME_OPS
    assert PAST_TIME_OPS == {
        "memory.ask": (("known_as_of", "as_of"), "coverage"),
        "memory.search": (("known_as_of", "as_of"), "coverage"),
        "search.query": (("known_as_of", "as_of"), "coverage"),
        "memory.bulk_get": (("known_as_of", "as_of"), "coverage"),
        "memory.get": (("known_as_of", "as_of", "version"), "coverage"),
        "memory.get_by_id": (("known_as_of", "as_of"), "coverage"),
        "memory.list": (("known_as_of", "as_of"), "coverage"),
        "namespace.history_coverage": (("known_as_of", "as_of"), "coverage"),
        "namespace.guide_get": (("known_as_of",), "coverage"),
        "skill.get": (("known_as_of",), "coverage"),
        "knowledge.get": (("known_as_of", "revision"), "history_coverage"),
        "knowledge.search": (("known_as_of",), "coverage"),
        "memory.record.query": (("known_as_of", "as_of"), "coverage"),
        "memory.definitions.list": (("known_as_of",), "coverage"),
        "facts.list": (("as_of",), "coverage"),
        "facts.related": (("as_of",), "coverage"),
        "facts.traverse": (("as_of",), "coverage"),
        "facts.path": (("as_of",), "coverage"),
    }


def _java_table(source: str) -> dict[str, tuple[str, ...]]:
    """`PAST_TIME_OPS` of the Java client: `Map.entry("op", List.of("field", ...))` entries
    of one `Map.ofEntries`."""
    table = re.search(r"PAST_TIME_OPS\s*=\s*Map\.ofEntries\((.*?)\);", source, re.S)
    assert table is not None, "the Java client has no PAST_TIME_OPS table"
    pairs = re.findall(r'"([^"]+)",\s*List\.of\(([^)]*)\)', table.group(1))
    return {op: tuple(re.findall(r'"([^"]+)"', fields)) for op, fields in pairs}


def _dotnet_table(source: str) -> dict[str, tuple[str, ...]]:
    """`PastTimeOps` of the .NET client: `["op"] = new[] { "field", ... }` entries."""
    table = re.search(r"PastTimeOps\s*=\s*new\(\)\s*\{(.*?)\};", source, re.S)
    assert table is not None, "the .NET client has no PastTimeOps table"
    entries = re.findall(r'\["([^"]+)"\]\s*=\s*new\[\]\s*\{([^}]*)\}', table.group(1))
    return {op: tuple(re.findall(r'"([^"]+)"', fields)) for op, fields in entries}


@pytest.mark.parametrize(
    ("path", "table", "reads_block"),
    [
        (
            "sdk/java/src/main/java/com/clickhouse/loom/LoomClient.java",
            _java_table,
            'answer.path("{block}")',
        ),
        (
            "sdk/dotnet/src/ClickHouse.Loom/LoomClient.cs",
            _dotnet_table,
            'answer.TryGetProperty("{block}"',
        ),
    ],
)
def test_the_hand_kept_tables_match_the_generated_one(
    path: str, table: Callable[[str], dict[str, tuple[str, ...]]], reads_block: str
) -> None:
    """The Java and .NET clients keep the table by hand, where the other clients read a
    generated one. Each lists the ops and the fields of `past_time_ops()` and no other,
    and reads the block under its name: an op that gains the block fails here until both
    clients check it."""
    from scripts.codegen.common import past_time_ops
    from server.core.paths import REPO_ROOT

    source = (REPO_ROOT / path).read_text()
    generated = past_time_ops()
    assert table(source) == {op: fields for op, (fields, _) in generated.items()}
    for block in {block for _, block in generated.values()}:
        assert reads_block.format(block=block) in source
