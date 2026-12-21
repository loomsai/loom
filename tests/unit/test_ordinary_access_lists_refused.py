"""The migration that makes loom.documents refuse an access list outside a mirror first
looks for live heads that hold one in an ordinary namespace, and refuses to run, naming
each namespace and its count, while it finds any (docs/architecture/document-sources.md,
The mirror)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from server.core.listed_names import NAME_NOT_SHOWN
from server.core.paths import MIGRATIONS_DIR
from server.core.schema import migrate, prechecks
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, migration_client
from tests.unit.clickhouse_local import ddl as local_ddl

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

CHECK = "access_lists_in_mirrors.sql"
MIRROR = "acl-0123456789abcdef01234567"
LISTED = (
    '{"anyone":false,"domains":[],"emails":["a@example.com"],"groups":[],"owner":"","unread":false}'
)


def _server(*rows: str, documents: bool = True) -> Client:
    """loom.documents holding `rows`, written before the store refused a list outside a
    mirror, as the migration client the check takes; no table without `documents`."""
    made = (
        [
            local_ddl("documents"),
            "ALTER TABLE loom.documents DROP CONSTRAINT access_list_in_mirror_only",
        ]
        if documents
        else []
    )
    return migration_client(LocalCH("SET enable_quantized_codec = 1", *made, *rows))


def _row(ns: str, uri: str, version: int, *, access: str = LISTED, deleted: bool = False) -> str:
    superseded = "now()" if deleted else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version,"
        f" superseded_at, access_json) VALUES ('o', '{ns}', '{uri}', 'c', {version},"
        f" {superseded}, '{access}')"
    )


def _check(server: Client) -> None:
    prechecks.PRECHECKS[CHECK](server)


def test_the_check_is_keyed_by_the_migration_file_that_adds_the_constraint() -> None:
    names = {migrate._unnumbered(p.name) for p in MIGRATIONS_DIR.glob("*.sql")}
    assert CHECK in names
    assert prechecks.PRECHECKS[CHECK] is prechecks.no_ordinary_access_lists


@needs_clickhouse
def test_a_live_head_with_a_list_outside_a_mirror_refuses_the_run() -> None:
    rows = [_row("team", "a", 1), _row("team", "b", 1), _row("legal", "c", 1)]
    with pytest.raises(RuntimeError) as refused:
        _check(_server(*rows, _row("team", "d", 1, access="")))
    text = str(refused.value)
    assert "'o/legal' (1), 'o/team' (2)" in text, text
    assert "knowledge.delete" in text


@needs_clickhouse
def test_two_names_that_cannot_be_listed_keep_both_counts() -> None:
    first, second = "a" * 2050, "b" * 2050
    rows = [_row(first, "a", 1), _row(second, "b", 1), _row(second, "c", 1)]
    with pytest.raises(RuntimeError) as refused:
        _check(_server(*rows))
    text = str(refused.value)
    assert f"{NAME_NOT_SHOWN} (1, 2)" in text or f"{NAME_NOT_SHOWN} (2, 1)" in text, text
    assert first not in text and second not in text


@needs_clickhouse
def test_superseded_versions_and_mirror_heads_pass_the_check() -> None:
    _check(
        _server(
            # A listed version replaced by one without a list, and one deleted since.
            _row("team", "a", 1),
            _row("team", "a", 2, access=""),
            _row("team", "b", 1),
            _row("team", "b", 2, access="", deleted=True),
            # A mirror's live heads hold their lists.
            _row(MIRROR, "c", 1),
            _row(MIRROR, "d", 1),
            _row("team", "e", 1, access=""),
        )
    )


@needs_clickhouse
def test_a_server_whose_documents_table_is_not_made_yet_passes_the_check() -> None:
    _check(_server(documents=False))


@needs_clickhouse
def test_the_refusal_names_ten_namespaces_and_counts_the_rest() -> None:
    live = (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, access_json)"
        f" SELECT 'o', concat('ns-', toString(number)), 'u', 'c', 1, '{LISTED}'"
        " FROM numbers(13)"
    )
    with pytest.raises(RuntimeError, match=re.escape("and 3 more")):
        _check(_server(live))
