"""CH-free tests for bench/supersession_audit.py: the pure core, and `audit` over
fetched rows with a fake store and a fake judge."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench import supersession_audit
from bench.supersession_audit import (
    VersionPair,
    _fetch,
    _pct,
    pair_versions,
    parse_label,
    summarize,
)

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _row(
    key: str, version: int, value: str, session: str = "s1", status: str = "active"
) -> dict[str, Any]:
    return {
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": session,
        "memory_key": key,
        "version": version,
        "value": value,
        "created_at": f"t{version}",
        "status": status,
    }


def _audit(
    rows: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    label: str = "corrects",
    sample: int = 0,
) -> tuple[dict[str, Any], list[str]]:
    """`audit` over `rows` with no ClickHouse and no provider: the record, and the
    text of every pair that reached the judge, which answers `label`."""

    class Versions:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return rows

    async def connect() -> Versions:
        return Versions()

    judged: list[str] = []

    def judge(request: httpx.Request) -> httpx.Response:
        judged.append(json.loads(request.content)["messages"][1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": label}}]})

    monkeypatch.setattr(supersession_audit, "connect", connect)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(judge), **kw),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    return asyncio.run(supersession_audit.audit("dev", ["n"], sample=sample)), judged


def test_consecutive_versions_of_one_identity_become_pairs() -> None:
    rows = [_row("k", 3, "c"), _row("k", 1, "a"), _row("k", 2, "b"), _row("solo", 1, "x")]
    pairs = pair_versions(rows)
    assert [(p.older_version, p.newer_version, p.older_value, p.newer_value) for p in pairs] == [
        (1, 2, "a", "b"),
        (2, 3, "b", "c"),
    ]


def test_identity_spans_sessions_and_duplicate_version_rows_collapse() -> None:
    # a later session writing the same key IS the supersession (0186 / 0260)
    rows = [
        _row("k", 1, "a", "s1"),
        _row("k", 2, "b", "s1"),
        _row("k", 3, "c", "s2"),
        _row("k", 2, "b", "s1"),
    ]  # RMT duplicate of version 2
    pairs = pair_versions(rows)
    assert [(p.older_value, p.newer_value) for p in pairs] == [("a", "b"), ("b", "c")]
    # The first pair is inside one session's row, the second between two rows.
    assert [p.same_row for p in pairs] == [True, False]
    # a different agent is a different identity
    assert pair_versions([_row("k", 1, "a"), {**_row("k", 2, "b"), "agent": "other"}]) == []


def test_parse_label_accepts_only_the_six_words() -> None:
    assert parse_label(" Corrects.") == "corrects"
    assert parse_label("unrelated\n") == "unrelated"
    assert parse_label("the newer one extends") == ""
    assert parse_label("") == ""


def test_summary_rates_count_reuse_and_restatement_as_false_supersession() -> None:
    pairs = [
        VersionPair("n", "k", 1, 2, "a", "b", label=lab)
        for lab in ("restates", "restates", "unrelated", "narrows", "corrects", "extends", "")
    ]
    s = summarize(pairs)
    assert s.pairs == 6  # the unlabelled pair is not counted
    assert s.rated == 7
    assert s.labels["restates"] == 2 and s.labels["unrelated"] == 1
    assert round(s.false_supersession_rate, 3) == 0.5
    assert round(s.omission_rate, 3) == round(1 / 6, 3)


def test_rates_are_null_without_a_labelled_pair() -> None:
    # No pair, or pairs the judge never labelled: there is no rate, not a rate of zero.
    for pairs in ([], [VersionPair("n", "k", 1, 2, "a", "b")]):
        s = summarize(pairs)
        assert s.pairs == 0
        assert s.false_supersession_rate is None and s.omission_rate is None
    assert _pct(None) == "n/a" and _pct(0.0) == "0.0%" and _pct(0.125) == "12.5%"


def test_fetch_binds_every_namespace() -> None:
    class Recorder:
        async def query_all(self, sql: str, params: dict) -> list[dict]:
            self.sql, self.params = sql, params
            return []

    ch = Recorder()
    names = ["bench-revision-ab12cd-d1-e0", "bench-revision-ab12cd-d2-e0", "x') OR ('1'='1"]
    assert asyncio.run(_fetch("dev", names, 1, ch)) == []
    assert ch.params == {"org": "dev", "nss": names, "days": 1}
    # The outer read and the key subquery both scope to the bound list.
    assert ch.sql.count("namespace IN {nss:Array(String)}") == 2
    assert not [n for n in names if n in ch.sql]
    # The session beside the key names the stored row, and its status names the move:
    # together they tell a re-version from a revision.
    select = ch.sql.split("FROM", 1)[0]
    assert "session_id" in select and "status" in select


def test_versions_of_one_stored_row_are_reversions_not_restates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One session's row of a key, flagged and then retired: three versions with one text.
    # Labelled `restates`, the two pairs read as a false-supersession rate of 1.0.
    rows = [
        _row("k", 1, "the module is alpha"),
        _row("k", 2, "the module is alpha", status="conflicted"),
        _row("k", 3, "the module is alpha", status="superseded"),
    ]
    record, judged = _audit(rows, monkeypatch)
    assert record["false_supersession_rate"] is None
    assert record["labels"] == {}
    pairs = pair_versions(rows)
    assert [(p.same_row, p.reversion, p.move) for p in pairs] == [
        (True, True, "active>conflicted"),
        (True, True, "conflicted>superseded"),
    ]
    s = summarize(pairs)
    assert (s.pairs, s.rated, dict(s.labels)) == (0, 0, {})
    assert s.false_supersession_rate is None and s.omission_rate is None
    assert judged == []
    assert record["reversions"] == {
        "total": 2,
        "by_move": {"active>conflicted": 1, "conflicted>superseded": 1},
    }
    assert (record["pairs"], record["rated_pairs"], record["labelled"]) == (2, 0, 0)
    assert record["omission_rate"] is None


def test_a_reversion_with_no_status_change_is_counted_with_move_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A version written for a change in a column the audit does not read.
    rows = [_row("k", 1, "a"), _row("k", 2, "a"), _row("k", 3, " a\n")]
    record, judged = _audit(rows, monkeypatch)
    assert record["false_supersession_rate"] is None
    assert record["labels"] == {}
    assert [(p.reversion, p.move) for p in pair_versions(rows)] == [(True, "none")] * 2
    assert judged == []
    assert record["reversions"] == {"total": 2, "by_move": {"none": 2}}
    assert record["rated_pairs"] == 0


def test_a_fixture_in_the_measured_shape_rates_only_cross_row_pairs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Ten keys, each written by three sessions with three texts, and seven more versions
    # that repeat their row's text: nine pairs a key, two of them between stored rows.
    # With the seventy re-versions labelled `restates` the rate over ninety pairs is 0.778.
    rows: list[dict[str, Any]] = []
    for k in range(10):
        key = f"project/{k}/module"
        rows += [
            _row(key, 10, "module alpha", "s1"),
            _row(key, 11, "module alpha", "s1", "conflicted"),
            _row(key, 12, "module alpha", "s1", "superseded"),
            _row(key, 20, "module beta", "s2"),
            _row(key, 21, "module beta", "s2", "conflicted"),
            _row(key, 22, "module beta", "s2"),
            _row(key, 23, "module beta", "s2"),
            _row(key, 24, "module beta", "s2", "superseded"),
            _row(key, 30, "module gamma", "s3"),
            _row(key, 31, "module gamma", "s3"),
        ]
    record, judged = _audit(rows, monkeypatch, label="corrects")
    assert record["pairs"] == 90
    assert record["reversions"] == {
        "total": 70,
        "by_move": {
            "active>conflicted": 20,
            "conflicted>superseded": 10,
            "conflicted>active": 10,
            "active>superseded": 10,
            "none": 20,
        },
    }
    # Only the pairs between two stored rows reach the judge and the rates.
    assert len(judged) == 20
    assert all("module beta" in t for t in judged)
    assert (record["rated_pairs"], record["labelled"]) == (20, 20)
    assert record["labels"] == {"corrects": 20}
    assert record["false_supersession_rate"] == 0.0 and record["omission_rate"] == 0.0
    out = capsys.readouterr().out
    assert "re-versions=70 rated=20" in out
    assert "0.0% of 20 labelled pairs" in out


def test_a_status_copy_written_after_another_rows_version_is_a_reversion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A later session's write retires the earlier row after it is stored, so the earlier
    # row's retired version sorts after the write that replaced it. Paired with its
    # neighbour, that copy reads as a second revision with the older value as the newer.
    rows = [
        _row("k", 10, "ships in March", "s1"),
        _row("k", 20, "ships in March, in two regions", "s2"),
        _row("k", 30, "ships in March", "s1", "superseded"),
    ]
    record, judged = _audit(rows, monkeypatch, label="extends")
    assert record["labels"] == {"extends": 1}
    assert (record["false_supersession_rate"], record["omission_rate"]) == (0.0, 0.0)
    assert len(judged) == 1
    assert judged[0].index("OLDER (v10)") < judged[0].index("NEWER (v20)")
    assert record["reversions"] == {"total": 1, "by_move": {"active>superseded": 1}}
    assert (record["pairs"], record["rated_pairs"], record["labelled"]) == (2, 1, 1)
    assert [
        (p.older_version, p.newer_version, p.same_row, p.reversion) for p in pair_versions(rows)
    ] == [(10, 20, False, False), (10, 30, True, True)]


def test_a_copy_of_a_row_that_restated_another_is_not_a_second_restates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The second session restated the first, and both rows were then re-versioned: the
    # second row once, the first by its retirement and once more after it.
    rows = [
        _row("k", 10, "a", "s1"),
        _row("k", 20, "a", "s2"),
        _row("k", 25, "a", "s2"),
        _row("k", 30, "a", "s1", "superseded"),
        _row("k", 40, "a", "s1", "superseded"),
        _row("k", 50, "b", "s3"),
    ]
    record, judged = _audit(rows, monkeypatch, label="corrects")
    assert record["labels"] == {"restates": 1, "corrects": 1}
    assert record["false_supersession_rate"] == 0.5
    assert len(judged) == 1  # the third session's value against the second's
    assert record["reversions"] == {"total": 3, "by_move": {"none": 2, "active>superseded": 1}}
    assert [(p.older_version, p.newer_version) for p in pair_versions(rows) if not p.reversion] == [
        (10, 20),
        (20, 50),
    ]


def test_a_sample_is_drawn_from_the_rated_pairs_and_every_reversion_is_counted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Four sessions wrote four texts and the first row was re-versioned twenty times:
    # three rated pairs among twenty-three. A re-version costs no judge call, so the
    # sample bounds the rated pairs alone.
    rows = [_row("k", 1 + i, "a", "s1") for i in range(21)]
    rows += [_row("k", 30, "b", "s2"), _row("k", 40, "c", "s3"), _row("k", 50, "d", "s4")]
    record, judged = _audit(rows, monkeypatch, sample=5)
    assert len(judged) == 3  # a sample above the rated pairs takes them all
    assert record["reversions"] == {"total": 20, "by_move": {"none": 20}}
    assert (record["pairs"], record["rated_pairs"], record["sampled"]) == (23, 3, 3)
    assert (record["labelled"], record["labels"]) == (3, {"corrects": 3})
    capsys.readouterr()
    record, judged = _audit(rows, monkeypatch, sample=2)
    assert len(judged) == 2
    assert record["reversions"] == {"total": 20, "by_move": {"none": 20}}
    assert (record["pairs"], record["rated_pairs"], record["sampled"]) == (23, 3, 2)
    assert (record["labelled"], record["labels"]) == (2, {"corrects": 2})
    assert record["false_supersession_rate"] == 0.0
    out = capsys.readouterr().out
    assert "pairs=23 re-versions=20 rated=3 sampled=2" in out
    assert "labelled pairs: 2 of 2 sampled" in out


def test_two_stored_rows_with_the_same_text_are_still_restates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A later session writing the value the key already holds replaced a row and added
    # nothing: the false supersession the audit counts.
    rows = [_row("k", 1, "a", "s1"), _row("k", 2, "a", "s2")]
    (pair,) = pair_versions(rows)
    assert (pair.same_row, pair.reversion) == (False, False)
    record, judged = _audit(rows, monkeypatch)
    assert judged == []  # identical text needs no judge
    assert record["reversions"] == {"total": 0, "by_move": {}}
    assert (record["rated_pairs"], record["labels"]) == (1, {"restates": 1})
    assert record["false_supersession_rate"] == 1.0


def test_a_same_row_edit_is_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    # One session rewriting its own row with another text is an edit, not a re-version.
    rows = [_row("k", 1, "ships in March"), _row("k", 2, "ships", status="conflicted")]
    (pair,) = pair_versions(rows)
    assert (pair.same_row, pair.reversion) == (True, False)
    record, judged = _audit(rows, monkeypatch, label="narrows")
    assert len(judged) == 1 and "ships in March" in judged[0]
    assert record["reversions"] == {"total": 0, "by_move": {}}
    assert (record["rated_pairs"], record["labels"]) == (1, {"narrows": 1})
    assert (record["false_supersession_rate"], record["omission_rate"]) == (0.0, 1.0)


def test_keys_written_once_have_no_pair_no_reversion_and_no_rate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    record, judged = _audit([_row("k1", 1, "a"), _row("k2", 2, "b")], monkeypatch)
    assert judged == []
    assert (record["pairs"], record["rated_pairs"]) == (0, 0)
    assert record["reversions"] == {"total": 0, "by_move": {}}
    assert record["false_supersession_rate"] is None and record["omission_rate"] is None
    assert capsys.readouterr().out.count("n/a") == 2
