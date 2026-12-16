"""bench/knowledge_retrieval.py --compare: reports are paired by query id whatever
their order, only over one corpus, query set, chunking and embedder, and the table in
docs/benchmarks/results.md is what the comparison gives for the committed reports."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from bench.knowledge_retrieval import PAIRED_BY, compare, main

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "bench" / "results"
BASELINE = RESULTS / "knowledge_retrieval_baseline_1.json"
BASELINE_REPEAT = RESULTS / "knowledge_retrieval_baseline_2.json"
RERANKED = [RESULTS / f"knowledge_retrieval_rerank_{i}.json" for i in (1, 2, 3)]
PAGE = ROOT / "docs" / "benchmarks" / "results.md"

# The page's name for each metric of the harness.
LABELS = {
    "recall@1": "Hit@1",
    "recall@5": "Hit@5",
    "recall@10": "Hit@10",
    "all_gold@10": "All-gold@10",
    "mrr": "MRR",
    "ndcg@10": "nDCG@10",
}


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _report(scores: dict[str, float], kind: str = "context") -> dict:
    """A report as the harness writes it, with one metric. A query's cluster is the part
    of its id before the dash."""
    return {
        "instrument": {
            "embedding_model": "m",
            "embedding_dim": 8,
            "fixture": "fixture:f",
            "queries": "q",
            "chunks": 3,
        },
        "params": {"rerank": "none"},
        "top_similarity": {"answerable": 0.5, "unanswerable": 0.25},
        "queries": [
            {"id": i, "cluster": i.split("-")[0], "kind": kind, "metrics": {"recall@1": s}}
            for i, s in scores.items()
        ],
    }


def _page_rows() -> set[tuple[str, ...]]:
    """Every table row of the results page as its cells, without the padding. A table
    inside a list item is indented."""
    lines = (line.strip() for line in PAGE.read_text(encoding="utf-8").splitlines())
    return {
        tuple(cell.strip() for cell in line.strip("|").split("|"))
        for line in lines
        if line.startswith("|")
    }


def _points(value: float) -> str:
    return f"{100 * value:+.1f}"


def test_the_comparison_of_the_committed_reports_gives_the_published_table() -> None:
    reports = [_load(BASELINE), *(_load(p) for p in RERANKED)]
    result = compare(reports[0], reports[1:])
    rows = _page_rows()
    for metric, row in result["all"]["metrics"].items():
        delta = row["delta"]
        published = (
            LABELS[metric],
            *(f"{v:.3f}" for v in row["values"]),
            _points(delta.mean),
            f"{_points(delta.lb)} to {_points(delta.ub)}",
            f"{delta.wins} / {delta.ties} / {delta.losses}",
        )
        assert published in rows, published
        # The page says no pass scores a query below the baseline.
        assert row["below"] == 0, metric
    for kind, block in result.items():
        if kind == "all":
            continue
        clusters = block["metrics"]["recall@1"]["delta"].clusters
        published = (
            kind.capitalize(),
            f"{block['n']} ({clusters})",
            *(
                f"{_points(row['delta'].mean)} ({_points(row['delta'].lb)} to "
                f"{_points(row['delta'].ub)})"
                for row in block["metrics"].values()
            ),
        )
        assert published in rows, published
    for answerability, label in (
        ("answerable", "76 answerable"),
        ("unanswerable", "5 unanswerable"),
    ):
        published = (label, *(f"{r['top_similarity'][answerability]:.3f}" for r in reports))
        assert published in rows, published
    # The page reports one baseline: the second report of that arm scores every query alike.
    assert _load(BASELINE_REPEAT)["queries"] == reports[0]["queries"]


def test_the_interval_does_not_depend_on_the_order_of_the_reports_queries() -> None:
    # Clusters of one to three queries, each query with its own gain: the bootstrap draws
    # clusters by position, so the bounds of an unsorted pairing move with the order the
    # rows are written in.
    ids = [f"{cluster}-{n}" for size, cluster in enumerate("abcdefgh") for n in range(1 + size % 3)]
    baseline = _report(dict.fromkeys(ids, 0.0))
    treatment = _report({i: (37 * k % 100) / 100 for k, i in enumerate(ids)})
    expected = compare(baseline, [treatment])["all"]["metrics"]["recall@1"]["delta"]
    assert expected.lb < expected.mean < expected.ub
    for seed in range(5):
        shuffled = [
            {**report, "queries": random.Random(seed + offset).sample(report["queries"], len(ids))}
            for offset, report in ((0, baseline), (100, treatment))
        ]
        delta = compare(shuffled[0], shuffled[1:])["all"]["metrics"]["recall@1"]["delta"]
        assert delta == expected


@pytest.mark.parametrize("field", PAIRED_BY)
def test_reports_of_different_fixtures_are_refused(field: str) -> None:
    baseline, other = _report({"a-1": 0.0}), _report({"a-1": 1.0})
    other["instrument"][field] = "another"
    with pytest.raises(SystemExit, match=field):
        compare(baseline, [other])


def test_the_mean_of_the_treatments_is_compared_and_a_lower_score_is_counted() -> None:
    baseline = _report({"a-1": 0.5, "b-1": 0.5})
    result = compare(
        baseline, [_report({"a-1": 1.0, "b-1": 1.0}), _report({"a-1": 1.0, "b-1": 0.0})]
    )
    row = result["all"]["metrics"]["recall@1"]
    assert row["values"] == [0.5, 1.0, 0.5]
    # b-1 averages its baseline score over the two treatments, and is below it in one.
    assert (row["delta"].mean, row["delta"].wins, row["delta"].ties) == (0.25, 1, 1)
    assert row["below"] == 1


def test_one_report_prints_no_interval(tmp_path, monkeypatch, capsys) -> None:
    path = tmp_path / "one.json"
    path.write_text(json.dumps(_report({"a-1": 1.0, "b-1": 0.0})))
    monkeypatch.setattr("sys.argv", ["knowledge_retrieval.py", "--compare", str(path)])
    assert main() == 0  # no server is asked: the default base URL has none in a unit test
    out = capsys.readouterr().out
    assert "recall@1" in out and "0.500" in out
    assert "paired delta" not in out
