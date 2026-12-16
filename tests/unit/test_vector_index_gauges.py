"""The vector-index gauges read keys the OTel probe computes, the failed builds this
process wrote, and every replica's document reads and cache misses."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.observability import otel_probes
from server.settings import settings


def test_gauges_read_keys_the_probe_returns() -> None:
    """The three index gauges read keys `_probe_state` must compute, or they
    emit nothing (the invariant test's rule, applied to the index gauges)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    otel = (root / "server" / "observability" / "otel_probes.py").read_text()
    metrics = (root / "server" / "observability" / "metrics_gauges.py").read_text()
    for gauge, key in {
        "loom.vector_index.searches_total": "usearch_searches_total",
        "loom.vector_index.adds_total": "usearch_adds_total",
        "loom.vector_index.reads_indexed_ratio": "vector_reads_indexed_ratio",
    }.items():
        assert f'name="{gauge}"' in metrics
        assert f'_reading("{key}")' in metrics
        assert f"AS {key}" in otel
        assert f'"{key}":' in otel


class _QueryLog:
    """A probe client whose cluster read fails with `error` (None: it answers)."""

    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.sent: list[str] = []

    def query(self, sql: str, *_: object, **__: object) -> SimpleNamespace:
        self.sent.append(sql)
        if self.error and "clusterAllReplicas" in sql:
            raise RuntimeError(self.error)
        return SimpleNamespace(result_rows=[("ch-1", 40, 30), ("ch-2", 10, None)])


def _probe(monkeypatch: pytest.MonkeyPatch, client: _QueryLog, cluster: str) -> dict:
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    monkeypatch.setattr(settings, "ch_cluster", cluster)
    return otel_probes._probe_index_cache()


def test_the_document_cache_probe_reads_every_replica_and_names_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One series per ClickHouse replica: its document reads and their cache misses,
    a replica with no miss at 0."""
    client = _QueryLog()

    got = _probe(monkeypatch, client, "default")

    assert len(client.sent) == 1
    assert "FROM clusterAllReplicas('default', system.query_log)" in client.sent[0]
    assert "NOT startsWith(log_comment, 'worker.')" in client.sent[0]
    assert got == {
        "document_index_reads": [(40.0, {"replica": "ch-1"}), (10.0, {"replica": "ch-2"})],
        "document_index_cache_misses": [(30.0, {"replica": "ch-1"}), (0.0, {"replica": "ch-2"})],
    }


def test_a_server_without_the_cluster_reads_its_own_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no LOOM_CH_CLUSTER, or one the server does not know (code 701), the probe
    reads the connected server's log; any other failure is the probe's failure."""
    unknown = _QueryLog("Code: 701. DB::Exception: Requested cluster 'x' not found")
    assert _probe(monkeypatch, unknown, "x")
    assert ["clusterAllReplicas" in sql for sql in unknown.sent] == [True, False]
    assert "FROM system.query_log" in unknown.sent[1]

    local = _QueryLog()
    assert _probe(monkeypatch, local, "")
    assert ["clusterAllReplicas" in sql for sql in local.sent] == [False]

    with pytest.raises(RuntimeError, match="Code: 241"):
        _probe(monkeypatch, _QueryLog("Code: 241. DB::Exception: memory limit"), "default")


def test_the_failed_builds_gauge_exports_each_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.vectors.index import build
    from server.observability import metrics_gauges

    counts = {("chunk_vectors", "cache_too_small"): 2, ("chunk_vectors", "recall_check_failed"): 0}
    monkeypatch.setattr(build, "failed_builds", lambda: counts)
    made: dict[str, list] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list, **_: object) -> None:
            made[name] = callbacks

    metrics_gauges._register_store_gauges(_Meter(), lambda _key: lambda _options: [])
    (callback,) = made["loom.vector_index.failed_builds_total"]
    got = {(o.attributes["index"], o.attributes["reason"]): o.value for o in callback(None)}
    assert got == counts
