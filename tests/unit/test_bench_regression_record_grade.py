"""The regression record grade harness in `bench/`: labels from a file or `run.list` pages,
the briefs it scores and the ones it leaves out, and the score, on made-up briefs."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from bench.regression_record_grade import (
    RETRY_WAIT_S,
    Kept,
    flags_of,
    grade,
    http_fetch,
    main,
    read_labels,
    score,
    wilson,
)


def _brief(verdict: str, listed: Sequence[int] = (), *, files: int = 1, before: str = "x") -> Any:
    rows = [{"qualified_name": "parse", "regression_prs": [{"pr_number": n} for n in listed]}]
    history = {"status": "served", "verdict": verdict, "rows": rows, "before": before}
    return {"source": "built", "sections": {"paths": {"rows_total": files}, "history": history}}


def _run(run_id: str, pr: Any, grade_: str) -> dict[str, Any]:
    return {"run_id": run_id, "metadata": {"pr_number": pr}, "grade": grade_}


def test_labels_read_from_a_map_or_run_list_pages(tmp_path: Path) -> None:
    f = tmp_path / "labels.json"
    f.write_text(json.dumps({"12": "fail", "13": "pass"}))
    assert read_labels(str(f)) == ({12: "fail", 13: "pass"}, 0)
    page = {"runs": [_run("label_pr_12", 12, "fail"), _run("label_pr_13", 13, "pass")]}
    f.write_text(json.dumps(page))
    assert read_labels(str(f)) == ({12: "fail", 13: "pass"}, 0)
    # pages as a list, and a rerun of one PR that agrees
    f.write_text(json.dumps([page, {"runs": [_run("again_12", 12, "fail")]}]))
    assert read_labels(str(f)) == ({12: "fail", 13: "pass"}, 0)


def test_a_pr_graded_both_ways_is_a_bug_and_counted(tmp_path: Path) -> None:
    """A PR cleared of one bug can still have shipped another: `fail` wins over `pass`."""
    f = tmp_path / "labels.json"
    runs = [_run("a", 12, "pass"), _run("b", 12, "fail"), _run("c", 13, "pass")]
    f.write_text(json.dumps({"runs": runs}))
    assert read_labels(str(f)) == ({12: "fail", 13: "pass"}, 1)


@pytest.mark.parametrize(
    ("labels", "message"),
    [
        ({"runs": [_run("a", None, "fail")]}, "no metadata.pr_number"),
        ({"runs": [_run("a", 12, "fail"), _run("b", 12, "")]}, "run 'b' is ''"),
        ({"12": "maybe"}, "fail or pass"),
    ],
)
def test_labels_that_do_not_read_stop_the_run(
    tmp_path: Path, labels: dict[str, Any], message: str
) -> None:
    f = tmp_path / "labels.json"
    f.write_text(json.dumps(labels))
    with pytest.raises(SystemExit, match=message):
        read_labels(str(f))


def test_a_brief_flags_by_its_history_as_at_the_merge() -> None:
    assert flags_of(_brief("regressions", [7], files=6)) == {
        "regressions": True,
        "five_files_or_more": True,
    }
    assert flags_of(_brief("clean")) == {"regressions": False, "five_files_or_more": False}
    # a server that ignores `history_at_merge` serves the history up to its head
    assert flags_of(_brief("regressions", [7], before="")) == "history_not_at_merge"
    # the touched functions were not read (`code.impact` failed): the history is failed
    unread = _brief("unknown")
    unread["sections"]["history"] |= {"status": "failed", "rows": []}
    assert flags_of(unread) == "history_not_served"
    # a PR that touches no function the index holds: an empty record flags nothing, and the
    # size rule still scores it
    no_symbols = _brief("no_symbols", files=7)
    no_symbols["sections"]["history"] |= {"status": "empty", "rows": []}
    assert flags_of(no_symbols) == {"regressions": False, "five_files_or_more": True}
    # git read the merge diff as empty: the same empty record, but of functions not known
    empty_diff = _brief("no_symbols", files=7)
    empty_diff["sections"]["history"] |= {"status": "empty", "rows": []}
    empty_diff["sections"]["paths"]["causes"] = ["diff_empty"]
    assert flags_of(empty_diff) == "diff_empty"

    # a record read that failed could hold the flags
    failed = _brief("clean")
    failed["sections"]["history"]["failed"] = ["tracker_unavailable:1"]
    assert flags_of(failed) == "history_partial"
    # the brief's cap on the functions it reads is the same on every read: scored as served
    capped = _brief("clean")
    capped["sections"]["history"]["causes"] = ["not_read:2"]
    assert isinstance(flags_of(capped), dict)


def test_grade_keeps_the_scored_prs_and_counts_the_rest_by_label() -> None:
    briefs: dict[int, Any] = {
        1: _brief("regressions", [7, 8]),
        2: _brief("clean"),
        3: "not_in_ledger",
    }

    async def fetch(pr: int) -> Any:
        return briefs[pr]

    kept, not_kept = asyncio.run(grade({1: "fail", 2: "pass", 3: "fail"}, fetch))
    assert [(k.pr, k.bug, k.verdict, k.regression_prs) for k in kept] == [
        (1, True, "regressions", [7, 8]),
        (2, False, "clean", []),
    ]
    assert not_kept == {"fail/not_in_ledger": 1}


def test_a_value_that_cannot_be_computed_is_none() -> None:
    nothing_flagged = {"regressions": False, "five_files_or_more": False}
    kept = [
        Kept(1, False, "clean", nothing_flagged, []),
        Kept(2, False, "clean", nothing_flagged, []),
    ]
    rule = score(kept)["rules"]["regressions"]
    assert score(kept)["base_rate"] == 0.0
    assert (rule["recall"], rule["precision"], rule["lift"]) == (None, None, None)
    assert rule["recall_ci95"] == [0.0, 1.0] and rule["others_rate"] == 0.0
    empty = score([])
    assert (empty["prs"], empty["base_rate"]) == (0, None)
    assert empty["rules"]["regressions"]["recall"] is None


def test_the_score_reads_precision_recall_and_lift() -> None:
    def kept(pr: int, bug: bool, flagged: bool) -> Kept:
        return Kept(pr, bug, "", {"regressions": flagged, "five_files_or_more": False}, [])

    rule = score(
        [kept(1, True, True), kept(2, True, False), kept(3, False, True), kept(4, False, False)]
    )["rules"]["regressions"]
    assert (rule["recall"], rule["precision"], rule["others_rate"], rule["lift"]) == (
        0.5,
        0.5,
        0.5,
        1.0,
    )
    assert rule["recall_ci95"] == wilson(1, 2)


class _Response:
    def __init__(self, status: int, body: dict[str, Any], headers: Any = None) -> None:
        self.status_code, self._body, self.text = status, body, json.dumps(body)
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self) -> dict[str, Any]:
        return self._body


class _Client:
    """Answers each PR's reads in turn, the last answer again past the end."""

    def __init__(self, answers: dict[int, list[_Response]]) -> None:
        self.answers, self.bodies = answers, []

    async def post(self, path: str, json: dict[str, Any]) -> _Response:
        assert path == "/v1/code.review_brief"
        self.bodies.append(json)
        answers = self.answers[json["pr_number"]]
        return answers.pop(0) if len(answers) > 1 else answers[0]


MISSING = _Response(200, {"source": "missing", "sections": {}})


def _fetch(client: _Client) -> tuple[Any, list[float]]:
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    return http_fetch(client, "o", "code-x", sleep=sleep), waits


def test_the_fetch_asks_for_the_history_at_merge_and_names_what_it_lacks() -> None:
    client = _Client(
        {
            1: [_Response(200, _brief("clean"))],
            2: [MISSING],
            3: [_Response(422, {"detail": {"code": "NOT_IN_LEDGER"}})],
            4: [_Response(500, {})],
        }
    )
    fetch, waits = _fetch(client)
    assert asyncio.run(fetch(1))["source"] == "built"
    assert asyncio.run(fetch(3)) == "not_in_ledger"
    # a brief the server could not build in every read is a failure, not a PR to leave out
    with pytest.raises(SystemExit, match="PR 2: the server built no brief in 4 reads"):
        asyncio.run(fetch(2))
    assert waits == [RETRY_WAIT_S] * 3
    with pytest.raises(RuntimeError):
        asyncio.run(fetch(4))
    body = client.bodies[0]
    assert body["history_at_merge"] is True and body["store"] is False
    assert body["consumer"].startswith("eval-") and body["sections"] == ["paths", "history"]


def test_a_503_or_a_missing_brief_is_read_again() -> None:
    busy = _Response(503, {"detail": {"code": "OVERLOADED"}}, {"retry-after": "2"})
    client = _Client(
        {
            1: [busy, MISSING, _Response(200, _brief("clean"))],
            2: [busy],
            3: [_Response(503, {}, {"retry-after": "Wed, 09 Dec 2026 13:00:00 GMT"}), MISSING],
        }
    )
    fetch, waits = _fetch(client)
    assert asyncio.run(fetch(1))["source"] == "built"
    assert waits == [2.0, RETRY_WAIT_S]
    # past the bounded reads a 503 stops the run as any other error does
    waits.clear()
    with pytest.raises(RuntimeError, match="503"):
        asyncio.run(fetch(2))
    assert waits == [2.0] * 3
    # a Retry-After that is a date waits the default
    waits.clear()
    with pytest.raises(SystemExit):
        asyncio.run(fetch(3))
    assert waits[0] == RETRY_WAIT_S


def test_main_self_checks_on_dry() -> None:
    assert main(["--dry"]) == 0


def test_main_needs_labels() -> None:
    with pytest.raises(SystemExit):
        main(["--org", "o"])


def test_the_measured_labels_are_committed() -> None:
    """The labels behind the results page's table: 30 bugs and 30 other PRs."""
    fixtures = Path(__file__).resolve().parents[2] / "bench" / "fixtures"
    labels, _ = read_labels(str(fixtures / "regression_record_labels.json"))
    assert sorted(Counter(labels.values()).items()) == [("fail", 30), ("pass", 30)]
