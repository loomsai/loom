"""Onboarding a tracker against a real ClickHouse.

1. A user made read-only the usual way (`SETTINGS readonly = 1`) refuses every
   per-query setting, and loom sets `readonly = 2` and a timeout on each
   read: the Check names the fix instead of saying "unreachable".
2. The schema check reads `system.columns` only: plain views pass it and then
   every read is ACCESS_DENIED (a plain view reads with the reader's rights).
   The Check reads one row through each required view and says so.
3. A tracker added from the page is a configured tracker namespace on every
   process, not only one that refreshed its registry snapshot: every process
   keeps it fresh.
4. The templates create DEFINER views and derive an issue's or PR's `id` with
   `loom_item_id` and other ids with `loom_uuid5`, each equal to Python's uuid5
   (checked on ClickHouse 26.5)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

import server.tracker.app.onboarding as ob
from server.core.errors import ValidationError
from server.tracker.app.sources import handle_tracker_source_add
from server.tracker.domain import contract as rc
from server.tracker.domain.item_ids import item_id
from tests.read_parity import vectors
from tests.unit.clickhouse_local import CLICKHOUSE, run
from tests.unit.test_tracker_source_add import (  # noqa: F401 — _cfg is the autouse fixture
    RO_GRANTS,
    _add_input,
    _cfg,
    _full_schema,
)


def _probe_result(unreadable: dict[str, str] | None = None):
    async def _fake(**kw: Any) -> ob.ProbeResult:
        return ob.ProbeResult(
            grants=ob.review_grants(RO_GRANTS, [{"role_name": "analyst"}]),
            described=_full_schema(),
            unreadable=dict(unreadable or {}),
        )

    return _fake


def test_readonly_mode_is_recognised_from_the_clickhouse_error() -> None:
    e = RuntimeError(
        "Code: 164. DB::Exception: Cannot modify 'readonly' setting in readonly mode. (READONLY)"
    )
    assert ob._is_readonly_mode(e)
    assert not ob._is_readonly_mode(RuntimeError("Code: 516. Authentication failed"))


@pytest.mark.asyncio
async def test_a_readonly_1_user_is_told_the_fix(_cfg, monkeypatch) -> None:  # noqa: F811
    async def refused(**kw: Any) -> ob.ProbeResult:
        raise ob.ReadonlyModeError(
            "'loom_ro' has readonly = 1 … Run: ALTER USER loom_ro SETTINGS readonly = 2"
        )

    monkeypatch.setattr(ob, "probe_credential", refused)
    with pytest.raises(ValidationError) as e:
        await handle_tracker_source_add(_add_input(dry_run=True))
    assert e.value.to_detail()["code"] == "CREDENTIAL_READONLY_MODE"
    assert "readonly = 2" in str(e.value)


@pytest.mark.asyncio
async def test_views_that_cannot_be_read_through_are_refused_even_in_a_dry_run(
    _cfg,  # noqa: F811
    monkeypatch,
) -> None:
    ch = _cfg
    monkeypatch.setattr(
        ob,
        "probe_credential",
        _probe_result(
            {
                "github_issues": "access denied to what the view reads",
                "edges": "access denied to what the view reads",
            }
        ),
    )
    for dry in (True, False):
        with pytest.raises(ValidationError) as e:
            await handle_tracker_source_add(_add_input(dry_run=dry))
        assert e.value.to_detail()["code"] == "VIEWS_NOT_READABLE"
        assert "SQL SECURITY DEFINER" in str(e.value) and "github_issues" in str(e.value)
    assert "loom.qa_sources" not in ch.inserted
    # an optional table that cannot be read does not block (it is simply not provided)
    monkeypatch.setattr(ob, "probe_credential", _probe_result({"core_incidents": "access denied"}))
    out = await handle_tracker_source_add(_add_input(dry_run=True))
    assert out.contract["ok"] is True


@pytest.mark.asyncio
async def test_the_probe_reads_one_row_through_each_described_contract_table() -> None:
    seen: list[str] = []

    async def query(sql: str, params: Any = None) -> list[dict[str, Any]]:
        seen.append(sql)
        if "`github_prs`" in sql:
            raise RuntimeError(
                "Code: 497. DB::Exception: loom_ro: Not enough privileges. (ACCESS_DENIED)"
            )
        return [{"1": 1}]

    described = {
        "github_issues": {"id": "UUID"},
        "github_prs": {"id": "UUID"},
        "unrelated": {"x": "String"},
    }
    out = await ob._read_one_row_each(query, "db", described, 1.0)
    assert out == {"github_prs": "access denied to what the view reads"}
    assert seen == [
        "SELECT 1 FROM `db`.`github_issues` LIMIT 1",
        "SELECT 1 FROM `db`.`github_prs` LIMIT 1",
    ]


def test_the_uuid5_expression_is_the_rfc_construction() -> None:
    sql = rc.uuid5_sql("name")
    assert "6ba7b8109dad11d180b400c04fd430c8" == uuid.NAMESPACE_DNS.hex
    assert (
        "bitOr(bitAnd(reinterpretAsUInt8(substring(" in sql
        and ", 15), 80)" in sql
        and ", 63), 128)" in sql
    )
    assert rc.uuid5_function_sql().startswith(
        "CREATE FUNCTION IF NOT EXISTS loom_uuid5 AS (name) -> toUUID("
    )


def test_templates_are_definer_views_with_derived_ids() -> None:
    t = rc.catalogue("loom_tracker")["templates"]
    for table, sql in t.items():
        assert "DEFINER = CURRENT_USER SQL SECURITY DEFINER AS" in sql, table
    issues = t["github_issues"]
    assert issues.startswith("-- ids: loom derives them locally; loom_item_id makes the same ones")
    # no visibility enters an item's id: a private row is the public row's item
    assert "loom_item_id('issue', source_id) AS id," in issues and "'_private" not in issues
    assert "loom_item_id('change', source_id) AS id," in t["github_prs"]
    # an issue or PR end, its type with or without `_private`, is the item id over its ref
    assert (
        "multiIf(replaceRegexpOne(from_type, '_private$', '') = 'github_issue', "
        "loom_item_id('issue', <from_source_id>), "
        "replaceRegexpOne(from_type, '_private$', '') = 'github_pr', "
        "loom_item_id('change', <from_source_id>), "
        "loom_uuid5(concat(from_type, ':', <from_source_id>))) AS from_id,"
    ) in t["edges"]
    # only the tables that carry ids declare the functions they call
    assert "loom_uuid5" not in issues and "CREATE FUNCTION" not in t["checks"]


def test_the_read_parity_vector_holds_what_the_op_answers() -> None:
    """The `tracker.contract` vector every SDK round-trips holds the catalogue's entries for
    the tables it names, as the op answers them."""
    answer = vectors()["tracker.contract"]["answer"]
    catalogue = rc.catalogue(answer["database"])
    names = {t["table"] for t in answer["tables"]}
    assert answer["tables"] == [t for t in catalogue["tables"] if t["table"] in names]
    assert answer["templates"] == {n: catalogue["templates"][n] for n in answer["templates"]}


def _statements(template: str, **names: str) -> list[str]:
    """A view template's statements, each `<placeholder>` replaced as `names` says."""
    for placeholder, name in names.items():
        template = template.replace(f"<{placeholder}>", name)
    return [s for s in template.rstrip().rstrip(";").split(";\n") if s.strip()]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("upstream", [False, True])
def test_an_item_template_runs_and_derives_the_id_loom_does(upstream: bool) -> None:
    """The issue template, run as written over a team's table, gives the id loom derives:
    from `upstream_id` when the table holds it, which the view keeps, else `source_id`."""
    issues = {
        "source_id": "String",
        "number": "UInt64",
        "url": "String",
        "title": "String",
        "body": "String",
        "created_at": "DateTime64(3)",
        **({"upstream_id": "String"} if upstream else {}),
    }
    rep = rc.diff("s", "loom_tracker", {**_full_schema(), "github_issues": issues})
    sql = rc.view_templates(rep)["github_issues"]
    assert ("upstream_id," in sql) is upstream
    columns = ", ".join(f"{name} {kind}" for name, kind in issues.items())
    values = "'acme/widgets#7', 7, '', '', '', now64(3)" + (", 'U7'" if upstream else "")
    rows = run(
        [
            "CREATE DATABASE loom_tracker",
            f"CREATE TABLE loom_tracker.raw ({columns}) ENGINE = Memory",
            f"INSERT INTO loom_tracker.raw SELECT {values}",
            *_statements(sql, your_table="loom_tracker.raw"),
        ],
        "SELECT toString(id) AS id, is_private FROM loom_tracker.github_issues",
    )
    assert rows == [
        {"id": str(item_id("issue", "U7" if upstream else "acme/widgets#7")), "is_private": 0}
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_edge_template_names_a_private_issue_end_by_the_issue_rows_id() -> None:
    """A team's edge to an issue typed `github_issue_private`, run through the edges and the
    issue templates as written, names the issue by its row's id, and its type drops the
    suffix: the far end resolves as through a mapping."""
    issues = {
        "source_id": "String",
        "number": "UInt64",
        "url": "String",
        "title": "String",
        "body": "String",
        "created_at": "DateTime64(3)",
        "is_private": "UInt8",
    }
    edges = {
        "from_type": "String",
        "from_ref": "String",
        "to_type": "String",
        "to_ref": "String",
        "rel_type": "String",
        "created_at": "DateTime64(3)",
    }
    rep = rc.diff("s", "loom_tracker", {**_full_schema(), "github_issues": issues, "edges": edges})
    templates = rc.view_templates(rep)
    assert "replaceRegexpOne(from_type, '_private$', '') AS from_type" in templates["edges"]
    rows = run(
        [
            "CREATE DATABASE loom_tracker",
            "CREATE TABLE loom_tracker.raw_issues"
            f" ({', '.join(f'{n} {k}' for n, k in issues.items())}) ENGINE = Memory",
            "INSERT INTO loom_tracker.raw_issues SELECT 'acme/widgets#1', 1, '', '', '',"
            " now64(3), 1",
            "CREATE TABLE loom_tracker.raw_edges"
            f" ({', '.join(f'{n} {k}' for n, k in edges.items())}) ENGINE = Memory",
            "INSERT INTO loom_tracker.raw_edges SELECT 'github_pr', 'acme/widgets#10',"
            " 'github_issue_private', 'acme/widgets#1', 'fixes', now64(3)",
            *_statements(templates["github_issues"], your_table="loom_tracker.raw_issues"),
            *_statements(
                templates["edges"],
                your_table="loom_tracker.raw_edges",
                from_source_id="from_ref",
                to_source_id="to_ref",
            ),
        ],
        "SELECT e.to_type AS to_type, toString(e.to_id) AS to_id, toString(i.id) AS id,"
        " toString(e.from_id) AS from_id"
        " FROM loom_tracker.edges AS e, loom_tracker.github_issues AS i",
    )
    assert rows == [
        {
            "to_type": "github_issue",
            "to_id": str(item_id("issue", "acme/widgets#1")),
            "id": str(item_id("issue", "acme/widgets#1")),
            "from_id": str(item_id("change", "acme/widgets#10")),
        }
    ]


def test_every_template_still_separates_columns_before_the_comment() -> None:
    for table, sql in rc.catalogue("db")["templates"].items():
        body = sql.split("\nSELECT\n", 1)[1].rsplit("\nFROM ", 1)[0]
        cols = [line.split("--", 1)[0].rstrip() for line in body.splitlines()]
        assert all(c.endswith(",") for c in cols[:-1]) and not cols[-1].endswith(","), table


@pytest.mark.asyncio
async def test_every_process_keeps_the_registry_fresh(monkeypatch) -> None:
    import asyncio

    from server import boot
    from server.tracker.app import registry_sources

    calls: list[bool] = []

    async def refresh(*, force: bool = False, ch: Any = None) -> list:
        calls.append(force)
        return []

    monkeypatch.setattr(registry_sources, "refresh_db_sources", refresh)
    monkeypatch.setattr(boot.settings, "tracker_sources_refresh_seconds", 0.0)
    real_sleep = asyncio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(boot.asyncio, "sleep", fast_sleep)
    task = boot.start_tracker_sources_refresher(object())
    for _ in range(20):
        await real_sleep(0)
    task.cancel()
    assert (
        calls[0] is True and len(calls) >= 2 and calls[1] is False
    )  # forced at boot, then the TTL
