"""`dated_at` holds a document's date: its source date when its metadata holds one the
column can read, else its write time. The migrations' own statements run on
clickhouse-local over rows written before them (the columns are computed on read) and
after them (computed by an insert that names neither column, as a build that predates
them makes)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.unit.clickhouse_local import CLICKHOUSE, migration, run

pytestmark = pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")

# The columns, then the range check that also holds on ClickHouse 26.8.
MIGRATIONS = ("142_document_source_columns.sql", "293_dated_at_before_1970.sql")
WRITTEN = "2024-01-02 03:04:05"
LINK = "https://pages.example.com/page-1?tab=2"

# name -> (the document's metadata, the `dated_at` it reads, the `source_link` it reads)
CASES: dict[str, tuple[Any, str, str]] = {
    "dated": ({"source_modified_at": "2024-05-01T10:00:00+00:00"}, "2024-05-01 10:00:00", ""),
    "offset": ({"source_modified_at": "2024-05-01T12:30:00+02:30"}, "2024-05-01 10:00:00", ""),
    # The form a write stores a time with a fraction of a second in.
    "fraction": (
        {"source_modified_at": "2024-05-01T10:00:00.250000+00:00"},
        "2024-05-01 10:00:00",
        "",
    ),
    "first": ({"source_modified_at": "1970-01-01T00:00:00+00:00"}, "1970-01-01 00:00:00", ""),
    "last": ({"source_modified_at": "2099-12-31T23:59:59+00:00"}, "2099-12-31 23:59:59", ""),
    "linked": (
        {"source_link": LINK, "source_modified_at": "2024-05-01T10:00:00Z"},
        "2024-05-01 10:00:00",
        LINK,
    ),
    "undated": ({"source_link": LINK, "team": "db"}, WRITTEN, LINK),
    "no-metadata": ({}, WRITTEN, ""),
    "unreadable": ({"source_modified_at": "last Tuesday"}, WRITTEN, ""),
    "empty": ({"source_modified_at": "", "source_link": ""}, WRITTEN, ""),
    "not-text": ({"source_modified_at": {"at": 1}}, WRITTEN, ""),
    "year-0001": ({"source_modified_at": "0001-01-01T00:00:00+00:00"}, WRITTEN, ""),
    "year-1969": ({"source_modified_at": "1969-12-31T23:59:59+00:00"}, WRITTEN, ""),
    "fraction-1969": ({"source_modified_at": "1969-12-31T23:59:59.500000+00:00"}, WRITTEN, ""),
    "year-2100": ({"source_modified_at": "2100-01-01T00:00:00+00:00"}, WRITTEN, ""),
    "year-2101": ({"source_modified_at": "2101-06-01T00:00:00+00:00"}, WRITTEN, ""),
    "year-9999": ({"source_modified_at": "9999-12-31T23:59:59+00:00"}, WRITTEN, ""),
    "offset-into-1969": ({"source_modified_at": "1970-01-01T00:30:00+01:00"}, WRITTEN, ""),
    "offset-into-2100": ({"source_modified_at": "2099-12-31T23:30:00-01:00"}, WRITTEN, ""),
}


def _insert(table: str, column: str, prefix: str) -> str:
    """An insert of every case that names the metadata and the write time alone."""
    values = ", ".join(
        f"('{prefix}/{name}', '{json.dumps(metadata)}', '{WRITTEN}')"
        for name, (metadata, _, _) in CASES.items()
    )
    return f"INSERT INTO loom.{table} (source_uri, {column}, ingested_at) VALUES {values}"


def _setup() -> list[str]:
    tables = [("chunks", "doc_metadata"), ("documents", "metadata")]
    created = [
        f"CREATE TABLE loom.{table} (source_uri String, {column} String, "
        "ingested_at DateTime) ENGINE MergeTree ORDER BY source_uri"
        for table, column in tables
    ]
    before = [_insert(table, column, "before") for table, column in tables]
    after = [_insert(table, column, "after") for table, column in tables]
    migrated = [statement for name in MIGRATIONS for statement in migration(name)]
    # Twice: a boot that runs the migrations again changes nothing.
    return [*created, *before, *migrated, *migrated, *after]


@pytest.mark.parametrize("table", ["chunks", "documents"])
def test_dated_at_is_the_source_date_or_the_write_time(table: str) -> None:
    """Fails when a row with an unreadable date, one outside 1970 to 2100 or none does
    not read its write time, when a date's offset is not applied, or when a row written
    before the migration reads another date than one written after it."""
    rows = run(_setup(), f"SELECT source_uri, toString(dated_at) AS dated_at FROM loom.{table}")
    read = {r["source_uri"]: r["dated_at"] for r in rows}
    assert read == {
        f"{prefix}/{name}": dated
        for prefix in ("before", "after")
        for name, (_, dated, _) in CASES.items()
    }


def test_source_link_is_the_metadata_link_or_empty() -> None:
    """Fails when a document without a link reads anything but '', or when a stored
    link is read changed."""
    rows = run(_setup(), "SELECT source_uri, source_link FROM loom.documents")
    read = {r["source_uri"]: r["source_link"] for r in rows}
    assert read == {
        f"{prefix}/{name}": link
        for prefix in ("before", "after")
        for name, (_, _, link) in CASES.items()
    }


def test_the_columns_are_computed_and_never_inserted() -> None:
    """Fails when a column becomes one a writer must name: a build that predates the
    migration names neither, and `SELECT *` (a move's copy) must leave them out."""
    rows = run(
        _setup(),
        "SELECT table, name, type, default_kind FROM system.columns WHERE database = 'loom' "
        "AND name IN ('dated_at', 'source_link') ORDER BY table, name",
    )
    assert [(r["table"], r["name"], r["type"], r["default_kind"]) for r in rows] == [
        ("chunks", "dated_at", "DateTime", "MATERIALIZED"),
        ("documents", "dated_at", "DateTime", "MATERIALIZED"),
        ("documents", "source_link", "String", "MATERIALIZED"),
    ]
    [star] = run(_setup(), "SELECT * FROM loom.documents ORDER BY source_uri LIMIT 1")
    assert sorted(star) == ["ingested_at", "metadata", "source_uri"]
