"""The codec setting rides on the SETTINGS fragment only when
the server knows it, so a pre-26.7 ClickHouse never sees an unknown name."""

from __future__ import annotations

import asyncio
import struct

import pytest

from server.core.vectors import quantized_setting
from server.core.vectors import search_settings as search_sql
from server.settings import settings
from tests.unit import clickhouse_local

_NAME = "vector_search_use_quantized_codes"


@pytest.fixture(autouse=True)
def _reset_probe():
    quantized_setting.set_quantized_codes_supported(None)
    yield
    quantized_setting.set_quantized_codes_supported(None)


def test_unprobed_server_gets_no_codec_setting() -> None:
    assert search_sql.vector_search_settings(limit=60) == ""


def test_probed_support_adds_the_setting_once_after_the_multiplier(monkeypatch) -> None:
    quantized_setting.set_quantized_codes_supported(True)
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    frag = search_sql.vector_search_settings(limit=60, fetch_multiplier=3.0)
    assert frag == f"SETTINGS vector_search_index_fetch_multiplier = 3.0, {_NAME} = 1"


def test_quantized_reads_use_their_own_smaller_multiplier(monkeypatch) -> None:
    """The codes-first scan keeps LIMIT x the codes multiplier; with codes off
    the read carries no settings; an explicit caller value still wins."""
    quantized_setting.set_quantized_codes_supported(True)
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    monkeypatch.setattr(settings, "vector_search_quantized_fetch_multiplier", 3.0)
    assert "vector_search_index_fetch_multiplier = 3.0" in search_sql.vector_search_settings(
        limit=60
    )
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    assert search_sql.vector_search_settings(limit=60) == ""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    assert "vector_search_index_fetch_multiplier = 7.0" in search_sql.vector_search_settings(
        limit=60, fetch_multiplier=7.0
    )


def _rescored(limit: int, multiplier: float) -> int:
    """The rows ClickHouse rescores at LIMIT x `multiplier`: it holds the multiplier as a
    Float32 and truncates the product."""
    (as_float32,) = struct.unpack("f", struct.pack("f", multiplier))
    return int(limit * as_float32)


def test_a_short_limit_shortlists_at_least_the_floor(settings_override) -> None:
    """A codes-first read rescores max(LIMIT x multiplier, the floor) rows: LIMIT 10 at
    x4 would rescore 40, too few to keep the exact top hits."""
    quantized_setting.set_quantized_codes_supported(True)
    settings_override(vector_search_quantized_codes=True, vector_search_quantized_min_shortlist=90)
    frag = search_sql.vector_search_settings(limit=10, fetch_multiplier=4.0)
    assert frag == f"SETTINGS vector_search_index_fetch_multiplier = 9.05, {_NAME} = 1"
    assert "multiplier = 4.0," in search_sql.vector_search_settings(limit=50, fetch_multiplier=4.0)
    assert search_sql.shortlist_multiplier(0, 3.0) == 90.5
    # 39 x (90 / 39) and 50 x 1.8 shortlist 89 rows in ClickHouse; LIMIT 1 at a floor of
    # 1000 sends 1000, ClickHouse's largest multiplier
    for floor in (1, 90, 1000):
        settings_override(vector_search_quantized_min_shortlist=floor)
        for limit in range(1, floor + 1):
            for multiplier in (1.0, 1.8):
                sent = search_sql.shortlist_multiplier(limit, multiplier)
                assert sent <= 1000.0
                rows = max(floor, _rescored(limit, multiplier))
                assert _rescored(limit, sent) == rows, (floor, limit, multiplier)
    settings_override(vector_search_quantized_min_shortlist=0)
    assert search_sql.shortlist_multiplier(10, 4.0) == 4.0


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_clickhouse_plans_the_floor_at_every_short_limit(settings_override) -> None:
    """The shortlist size in ClickHouse's own plan of the coded read, at every LIMIT up
    to the floor and where LIMIT x multiplier lands on the floor."""
    quantized_setting.set_quantized_codes_supported(True)
    settings_override(vector_search_quantized_codes=True, vector_search_quantized_min_shortlist=90)
    reads = [(limit, 1.0) for limit in range(1, 91)] + [(50, 1.8), (30, 3.0)]
    explains = [
        "EXPLAIN actions = 1 SELECT memory_key FROM loom.memory_embeddings"
        f" ORDER BY cosineDistance(embedding, {{q:Array(Float32)}}) ASC LIMIT {limit} "
        + search_sql.vector_search_settings(limit=limit, fetch_multiplier=multiplier)
        for limit, multiplier in reads
    ]
    row = (
        "INSERT INTO loom.memory_embeddings (org, namespace, memory_key, embedding,"
        f" memory_key_embedding) VALUES ('o', 'ns', 'k', {clickhouse_local.VECTOR},"
        f" {clickhouse_local.VECTOR})"
    )
    # run() formats the last statement; the others print the same JSON lines
    *first, last = explains
    setup = [*clickhouse_local.EMBEDDINGS, row, *(e + " FORMAT JSONEachRow" for e in first)]
    plan = [line["explain"] for line in clickhouse_local.run(setup, last, {"q": [0.1] * 3072})]
    shortlists = [
        int(plan[i + 1].split()[-1])
        for i, line in enumerate(plan)
        if "(quantized shortlist limit)" in line
    ]
    assert shortlists == [90] * 92


def test_default_is_on_but_gated_by_the_replica_probe() -> None:
    """On by default (every vector table is coded); a mixed 26.7/26.6
    cluster's failure is prevented by the per-replica probe,
    which keeps the name off the fragment until every replica knows it."""
    assert settings.vector_search_quantized_codes is True
    quantized_setting.set_quantized_codes_supported(False)
    assert _NAME not in search_sql.vector_search_settings(limit=60)
    quantized_setting.set_quantized_codes_supported(True)
    assert _NAME in search_sql.vector_search_settings(limit=60)


class _CH:
    """Answers the clusterAllReplicas probe with (replicas, with_setting), or
    raises on it so the local system.settings fallback runs."""

    def __init__(
        self,
        replicas: int | None = None,
        with_setting: int = 0,
        local_rows=None,
        cluster_error: Exception | None = None,
        local_error: Exception | None = None,
    ) -> None:
        self.replicas, self.with_setting = replicas, with_setting
        self.local_rows, self.cluster_error, self.local_error = (
            local_rows or [],
            cluster_error,
            local_error,
        )
        self.calls: list[str] = []

    async def query_all(self, sql, params=None):
        self.calls.append(sql)
        assert params == {"n": _NAME}
        if "clusterAllReplicas" in sql:
            if self.cluster_error:
                raise self.cluster_error
            return [{"replicas": self.replicas, "with_setting": self.with_setting}]
        if self.local_error:
            raise self.local_error
        return self.local_rows


def _probe(ch: _CH) -> bool:
    return asyncio.run(quantized_setting.probe_vector_search_settings(ch))


def test_probe_needs_every_replica_to_know_the_setting() -> None:
    assert _probe(_CH(replicas=3, with_setting=3)) is True
    assert quantized_setting.quantized_codes_supported() is True


def test_probe_mixed_cluster_stays_off() -> None:
    """Two replicas on 26.7, one on 26.6: unsupported."""
    ch = _CH(replicas=3, with_setting=2)
    assert _probe(ch) is False
    assert not quantized_setting.quantized_codes_supported()
    assert len(ch.calls) == 1, "a mixed answer is final; no local fallback"


def test_probe_falls_back_to_the_local_server_without_a_cluster() -> None:
    ch = _CH(
        cluster_error=RuntimeError("Requested cluster 'default' not found"),
        local_rows=[{"name": _NAME}],
    )
    assert _probe(ch) is True
    assert "system.settings" in ch.calls[1] and "clusterAllReplicas" not in ch.calls[1]
    ch = _CH(cluster_error=RuntimeError("x"), local_rows=[])
    assert _probe(ch) is False


def test_probe_on_error_stays_unsupported() -> None:
    assert _probe(_CH(cluster_error=RuntimeError("x"), local_error=RuntimeError("y"))) is False
    assert not quantized_setting.quantized_codes_supported()
    assert _probe(_CH(replicas=0, with_setting=0)) is False
