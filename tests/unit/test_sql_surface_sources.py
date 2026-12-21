"""The SQL surface's two source views: every sql_v1 view, and each Postgres-mode variant
`mode_views` puts in place of one, reads its scope and its restricted namespaces through
them, each once per query, and only `server.insights.app.sql_surface_pg` changes them once
the migration made them, since under the Postgres authority a boot points them at Postgres
(docs/reference/sql-surface.md)."""

from __future__ import annotations

import re

import pytest

from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR
from server.core.schema import mode_views
from server.core.schema.journal import migration_number, sorted_migrations, split_statements
from server.insights.domain import sql_surface as surface
from server.insights.domain import sql_surface_pg as surface_pg

_MADE_IN = 300
_SOURCE = re.compile(
    rf"\b(?:{'|'.join((surface_pg.SCOPE, surface_pg.RESTRICTED, *surface_pg.TABLES))})\b"
)
# A statement that creates a view, its database's name quoted or not: its name and its body
# to the statement's end, as the migration runner sends it.
_VIEW = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:`?loom`?\.)?`?(\w+)`?(.*)",
    re.S | re.I,
)
_DROP = re.compile(r"DROP\s+VIEW\b", re.I)


def _migrations() -> list[tuple[int, str]]:
    return [
        (migration_number(p.name) or 0, p.read_text(encoding="utf-8"))
        for p in sorted_migrations(MIGRATIONS_DIR.glob("*.sql"))
    ]


def _unread_changes(text: str) -> list[str]:
    """The statements that name a sql_v1 view or a source, other than a creation `_VIEW`
    reads of one sql_v1 view or a DROP VIEW of sql_v1 views: a source changed reopens the
    surface to the frozen ClickHouse grants, and any other change gives a view a body the
    checks below do not read."""
    changes = []
    for sql in split_statements(text):
        views = set(re.findall(r"\bsql_v1_\w+", sql))
        sources = _SOURCE.search(sql) is not None
        made = _VIEW.match(sql)
        created = made is not None and views == {made[1]}
        dropped = _DROP.match(sql) is not None and not sources
        if (views or sources) and not (created or dropped):
            changes.append(sql)
    return changes


def _views(text: str) -> dict[str, str]:
    """The views `text` creates, each with its body, from the statements the runner sends."""
    return {
        made[1]: " ".join(made[2].split())
        for sql in split_statements(text)
        if (made := _VIEW.match(sql))
    }


def _last_views() -> dict[str, tuple[int, str]]:
    """Each view as the last migration that defines it leaves it, with that file's number."""
    views: dict[str, tuple[int, str]] = {}
    for number, text in _migrations():
        for name, body in _views(text).items():
            views[name] = (number, body)
    return views


def test_later_migrations_change_a_view_only_by_creating_it_and_no_source() -> None:
    for number, text in _migrations():
        if number > _MADE_IN:
            assert not _unread_changes(text), number


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE VIEW loom.sql_v1_runs AS SELECT 1 FROM loom.sql_surface_scope;",
        "DROP VIEW loom.sql_v1_runs;\ncreate or replace view loom.`sql_v1_runs`\nAS SELECT 1;",
        "CREATE VIEW IF NOT EXISTS sql_v1_runs AS SELECT 1;",
        "CREATE OR REPLACE VIEW `loom`.`sql_v1_runs` AS SELECT 1;",
    ],
)
def test_the_checks_read_a_view_created_in_these_forms(sql: str) -> None:
    assert list(_views(sql)) == ["sql_v1_runs"]
    assert not _unread_changes(sql)


def test_the_checks_read_a_whole_body_and_no_comment_line() -> None:
    sql = (
        "CREATE OR REPLACE VIEW loom.sql_v1_runs AS SELECT arrayStringConcat(['a'], '; ') AS s\n"
        "FROM loom.runs WHERE org IN (SELECT org FROM loom.sql_access);\n"
        "-- CREATE OR REPLACE VIEW loom.sql_v1_runs AS SELECT 1;\n"
    )
    assert _views(sql)["sql_v1_runs"].endswith("FROM loom.sql_access)")


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE loom.sql_v1_runs\n  MODIFY QUERY SELECT 1;",
        "CREATE VIEW loom.sql_v1_runs_next AS SELECT 1;\n"
        "EXCHANGE TABLES loom.sql_v1_runs_next AND loom.sql_v1_runs;",
        "RENAME TABLE loom.sql_v1_runs_next TO loom.sql_v1_runs;",
        "ATTACH VIEW loom.sql_v1_runs AS SELECT 1;",
        'CREATE VIEW "loom"."sql_v1_runs" AS SELECT 1;',
        "CREATE VIEW loom . sql_v1_runs AS SELECT 1;",
        "CREATE OR REPLACE VIEW loom.sql_surface_scope AS SELECT 1;",
        "DROP VIEW loom.sql_surface_restricted;",
    ],
)
def test_the_checks_refuse_a_change_they_do_not_read(sql: str) -> None:
    assert len(_unread_changes(sql)) == 1


def test_the_migration_makes_the_sources_only_when_absent() -> None:
    text = dict(_migrations())[_MADE_IN]
    for name in (surface_pg.SCOPE, surface_pg.RESTRICTED):
        assert f"CREATE VIEW IF NOT EXISTS loom.{name}\n" in text, name
        assert f"OR REPLACE VIEW loom.{name}\n" not in text, name


def _reads_each_source_once(view: str, body: str) -> None:
    sources = ((surface_pg.SCOPE, "scope_rows"), (surface_pg.RESTRICTED, "restricted_rows"))
    for source, rows in sources:
        scalar = f"(SELECT groupUniqArray((org, namespace)) FROM loom.{source}) AS {rows}"
        assert body.count(f"loom.{source}") == 1 and scalar in body, (view, source)
    for table in ("loom.sql_access", "loom.namespaces", "loom.code_repos"):
        assert table not in body, (view, table)


@pytest.mark.parametrize("view", surface.VIEWS)
def test_each_view_reads_each_source_once_as_a_scalar(view: str) -> None:
    number, body = _last_views()[view]
    assert number >= _MADE_IN, view
    _reads_each_source_once(view, body)


@pytest.mark.parametrize("view", sorted(mode_views.MODE_VIEWS))
def test_each_postgres_mode_variant_reads_each_source_once_as_a_scalar(view: str) -> None:
    """Under the Postgres authority the runner puts this text in place of the migrations'
    view: it reads the sources as they do, never ClickHouse's frozen grants."""
    _reads_each_source_once(view, " ".join(mode_views.MODE_VIEWS[view].select.split()))


def test_the_clickhouse_sources_admit_what_the_views_admitted() -> None:
    """Under ClickHouse-only the sources read the tables the views' own CTEs read before."""
    views = _last_views()
    scope = views[surface_pg.SCOPE][1]
    restricted = views[surface_pg.RESTRICTED][1]
    assert scope.endswith(
        "SELECT user_name, org, namespace FROM loom.sql_access FINAL "
        "WHERE granted AND user_name = (SELECT currentUser())"
    )
    assert restricted.endswith(
        "SELECT org, namespace FROM loom.namespaces FINAL WHERE classification = 'restricted' "
        "UNION ALL SELECT org, namespace FROM loom.code_repos FINAL "
        "WHERE classification = 'restricted'"
    )


def test_the_postgres_sources_read_postgres_alone_and_filter_on_the_caller() -> None:
    """The code registry's restricted repositories are a leg of the Postgres view, beside the
    directory's restricted namespaces: the source reads no ClickHouse table."""
    restricted = surface_pg.restricted_sql("loom")
    assert "code_repos" not in restricted and "FINAL" not in restricted
    text = (PG_MIGRATIONS_DIR / "125_sql_access.sql").read_text(encoding="utf-8")
    view = text.split(f"CREATE OR REPLACE VIEW loom.{surface_pg.RESTRICTED} AS", 1)[1]
    view = view.split(";", 1)[0]
    for table in ("loom.namespaces", "loom.code_repos"):
        assert view.count(f"FROM {table} WHERE classification = 'restricted'") == 2, table
    for sql, table in (
        (restricted, surface_pg.RESTRICTED_TABLE),
        (surface_pg.scope_sql("loom"), surface_pg.SCOPE_TABLE),
    ):
        assert f"FROM loom.{table} WHERE user_name = (SELECT currentUser())" in sql
        assert "DEFINER = CURRENT_USER SQL SECURITY DEFINER" in sql
    # Closed, the scope view first; neither reads a table.
    scope, restricted = surface_pg.closed_sql("loom")
    assert scope.startswith(f"CREATE OR REPLACE VIEW loom.{surface_pg.SCOPE} ")
    assert restricted.startswith(f"CREATE OR REPLACE VIEW loom.{surface_pg.RESTRICTED} ")
    for sql, body in ((scope, surface_pg.CLOSED_SCOPE), (restricted, surface_pg.CLOSED_RESTRICTED)):
        assert sql.endswith(f"AS {body}") and body.endswith("WHERE 0") and " FROM " not in body


def test_each_postgres_view_has_the_columns_its_table_declares() -> None:
    text = (PG_MIGRATIONS_DIR / "125_sql_access.sql").read_text(encoding="utf-8")
    bodies = dict(re.findall(r"CREATE OR REPLACE VIEW loom\.(\w+)[^\n]*\n(.*?);", text, re.S))
    for view, columns in surface_pg.TABLES.values():
        selected = re.split(r"\sFROM\s", bodies[view].removeprefix("SELECT "), maxsplit=1)[0]
        # Each item's alias or column; a comma inside a call's parentheses splits nothing.
        items = re.split(r",(?![^(]*\))", selected)
        assert tuple(re.split(r"\s+AS\s+|\.", i.strip())[-1] for i in items) == columns, view
