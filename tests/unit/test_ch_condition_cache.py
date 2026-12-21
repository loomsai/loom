"""The query condition cache guard in server/core/ch.py: every Loom connection
runs with the cache off when any replica predates ClickHouse's condition-cache fixes (26.12)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

# The conftest stubs it for fake clients; this file tests the real one.
from server.core.ch import _turn_off_unsafe_condition_cache as _real_cache_guard
from server.core.ch import condition_cache_unsafe


@pytest.mark.parametrize(
    "version",
    ["26.8.67.13", "26.9.18.11", "26.10.33.35", "26.11.22.26"],
)
def test_the_condition_cache_is_unsafe_below_26_12(version: str) -> None:
    assert condition_cache_unsafe(version)


@pytest.mark.parametrize("version", ["26.12.1.1", "27.1.1.1"])
def test_the_condition_cache_is_safe_from_26_12(version: str) -> None:
    assert not condition_cache_unsafe(version)


@pytest.mark.parametrize(
    ("replicas", "turned_off"),
    [
        (["26.12.1.1", "26.11.22.26", "27.1.1.1"], True),
        (["26.11.22.26"], True),
        (["26.12.1.1"], False),
        (None, True),
    ],
)
@pytest.mark.asyncio
async def test_a_connection_turns_the_condition_cache_off_when_any_replica_is_old(
    replicas: list[str] | None, turned_off: bool
) -> None:
    class _Client:
        def __init__(self) -> None:
            self.settings: dict[str, object] = {}
            self.tags: set[object] = set()

        async def query(self, sql: str, settings: dict[str, object]) -> SimpleNamespace:
            self.tags.add(settings.get("log_comment"))
            if "clusterAllReplicas" in sql:
                if replicas is None:
                    raise RuntimeError("Code: 701. Requested cluster 'default' not found")
                return SimpleNamespace(result_rows=[(v,) for v in replicas])
            return SimpleNamespace(result_rows=[("26.11.22.26",)])

        def set_client_setting(self, key: str, value: object) -> None:
            self.settings[key] = value

    client = _Client()
    await _real_cache_guard(client)  # type: ignore[arg-type]
    assert (client.settings == {"use_query_condition_cache": 0}) is turned_off
    assert client.tags == {"ch.condition_cache_probe"}
