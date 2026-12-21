"""A feature is advertised only when a sample of its rows holds real data: present columns
of empty or all-zero values leave it off, each table's verdict is kept on the report, and a
sample that cannot be read leaves the feature off and the report kept for a minute."""

from __future__ import annotations

import time
from typing import Any

import pytest

import server.tracker.store.source.qa_intel as qi
from server.settings import settings
from server.tracker.app import contract as ct
from server.tracker.app import onboarding as ob
from server.tracker.app import sources as tracker_sources
from server.tracker.domain import contract as rc
from server.tracker.domain import feature_sample as fs
from server.tracker.domain import mapping as m
from server.tracker.store.source import contract_reports
from tests.unit import _tracker_statements as h
from tests.unit.test_tracker_mapping import ACME_LIVE, _acme_mapping
from tests.unit.test_tracker_sources import _full_schema


@pytest.fixture(autouse=True)
def _source(monkeypatch: pytest.MonkeyPatch):
    h.configure(monkeypatch, {"tracker-pub": {"repos": [h.REPO], "restricted": False}})
    contract_reports.reset_for_tests()
    yield
    contract_reports.reset_for_tests()


def test_the_sample_statement_counts_under_positional_aliases() -> None:
    """`countIf(...) AS embedding` would shadow the column inside its own aggregate. The
    inner read selects the predicates, so a string or an array of strings is answered from
    its size, never its text."""
    sql = fs.sample_sql("db", "github_issues", {"embedding": "Array(Float)"})
    assert sql == (
        "SELECT count() AS sampled, countIf(p_0) AS present_0, countIf(r_0) AS real_0 "
        "FROM (SELECT notEmpty(embedding) AS p_0, "
        "notEmpty(embedding) AND arrayExists(x -> x != 0, embedding) AS r_0 "
        "FROM db.github_issues LIMIT {n:UInt32})"
    )
    two = fs.sample_sql(
        "db", "github_prs", {"diff": "String", "affected_file_paths": "Array(String)"}
    )
    assert "SELECT notEmpty(diff) AS p_0, notEmpty(diff) AS r_0, " in two
    assert "notEmpty(affected_file_paths) AS r_1 FROM db.github_prs " in two
    assert "countIf(r_1) AS real_1 FROM (" in two


@pytest.mark.parametrize(
    ("row", "verdict"),
    [
        ({}, fs.NO_ROWS),
        ({"sampled": 0}, fs.NO_ROWS),
        ({"sampled": 10, "present_0": 10, "real_0": 3}, fs.REAL),
        ({"sampled": 10, "present_0": 10, "real_0": 0}, fs.ZERO),
        ({"sampled": 10, "present_0": 0, "real_0": 0}, fs.EMPTY),
    ],
)
def test_a_tables_verdict(row: dict[str, int], verdict: str) -> None:
    assert fs.verdict(row, ["embedding"]) == verdict


def test_a_tables_verdict_is_its_weakest_columns() -> None:
    row = {"sampled": 10, "present_0": 10, "real_0": 10, "present_1": 0, "real_1": 0}
    assert fs.verdict(row, ["diff", "affected_file_paths"]) == fs.EMPTY


def _answer(real: dict[str, int]):
    """An upstream with every column the contract names whose sampled rows hold real
    data in `real[table]` of them (none by default): all held, so zero vectors."""
    described = _full_schema()
    asked: list[dict[str, Any]] = []

    async def _q(sql, params=None, *, credential="qa", **kw):
        if "system.columns" in sql:
            return [
                {"table": t, "name": c, "type": ty}
                for t, cols in described.items()
                for c, ty in cols.items()
            ]
        assert "AS sampled" in sql
        asked.append(dict(params or {}))
        table = sql.rsplit(f"{h.DATABASE}.", 1)[1].split()[0]
        n = sql.count("AS present_")
        held = {f"present_{i}": 100 for i in range(n)}
        return [{"sampled": 100, **held, **{f"real_{i}": real.get(table, 0) for i in range(n)}}]

    return _q, asked


@pytest.mark.asyncio
async def test_zero_vectors_leave_the_vector_feature_off(monkeypatch: pytest.MonkeyPatch) -> None:
    q, asked = _answer({})
    monkeypatch.setattr(qi, "query_rows", q)
    rep = await ct.check(h.SOURCE, h.DATABASE)
    assert rep.ok and rep.features["vector"] is False
    assert rep.feature_samples["vector"] == {"github_issues": fs.ZERO, "github_prs": fs.ZERO}
    assert rep.to_dict()["feature_samples"]["vector"]["github_issues"] == fs.ZERO
    assert asked and all(p == {"n": settings.tracker_feature_sample_rows} for p in asked)


@pytest.mark.asyncio
async def test_real_vectors_on_one_table_advertise_the_feature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q, _ = _answer({"github_issues": 40})
    monkeypatch.setattr(qi, "query_rows", q)
    rep = await ct.check(h.SOURCE, h.DATABASE)
    assert rep.features["vector"] is True
    assert rep.feature_samples["vector"] == {"github_issues": fs.REAL, "github_prs": fs.ZERO}


@pytest.mark.asyncio
async def test_a_feature_whose_columns_are_absent_is_not_sampled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    described = _full_schema()
    del described["github_prs"]["embedding"]
    report = rc.diff(h.SOURCE, h.DATABASE, described)
    sampled: list[str] = []

    async def _q(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sampled.append(sql)
        return [{"sampled": 1, "present_0": 1, "real_0": 1, "present_1": 1, "real_1": 1}]

    await ct.sample_features(report, _q, budget_s=1.0)
    assert report.features["vector"] is False and "vector" not in report.feature_samples
    assert sampled and not any("countIf(notEmpty(embedding))" in s for s in sampled)


@pytest.mark.asyncio
async def test_a_report_that_fails_the_contract_is_not_sampled() -> None:
    """A failing source answers every read unavailable: its checks read no sample, and it
    advertises no feature."""
    described = _full_schema()
    del described["github_issues"]["title"]
    report = rc.diff(h.SOURCE, h.DATABASE, described)
    assert not report.ok and report.features["vector"]

    async def _q(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise AssertionError(sql)

    await ct.sample_features(report, _q, budget_s=1.0)
    assert report.feature_samples == {} and not any(report.features.values())


@pytest.mark.asyncio
async def test_a_failed_sample_leaves_the_feature_off_and_the_report_kept_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q, _ = _answer({"github_issues": 40, "github_prs": 40})

    async def _slow(sql, params=None, *, credential="qa", **kw):
        if "AS sampled" in sql:
            raise TimeoutError
        return await q(sql, params, credential=credential, **kw)

    monkeypatch.setattr(qi, "query_rows", _slow)
    rep = await ct.check(h.SOURCE, h.DATABASE)
    assert rep.ok and rep.unsampled
    assert rep.features == {name: False for name in rc.FEATURES}
    assert rep.feature_samples["vector"] == {
        "github_issues": "unsampled: TimeoutError",
        "github_prs": "unsampled: TimeoutError",
    }
    entry = contract_reports._reports._items[h.SOURCE]
    assert entry.expires - time.monotonic() <= 60.0


@pytest.mark.asyncio
async def test_a_registration_advertises_the_features_its_probe_sampled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe samples while it holds the connection; the report the add stores
    advertises a feature from those samples."""
    samples = {
        "vector": {"github_issues": fs.ZERO, "github_prs": fs.ZERO},
        "bisect": {"github_prs": fs.REAL},
    }

    async def _probe(**kw: Any) -> ob.ProbeResult:
        return ob.ProbeResult(
            grants=ob.review_grants(["GRANT SELECT ON loom.* TO ro"], []),
            described=_full_schema(),
            feature_samples=samples,
        )

    async def _public(host: str) -> str:
        return ""

    monkeypatch.setattr(ob, "host_refusal", _public)
    monkeypatch.setattr(ob, "probe_credential", _probe)
    _, report = await tracker_sources._probe_or_refuse(
        host="db.example.com",
        port=8443,
        secure=True,
        database=h.DATABASE,
        user="ro",
        password="pw",
        key="acme-source",
    )
    assert report.features["vector"] is False and report.features["bisect"] is True
    assert report.feature_samples == samples


def _acme_with_vectors() -> tuple[m.SourceMapping, dict[str, dict[str, str]]]:
    """The acme mapping with each table's `vec` column mapped as its `embedding`."""
    raw = _acme_mapping().to_dict()
    live = {table: dict(cols) for table, cols in ACME_LIVE.items()}
    for logical, table in (("github_issues", "acme.issues"), ("github_prs", "acme.pull_requests")):
        raw["tables"][logical]["columns"]["embedding"] = "vec"
        live[table]["vec"] = "Array(Float32)"
    mp = m.parse(raw)
    assert mp is not None
    return mp, live


def test_a_mapped_sources_features_follow_its_mapped_and_defaulted_columns() -> None:
    """A feature column the mapping does not name is a default, so its feature is off
    before any sample; `merged_at`, derived from what the mapping names, is held."""
    rep = rc.diff_mapped("acme", "acme", _acme_mapping(), ACME_LIVE)
    # a mapping names no `upstream_id`, so a mapped source's ids follow `source_id`
    assert rep.ok and rep.features == {
        "vector": False,
        "bisect": False,
        "merge_time": True,
        "stable_ids": False,
    }
    mp, live = _acme_with_vectors()
    assert rc.diff_mapped("acme", "acme", mp, live).features["vector"] is True


@pytest.mark.asyncio
async def test_a_mapped_source_is_sampled_through_its_mapping() -> None:
    """Each sample reads the mapped table, never the logical name, and its verdicts
    decide the features: real vectors on the issues advertise the vector feature."""
    mp, live = _acme_with_vectors()
    rep = rc.diff_mapped("acme", "acme", mp, live)
    sent: list[str] = []

    async def _q(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sent.append(sql)
        n = sql.count("AS present_")
        real = 100 if "`acme`.`issues`" in sql or "isNotNull(merged_at)" in sql else 0
        return [
            {"sampled": 100, **{f"present_{i}": 100 for i in range(n)}}
            | {f"real_{i}": real for i in range(n)}
        ]

    await ct.sample_features(rep, _q, budget_s=1.0)
    assert len(sent) == 3  # issues and PRs for the vectors, PRs for the merge time
    assert not any(f"acme.{logical}" in sql for sql in sent for logical in rc.FEATURES["vector"])
    assert sum("FROM `acme`.`issues`" in sql for sql in sent) == 1
    assert sum("FROM `acme`.`pull_requests`" in sql for sql in sent) == 2
    assert rep.feature_samples == {
        "vector": {"github_issues": fs.REAL, "github_prs": fs.ZERO},
        "merge_time": {"github_prs": fs.REAL},
    }
    assert rep.features == {
        "vector": True,
        "bisect": False,
        "merge_time": True,
        "stable_ids": False,
    }
