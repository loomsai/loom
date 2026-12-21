"""bench/documents_scale.py: the own-store check, the loader's columns, the bars and the
"not built" answer. No server, no store, no spend."""

from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from bench import documents_scale as ds
from bench.documents_scale_corpus import CorpusSpec
from bench.scale_load import flush_logs
from server.knowledge.domain.chunking import Chunk
from server.knowledge.store.chunks import build_chunk_rows
from tests.unit.clickhouse_local import CLICKHOUSE, run


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _Store:
    """A ClickHouse client whose every count is `counts[table]`, whose loom.chunks
    partitions hold `parts` active parts each and whose rows of the namespaces a query
    names are in `load_parts` of them, recording its writes."""

    def __init__(
        self, counts: dict[str, int], parts: tuple[int, ...] = (1,), load_parts: int = 1
    ) -> None:
        self.counts = counts
        self.parts = parts
        self.load_parts = load_parts
        self.part_scopes: list[list[str]] = []
        self.commands: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        if "FROM system.parts" in sql:
            return _Result([(f"2026{i:02}", 1000, n) for i, n in enumerate(self.parts, 1)])
        if "uniqExact(_part)" in sql:
            self.part_scopes.append((parameters or {})["nss"])
            return _Result([(self.load_parts,)])
        table = sql.split("FROM loom.")[1].split()[0]
        return _Result([(self.counts.get(table, 0),)])

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)


def _loaded(shape: ds.Shape, parts: tuple[int, ...] = (1,), load_parts: int = 1) -> _Store:
    """A store that holds the whole load of `shape`, merged into `load_parts` parts."""
    counts = {
        "chunks": shape.chunk_rows,
        "chunk_supersessions": shape.b_supersessions + shape.c_supersessions,
    }
    return _Store(counts, parts, load_parts)


def _run() -> ds.Run:
    return ds.Run("http://x", {}, None, ds.SIZES["fifth"], 1.0, random.Random(0), {})


def _serve(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> None:
    """Every request the harness sends through `httpx.Client` gets `answer`."""
    client = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=answer))
    monkeypatch.setattr(
        ds.httpx, "Client", lambda **kw: client(transport=transport, base_url=kw["base_url"])
    )


def _measured(rate: float = 1.0, p95: float = 100.0, **statement: Any) -> dict[str, Any]:
    reads = {"statements": 1, "max_read_rows": 0, "max_read_bytes": 0, "p95_ms": 1.0}
    return {"rate": rate, "p95_ms": p95, "failed": {}, "statement": {**reads, **statement}}


@pytest.mark.parametrize("table", ["memory", "documents", "chunks", "chunk_supersessions"])
def test_the_loader_refuses_a_clickhouse_that_holds_other_rows(table: str) -> None:
    # A defect that dropped one table's check would let the run merge and alter a store
    # that serves another organization.
    store = _Store({table: 7})
    with pytest.raises(SystemExit, match="7 .*other orgs"):
        ds.own_document_stores(store)
    ds.own_document_stores(_Store({}))  # only the harness's own rows: accepted


def test_a_partial_load_is_refused_and_a_whole_one_is_not_loaded_again() -> None:
    shape = ds.SIZES["fifth"]
    whole = _loaded(shape)
    assert ds.ensure_loaded(whole, shape) is None
    assert whole.commands == []
    with pytest.raises(SystemExit, match="start from an empty store"):
        ds.ensure_loaded(_Store({"chunks": 5}), shape)
    # A load stopped after its last chunk insert holds every chunk row, but not c's
    # supersession rows or the one merged part the legs measure on.
    stopped = _loaded(shape)
    stopped.counts["chunk_supersessions"] = shape.b_supersessions
    for partial in (stopped, _loaded(shape, load_parts=10)):
        with pytest.raises(SystemExit, match="start from an empty store"):
            ds.ensure_loaded(partial, shape)
        assert partial.commands == []
    # The `backfill` leg, and a source worker that uploads to a source in a namespace
    # the load does not use, write parts that hold no row of it: a later call still runs.
    written = _loaded(shape, parts=(1, 10))
    assert ds.ensure_loaded(written, shape) is None
    assert written.commands == []
    assert written.part_scopes == [["a", "b", "b0"]]


def test_generated_rows_have_the_columns_the_row_builder_writes() -> None:
    # Fails when `build_chunk_rows` gains a column the loader lacks: a loaded chunk would
    # then read that column's default where a served one holds a value.
    built = build_chunk_rows(
        org="o",
        namespace="n",
        source_uri="u",
        title="t",
        chunks=[Chunk(idx=0, text="x", char_start=0, section_path=(), section_idx=0)],
        contexts=["t"],
        embeddings=[[0.0]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=1,
        now=datetime.now(UTC),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "asserted"},
    )
    assert set(ds.CHUNK_COLUMNS) == set(built[0])


def test_the_planted_literals_and_the_vocabulary_are_what_the_sql_spells() -> None:
    # The literal leg searches for what `literals` returns and every leg for words of
    # `word`: a twin that drifted from the SQL would search for text no chunk holds.
    assert len({ds.word(i) for i in range(ds.VOCABULARY)}) == ds.VOCABULARY
    assert ds.word(0) == "bababa" and "'ba','be'" in ds._WORD_SQL
    uuid, setting, code, line = ds.literals(20_000)
    assert uuid == "d9798cdf-31c0-2d86-b8b8-1cc119d94836"  # the md5 of "20000", as a UUID
    assert (setting, code) == ("max-retry-window-20000", "ERR_SCALE_20000")
    assert line == '"worker 20000 stopped after 18 retries"'
    assert set(ds.query_text(random.Random(3)).split()) <= {
        ds.word(i) for i in range(ds.VOCABULARY)
    }


def test_the_shape_is_the_declared_counts() -> None:
    full = ds.SIZES["full"]
    assert (full.a_chunks, full.largest_chunks, full.b_chunks) == (1_500_000, 500_000, 300_000)
    assert (full.b_supersessions, full.c_supersessions) == (120_000, 1_000_000)
    # a's live chunks, b's live and 600,000 retired, and b0's
    assert full.chunk_rows == 1_500_000 + 900_000 + 300_000
    rows = ds._rows_sql(0, 10, 4, 3)
    assert "if(d < 4, 0, 1 + (d - 4) % 11)" in rows and "range(15)" in rows


def test_a_missed_bar_exits_non_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    # The exit code is what a caller gates on: a miss that only printed would pass.
    shape = ds.SIZES["full"]
    semantic = ds.CASES["semantic"][0]
    assert ds.judge(semantic, shape, _measured(p95=2500.0)) == []
    assert ds.judge(semantic, shape, _measured(p95=2501.0)) == ["p95 2501.0 ms is over 2,500 ms"]
    over = _measured(max_read_bytes=1024 * 1_500_000 + 1, max_read_rows=1_650_001)
    assert len(ds.judge(semantic, shape, over)) == 2  # the bytes and the rows a live chunk
    assert ds.judge(semantic, shape, _measured(statements=0)) == [
        "no statement with `ORDER BY distance ASC` ran"
    ]

    results = iter(
        [{"rates": [], "misses": ["at 1 a second: p95 over"]}, {"rates": [], "misses": []}]
    )
    monkeypatch.setattr(ds, "ch_client", lambda env: _loaded(shape))
    monkeypatch.setattr(ds, "own_document_stores", lambda ch: None)  # the corpus is loaded
    monkeypatch.setattr(ds, "free_server", lambda base_url, corpus=None: {"build": "b"})
    monkeypatch.setattr(ds, "bench_tokens", lambda base_url: ds.Tokens())
    monkeypatch.setattr(ds, "serves_loaded_store", lambda base_url, headers=None: None)
    monkeypatch.setattr(ds, "allow_rate", lambda base_url, rate, headers=None: None)
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    monkeypatch.setattr(ds, "run_case", lambda run, case, workers, keep: next(results))
    argv = ["--size", "full", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    out = ["--out", str(tmp_path / "r.json")]
    assert ds.main([*argv, *out, "--leg", "semantic"]) == 1
    assert ds.main([*argv, *out, "--leg", "lexical"]) == 0
    # the second run kept the first one's row in the file
    assert set(json.loads((tmp_path / "r.json").read_text())["legs"]) == {"semantic", "lexical"}


def test_one_system_log_is_flushed_alone() -> None:
    # After ten searches a second a flush of every system log can outlast ClickHouse's
    # limit, which fails the leg after its searches ran: a leg flushes the query log only.
    store = _Store({})
    flush_logs(store, log="query_log")
    flush_logs(store)
    assert store.commands == ["SYSTEM FLUSH LOGS query_log", "SYSTEM FLUSH LOGS"]


def test_a_server_on_a_paid_embedder_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # The run is free: a server that would embed each query with a provider must not start it.
    health = {"embedding_model": "text-embedding-3-large", "build_commit": "b"}
    monkeypatch.setattr(ds.httpx, "get", lambda url, timeout: httpx.Response(200, json=health))
    with pytest.raises(SystemExit, match="LOOM_EMBEDDING_MODEL=fake-ngram-3072"):
        ds.free_server("http://x")
    health["embedding_model"] = "fake-ngram-3072"
    assert ds.free_server("http://x") == {"build": "b", "embedding_model": "fake-ngram-3072"}


def test_a_server_that_does_not_read_the_loaded_store_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # The run sets rate limits and, in `backfill`, writes documents through the server: one
    # on another ClickHouse would take them into a store the run never verified.
    sent: list[dict[str, Any]] = []
    answer: dict[str, Any] = {"results": []}

    def post(url: str, json: dict[str, Any], timeout: float, headers: Any = None) -> httpx.Response:
        sent.append({"url": url, **json})
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(ds.httpx, "post", post)
    with pytest.raises(SystemExit, match="does not read the store this run loaded"):
        ds.serves_loaded_store("http://x")
    assert sent[0]["url"] == "http://x/v1/knowledge.search"
    assert (sent[0]["org"], sent[0]["namespace"], sent[0]["top_k"]) == ("scale-docs", "a", 1)
    assert (sent[0]["search_mode"], sent[0]["rerank"]) == ("semantic", "none")

    # the run stops there: no rate limit is set through that server
    shape = ds.SIZES["fifth"]
    limits: list[float] = []
    monkeypatch.setattr(ds, "ch_client", lambda env: _loaded(shape))
    monkeypatch.setattr(ds, "own_document_stores", lambda ch: None)  # the corpus is loaded
    monkeypatch.setattr(ds, "free_server", lambda base_url, corpus=None: {"build": "b"})
    monkeypatch.setattr(ds, "allow_rate", lambda base_url, rate, headers=None: limits.append(rate))
    argv = ["--size", "fifth", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    with pytest.raises(SystemExit, match="does not read the store this run loaded"):
        ds.main([*argv, "--out", str(tmp_path / "r.json")])
    assert limits == []

    answer["results"] = [{"source_uri": "src00/doc0"}]
    ds.serves_loaded_store("http://x")


def test_a_refused_tie_in_search_reports_its_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 401 from a server with auth on says nothing about the store the server reads: the
    # message names the status and the body, which hold the cause.
    refused = httpx.Response(401, json={"error": {"code": "UNAUTHENTICATED"}})
    monkeypatch.setattr(ds.httpx, "post", lambda url, json, timeout, headers=None: refused)
    with pytest.raises(SystemExit) as stopped:
        ds.serves_loaded_store("http://x")
    message = str(stopped.value)
    assert "answered 401" in message and "UNAUTHENTICATED" in message
    assert "does not read the store" not in message


def test_a_search_names_no_reranker() -> None:
    # An omitted `rerank` is the deployment default, which may be a provider's model: the
    # run is free and its bars are on the reads of an unreranked search.
    run = _run()
    for cases in ds.CASES.values():
        for case in cases:
            assert case.body(run)["rerank"] == "none", case.name


def test_a_literal_needle_is_half_absent_and_an_absent_one_is_fresh() -> None:
    run = _run()
    shape = run.shape
    over_a, in_largest, _match_all = ds.CASES["literal"]

    def planted_below(chunks: int) -> set[str]:
        return {lit for n in range(0, chunks, ds.PLANT_EVERY) for lit in ds.literals(n)}

    every = planted_below(shape.a_chunks)
    for case, chunks in ((over_a, shape.a_chunks), (in_largest, shape.largest_chunks)):
        drawn = [case.body(run)["contains"] for _ in range(2000)]
        planted = {d for d in drawn if d in every}
        absent = [d for d in drawn if d not in every]
        # a planted needle is in a chunk the case's filter keeps
        assert planted <= planted_below(chunks), case.name
        assert 900 < len(absent) < 1100, case.name
        # an absent needle is sent once, and no planted literal holds it
        assert len(set(absent)) == len(absent), case.name
        assert not any(a in lit for a in absent for lit in every), case.name


def test_ten_a_second_allows_three_times_the_bar_and_no_failure() -> None:
    shape = ds.SIZES["full"]
    hybrid = ds.CASES["hybrid"][0]
    assert ds.judge(hybrid, shape, _measured(rate=10.0, p95=12_000.0)) == []
    assert ds.judge(hybrid, shape, _measured(rate=10.0, p95=12_001.0)) == [
        "p95 12001.0 ms is over 12,000 ms"
    ]
    failed = {**_measured(rate=10.0), "failed": {"429:RATE_LIMITED": 2}}
    assert ds.judge(hybrid, shape, failed) == ["requests failed: {'429:RATE_LIMITED': 2}"]
    # at one a second too: a leg whose every request failed has a p95 of zero
    assert ds.judge(hybrid, shape, {**failed, "rate": 1.0, "p95_ms": 0.0}) == [
        "requests failed: {'429:RATE_LIMITED': 2}"
    ]


def test_a_leg_whose_field_is_ignored_reports_not_built(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    # A build without the field would otherwise be measured as an unfiltered search and
    # pass or miss a bar that is not its own.
    recent = ds.CASES["recent"][0]
    assert ds.not_built(recent, {"ignored_args": ["order"], "results": []}, set()) == (
        "the build ignores order"
    )
    assert ds.not_built(recent, {"results": []}, set()) == ""
    hit_read = ds.CASES["hit-read"][0]
    assert ds.not_built(hit_read, {"results": [{"source_uri": "u"}]}, set()) == (
        "a hit carries no source_modified_at"
    )
    purge = ds.CASES["purge"][0]
    assert "not registered" in ds.not_built(purge, {"results": []}, {"knowledge_ingest"})
    assert ds.not_built(purge, {"results": []}, {ds.PURGE_WORKER}) == ""
    # the workers are the server's own, not those of the checkout the harness runs from
    status = {"workers": {"knowledge_ingest": {"enabled": True}}, "store": {}}
    asked: list[str] = []

    def get(url: str, timeout: float, headers: Any = None) -> httpx.Response:
        asked.append(url)
        return httpx.Response(200, json=status, request=httpx.Request("GET", url))

    monkeypatch.setattr(ds.httpx, "get", get)
    assert ds.registered_workers("http://x") == {"knowledge_ingest"}
    assert asked == ["http://x/v1/admin/workers.status"]

    # the whole leg, against a server that answers the probe with the field ignored
    _serve(monkeypatch, {"results": [], "ignored_args": ["order"]})
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(_run(), ["recent"], str(tmp_path / "r.json"), result) == 0
    assert "recent: not built (the build ignores order)" in capsys.readouterr().out
    assert result["legs"]["recent"] == {"not_built": "the build ignores order"}


def test_a_run_cut_short_keeps_the_rates_it_measured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # A leg is ten minutes: a failure in its second rate must not lose the first.
    def measure(run: ds.Run, case: ds.Case, rate: float) -> dict[str, Any]:
        if rate > 1:
            raise RuntimeError("the store stopped answering")
        return _measured(rate=rate)

    _serve(monkeypatch, {"results": []})
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    monkeypatch.setattr(ds, "measure_case", measure)
    out = tmp_path / "r.json"
    with pytest.raises(RuntimeError):
        ds.run_legs(_run(), ["hybrid"], str(out), {"legs": {}})
    kept = json.loads(out.read_text())["legs"]["hybrid"]
    assert [m["rate"] for m in kept["rates"]] == [1.0] and kept["misses"] == []


def test_the_fifth_size_scales_the_bars() -> None:
    full, fifth = ds.SIZES["full"], ds.SIZES["fifth"]
    # a time bar is one fifth plus 150 ms
    assert [fifth.time_bar(ms) for ms in (2500, 1000, 4000, 1500, 500)] == [650, 350, 950, 450, 250]
    assert full.time_bar(2500) == 2500
    # every count is one fifth, so a bar on rows or bytes is too
    for count in ("a_chunks", "largest_chunks", "b_chunks", "b_supersessions", "c_supersessions"):
        assert getattr(fifth, count) * 5 == getattr(full, count)
    semantic = ds.CASES["semantic"][0]
    at_full_bar = _measured(max_read_bytes=1024 * full.a_chunks, max_read_rows=full.a_chunks)
    assert ds.judge(semantic, full, at_full_bar) == []
    assert ds.judge(semantic, fifth, at_full_bar) == [
        "read_bytes 1,536,000,000 is over 307,200,000",
        "read_rows 1,500,000 is over 330,000",
    ]
    assert ds.judge(semantic, fifth, _measured(p95=651.0)) == ["p95 651.0 ms is over 650 ms"]


def test_a_baseline_replaces_the_fixed_bars() -> None:
    # The purge's second row is judged against b loaded without retired versions.
    applied = ds.CASES["purge"][1]
    base = _measured(p95=100.0, max_read_rows=1000)
    assert ds.judge(applied, ds.SIZES["full"], _measured(p95=120.0, max_read_rows=1050), base) == []
    assert ds.judge(applied, ds.SIZES["full"], _measured(p95=121.0, max_read_rows=1051), base) == [
        "read_rows 1,051 is over 1.05 times the baseline's (1,050)",
        "p95 121.0 ms is over 120 ms",
    ]


def test_every_leg_of_the_command_line_is_built() -> None:
    assert set(ds.LEGS) == set(ds.CASES) | set(ds.SPECIAL)
    assert "permissioned" in ds.SPECIAL
    names = [case.name for cases in ds.CASES.values() for case in cases]
    assert len(names) == len(set(names))


def test_a_corpus_run_needs_the_corpus_model_on_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    # The server embeds the held-out query texts: a fake embedder, or another model, would
    # rank vectors it did not make and measure a recall that says nothing.
    corpus = CorpusSpec("tiny", "text-embedding-3-large", 1536, 10, {"f.parquet": "0"})
    health: dict[str, Any] = {"embedding_model": "fake-ngram-3072", "fake_embedding": True}
    monkeypatch.setattr(ds.httpx, "get", lambda url, timeout: httpx.Response(200, json=health))
    with pytest.raises(SystemExit, match="a fake embedder.*corpus tiny holds"):
        ds.free_server("http://x", corpus)
    health.update(embedding_model="text-embedding-3-large", fake_embedding=False)
    health["embedding_dim_configured"] = 3072
    with pytest.raises(SystemExit, match="at 3072 dimensions; corpus tiny holds .* at 1536"):
        ds.free_server("http://x", corpus)
    health["embedding_dim_configured"] = 1536
    assert ds.free_server("http://x", corpus)["embedding_dim"] == 1536


def test_a_run_without_auth_reports_the_permissioned_leg_not_built(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    # Mirror reads admit a reader by its token: with auth off nothing would be filtered.
    answers = iter([httpx.Response(200, json={"results": []}), httpx.Response(401)])
    monkeypatch.setattr(ds.httpx, "post", lambda url, json, timeout: next(answers))
    assert ds.bench_tokens("http://x") == ds.Tokens()
    assert ds.auth_on("http://x")
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(_run(), ["permissioned"], str(tmp_path / "r.json"), result) == 0
    assert "permissioned: not built (mirror reads need auth on)" in capsys.readouterr().out
    assert result["legs"]["permissioned"] == {"not_built": "mirror reads need auth on"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_corpus_chunk_holds_its_corpus_row() -> None:
    corpus = [
        "CREATE TABLE loom.corpus (r UInt64, text String, embedding Array(Float32)) "
        "ENGINE = MergeTree ORDER BY r",
        "INSERT INTO loom.corpus SELECT number, concat('row ', toString(number)), "
        "[number, 1] FROM numbers(20)",
    ]
    sql = f"SELECT n, text, vec FROM ({ds._rows_sql(1, 2, 1, 1, 'loom.corpus')}) ORDER BY n"
    rows = run(corpus, sql)
    assert [(r["n"], r["text"], r["vec"]) for r in rows] == [
        (n, f"row {n}", [n, 1]) for n in range(5, 15)
    ]


def test_the_analyst_leg_needs_both_computes_and_a_separate_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    from bench import documents_scale_analyst as analyst

    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(_run(), ["analyst-isolation"], str(tmp_path / "r.json"), result) == 0
    assert "needs --serving-ch-url and --analyst-ch-url" in capsys.readouterr().out
    # A server that runs insights.query on its serving compute measures no separation.
    listed = {"settings": [{"name": "ch_analyst_host", "value": ""}]}

    def post(url: str, **_kw: Any) -> httpx.Response:
        return httpx.Response(200, json=listed, request=httpx.Request("POST", url))

    monkeypatch.setattr(analyst.httpx, "post", post)
    both = replace(_run(), serving_ch=(_Store({}),), analyst_ch=(_Store({}),))
    assert "ch_analyst_host is empty" in analyst.not_built(both)


def test_the_analyst_leg_holds_the_knowledge_leg_to_its_bars() -> None:
    from bench import documents_scale_analyst as analyst

    def at(p95: float, p99: float, failed: dict[str, int] | None = None) -> dict[str, Any]:
        return {"p95_ms": p95, "p99_ms": p99, "failed": failed or {}}

    assert analyst.misses(1.0, at(1500, 3000)) == []
    assert analyst.misses(10.0, at(1501, 3001, {"503:overloaded": 1})) == [
        "at 10 a second: p95 1501 ms is over 1,500 ms",
        "at 10 a second: p99 3001 ms is over 3,000 ms",
        "at 10 a second: searches failed: {'503:overloaded': 1}",
    ]


class _Log:
    """What one URL reads of its replicas' system.query_log: `rows`, each led by its
    replica's host, for every read, and the flushes it was sent. `cluster`: whether its
    server has the cluster `default`."""

    def __init__(self, *rows: tuple[Any, ...], cluster: bool = True) -> None:
        self.rows = list(rows)
        self.cluster = cluster
        self.commands: list[str] = []
        self.reads: list[dict[str, Any]] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        self.reads.append({**(parameters or {}), "sql": sql})
        return _Result(self.rows)

    def command(self, sql: str, **_kw: Any) -> None:
        if "ON CLUSTER" in sql and not self.cluster:
            from clickhouse_connect.driver.exceptions import DatabaseError

            raise DatabaseError("Code: 701. DB::Exception: Requested cluster 'default' not found")
        self.commands.append(sql)


def test_the_analyst_compute_is_read_on_every_replica() -> None:
    from bench import documents_scale_analyst as analyst

    # (host, exception_code, the time of statements that ran, statements): a statement a cap
    # cut held the compute until then, and one refused past the user's cap held nothing.
    compute = (
        ("a1", 0, 30_000, 12),
        ("a1", 159, 10_000, 1),
        ("a2", 0, 30_000, 9),
        ("a2", 202, 0, 4),
    )
    # Each URL reaches both replicas: a second one counts neither again.
    clients = (_Log(*compute), _Log(*compute))
    # 70 s of statements over a 10 s window: seven running at once on average.
    assert analyst.analyst_load(clients, 100.0, 110.0) == (7.0, {"159": 1, "202": 4})
    assert clients[0].commands == ["SYSTEM FLUSH LOGS ON CLUSTER 'default' query_log"]
    read = clients[0].reads[0]
    assert read["u"] == "loom_analyst"
    assert "FROM clusterAllReplicas('default', system.query_log)" in read["sql"]
    assert "'ExceptionWhileProcessing'" in read["sql"]
    assert "sumIf(query_duration_ms, type != 'ExceptionBeforeStart')" in read["sql"]
    # The nodes of a server with no cluster `default`: each URL reads its own log.
    serving = (_Log(("s1", 0), cluster=False), _Log(("s2", 2), cluster=False))
    assert analyst.serving_statements(serving, 100.0) == 2
    assert serving[1].commands == ["SYSTEM FLUSH LOGS query_log"]
    # Each statement once, not its start row and its end row.
    assert "uniqExact(query_id) FROM system.query_log" in serving[1].reads[0]["sql"]


@pytest.mark.parametrize(
    ("busy", "leaked", "verdict"),
    [
        (7.2, 0, {"misses": []}),
        (7.2, 3, {"misses": ["3 analyst statements ran on the serving compute"]}),
        (7.1, 0, {"not_built": "analyst load did not saturate (7.1 of 8)"}),
        # Statements on the serving compute leave the analyst one idle: a miss all the same.
        (0.0, 3, {"misses": ["3 analyst statements ran on the serving compute"]}),
    ],
)
def test_the_analyst_leg_needs_a_saturating_load_and_no_serving_statement(
    monkeypatch: pytest.MonkeyPatch, busy: float, leaked: int, verdict: dict[str, Any]
) -> None:
    from bench import documents_scale_analyst as analyst

    held = {"ch_analysis_max_concurrent_per_org": "2", "ch_analysis_max_concurrent": "8"}
    loops: list[tuple[str, str]] = []
    monkeypatch.setattr(analyst, "not_built", lambda run: "")
    monkeypatch.setattr(analyst, "seed", lambda run: [("scale-z0", "ns0"), ("scale-z1", "ns0")])
    monkeypatch.setattr(analyst, "_setting", lambda run, name: held[name])
    monkeypatch.setattr(analyst, "_loop", lambda run, org, ns, stop, answers: loops.append(org))
    measured = {"p95_ms": 10, "p99_ms": 20, "failed": {}}
    monkeypatch.setattr(ds, "measure_case", lambda run, case, rate: measured)
    load = (busy, {"159": 2})
    monkeypatch.setattr(analyst, "analyst_load", lambda clients, since, until: load)
    monkeypatch.setattr(analyst, "serving_statements", lambda clients, since: leaked)
    kept: list[dict[str, Any]] = []
    row = analyst.analyst_isolation(_run(), kept.append)
    assert sorted(loops) == ["scale-z0", "scale-z0", "scale-z1", "scale-z1"]
    assert len(row["baseline"]) == len(row["rates"]) == len(ds.RATES)
    assert row["analyst"]["threads"] == 4
    assert row["analyst"]["failed"] == {"159": 2}
    assert {k: row[k] for k in verdict} == verdict
    assert ("not_built" in row) == ("not_built" in verdict)


def _backfill(**kw: Any) -> tuple[list[dict[str, Any]], list[str], Any]:
    """`backfill_writer` at 60 documents a second for 0.25 s in batches of 3 (five calls),
    on a fake server that refuses the batch from `doc3` with a 429 and drops the one
    from `doc6`: the bodies it was sent, the outcomes `answered` got, and the loop."""
    sent: list[dict[str, Any]] = []
    outcomes: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer sync"
        sent.append(body)
        first = body["entries"][0]["source_uri"]
        if first == f"{ds.LARGEST}doc3":
            return httpx.Response(429, json={"detail": {"code": "RATE_LIMITED", "tier": "org"}})
        if first == f"{ds.LARGEST}doc6":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={})

    async def go() -> Any:
        async with httpx.AsyncClient(
            base_url="http://bench",
            headers={"Authorization": "Bearer sync"},
            transport=httpx.MockTransport(answer),
        ) as http:
            return await ds.backfill_writer(
                http,
                random.Random(0),
                60.0,
                0.25,
                batch=3,
                answered=lambda outcome, _ms: outcomes.append(outcome),
                **kw,
            )

    return sent, outcomes, asyncio.run(go())


def test_a_backfill_writes_its_batches_and_reports_each_outcome() -> None:
    sent, outcomes, loop = _backfill()
    assert (loop.scheduled, loop.started) == (5, 5)
    assert {(b["org"], b["namespace"], b["replace"]) for b in sent} == {
        (ds.ORG, ds.NS_BACKFILL, True)
    }
    assert {len(b["entries"]) for b in sent} == {3}
    uris = sorted(e["source_uri"] for b in sent for e in b["entries"])
    assert uris == sorted(f"{ds.LARGEST}doc{n}" for n in range(15))  # every call new ones
    assert sorted(outcomes) == ["429:org", "ConnectError", "ok", "ok", "ok"]


def test_a_wrapped_backfill_replaces_its_addresses_and_a_stopped_one_sends_nothing() -> None:
    sent, _outcomes, _loop = _backfill(addresses=4)
    uris = [e["source_uri"] for b in sent for e in b["entries"]]
    assert len(uris) == 15 and set(uris) == {f"{ds.LARGEST}doc{n}" for n in range(4)}
    stop = asyncio.Event()
    stop.set()
    sent, outcomes, loop = _backfill(stop=stop)
    assert (sent, outcomes) == ([], [])
    assert (loop.started, loop.skipped) == (0, 5)


def test_a_backfill_body_follows_from_the_generator_whatever_order_it_is_drawn_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def by_call(sent: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {b["entries"][0]["source_uri"]: b for b in sent}

    first, _outcomes, _loop = _backfill()
    drawn = ds.backfill_batch

    def late(rng: random.Random, i: int, *args: Any) -> dict[str, Any]:
        if i == 0:
            time.sleep(0.12)  # the first call draws after the two due 0.05 s and 0.1 s in
        return drawn(rng, i, *args)

    monkeypatch.setattr(ds, "backfill_batch", late)
    again, _outcomes, _loop = _backfill()
    assert by_call(again) == by_call(first)
