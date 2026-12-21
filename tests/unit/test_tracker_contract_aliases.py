"""A contract column the source spells another way is an
alias — declared in the contract, verified like a column, reported apart,
and projected onto the table reference once, in `TrackerSource._rows`. The
fixture is the default source's shape after an upstream column rename, which
without aliases would take every tracker read dark."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import server.identity.app.namespace_classification as ncls
import server.tracker.app.contract as ct
import server.tracker.store.source as src
from server.tracker.domain import contract as rc
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.store.source import contract_reports as reports
from tests.unit.clickhouse_local import CLICKHOUSE, run
from tests.unit.test_tracker_sources import _full_schema

pytestmark = pytest.mark.usefixtures("seed_relations")

DB = "qa_intelligence"


def _live_described() -> rc.Described:
    """`system.columns` of the renamed source — the contract's tables only,
    types as the catalogue prints them."""
    issues = _full_schema()["github_issues"]
    del issues["severity_level"]
    del issues["has_test"]
    issues["severity"] = "LowCardinality(String)"
    issues["metadata"] = "JSON"
    prs = _full_schema()["github_prs"]
    for gone in (
        "severity_level",
        "has_test",
        "review_requests_test",
        "upstream_pr_number",
        "ci_result",
    ):
        del prs[gone]
    prs.update(
        {
            "tests_added": "UInt16",
            "synced_from_pr_id": "UUID",
            "metadata": "JSON",
            "is_reverted": "UInt8",
            "merged_at": "Nullable(DateTime64(3))",
        }
    )  # ALIAS upstream
    incidents = _full_schema()["core_incidents"]
    del incidents["severity_level"]
    del incidents["has_test"]
    incidents["metadata"] = "JSON"
    return {
        **_full_schema(),
        "github_issues": issues,
        "github_prs": prs,
        "core_incidents": incidents,
        "qa_bugs": {
            "source_id": "String",
            "url": "String",
            "title": "String",
            "source": "String",
            "severity": "LowCardinality(String)",
            "primary_component": "LowCardinality(String)",
            "labels": "Array(String)",
            "metadata": "JSON",
            "created_at": "DateTime64(3)",
        },
    }


# ------------------------------------------------------------------ the diff


def test_the_live_rename_meets_the_contract_through_aliases() -> None:
    rep = rc.diff("qa", DB, _live_described())
    assert rep.ok, rep.summary()
    assert rep.missing_columns == {} and rep.missing_tables == []
    assert rep.aliased["github_issues"] == {
        "severity_level": "severity",
        "has_test": "toUInt8(metadata.has_test.:Bool)",
    }
    assert rep.aliased["github_prs"] == {
        "has_test": "toUInt8(metadata.has_test.:Bool)",
        "upstream_pr_number": "ifNull(toUInt32(metadata.original_pr_number.:Int64), 0)",
    }
    assert rep.defaulted["github_prs"] == {
        "severity_level": "''",
        "review_requests_test": "CAST(NULL AS Nullable(UInt8))",
        "ci_result": "''",
    }
    # the optional incidents table is present again, with its default
    assert "core_incidents" in rep.optional_present
    assert rep.defaulted["core_incidents"] == {"severity_level": "''"}
    assert rep.aliased["core_incidents"] == {"has_test": "toUInt8(metadata.has_test.:Bool)"}
    # a table outside the contract that a statement reads gets its aliases too
    assert rep.aliased["qa_bugs"] == {
        "severity_level": "severity",
        "has_test": "toUInt8(metadata.has_test.:Bool)",
    }
    s = rep.summary()
    assert s.startswith("ok; aliased ") and "github_prs.{has_test, upstream_pr_number}" in s
    assert "defaulted github_prs.{severity_level, review_requests_test, ci_result}" in s
    d = rep.to_dict()
    assert d["aliased"]["github_issues"]["severity_level"] == "severity" and d["summary"] == s
    # every projected table names its live columns one by one (ALIAS columns included)
    assert set(rep.columns) == {"github_issues", "github_prs", "core_incidents", "qa_bugs"}
    assert "is_reverted" in rep.columns["github_prs"] and "merged_at" in rep.columns["github_prs"]
    assert d["projected_columns"]["github_prs"] == len(rep.columns["github_prs"])


def test_an_alias_is_verified_like_a_column_and_falls_back_in_order() -> None:
    described = _live_described()
    # no JSON column: `has_test` falls back to the count, `upstream_pr_number` to 0
    del described["github_prs"]["metadata"]
    rep = rc.diff("qa", DB, described)
    assert rep.ok and rep.aliased["github_prs"] == {"has_test": "toUInt8(tests_added > 0)"}
    assert rep.defaulted["github_prs"]["upstream_pr_number"] == "0"
    # an incidents table without the JSON column reads `has_test` as unknown
    del described["core_incidents"]["metadata"]
    rep = rc.diff("qa", DB, described)
    assert rep.ok and rep.defaulted["core_incidents"] == {
        "severity_level": "''",
        "has_test": "CAST(NULL AS Nullable(UInt8))",
    }
    # the alias's own column with the wrong family is no alias
    described["github_prs"]["tests_added"] = "String"
    rep = rc.diff("qa", DB, described)
    assert not rep.ok and rep.missing_columns == {"github_prs": ["has_test"]}
    assert "missing columns github_prs.{has_test}" in rep.summary()
    # neither the column nor any alias: missing, as before
    described = _live_described()
    del described["github_issues"]["severity"]
    rep = rc.diff("qa", DB, described)
    assert not rep.ok and rep.missing_columns == {"github_issues": ["severity_level"]}


def test_a_source_with_the_contract_columns_has_no_aliases_and_the_statement_is_untouched():
    rep = rc.diff("cs", "loom_qa", _full_schema())
    assert rep.ok and rep.summary() == "ok" and not rep.aliased and not rep.defaulted
    sql = "SELECT title FROM loom_qa.github_prs FINAL WHERE has_test = 0"
    assert rep.rewrite(sql, "loom_qa") == sql
    assert rep.table_expr("loom_qa", "github_prs", final=True) == "loom_qa.github_prs FINAL"


def test_family_json_covers_the_json_column_types() -> None:
    assert rc.family_ok("JSON", "JSON") and rc.family_ok("JSON", "JSON(max_dynamic_paths=16)")
    assert rc.family_ok("JSON", "Object('json')") and not rc.family_ok("JSON", "String")


def test_every_alias_names_only_columns_the_contract_lacks_and_reads_families_it_knows():
    families = {"String", "UInt", "Int", "Float", "DateTime", "UUID", "JSON", "Array(String)"}
    for table, cols in rc.ALIASES.items():
        # an optional table's statements read past its minimum, and each such column
        # may default
        contract_cols = {
            **rc.REQUIRED.get(table, {}),
            **(COLUMNS_READ[table] if table in rc.OPTIONAL else {}),
        }
        for feature in rc.FEATURES.values():
            contract_cols.update(feature.get(table, {}))
        for col, aliases in cols.items():
            if table in rc.REQUIRED or table in rc.OPTIONAL:
                assert col in contract_cols, f"{table}.{col} is not a contract column"
            assert aliases, f"{table}.{col} has no alias"
            for a in aliases:
                assert a.expr.strip()
                assert set(a.needs.values()) <= families, (table, col, a.needs)
    # a described table is asked for every alias table, or its aliases never resolve
    assert set(rc.ALIASES) <= set(ct._tables_of_interest())


# --------------------------------------------------------------- the rewrite


def test_rewrite_projects_the_aliases_onto_every_reference_and_keeps_final() -> None:
    rep = rc.diff("qa", DB, _live_described())
    sql = f"""
        SELECT source_id, severity_level FROM {DB}.github_issues FINAL WHERE is_private = 0
        UNION ALL
        SELECT source_id, severity_level FROM {DB}.github_prs FINAL WHERE ifNull(has_test, 0) = 0
        UNION ALL
        SELECT source_id, severity_level FROM {DB}.qa_bugs WHERE source IN {{s:Array(String)}}
    """
    out = rep.rewrite(sql, DB)
    issues = f"FROM (SELECT {', '.join(rep.columns['github_issues'])}, severity AS severity_level, toUInt8(metadata.has_test.:Bool) AS has_test FROM {DB}.github_issues FINAL) WHERE"
    assert issues in out and "severity_level, " not in issues.split(" AS ")[0]
    assert (
        f", toUInt8(metadata.has_test.:Bool) AS has_test, "
        f"ifNull(toUInt32(metadata.original_pr_number.:Int64), 0) AS upstream_pr_number, "
        f"'' AS severity_level, CAST(NULL AS Nullable(UInt8)) AS review_requests_test, "
        f"'' AS ci_result FROM {DB}.github_prs FINAL) WHERE ifNull(has_test, 0) = 0"
    ) in out
    assert "SELECT *" not in out
    # a live column the projection defines is named once, as the alias
    prs_inner = out.split(f"FROM {DB}.github_prs FINAL)")[0].rsplit("(SELECT ", 1)[1]
    assert (
        prs_inner.count(" has_test") == 1
        and prs_inner.split(",")[0].strip() in rep.columns["github_prs"]
    )
    # the view is read without FINAL and stays that way; as an optional table, a column
    # the statements read that it lacks reads a typed default
    assert ", severity AS severity_level, toUInt8(metadata.has_test.:Bool) AS has_test, " in out
    assert f", '' AS audience FROM {DB}.qa_bugs) WHERE" in out
    # untouched: the edge table, a table of another database, a longer name
    other = f"SELECT 1 FROM {DB}.edges JOIN other.github_prs FINAL USING x, {DB}.github_prs_stats"
    assert rep.rewrite(other, DB) == other


def test_the_reads_project_through_the_report_only_when_it_says_so() -> None:
    """The statements in the `source` package name the contract's columns;
    `rewrite` reaches every table reference they make — the f-strings say
    `{self.db}.<table>` and nothing else (a reference the rewrite cannot see
    would fail live)."""
    text = "".join(
        p.read_text(encoding="utf-8") for p in sorted(Path(src.__file__).parent.glob("*.py"))
    )
    refs = re.findall(r"\{self\.db\}\.([a-z_]+)", text)
    assert {"github_prs", "github_issues", "core_incidents", "qa_bugs"} <= set(refs)
    bad = re.findall(
        r"(?<!\{self\.db\}\.)\b(?:qa_intelligence|loom_qa)\.(?:github_prs|github_issues)\b", text
    )
    assert not bad, bad


@pytest.mark.asyncio
async def test_rows_rewrites_after_the_gate_cached_the_report(monkeypatch) -> None:
    """The funnel: `_admit` caches the report, `_rows` applies it — so the
    first read of a process already projects the aliases."""
    from tests.unit.test_tracker_sources import ORG, PUB, _with_sources

    _with_sources(monkeypatch)
    reports.reset_for_tests()
    src.reset_cache_for_tests()
    monkeypatch.setattr(
        "server.tracker.store.source.base.settings.tracker_live_serve", True, raising=False
    )
    monkeypatch.setattr(ct, "_enforce", True)
    seen: list[str] = []

    async def fake_query_rows(sql, params=None, *, credential="qa", **kw):
        if "system.columns" in sql:
            return [
                {"table": t, "name": c, "type": ty}
                for t, cols in _live_described().items()
                for c, ty in cols.items()
            ]
        if "AS sampled" in sql:  # the check's feature sample
            return []
        seen.append(sql)
        return [{"n": 1}]

    monkeypatch.setattr("server.tracker.store.source.qa_intel.query_rows", fake_query_rows)
    monkeypatch.setattr("server.tracker.domain.sources.credential_configured", lambda c: True)
    s = src.TrackerSource(ORG, PUB)
    rows = await s._rows(
        "t",
        f"SELECT count() AS n FROM {s.db}.github_prs FINAL WHERE has_test = 1",
        {},
        cache_key={"k": 1},
    )
    assert rows == [{"n": 1}]
    assert len(seen) == 1 and "AS has_test," in seen[0] and "github_prs FINAL) WHERE" in seen[0]
    assert "SELECT *" not in seen[0]
    assert " is_reverted," in seen[0] and " merged_at," in seen[0]  # ALIAS columns, named


_TRIAGE = (
    "triage_bisect_outcome",
    "triage_reproduces_on",
    "triage_clean_on",
    "triage_introduced_commit",
    "triage_component",
    "triage_confidence",
)


def test_a_tracker_without_triage_columns_serves_them_empty() -> None:
    described = _full_schema()
    for col in _TRIAGE:
        del described["github_issues"][col]
    rep = rc.diff("cs", "loom_qa", described)
    assert rep.ok, rep.summary()
    assert rep.defaulted["github_issues"]["triage_bisect_outcome"] == "''"
    assert rep.defaulted["github_issues"]["triage_clean_on"] == "CAST([] AS Array(String))"
    assert not rep.has_column("github_issues", "triage_bisect_outcome")


def test_a_configured_rename_serves_a_contract_column_from_the_trackers_own() -> None:
    described = _full_schema()
    described["github_issues"]["bisect_result"] = described["github_issues"].pop(
        "triage_bisect_outcome"
    )
    rep = rc.diff(
        "cs",
        "loom_qa",
        described,
        {"github_issues": {"triage_bisect_outcome": "bisect_result"}},
    )
    assert rep.ok, rep.summary()
    assert rep.aliased["github_issues"] == {"triage_bisect_outcome": "`bisect_result`"}
    assert rep.has_column("github_issues", "triage_bisect_outcome")
    sql = rep.rewrite("SELECT triage_bisect_outcome FROM loom_qa.github_issues", "loom_qa")
    assert "`bisect_result` AS triage_bisect_outcome" in sql


def test_a_rename_is_checked_like_the_column_it_serves() -> None:
    described = _full_schema()
    described["github_issues"].pop("triage_reproduces_on")
    described["github_issues"]["repro"] = "UInt8"
    rep = rc.diff("cs", "loom_qa", described, {"github_issues": {"triage_reproduces_on": "repro"}})
    assert "triage_reproduces_on" in rep.type_mismatches.get("github_issues", {})


def test_a_tracker_without_pr_test_types_or_src_components_serves_them_empty() -> None:
    described = _full_schema()
    del described["github_prs"]["test_types"]
    del described["github_prs"]["src_components"]
    rep = rc.diff("qa", DB, described)
    assert rep.ok, rep.summary()
    assert rep.defaulted["github_prs"] == {
        "test_types": "CAST([] AS Array(String))",
        "src_components": "CAST([] AS Array(String))",
    }
    assert "defaulted github_prs.{test_types, src_components}" in rep.summary()
    sql = rep.rewrite(f"SELECT test_types, src_components FROM {DB}.github_prs FINAL", DB)
    assert "CAST([] AS Array(String)) AS test_types" in sql
    assert "CAST([] AS Array(String)) AS src_components" in sql


def test_a_tracker_without_the_bisect_columns_serves_them_empty() -> None:
    described = _full_schema()
    del described["github_prs"]["diff"]
    del described["github_prs"]["affected_file_paths"]
    rep = rc.diff("qa", DB, described)
    assert rep.ok, rep.summary()
    assert rep.defaulted["github_prs"] == {
        "diff": "''",
        "affected_file_paths": "CAST([] AS Array(String))",
    }
    assert rep.features["bisect"] is False and not rep.capabilities()["bisect"]
    assert not rep.has_column("github_prs", "affected_file_paths")
    assert "defaulted github_prs.{diff, affected_file_paths}" in rep.summary()


def minimum(table: str) -> dict[str, str]:
    """Optional `table` as a view with only its minimum columns (`OPTIONAL`)."""
    return {c: t for c, t in _full_schema()[table].items() if c in rc.OPTIONAL[table]}


def test_an_optional_tables_other_read_columns_default_when_the_source_lacks_them() -> None:
    """A `core_incidents` or `support_cases` view with only its minimum columns is
    present, and every other column a statement reads on it reads its alias or a typed
    default: listed under `defaulted`, projected onto the table, never taken for data."""
    described = _full_schema(
        core_incidents=minimum("core_incidents"), support_cases=minimum("support_cases")
    )
    rep = rc.diff("qa", DB, described)
    assert rep.ok and {"core_incidents", "support_cases"} <= set(rep.optional_present)
    incidents = rep.defaulted["core_incidents"]
    assert set(incidents) == set(COLUMNS_READ["core_incidents"]) - set(described["core_incidents"])
    assert incidents["rca_caused_by_prs"] == "CAST([] AS Array(String))"
    assert incidents["url"] == "''" and incidents["closed_at"] == "toDateTime64(0, 3)"
    # a case's linked test is unknown, never "no test"
    assert rep.defaulted["support_cases"]["has_test"] == "CAST(NULL AS Nullable(UInt8))"
    assert rep.has_column("core_incidents", "title")
    assert not rep.has_column("core_incidents", "rca_confidence")
    assert "defaulted " in rep.summary() and "core_incidents.{" in rep.summary()
    sql = rep.rewrite(
        f"SELECT url, rca_caused_by_prs FROM {DB}.core_incidents FINAL WHERE source_id = 'x'", DB
    )
    assert "CAST([] AS Array(String)) AS rca_caused_by_prs" in sql and "'' AS url" in sql
    assert sql.endswith(f"FROM {DB}.core_incidents FINAL) WHERE source_id = 'x'")
    # a case's JSON `metadata` serves its `has_test`, as on the incidents table
    described["support_cases"]["metadata"] = "JSON"
    rep = rc.diff("qa", DB, described)
    assert rep.aliased["support_cases"] == {"has_test": "toUInt8(metadata.has_test.:Bool)"}
    # the minimum stays required: without it the table is incomplete and reads nothing
    del described["core_incidents"]["title"]
    rep = rc.diff("qa", DB, described)
    assert rep.optional_incomplete["core_incidents"] == ["title missing"]
    assert "core_incidents" not in rep.defaulted and not rep.provides("core_incidents")


def _source_on_clickhouse(
    monkeypatch,
    described: rc.Described,
    rows: list[str],
    tables: tuple[str, ...] = ("github_issues", "github_prs"),
    ns: str | None = None,
    audience: dict[str, list[str]] | None = None,
):
    """A tracker source whose `tables` are tables on clickhouse-local with the columns
    `described` names, holding `rows`; every read goes through the contract check and
    `_rows`' rewrite. `ns` is the tracker namespace, the public one by default, and
    `audience` what the restricted one declares."""
    from tests.unit.test_tracker_sources import ORG, PUB, _with_sources

    _with_sources(monkeypatch, audience)
    monkeypatch.setattr(
        "server.tracker.store.source.base.settings.tracker_live_serve", True, raising=False
    )
    setup = [f"CREATE DATABASE {DB}"]
    for table in tables:
        cols = ", ".join(f"`{c}` {t}" for c, t in described[table].items())
        setup.append(
            f"CREATE TABLE {DB}.{table} ({cols}) ENGINE = ReplacingMergeTree ORDER BY source_id"
        )
    setup += rows
    reports.reset_for_tests()
    src.reset_cache_for_tests()
    monkeypatch.setattr(ct, "_enforce", True)

    async def query_rows(sql, params=None, *, credential="qa", **kw):
        if "system.columns" in sql:
            return [
                {"table": t, "name": c, "type": ty}
                for t, tcols in described.items()
                for c, ty in tcols.items()
            ]
        return run(setup, sql, params or {})

    monkeypatch.setattr("server.tracker.store.source.qa_intel.query_rows", query_rows)
    monkeypatch.setattr("server.tracker.domain.sources.credential_configured", lambda c: True)
    return src.TrackerSource(ORG, ns or PUB)


def _live_prs(described: rc.Described) -> rc.Described:
    # read beside the contract's columns, as the live table holds them
    described["github_prs"].update({"is_reverted": "UInt8", "backport_required": "UInt8"})
    return described


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_pr_file_reads_run_on_a_tracker_without_the_bisect_columns(monkeypatch) -> None:
    """The reads that name `affected_file_paths` and `diff`, run on ClickHouse against a
    `github_prs` without either column: each answers as for a PR that touched no file."""
    from tests.unit.test_tracker_sources import ORG, PUB, REPO

    described = _live_prs(_full_schema())
    del described["github_prs"]["diff"]
    del described["github_prs"]["affected_file_paths"]
    s = _source_on_clickhouse(
        monkeypatch,
        described,
        [
            f"INSERT INTO {DB}.github_prs (source_id, pr_number, number, title, is_private,"
            f" is_merged, created_at) VALUES ('{REPO}#5', 5, 5, 'a fix', 0, 1, now64(3))"
        ],
    )
    assert await s.pr_files(ORG, PUB, [5]) == {5: []}
    assert await s.prs_touching_paths(ORG, PUB, ["src/a.cpp"]) == []
    change = await s.pr_change(ORG, PUB, 5)
    assert change is not None and change["files"] == [] and change["hunk_contexts"] == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_pr_facts_read_runs_on_a_tracker_without_ci_result(monkeypatch) -> None:
    """The PR facts read names `ci_result`: run on ClickHouse against a `github_prs` without
    it, it answers with the PR and an empty CI result."""
    from tests.unit.test_tracker_sources import ORG, PUB, REPO

    described = _live_prs(_full_schema())
    del described["github_prs"]["ci_result"]
    s = _source_on_clickhouse(
        monkeypatch,
        described,
        [
            f"INSERT INTO {DB}.github_prs (source_id, pr_number, number, title, is_private,"
            f" is_merged, created_at) VALUES ('{REPO}#5', 5, 5, 'a fix', 0, 1, now64(3))"
        ],
    )
    facts = await s.prs_facts(ORG, PUB, [5])
    assert facts[5]["ci_result"] == "" and facts[5]["is_merged"] == 1


def test_a_tracker_without_merged_at_reads_a_merged_prs_close() -> None:
    described = _full_schema()
    del described["github_prs"]["merged_at"]
    rep = rc.diff("qa", DB, described)
    assert rep.ok, rep.summary()
    assert rep.aliased["github_prs"]["merged_at"] == (
        "if(is_merged = 1, closed_at, toDateTime64(0, 3))"
    )
    assert "merged_at" not in rep.defaulted.get("github_prs", {})
    assert rep.features["merge_time"] is False


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_merge_window_read_finds_a_merged_pr_without_merged_at(monkeypatch) -> None:
    """`backport_wanted_prs` filters on `merged_at`: through the alias, a source without the
    column still answers with the PR merged (closed) in the window, and not the one closed
    unmerged."""
    from datetime import UTC, datetime, timedelta

    from tests.unit.test_tracker_sources import ORG, PUB, REPO

    described = _live_prs(_full_schema())
    del described["github_prs"]["merged_at"]
    insert = (
        f"INSERT INTO {DB}.github_prs (source_id, pr_number, number, title, is_private,"
        " is_merged, backport_required, created_at, closed_at) VALUES"
    )
    s = _source_on_clickhouse(
        monkeypatch,
        described,
        [
            f"{insert} ('{REPO}#5', 5, 5, 'a fix', 0, 1, 1, now64(3), now64(3)),"
            f" ('{REPO}#6', 6, 6, 'not merged', 0, 0, 1, now64(3), now64(3))"
        ],
    )
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
    assert await s.backport_wanted_prs(ORG, PUB, since=since) == [5]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_vector_read_skips_a_tracker_without_embeddings(monkeypatch) -> None:
    """A defaulted `embedding` is an empty vector, which the zero-vector filter skips: the
    vector leg answers no neighbour rather than failing."""
    from tests.unit.test_tracker_sources import ORG, PUB, REPO

    described = _live_prs(_full_schema())
    del described["github_issues"]["embedding"]
    del described["github_prs"]["embedding"]
    insert = (
        f"INSERT INTO {DB}.github_issues (source_id, number, title, is_private, created_at) VALUES"
    )
    s = _source_on_clickhouse(
        monkeypatch,
        described,
        [f"{insert} ('{REPO}#7', 7, 'a crash', 0, now64(3)), ('{REPO}#8', 8, 'b', 0, now64(3))"],
    )
    assert await s.similar_vector(ORG, PUB, number=7, before=None) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_incidents_read_runs_on_a_tracker_without_has_test(monkeypatch) -> None:
    """The incidents-in-area read names `has_test`: run on ClickHouse against a
    `core_incidents` that keeps it only under `metadata`, it reads it from there, and an
    incident whose metadata lacks it reads as unknown."""
    from tests.unit.test_tracker_sources import ORG, PRIV

    described = _full_schema()
    incidents = described["core_incidents"]
    del incidents["has_test"]
    # read beside the contract's columns, as the live table holds them
    incidents.update(
        {
            "url": "String",
            "error_type": "String",
            "error_name": "String",
            "signal": "String",
            "top_function": "String",
            "closed_at": "Nullable(DateTime64(3))",
            "time_to_fix_days": "Nullable(Float64)",
            "metadata": "JSON",
        }
    )
    s = _source_on_clickhouse(
        monkeypatch,
        described,
        [
            f"INSERT INTO {DB}.core_incidents (source_id, title, primary_component, metadata,"
            " created_at) VALUES ('i#1', 'a crash', 'MergeTree', '{\"has_test\": true}',"
            " now64(3)), ('i#2', 'another crash', 'MergeTree', '{}', now64(3))"
        ],
        tables=("github_issues", "github_prs", "core_incidents"),
        ns=PRIV,
        audience={"containers": ["i"]},
    )

    async def restricted(org: str, ns: str) -> bool:
        return ns == PRIV

    monkeypatch.setattr(ncls, "is_restricted", restricted)
    rows = await s.incidents_in_area(ORG, PRIV, component="MergeTree")
    has_test = {r["source_id"]: r["has_test"] for r in rows}
    assert has_test["i#1"] is True and has_test["i#2"] is None and len(has_test) == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_context_reads_run_on_incident_and_case_views_with_only_their_minimum(
    monkeypatch,
) -> None:
    """The incident and escalation head reads name the detail and RCA columns: run on
    ClickHouse against a `core_incidents` and a `support_cases` with only their minimum
    columns, on a source without the lifecycle or instance-mention tables, each answers
    its record, and the incident names the instances it has no table for and carries no
    root cause."""
    from server.settings import settings
    from tests.unit.test_tracker_sources import ORG, PRIV

    described = _full_schema(
        core_incidents=minimum("core_incidents"), support_cases=minimum("support_cases")
    )
    del described["slack_incidents"]
    del described["rel_instance_mentions"]
    monkeypatch.setattr(
        settings,
        "tracker_restricted_repos_json",
        '{"incident": "acme/incidents", "escalation": "acme/cases"}',
    )
    s = _source_on_clickhouse(
        monkeypatch,
        described,
        [
            f"CREATE TABLE {DB}.edges (from_id UUID, from_type String, to_id UUID,"
            " to_type String, rel_type String, created_at DateTime64(3))"
            " ENGINE = MergeTree ORDER BY from_id",
            f"INSERT INTO {DB}.core_incidents (source_id, title, primary_component, created_at)"
            " VALUES ('acme/incidents#7', 'a crash in Storage', 'Storage', now64(3))",
            f"INSERT INTO {DB}.support_cases (source_id, title)"
            " VALUES ('acme/cases#3', 'Storage reads are slow')",
        ],
        tables=("github_issues", "github_prs", "core_incidents", "support_cases"),
        ns=PRIV,
        audience={"containers": ["acme/incidents", "acme/cases"]},
    )

    async def restricted(org: str, ns: str) -> bool:
        return ns == PRIV

    monkeypatch.setattr(ncls, "is_restricted", restricted)
    ctx = await s.incident_context(ORG, PRIV, number=7)
    assert ctx["doc"]["title"] == "a crash in Storage" and ctx["doc"]["url"] == ""
    assert ctx["doc"]["closed_at"] is None and ctx["links"] == []
    # no instance-mention table: the instances are left out and named
    assert "instances" not in ctx and "instances" in ctx["not_provided"]
    assert "rca" not in ctx and "lifecycle" not in ctx
    ctx = await s.escalation_context(ORG, PRIV, number=3)
    assert ctx["doc"]["title"] == "Storage reads are slow" and ctx["doc"]["severity"] == ""
