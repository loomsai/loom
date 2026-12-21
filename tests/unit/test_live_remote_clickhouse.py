"""Statements on a registered target are read raw and parsed on the event loop: never
through the driver's native query path."""

from __future__ import annotations

from typing import Any

from server.live.store import remote_clickhouse


class _Client:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.calls: list[dict[str, Any]] = []

    async def raw_query(self, sql: str, **kwargs: Any) -> bytes:
        self.calls.append({"sql": sql, **kwargs})
        return self.body

    async def query(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("client.query parses in the loop's default executor")


async def test_query_reads_json_each_row_raw() -> None:
    client = _Client(b'{"v":"25.8"}\n{"v":"25.9"}\n')
    rows = await remote_clickhouse.query(
        client,
        "SELECT version() AS v",
        {"x": 1},
        settings={"max_execution_time": 5},
        headers={"traceparent": "00-a-b-01"},
    )
    assert rows == [{"v": "25.8"}, {"v": "25.9"}]
    assert client.calls == [
        {
            "sql": "SELECT version() AS v",
            "parameters": {"x": 1},
            "settings": {"max_execution_time": 5},
            "fmt": "JSONEachRow",
            "transport_settings": {"traceparent": "00-a-b-01"},
        }
    ]


async def test_columns_reads_the_two_header_lines() -> None:
    client = _Client(b'["day","n"]\n["Date","UInt64"]\n["2026-01-01",3]\n')
    assert await remote_clickhouse.columns(client, "SELECT day, n FROM t") == [
        ("day", "Date"),
        ("n", "UInt64"),
    ]
    assert client.calls[0]["fmt"] == "JSONCompactEachRowWithNamesAndTypes"
