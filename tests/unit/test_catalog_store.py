"""The statements of `loom.knowledge_source_cards`: the one row builder, which starts from
the stored row of its key and changes only what it is asked to, the columns and the key
the dump declares, and the reads and deletes, every value bound as a parameter."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import rmt_carry
from server.knowledge.domain.catalog_card import item_key_of
from server.knowledge.store import catalog as store
from server.knowledge.store.catalog import (
    CARD_COLUMNS,
    CARD_DEFAULTS,
    ROW_COLUMNS,
    TABLE_CARDS,
    CardRow,
    card_row,
)
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.schema_ddl import column_names, ddl

# The card table's own statements run, not the unit default's drop.
pytestmark = pytest.mark.source_controls


def _stored(**over: Any) -> CardRow:
    row = card_row(
        None,
        "acme",
        "support",
        "help-center",
        source_id="s_1",
        changes={
            "description": "Holds the help articles",
            "tags": ["team:a"],
            "item_descriptions": {"channel:C1": "one"},
            "item_tags": {"channel:C1": ["team:x"]},
            "authority": "primary",
        },
        actor="alice",
        version=1,
    )
    return {**row, **over}  # type: ignore[typeddict-item]


def test_the_row_has_exactly_the_tables_columns_and_carries_them() -> None:
    assert set(_stored()) == set(CARD_COLUMNS)
    assert rmt_carry.carries(TABLE_CARDS)


def test_the_carry_key_is_the_tables_key_with_the_source_id() -> None:
    """An older build's write carries a later column from the newest row of its key: with
    the source id in it, never from an earlier source of the same name."""
    (order_by,) = re.findall(r"ORDER BY \(([^)]*)\)", ddl("knowledge_source_cards"))
    assert rmt_carry.key(TABLE_CARDS) == tuple(order_by.split(", "))
    assert rmt_carry.key(TABLE_CARDS) == ("org", "namespace", "card_key", "source_id")


def test_the_dumps_columns_are_the_row_and_the_registered_card_columns() -> None:
    assert set(column_names("knowledge_source_cards")) == {*ROW_COLUMNS, *CARD_DEFAULTS}


def test_the_row_names_the_writer_and_an_asserted_class() -> None:
    row = _stored()
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    assert row["actor"] == row["updated_by"] == "alice"
    assert row["source_class"] == "asserted"
    assert row["version"] == 1


def test_a_write_starts_from_the_stored_row_and_changes_only_its_keys() -> None:
    stored = _stored()
    row = card_row(
        stored,
        "acme",
        "support",
        "help-center",
        source_id="s_1",
        changes={"tags": ["team:b"]},
        actor="bob",
        version=2,
    )
    assert row["tags"] == ["team:b"]
    for column in CARD_DEFAULTS:
        if column != "tags":
            assert row[column] == stored[column], column  # type: ignore[literal-required]
    assert row["updated_by"] == "bob"
    assert row["version"] == 2


def test_a_first_write_starts_from_the_defaults() -> None:
    row = card_row(
        None,
        "acme",
        "support",
        "help-center",
        source_id="s_2",
        changes={"tags": ["team:b"]},
        actor="bob",
        version=2,
    )
    assert row["source_id"] == "s_2"
    assert row["tags"] == ["team:b"]
    assert row["description"] == "" and row["authority"] == "unrated"
    assert row["item_descriptions"] == {} and row["item_tags"] == {}


def test_a_change_outside_the_registered_columns_raises() -> None:
    with pytest.raises(ValueError, match="not a card column: source_id"):
        card_row(
            None,
            "acme",
            "support",
            "x",
            source_id="s_1",
            changes={"source_id": "s_9"},
            actor="a",
            version=1,
        )


def test_the_row_shares_no_list_or_map_with_its_inputs() -> None:
    stored = _stored()
    row = card_row(
        stored, "acme", "support", "x", source_id="s_1", changes={}, actor="a", version=2
    )
    row["tags"].append("team:z")
    row["item_tags"]["channel:C1"].append("team:z")
    assert stored["tags"] == ["team:a"]
    assert stored["item_tags"] == {"channel:C1": ["team:x"]}
    blank = store.blank_changes()
    blank["tags"].append("team:z")
    assert CARD_DEFAULTS["tags"] == []


async def test_a_write_read_binds_every_key_across_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on(f"FROM {TABLE_CARDS} FINAL", [dict(_stored())]).install(monkeypatch)
    help_center = ("support", "help-center", "s_1")
    rows = await store.read_cards("acme", [help_center, ("archive", "repo:r1", ""), help_center])
    assert list(rows) == [help_center]
    (read,) = ch.statements(TABLE_CARDS)
    assert (
        "(namespace, card_key, source_id) IN {keys:Array(Tuple(String, String, String))}"
        in read.sql
    )
    assert read.params == {
        "org": "acme",
        "keys": [("archive", "repo:r1", ""), help_center],
        "limit": 2,
    }
    assert "acme" not in read.sql and "help-center" not in read.sql


async def test_a_shown_read_picks_each_card_by_its_name_and_source_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on(f"FROM {TABLE_CARDS} FINAL", [dict(_stored())]).install(monkeypatch)
    rows = await store.read_shown_cards("acme", "support", [("help-center", "s_1"), ("b", "s_2")])
    assert list(rows) == [("help-center", "s_1")]
    (read,) = ch.statements(TABLE_CARDS)
    assert "(card_key, source_id) IN {keys:Array(Tuple(String, String))}" in read.sql
    assert read.params == {
        "org": "acme",
        "ns": "support",
        "keys": [("b", "s_2"), ("help-center", "s_1")],
        "limit": 2,
    }


async def test_a_shown_read_takes_only_the_item_maps_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on(f"FROM {TABLE_CARDS} FINAL", []).install(monkeypatch)
    await store.read_shown_cards("acme", "support", [("a", "s_1")])
    await store.read_shown_cards("acme", "support", [("a", "s_1")], maps=("item_descriptions",))
    plain, described = (s.sql for s in ch.statements(TABLE_CARDS))
    assert "item_descriptions" not in plain and "item_tags" not in plain
    assert "item_descriptions" in described and "item_tags" not in described
    for sql in (plain, described):
        for column in ("card_key", "source_id", "description", "tags", "authority"):
            assert f" {column}," in sql or f" {column} FROM" in sql, (column, sql)


async def test_the_next_version_is_of_the_cards_whole_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on("max(version)", [{"v": 7}]).install(monkeypatch)
    assert await store.card_next_version("acme", "support", "help-center", "s_1") == 7
    (read,) = ch.statements("max(version)")
    assert read.params == {"k0": "acme", "k1": "support", "k2": "help-center", "k3": "s_1"}
    assert "source_id = {k3:String}" in read.sql


async def test_a_namespace_delete_is_a_lightweight_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)
    await store.delete_namespaces("acme", ["b", "a", "b"])
    (stmt,) = ch.statements("DELETE FROM")
    assert stmt.sql.startswith(f"DELETE FROM {TABLE_CARDS} ")
    assert "ALTER" not in stmt.sql
    assert stmt.params == {"org": "acme", "namespaces": ["a", "b"]}


async def test_a_write_inserts_the_built_row(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)
    row = _stored()
    await store.write_card(row)
    assert ch.inserted(TABLE_CARDS) == [dict(row)]


async def test_the_link_hosts_read_asks_for_the_hosts_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on("FROM loom.documents", [{"host": "wiki.example.com"}])
    ch.install(monkeypatch)
    asked = ["wiki.example.com", "example.com", "wiki.example.com"]
    hosts = await store.source_link_hosts("acme", "support", "source-id:s_1", asked)
    assert hosts == ["wiki.example.com"]
    (read,) = ch.statements("FROM loom.documents")
    assert read.params == {
        "org": "acme",
        "ns": "support",
        "tag": "source-id:s_1",
        "hosts": ["example.com", "wiki.example.com"],
        "limit": 2,
    }
    assert "IN {hosts:Array(String)}" in read.sql and "LIMIT 1 BY host" in read.sql
    assert "wiki.example.com" not in read.sql


# ---- the catalogue leg's reads


async def test_a_copy_page_reads_by_address_with_no_final_and_binds_every_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts = {
        "source_catalog_tags": ["team:a"],
        "source_created_at": "2026-01-02T00:00:00+00:00",
        "source_author": "",
        "source_item_type": "",
    }
    row = {"source_uri": "doc://b", "tags": ["source:decks", "team:a"], "facts": facts}
    ch = RecordingCH().on("FROM loom.documents", [row]).install(monkeypatch)
    (copy,) = await store.copy_page(
        "acme", "support", tag="source:decks", actor="sync", after="doc://a", limit=2000
    )
    assert copy == store.CopyRow(
        uri="doc://b",
        tags=["source:decks", "team:a"],
        stamped=["team:a"],
        facts={
            "source_created_at": "2026-01-02T00:00:00+00:00",
            "source_author": "",
            "source_item_type": "",
        },
    )
    (read,) = ch.statements("FROM loom.documents")
    assert "FINAL" not in read.sql
    assert "ORDER BY source_uri, version DESC LIMIT 1 BY source_uri" in read.sql
    assert read.sql.count("JSONExtract") == 1  # each row's metadata parsed once
    assert read.params == {
        "org": "acme",
        "ns": "support",
        "after": "doc://a",
        "tag": "source:decks",
        "actor": "sync",
        "n": 2000,
    }
    assert "support" not in read.sql and "decks" not in read.sql


async def test_the_copies_marks_are_one_read_with_a_mark_per_ownership_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"owner_tag": "source:a", "n": 3, "newest": 70}
    ch = RecordingCH().on("FROM loom.documents", [row]).install(monkeypatch)
    marks = await store.copies_marks("acme", "support", ["source:b", "source:a", "source:a"])
    assert marks == {"source:a": "3:70", "source:b": "0:0"}  # a tag no row carries
    (read,) = ch.statements("FROM loom.documents")
    assert "FINAL" not in read.sql and "GROUP BY owner_tag" in read.sql
    assert read.params == {
        "org": "acme",
        "ns": "support",
        "tags": ["source:a", "source:b"],
        "n": 2,
    }


async def test_the_newest_clocks_of_every_org_are_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The governance pass reads the newest clocks row of every source of every org it
    serves in one statement, bounded per org asked."""
    at = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
    row = {"org": "globex", "namespace": "sales", "source_id": "s_1", "computed_at": at}
    ch = RecordingCH().on(f"FROM {store.TABLE_STATS}", [{**row, "body": "{}"}])
    ch.install(monkeypatch)
    found = await store.newest_clocks(["globex", "acme", "acme"])
    assert found == {("globex", "sales", "s_1"): (at, "{}")}
    (read,) = ch.statements(store.TABLE_STATS)
    assert read.params == {"orgs": ["acme", "globex"], "limit": 2 * store.STATS_SOURCES_READ_MAX}
    assert "org IN {orgs:Array(String)}" in read.sql and "namespace = home_namespace" in read.sql
    assert "GROUP BY org, namespace, source_id" in read.sql
    assert await store.newest_clocks([]) == {}
    assert len(ch.statements(store.TABLE_STATS)) == 1  # no org, no statement


async def test_the_newest_rows_of_a_namespaces_sources_bind_the_kinds_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a kind is written into the statement's text rather than bound."""
    at = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
    row = {"source_id": "s_1", "kind": "probe", "computed_at": at, "body": "{}"}
    ch = RecordingCH().on(f"FROM {store.TABLE_STATS}", [row]).install(monkeypatch)
    found = await store.newest_of("acme", "support", ["s_2", "s_1", "s_1"], ["probe", "fields"])
    assert found == {("s_1", "probe"): (at, "{}")}
    (read,) = ch.statements(store.TABLE_STATS)
    assert "kind IN {kinds:Array(String)}" in read.sql and "'probe'" not in read.sql
    assert "GROUP BY org, namespace, source_id, kind" in read.sql
    assert read.params == {
        "kinds": ["fields", "probe"],
        "org": "acme",
        "ns": "support",
        "ids": ["s_1", "s_2"],
        "limit": 4,
    }
    assert await store.newest_of("acme", "support", ["s_1"], []) == {}
    assert len(ch.statements(store.TABLE_STATS)) == 1  # no kind, no statement


async def test_a_stats_read_takes_the_columns_a_card_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().on(f"FROM {store.TABLE_STATS}", []).install(monkeypatch)
    at = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
    await store.read_stats("acme", [("support", "s_1", "count", at)])
    (read,) = ch.statements(store.TABLE_STATS)
    assert read.sql.startswith(f"SELECT {', '.join(store.SHOWN_COLUMNS)} FROM")
    assert set(store.SHOWN_COLUMNS) < set(store.STAT_COLUMNS)
    assert not {"body", "home_namespace", "source_name"} & set(store.SHOWN_COLUMNS)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_item_key_in_sql_is_item_key_of() -> None:
    """The item key a count statement groups copies by is the one a copy's tags follow."""
    uris = [
        "slack://T0123ABCD/C0123ABCD/1700000000.000100",
        "slack://T0123ABCD/C0123ABCD/day/2026-01-05",
        "slack://T0123ABCD/C0123ABCD/1700000000.000100#s_1",
        "slack://T0123ABCD",
        "slack://T0123ABCD//1700000000.000100",
        "https://docs.example.com/document/d/doc1/edit",
        "repo://acme/app/docs/intro.md",
    ]
    rows = clickhouse_local.run(
        [],
        f"SELECT source_uri, {store.ITEM_KEY_SQL} AS item"
        " FROM (SELECT arrayJoin({uris:Array(String)}) AS source_uri)",
        {"uris": uris},
    )
    assert {r["source_uri"]: r["item"] for r in rows} == {u: item_key_of(u) for u in uris}


async def test_the_card_tags_are_read_by_key_across_orgs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {
        "org": "acme",
        "namespace": "support",
        "card_key": "help-center",
        "source_id": "s_1",
        "tags": ["team:a"],
        "item_tags": {},
        "version": 3,
    }
    ch = RecordingCH().on(f"FROM {TABLE_CARDS} FINAL", [row]).install(monkeypatch)
    keys = [("acme", "support", "help-center", "s_1"), ("globex", "sales", "repo:r1", "")]
    found = await store.read_card_tags(keys)
    assert found == {keys[0]: row}
    (read,) = ch.statements(TABLE_CARDS)
    assert "item_descriptions" not in read.sql and "description" not in read.sql
    assert "(org, namespace, card_key, source_id) IN" in read.sql
    assert read.params == {"keys": sorted(keys), "limit": 2}


async def test_the_repository_cards_are_the_rows_of_no_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on(f"FROM {TABLE_CARDS} FINAL", []).install(monkeypatch)
    await store.repository_cards()
    (read,) = ch.statements(TABLE_CARDS)
    assert "startsWith(card_key, 'repo:') AND source_id = ''" in read.sql
    assert read.params == {"limit": store.CARDS_FLEET_READ}


async def test_the_owner_states_are_read_by_key_and_written_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {
        "org": "acme",
        "namespace": "support",
        "state_key": "catalog_tags:s_1",
        "detail": '{"a": 1}',
    }
    ch = RecordingCH().on("FROM loom.code_index_state FINAL", [state]).install(monkeypatch)
    keys = [("acme", "support", "catalog_tags:s_1"), ("globex", "support", "catalog_tags:s_2")]
    assert await store.read_owner_states(keys + keys[:1]) == {keys[0]: {"a": 1}}
    (read,) = ch.statements("code_index_state")
    assert "(org, namespace, state_key) IN" in read.sql
    assert read.params == {"keys": keys, "limit": 2}
    await store.write_owner_state("acme", "support", "catalog_tags:s_1", {"pending": False})
    (written,) = ch.inserted("loom.code_index_state")
    assert (written["namespace"], written["state_key"], written["detail"]) == (
        "support",
        "catalog_tags:s_1",
        '{"pending": false}',
    )
