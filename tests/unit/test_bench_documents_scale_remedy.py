"""bench/documents_scale_remedy.py and bench/documents_scale_corpus.py: the remedy rule,
the reader classes, the granule cut, the leak probe, the index row, the access models and
the corpus list. No server and no spend; the SQL cases run on clickhouse-local and skip
without it."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import documents_scale as ds
from bench import documents_scale_corpus as cf
from bench import documents_scale_remedy as rm
from server.knowledge.domain.access_list import AccessList, to_json
from tests.unit.clickhouse_local import CLICKHOUSE, run

ROWS = 1_000_000


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _CH:
    """A ClickHouse client that answers every query with `answer(sql, parameters)` and
    records its commands."""

    def __init__(self, answer: Callable[[str, dict[str, Any]], list[tuple[Any, ...]]]) -> None:
        self.answer = answer
        self.commands: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None, **_kw: Any) -> _Result:
        return _Result(self.answer(sql, parameters or {}))

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)


def _run(
    ch: Any = None, *, corpus: cf.CorpusSpec | None = None, size: str = "full", mirror: int = ROWS
) -> ds.Run:
    options = ds.Permissioned(corpus=corpus, mirror_rows=mirror, target_rows=ROWS)
    shape = ds.SIZES[size]
    return ds.Run("http://x", {}, ch, shape, 1.0, random.Random(0), {}, permissioned=options)


def _bench(run: ds.Run, kind: cf.AccessKind = "grouped", queries: int = 3) -> rm.Bench:
    lay, readers = cf.layout(kind)
    probes = [r for r in readers if not r.sweep]
    return rm.Bench(
        run,
        kind,
        ROWS,
        [cf.Query(str(i), f"query {i}", [float(i)]) for i in range(queries)],
        probes,
        {r.name: r.share for r in probes},
        {r.name: [(i, int(ROWS * r.share))] for i, r in enumerate(probes)},
        "",
    )


def _cell(
    remedy: rm.Remedy,
    corpus: cf.AccessKind,
    share: float,
    *,
    variant: str = "codes x3, x5",
    p95: tuple[float, float] = (100.0, 200.0),
    cpu: float = 50.0,
    recall: float | None = 1.0,
    cache: int = 0,
    reader: str = "",
    **kw: Any,
) -> rm.Cell:
    rates = [
        rm.RateRow(rate, 300, {}, ms, ms, ms, judged_p95_ms=ms)
        for rate, ms in zip(ds.RATES, p95, strict=True)
    ]
    name = reader or f"R{share * 100:g}"
    return rm.Cell(
        remedy,
        variant,
        corpus,
        name,
        share,
        cache,
        rates,
        cpu_ms=cpu,
        recall_mean=recall,
        recall_worst=recall,
        **kw,
    )


def _passing() -> list[rm.Cell]:
    """A′ passes on the grouped model at every share, A on the random one at 10%, 1%
    and 0.1%, and A at 100% on the grouped one, which stands for both."""
    return [
        *(_cell("A'", "grouped", s) for s in rm.SHARES),
        _cell("A", "grouped", 1.0),
        *(_cell("A", "random", s) for s in rm.SHARES[1:]),
    ]


def _deployment(*readers: rm.ReaderSets, rows: int = ROWS) -> rm.Distribution:
    return rm.Distribution(rows, readers)


# A reader of every row, readers of one large set at 10%, 1% and 0.1%, and random-list
# readers at the same shares, each in sets of one row.
_SHAPED = _deployment(
    rm.ReaderSets((ROWS,)),
    *(rm.ReaderSets((int(ROWS * s),)) for s in rm.SHARES[1:]),
    *(rm.ReaderSets((1,) * int(ROWS * s), random_list=True) for s in rm.SHARES[1:]),
)


def test_a_grouped_deployment_takes_a_prime_with_its_fallback() -> None:
    choice = rm.choose(_passing(), _SHAPED, cut=0.25)
    assert choice.evidence == "" and choice.blocked == []
    assert choice.remedy == {
        "ranges 10% large sets": "A'",  # a set of 100,000 rows or more
        "ranges 1%": "A'",
        "ranges 0.1%": "A'",
        "fallback 100% large sets": "A",
        "fallback 10% random lists": "A",
        "fallback 1% random lists": "A",
        "fallback 0.1% random lists": "A",
    }
    assert set(choice.why_not) == {"C", "B"}
    assert choice.why_not["C"].startswith("C: CPU does not bind (A' at most 50 ms a search")
    assert choice.why_not["B"] == "B: not measured at x1000 (no x1000 row)"
    assert choice.distribution == "deployment" and choice.final


def test_the_fallback_must_pass_on_the_random_corpus() -> None:
    cells = _passing()
    slow = next(c for c in cells if c.remedy == "A" and c.corpus == "random" and c.share == 0.01)
    slow.rates[1].judged_p95_ms = 7212.0
    choice = rm.choose(cells, _SHAPED, cut=0.25)
    assert "A'" not in choice.remedy.values()
    assert "fallback 1% random lists" in choice.blocked
    assert choice.why_not["A"] == "A: p95 at 10/s on random 1% was 7,212 ms, above 6,000 ms"
    assert choice.why_not["A'"] == "A': its fallback A fails on the random model"
    # a deployment with no reader at a fallback share still needs A at 10%, 1% and 0.1%
    grouped_only = _deployment(*(rm.ReaderSets((int(ROWS * s),)) for s in rm.SHARES[1:]))
    assert rm.choose(cells, grouped_only, cut=0.25).remedy == {}


def test_c_is_considered_only_where_cpu_binds() -> None:
    large = _deployment(rm.ReaderSets((ROWS // 10,)), rm.ReaderSets((ROWS // 1000,)))
    cells = [c for c in _passing() if not (c.remedy == "A'" and c.share == 0.1)]
    cells += [_cell("A'", "grouped", 0.1, cpu=1200.0), _cell("C", "grouped", 0.1, cpu=11.0)]
    choice = rm.choose(cells, large, cut=0.25, c_min_rows=100_000)
    # the 10% class's one set is large: C; the 0.1% class's is not, so it keeps A′
    assert choice.remedy == {"ranges 10% large sets": "C", "ranges 0.1%": "A'"}
    cells[-2].cpu_ms = 900.0
    choice = rm.choose(cells, large, cut=0.25, c_min_rows=100_000)
    assert choice.remedy == {"ranges 10% large sets": "A'", "ranges 0.1%": "A'"}
    assert choice.why_not["C"] == (
        "C: CPU does not bind (A' at most 900 ms a search; the bound is 1,000 ms)"
    )


def test_b_serves_only_random_list_readers_at_ten_percent_after_x1000() -> None:
    cells = _passing()
    for c in cells:
        if c.remedy == "A" and c.corpus == "random" and c.share in (0.1, 0.01):
            c.recall_mean = 0.9  # A misses at 10% and 1% on random lists
    b = [_cell("B", "random", s, variant="post-filter x100") for s in (0.1, 0.01)]
    choice = rm.choose(cells + b, _SHAPED, cut=0.25)
    assert "B" not in choice.remedy.values()
    assert choice.why_not["B"] == "B: not measured at x1000 (no x1000 row)"
    x1000 = _cell("B", "random", 0.1, variant="x1000", reader="R10")
    choice = rm.choose([*cells, *b, x1000], _SHAPED, cut=0.25)
    assert choice.remedy["fallback 10% random lists"] == "B"
    # never below 10%, however well B does there
    assert "fallback 1% random lists" in choice.blocked


def test_random_vectors_choose_nothing() -> None:
    assert rm.evidence_of(_run()) == "not evidence: random vectors"
    spec = cf.CorpusSpec("c", "m", 4, 10, {"f": "0"})
    assert rm.evidence_of(_run(corpus=spec, size="fifth")) == "not evidence: below the target size"
    assert rm.evidence_of(_run(corpus=spec, mirror=ROWS - 1)) == (
        "not evidence: below the target size"
    )
    assert rm.evidence_of(_run(corpus=spec)) == ""
    for reason in ("not evidence: random vectors", "not evidence: below the target size"):
        cells = _passing()
        for c in cells:
            c.evidence = reason
        choice = rm.choose(cells, _SHAPED, cut=0.25)
        assert choice.remedy == {} and choice.blocked == [] and choice.evidence == reason


def test_a_leaking_remedy_is_never_chosen() -> None:
    cells = _passing()
    cells[1].leaked = True  # A′ at 10%
    choice = rm.choose(cells, _SHAPED, cut=0.25)
    assert "A'" not in choice.remedy.values()
    assert choice.why_not["A'"] == "A': a planted row reached a reader its filter must refuse"


def test_cache_changed_results_rows_are_not_chosen() -> None:
    off = _cell("A'", "grouped", 0.1, cpu=40.0)
    on = _cell("A'", "grouped", 0.1, cpu=10.0, cache=1, cache_changed_results=True)
    cell, _why = rm._Rows([off, on]).passes("A'", "grouped", 0.1)
    assert cell is off
    on.cache_changed_results = False
    assert rm._Rows([off, on]).passes("A'", "grouped", 0.1)[0] is on
    # with only the changed row passing, nothing passes
    off.recall_mean = 0.5
    on.cache_changed_results = True
    assert rm._Rows([off, on]).passes("A'", "grouped", 0.1)[0] is None


def test_reader_classes_follow_the_distribution() -> None:
    rows = 1_500_000
    three = rm.ReaderSets((5_000, 5_000, 5_000), count=4)
    scattered = rm.ReaderSets((1,) * 9_000, count=2, random_list=True)
    classes = rm.reader_classes(_deployment(three, scattered, rows=rows), 0.25, c_min_rows=100)
    assert classes == [
        rm.ReaderClass("fallback", 0.01, 2, True, False),
        rm.ReaderClass("ranges", 0.01, 4, False, True),
    ]


def test_the_granule_cut_is_interpolated_between_bracketing_sweep_points() -> None:
    # (granule share, A′ CPU, A CPU): A′ crosses A between 0.1 and 0.3
    points = [(0.3, 120.0, 100.0), (0.01, 5.0, 100.0), (0.1, 20.0, 100.0), (0.6, 300.0, 100.0)]
    assert rm.granule_cut(points) == pytest.approx(0.26)


def test_no_crossing_gives_one() -> None:
    assert rm.granule_cut([(0.01, 5.0, 100.0), (0.9, 99.0, 100.0)]) == 1.0
    cells = [
        _cell(remedy, "grouped", 0.01, reader="S4", cpu=cpu, sweep=True, granule_share=g)
        for remedy, cpu, g in (("A'", 5.0, 0.01), ("A", 100.0, None))
    ]
    assert rm._cut(cells) == (
        1.0,
        "A' stays cheaper than A at every swept granule share: the cut is 1.0",
    )


def test_multipliers_keep_the_shortlist_floor() -> None:
    # LIMIT 10 at x3 or x5 would rescore 30 or 50 rows: the 90-row floor sends both alike
    assert dict(rm.codes(3))["vector_search_index_fetch_multiplier"] == pytest.approx(9.05)
    assert dict(rm.codes(5)) == dict(rm.codes(3))
    assert dict(rm.codes(30))["vector_search_index_fetch_multiplier"] == 30
    names = [v.name for v in rm.variants("grouped", ROWS) if v.remedy == "A"]
    assert names == ["exact", "codes x3, x5", "codes x10", "codes x30", "codes x100"]


def test_a_planted_row_returned_to_another_reader_fails_the_leg(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    b = _bench(_run(_CH(lambda sql, p: [(0,)])))
    reader = b.readers[1]

    def send(*_a: Any, **_kw: Any) -> rm.Sent:
        # query 2 returns its planted row, which only the leak principal may read
        return rm.Sent([1.0], results={0: {5: 0.1}, 2: {b.planted(2): 0.0}}, leaked={2})

    monkeypatch.setattr(rm, "send_statements", send)
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    monkeypatch.setattr(rm, "logged", lambda ch, comment, since: dict.fromkeys(_LOGGED, 1.0))
    cell, _sent = rm.measure_cell(b, rm.variants("grouped", ROWS)[1], reader, 0)
    line = f"LEAK A codes x3, x5 grouped {reader.name} 2"
    assert cell.leaked and b.leaks == [line] and line in capsys.readouterr().out

    # the leg's row misses on it, so the run exits 1
    def measure(run: ds.Run, kind: str, spec: Any, cells: list[rm.Cell], save: Any) -> rm.Bench:
        cells.append(cell)
        return b

    monkeypatch.setattr(rm, "measure_model", measure)
    monkeypatch.setattr(rm, "served_store", lambda run: "")
    monkeypatch.setattr(rm, "index_row", lambda run, workers: {"misses": []})
    monkeypatch.setattr(rm.cf, "stage", lambda ch, spec: 0)
    monkeypatch.setattr(rm.cf, "require_rows", lambda *a: None)
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    run = _run(b.run.ch)
    run.tokens = ds.Tokens(ops={"Authorization": "Bearer t"})
    run.permissioned = ds.Permissioned(access=("grouped",), mirror_rows=ROWS)
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(run, ["permissioned"], str(tmp_path / "r.json"), result) == 1
    assert result["legs"]["permissioned"]["misses"] == [line]
    assert "DROP DATABASE IF EXISTS bench_remedy SYNC" in b.run.ch.commands


_LOGGED = ("statements", "p50_ms", "p95_ms", "cpu_us", "bytes", "rows", "marks")
_LOGGED += ("graph", "misses", "no_graph")


def test_a_failed_positive_control_marks_the_remedy_not_evidence() -> None:
    b = _bench(_run(_CH(lambda sql, p: [(b.planted(0),), (7,)])), queries=2)
    a_codes = rm.variants("grouped", ROWS)[1]
    assert rm.control(b, a_codes, 1) == "query 1 returned 1000001 first"
    found = iter([[(b.planted(0),)], [(b.planted(1),)]])
    b.run.ch = _CH(lambda sql, p: next(found))
    assert rm.control(b, a_codes, 1) == ""

    cells = _passing()
    rm._not_evidence(cells, "random", "A", "query 1 returned 7 first")
    marked = [c for c in cells if c.evidence]
    assert {(c.remedy, c.corpus) for c in marked} == {("A", "random")}
    choice = rm.choose(cells, _SHAPED, cut=0.25)
    assert choice.remedy == {}
    assert choice.evidence.startswith("not evidence: the leak probe cannot see this remedy's rows")
    # the control reads the variant with the fewest candidates, and x1000 apart
    controlled = rm._controlled(rm.variants("grouped", ROWS))
    assert [(v.remedy, v.name) for v in controlled] == [
        ("A", "codes x3, x5"),
        ("A'", "codes x3, x5"),
        ("C", "graph per large set"),
        ("B", "post-filter x10"),
        ("B", "x1000"),
    ]


def test_shares_off_target_refuse_the_run() -> None:
    _lay, readers = cf.layout("grouped")
    r1 = next(r for r in readers if r.name == "R1")
    ch = _CH(lambda sql, p: [(100_000, 1_070)])
    with pytest.raises(SystemExit, match=r"R1 reads 1\.07% of rows; the model asks for 1\.00%"):
        cf.assert_shares(ch, "t", [r1])
    assert cf.assert_shares(_CH(lambda sql, p: [(100_000, 1_010)]), "t", [r1]) == {"R1": 0.0101}


def test_b_x1000_without_the_raised_cap_is_not_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not rm.x1000_cap_taken(_CH(lambda sql, p: [(1000,)]))
    assert rm.x1000_cap_taken(_CH(lambda sql, p: [(rm.X1000_CAP,)]))
    b = _bench(_run(_CH(lambda sql, p: [(1000,)])), "random")
    cells: list[rm.Cell] = []
    x1000 = [v for v in rm.variants("random", ROWS) if v.name == "x1000"]
    rm._measure_variants(b, x1000, cells, cells.append)
    assert [(c.reader, c.evidence, c.rates) for c in cells] == [
        (r.name, rm.NO_CAP, []) for r in b.readers
    ]
    choice = rm.choose([*_passing(), *cells], _SHAPED, cut=0.25)
    assert choice.why_not["B"] == (
        "B: not measured at x1000 (the server did not take max_limit_for_vector_search_queries)"
    )
    # with the cap taken, a statement that searched no graph scanned past it: not measured
    logged = {**dict.fromkeys(_LOGGED, 4.0), "no_graph": 1.0}
    monkeypatch.setattr(rm, "send_statements", lambda *a, **kw: rm.Sent([1.0]))
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    monkeypatch.setattr(rm, "logged", lambda ch, comment, since: logged)
    scanned, _sent = rm.measure_cell(b, x1000[0], b.readers[0], 0)
    assert scanned.evidence == (
        "not measured: 1 of 4 statements at 1/s searched no graph (the engine scanned past "
        "its candidate cap)"
    )
    assert rm.x1000_missing([scanned]) == scanned.evidence


def test_the_index_row_misses_when_a_statement_searched_no_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths: list[str] = []
    search: list[Callable[[], httpx.Response]] = [lambda: httpx.Response(200, json={})]

    def answer(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("vector_search_status"):
            return httpx.Response(200, json={"eligible": True, "serving": True})
        if request.url.path.endswith("knowledge.search"):
            return search[0]()
        return httpx.Response(200, json={"results": []})

    transport = httpx.MockTransport(answer)
    client, async_client = httpx.Client, httpx.AsyncClient
    monkeypatch.setattr(rm.httpx, "Client", lambda **kw: client(transport=transport, **kw))
    monkeypatch.setattr(
        rm.httpx, "AsyncClient", lambda **kw: async_client(transport=transport, **kw)
    )

    async def loop(
        total: int, rate: float, cap: int, one: Callable[[int], Awaitable[None]]
    ) -> tuple[int, float]:
        for i in range(total):
            await one(i)
        return 0, 0.0

    monkeypatch.setattr(rm, "open_loop", loop)
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    run = _run(_CH(lambda sql, p: [(60, 3)]))
    row = rm.index_row(run, {rm.INDEX_WORKER})
    assert row["misses"] == ["index not used: 3 of 60 statements searched no graph"]
    # the method is set back once the row is measured
    assert paths[-1] == "/v1/knowledge.vector_search_set"
    run.ch = _CH(lambda sql, p: [(60, 0)])
    assert rm.index_row(run, {rm.INDEX_WORKER})["misses"] == []
    assert "not registered" in rm.index_row(run, set())["not_built"]

    # a search that timed out or was refused is a miss of the row, not the end of the run
    def timed_out() -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    search[0] = timed_out
    assert rm.index_row(run, {rm.INDEX_WORKER})["misses"] == [
        "1 of 1 searches failed (1 ReadTimeout)"
    ]
    search[0] = lambda: httpx.Response(503, json={"detail": {"code": "BACKEND_UNAVAILABLE"}})
    row = rm.index_row(run, {rm.INDEX_WORKER})
    assert row["misses"] == ["1 of 1 searches failed (1 503:BACKEND_UNAVAILABLE)"]
    assert row["failed"] == {"503:BACKEND_UNAVAILABLE": 1}


def _listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes) -> str:
    """A corpus list of one corpus whose one file holds `body`; its digest."""
    digest = hashlib.sha256(body).hexdigest()
    spec = {"name": "tiny", "model": "m", "dims": 4, "rows": 10, "files": {"f.parquet": digest}}
    listing = tmp_path / "corpora.json"
    listing.write_text(json.dumps({"corpora": [spec]}))
    monkeypatch.setattr(cf, "CORPORA_FILE", listing)
    cf.corpora.cache_clear()
    return digest


def test_an_unlisted_corpus_or_a_wrong_digest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = cf.corpora()["encyclopedia-1536"]  # the committed list parses
    assert (listed.dims, listed.rows, len(listed.files)) == (1536, 1_000_000, 26)
    assert set(listed.columns) == set(cf.FIELDS)
    digest = _listed(tmp_path, monkeypatch, b"the listed bytes")
    try:
        with pytest.raises(SystemExit, match="corpus other is not listed"):
            cf.check("other", tmp_path)
        with pytest.raises(SystemExit, match="f.parquet is not in"):
            cf.check("tiny", tmp_path)
        (tmp_path / "f.parquet").write_bytes(b"other bytes")
        with pytest.raises(SystemExit, match=f"the list says {digest}"):
            cf.check("tiny", tmp_path)
        (tmp_path / "f.parquet").write_bytes(b"the listed bytes")
        assert cf.check("tiny", tmp_path).name == "tiny"
    finally:
        cf.corpora.cache_clear()


def test_a_corpus_smaller_than_the_target_is_refused() -> None:
    spec = cf.CorpusSpec("tiny", "m", 4, 10, {"f.parquet": "0"})
    with pytest.raises(SystemExit, match="holds 999 rows outside the hold-out; --mirror-rows"):
        cf.require_rows(_CH(lambda sql, p: [(999,)]), spec, 1000, "--mirror-rows")
    cf.require_rows(_CH(lambda sql, p: [(1000,)]), spec, 1000, "--mirror-rows")


def test_the_mirror_row_sql_matches_to_json_parts() -> None:
    # The SQL is the head, the emails, the middle, the groups and the tail of `to_json`'s
    # own rendering: joined around two compact arrays they are `to_json` again.
    head, middle, tail = cf._access_json_parts()
    emails, groups = ("a@example.com", "b@example.com"), ("team-1@example.com",)
    rendered = head + json.dumps(list(emails)) + middle + json.dumps(list(groups)) + tail
    assert rendered.replace(", ", ",") == to_json(AccessList(emails=emails, groups=groups))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_mirror_row_sql_matches_to_json() -> None:
    emails = ["b@example.com", "a@example.com", "b@example.com"]
    groups = ["team-2@example.com", "all@example.com"]
    sql = "SELECT " + cf.access_json_sql("{e:Array(String)}", "{g:Array(String)}") + " AS j"
    (row,) = run([], sql, {"e": emails, "g": groups})
    assert row["j"] == to_json(AccessList(emails=tuple(emails), groups=tuple(groups)))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("kind", cf.ACCESS_KINDS)
def test_each_reader_reads_its_share_to_one_row(kind: cf.AccessKind) -> None:
    rows = 1_000_000  # the grouped model's small rows split evenly over its 1,000 teams
    lay, readers = cf.layout(kind)
    counted = ", ".join(
        f"countIf(hasAny(acl_keys, {{k{i}:Array(String)}})) AS n{i}" for i in range(len(readers))
    )
    sql = (
        f"SELECT count() AS total, uniqExact(set_id) AS sets, {counted} FROM (SELECT "
        f"{lay.keys} AS acl_keys, {lay.set_id} AS set_id FROM (SELECT number AS r "
        f"FROM numbers({rows})))"
    )
    (row,) = run([], sql, {f"k{i}": list(r.keys) for i, r in enumerate(readers)})
    assert row["total"] == rows
    for i, r in enumerate(readers):
        assert abs(int(row[f"n{i}"]) - r.share * rows) <= 1, r.name
    # a grouped row is in one of 1,003 sets; most random-list rows are a set of their own
    assert int(row["sets"]) == 1003 if kind == "grouped" else int(row["sets"]) > 0.7 * rows


def test_only_the_c_statement_is_sent_the_readers_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    # The driver sends every parameter it is given, and a random-list reader's sets run to
    # one id per few rows: a statement that does not name them must not carry them.
    b = _bench(_run(_CH(lambda sql, p: [(0,)])))
    sent: dict[str, dict[str, Any]] = {}

    def send(env: Any, sql: str, params: Callable[[int], dict[str, Any]], *a: Any) -> rm.Sent:
        sent[sql] = params(0)
        return rm.Sent([1.0])

    monkeypatch.setattr(rm, "send_statements", send)
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    monkeypatch.setattr(rm, "logged", lambda ch, comment, since: dict.fromkeys(_LOGGED, 1.0))
    for v in rm.variants("grouped", ROWS):
        rm.measure_cell(b, v, b.readers[1], 0)
        assert ("sets" in sent[rm.statement(v, "grouped")]) == (v.remedy == "C"), v.name
    asked: list[dict[str, Any]] = []

    def answer(sql: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
        asked.append(params)
        return [(b.planted(0),)]

    b.run.ch = _CH(answer)
    for v in rm.variants("grouped", ROWS):
        asked.clear()
        rm.control(b, v, 7)
        assert ("sets" in asked[0]) == (v.remedy == "C"), v.name


def test_the_granule_share_leaves_out_the_access_set_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A′ reads its access-set table whole to resolve the reader's sets: those marks are
    # not the remedy table's.
    marks = {"mirror_by_set_grouped": 100, "mirror_doc_grouped": 100, "access_sets_grouped": 4}
    b = _bench(_run(_CH(lambda sql, p: [(marks[p["t"]],)])))
    monkeypatch.setattr(rm, "send_statements", lambda *a, **kw: rm.Sent([1.0]))
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    logged = {**dict.fromkeys(_LOGGED, 1.0), "marks": 30.0}
    monkeypatch.setattr(rm, "logged", lambda ch, comment, since: logged)
    vs = {(v.remedy, v.name): v for v in rm.variants("grouped", ROWS)}
    prime, _sent = rm.measure_cell(b, vs[("A'", "codes x3, x5")], b.readers[1], 0)
    plain, _sent = rm.measure_cell(b, vs[("A", "codes x3, x5")], b.readers[1], 0)
    assert (prime.granule_share, plain.granule_share) == (0.26, 0.3)


def _served(reader: str, share: float, p95: tuple[tuple[float, float], ...]) -> rm.Cell:
    """A served row of `reader`: (request p95, statement p95) at each rate."""
    rates = [
        rm.RateRow(rate, 300, {}, request, request, statement)
        for rate, (request, statement) in zip(ds.RATES, p95, strict=True)
    ]
    return rm.Cell("A_served", "served", "grouped", reader, share, 0, rates)


def test_a_statement_p95_is_judged_with_the_served_overhead() -> None:
    own = _served("R10", 0.1, ((300.0, 100.0), (900.0, 300.0)))
    answered_nothing = _served("R10m", 0.1, ((0.0, 0.0), (0.0, 0.0)))
    no_statement = _served("R1", 0.01, ((400.0, 0.0), (500.0, 0.0)))
    mine = _cell("A'", "grouped", 0.1, p95=(50.0, 60.0), reader="R10")
    fallback = _cell("A'", "grouped", 0.1, p95=(70.0, 80.0), reader="R10m")
    unserved = _cell("A'", "grouped", 0.1, p95=(70.0, 80.0), reader="R10x")
    alone = _cell("A'", "grouped", 0.01, p95=(90.0, 95.0), reader="R1")
    sweep = _cell("A'", "grouped", 0.01, p95=(90.0, 95.0), reader="S16", sweep=True)
    rm.judge([own, answered_nothing, no_statement, mine, fallback, unserved, alone, sweep])

    def judged(c: rm.Cell) -> list[float]:
        return [r.judged_p95_ms for r in c.rates]

    # its own reader's overhead at each rate: 200 ms and 600 ms
    assert judged(mine) == [250.0, 660.0] and mine.evidence == ""
    # a reader whose served row answered nothing, or that has none, takes the largest
    # overhead of its share
    assert judged(fallback) == judged(unserved) == [270.0, 680.0]
    # a served row whose statement was not found gives no overhead, and with none of its
    # share left the probe row is judged on its statement alone and is not evidence
    assert judged(alone) == [90.0, 95.0] and alone.evidence == rm.NO_OVERHEAD
    assert sweep.evidence == ""


def test_a_served_row_that_found_nothing_is_not_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    # A stale listing admits nobody: its searches answer fast and empty, and such a row
    # would judge every statement cell's p95 without the server's time.
    b = _bench(_run(_CH(lambda sql, p: [(0,)])))
    mirror = rm.Mirror("grouped", "m-grouped", "acl-x", "s", {r.name: {} for r in b.readers})
    got = rm._Served(lat=[10.0, 12.0], empty=2)
    log = dict.fromkeys(("statements", "p95_ms", "cpu_us", "bytes", "rows", "graph"), 4.0)
    log.update(misses=0.0, cache=0.0)

    async def drive(*_a: Any) -> rm._Served:
        return got

    monkeypatch.setattr(rm, "_drive_served", drive)
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    monkeypatch.setattr(rm, "served_statements", lambda ch, m, since, until: log)
    reader = b.readers[0]
    assert rm.served_cell(b, mirror, reader).evidence == (
        "not evidence: 2 of 2 served searches at 1/s found no hit, so the mirror admitted nobody"
    )
    got.empty, log["statements"] = 0, 0.0
    assert rm.served_cell(b, mirror, reader).evidence == (
        "not evidence: no mirror candidate statement at 1/s is in the query log"
    )
    got.lat = []
    assert rm.served_cell(b, mirror, reader).evidence == (
        "not evidence: no served search answered at 1/s"
    )
    got.lat, log["statements"] = [10.0], 4.0
    assert rm.served_cell(b, mirror, reader).evidence == ""


def test_the_leg_is_not_built_where_its_served_statements_cannot_be_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import ch_target

    health = {"storage_authority": "postgres"}
    monkeypatch.setattr(rm.httpx, "get", lambda url, timeout: httpx.Response(200, json=health))
    monkeypatch.setattr(ch_target, "connection_kwargs", lambda: {"host": "localhost", "port": 8123})
    run = _run()
    assert rm.served_store(run).startswith("the server runs the postgres storage authority")
    health["storage_authority"] = "clickhouse"
    assert rm.served_store(run) == ""
    # the mirror's source rows go through the server's client: it must reach the run's
    run.env = {"LOOM_CH_PORT": "18123"}
    assert rm.served_store(run) == (
        "this checkout's settings name ClickHouse localhost:8123, the run's --env localhost:18123"
    )


def test_the_listing_is_written_at_once_and_after_a_failed_refresh(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[int] = []

    def refresh(write: Any) -> None:
        calls.append(len(calls))
        if len(calls) == 1:
            raise RuntimeError("the server is down")

    monkeypatch.setattr(rm, "with_server_client", refresh)
    monkeypatch.setattr(rm.Listing, "EVERY_S", 0.01)
    with rm.Listing(rm.Mirror("grouped", "m-grouped", "acl-x", "s"), []):
        deadline = time.monotonic() + 10
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(calls) >= 2
    assert "the listing of m-grouped was not refreshed: the server is down" in (
        capsys.readouterr().out
    )


def test_merges_left_after_the_wait_mark_the_cells_measured_beside_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(rm, "SETTLE_S", 20)
    monkeypatch.setattr(time, "sleep", slept.append)
    assert rm.settle(_CH(lambda sql, p: [(3,)])) == 3
    assert slept == [10, 10]
    assert "3 merges of bench_remedy still run after 20 s" in capsys.readouterr().out
    assert rm.settle(_CH(lambda sql, p: [(0,)])) == 0
    assert rm.merging(3) == "not evidence: measured beside 3 merges of bench_remedy"
    assert rm.merging(0) == ""


def test_a_bad_distribution_stops_the_run_before_it_loads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bad = tmp_path / "readers.json"
    bad.write_text("{}")

    def reached(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise AssertionError("the run reached the server")

    monkeypatch.setattr(ds, "free_server", reached)
    argv = ["--size", "fifth", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    with pytest.raises(SystemExit, match="readers.json is not a reader distribution"):
        ds.main([*argv, "--leg", "permissioned", "--distribution", str(bad)])
    bad.write_text(json.dumps({"mirror_rows": 10, "readers": [{"set_rows": [5], "count": 2}]}))
    args = argparse.Namespace(**{**vars(_defaults()), "distribution": bad})
    assert ds._permissioned(args, None).distribution == rm.Distribution(
        10, (rm.ReaderSets((5,), 2),)
    )


def _defaults() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    ds._permissioned_args(p)
    return p.parse_args([])


class _Local:
    """`stage`'s client on clickhouse-local, its databases kept under `path`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def command(self, sql: str, data: bytes | None = None, **_kw: Any) -> None:
        out = subprocess.run(
            [CLICKHOUSE or "clickhouse", "local", "--path", str(self.path), "--query", sql],
            input=data,
            capture_output=True,
        )
        assert out.returncode == 0, out.stderr.decode(errors="replace")[-2000:]

    def query(self, sql: str, parameters: dict[str, Any] | None = None, **_kw: Any) -> _Result:
        return _Result([tuple(r.values()) for r in run([], sql, parameters, path=self.path)])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_listed_parquet_file_is_staged_and_numbered(tmp_path: Path) -> None:
    # A listed file names its columns as its maker did (`_id`, a dashed embedding column)
    # and holds 64-bit floats; ClickHouse decodes it under the stage's own types.
    parquet = subprocess.run(
        [
            CLICKHOUSE or "clickhouse",
            "local",
            "--query",
            "SELECT 'a1' AS _id, 'first text' AS text, CAST([0.5, 0.25] AS Array(Float64)) "
            "AS `emb-col` UNION ALL SELECT 'b2', 'second text', [1.5, -2.0] FORMAT Parquet",
        ],
        capture_output=True,
        check=True,
    ).stdout
    (tmp_path / "f.parquet").write_bytes(parquet)
    columns = {"id": "_id", "text": "text", "embedding": "emb-col"}
    spec = cf.CorpusSpec("tiny", "m", 2, 2, {"f.parquet": "0"}, columns)
    (tmp_path / "db").mkdir()
    ch = _Local(tmp_path / "db")
    assert cf.stage(ch, spec, tmp_path) == 2
    numbered = f"SELECT r, id, text, embedding FROM {spec.numbered} ORDER BY id"
    rows = ch.query(numbered).result_rows
    assert sorted(int(r) for r, *_ in rows) == [0, 1]  # JSON quotes a UInt64
    assert [tuple(rest) for _r, *rest in rows] == [
        ("a1", "first text", [0.5, 0.25]),
        ("b2", "second text", [1.5, -2]),
    ]
    assert cf.stage(ch, spec, tmp_path) == 2  # a staged corpus is left as it is
    assert int(ch.query(f"SELECT count() FROM {spec.table}").result_rows[0][0]) == 2
