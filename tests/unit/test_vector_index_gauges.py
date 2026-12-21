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

    counts = {
        ("chunk_vectors", "recall_check_failed"): 2,
        ("memory_vectors", "recall_check_failed"): 0,
    }
    monkeypatch.setattr(build, "failed_builds", lambda: counts)
    made: dict[str, list] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list, **_: object) -> None:
            made[name] = callbacks

    metrics_gauges._register_store_gauges(_Meter(), lambda _key: lambda _options: [])
    (callback,) = made["loom.vector_index.failed_builds_total"]
    got = {(o.attributes["index"], o.attributes["reason"]): o.value for o in callback(None)}
    assert got == counts


def _gauges() -> dict[str, list]:
    from server.observability import metrics_gauges

    made: dict[str, list] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list, **_: object) -> None:
            made[name] = callbacks

    metrics_gauges._register_store_gauges(_Meter(), lambda _key: lambda _options: [])
    return made


def _read(made: dict[str, list], name: str) -> dict[tuple[str, ...], float]:
    (callback,) = made[name]
    return {tuple(sorted((o.attributes or {}).items())): o.value for o in callback(None)}


@pytest.fixture
def levels():
    from server.core.vectors.index import budget

    budget.reset_levels()
    yield budget
    budget.reset_levels()


def test_the_budget_gauges_export_what_the_last_pass_read(levels) -> None:
    """The budget and the used bytes from the latest pass, with no org label; each
    index's loaded bytes and waiting builds by state; nothing from a process whose
    build passes stopped or never ran here."""
    made = _gauges()
    assert _read(made, "loom.vector_index.budget_bytes") == {}
    assert _read(made, "loom.vector_index.builds_waiting") == {}

    import time

    now = time.monotonic()
    stale = now - levels.LEVELS_FRESH_SECONDS - 1
    levels.record_levels(
        "chunk_vectors", levels.Levels(limit=800, used=500, loaded=300, queued=2, held=1, at=stale)
    )
    # A process whose worker moved elsewhere stops reporting.
    assert _read(made, "loom.vector_index.budget_bytes") == {}

    levels.record_levels(
        "chunk_vectors", levels.Levels(limit=800, used=500, loaded=300, queued=2, held=1, at=now)
    )
    levels.record_levels(
        "memory_vectors",
        levels.Levels(limit=900, used=600, loaded=200, queued=0, held=0, at=now + 1),
    )
    assert _read(made, "loom.vector_index.budget_bytes") == {(): 900}
    assert _read(made, "loom.vector_index.budget_used_bytes") == {(): 600}
    assert _read(made, "loom.vector_index.loaded_bytes") == {
        (("index", "chunk_vectors"),): 300,
        (("index", "memory_vectors"),): 200,
    }
    assert _read(made, "loom.vector_index.builds_waiting") == {
        (("index", "chunk_vectors"), ("state", "held")): 1,
        (("index", "chunk_vectors"), ("state", "queued")): 2,
        (("index", "memory_vectors"), ("state", "held")): 0,
        (("index", "memory_vectors"), ("state", "queued")): 0,
    }


def test_an_unread_budget_exports_no_budget_but_the_used_bytes(levels) -> None:
    import time

    levels.record_levels(
        "chunk_vectors",
        levels.Levels(limit=None, used=500, loaded=500, queued=0, held=0, at=time.monotonic()),
    )
    made = _gauges()
    assert _read(made, "loom.vector_index.budget_bytes") == {}
    assert _read(made, "loom.vector_index.budget_used_bytes") == {(): 500}


def test_a_pass_with_no_index_to_build_leaves_the_deployments_levels(levels) -> None:
    """The memory index's pass, with no namespace to build, reads neither the budget
    nor the graphs. Run after the document index's pass, it leaves the budget and the
    used bytes that pass read, and reports its own index's levels."""
    import time

    now = time.monotonic()
    levels.record_levels(
        "chunk_vectors", levels.Levels(limit=800, used=900, loaded=900, queued=0, held=1, at=now)
    )
    levels.record_levels(
        "memory_vectors",
        levels.Levels(limit=None, used=None, loaded=0, queued=0, held=0, at=now + 1),
    )
    made = _gauges()
    assert _read(made, "loom.vector_index.budget_bytes") == {(): 800}
    assert _read(made, "loom.vector_index.budget_used_bytes") == {(): 900}
    assert _read(made, "loom.vector_index.loaded_bytes") == {
        (("index", "chunk_vectors"),): 900,
        (("index", "memory_vectors"),): 0,
    }


def test_the_disagreements_gauge_exports_each_index(levels, monkeypatch) -> None:
    monkeypatch.setattr(levels, "disagreed", lambda: {"chunk_vectors": 3})
    assert _read(_gauges(), "loom.vector_index.loaded_bytes_disagreed_total") == {
        (("index", "chunk_vectors"),): 3
    }
