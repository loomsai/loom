import json
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from server.core.ch import query_settings
from server.core.errors import OverloadedError
from server.erasure.app.connected_accounts import require_restore_erased
from server.knowledge.app.connected_restore import _metadata
from server.knowledge.domain.sources import mirror_synced, options_in, served
from server.knowledge.store import sources
from tests.unit.ch_fake import RecordingCH

CONNECTION = UUID("abcd0000-1234-4abc-8000-0000ffffffff")
SOURCE = UUID("dcba0000-1234-4abc-8000-0000ffffffff")
RAW_CONFIG = ' {"opaque-config": '
RAW_ITEMS = '[{"opaque-items": 1}, '


def _row() -> dict[str, Any]:
    return {
        "org": "tenant",
        "namespace": "docs",
        "name": "selected",
        "source_kind": "mcp",
        "source_id": SOURCE,
        "credential_mode": "worker",
        "owner_subject": "reader",
        "connection_id": str(CONNECTION),
        "active": False,
    }


async def test_worker_metadata_roundtrip_keeps_raw_payload_and_stays_inactive():
    row = dict(
        _row(), config_json=RAW_CONFIG, items_json=RAW_ITEMS, options_json='{"opaque-later":1}'
    )
    ch = RecordingCH().on("loom.knowledge_sources FINAL", [row])
    source = await sources.latest_source("tenant", "docs", "selected", ch=ch)
    assert source is not None
    assert source.config == {} and source.items == [] and source.crawl_options == {}
    assert "opaque-" not in repr(source)
    assert not served(source) and not mirror_synced(source)

    await sources.insert_source(source, ch=ch)
    [written] = ch.calls[-1].rows
    for name in (
        "config_json",
        "items_json",
        "options_json",
        "credential_mode",
        "connection_id",
        "owner_subject",
    ):
        assert written[name] == row[name]
    assert written["source_id"] == str(SOURCE)
    assert not written["active"] and not written["kind"]

    with pytest.raises(ValueError, match="only inactive worker source history"):
        await sources.insert_source(replace(source, active=True), ch=ch)
    assert [call.kind for call in ch.calls] == ["query_one", "insert"]


async def test_active_worker_row_keeps_its_registration_only_in_history():
    registration = {"worker_registration": '{"version":2}'}
    items = [{"id": "urn:doc:selected", "type": "resource"}]
    row = dict(
        _row(),
        active=True,
        access="mirrored",
        config_json=json.dumps(registration),
        items_json=json.dumps(items),
    )
    ch = RecordingCH().on("loom.knowledge_sources FINAL", [row])
    source = await sources.get_source("tenant", "docs", "selected", ch=ch)
    assert source is not None
    assert source.config == {} and source.items == []
    assert source.worker_history is not None
    assert source.worker_history.config_json == row["config_json"]
    assert source.worker_history.items_json == row["items_json"]
    assert not served(source) and not mirror_synced(source)


@pytest.mark.parametrize("raw_items", ['[{"id":"urn:doc:selected"}, null]', "{}", "["])
async def test_active_worker_does_not_repair_a_damaged_selection(raw_items):
    row = dict(_row(), active=True, access="mirrored", config_json="{}", items_json=raw_items)
    ch = RecordingCH().on("loom.knowledge_sources FINAL", [row])
    source = await sources.get_source("tenant", "docs", "selected", ch=ch)
    assert source is not None
    assert source.items == []
    assert source.worker_history is not None and source.worker_history.items_json == raw_items


async def test_unreadable_worker_config_does_not_block_native_sync_inventory():
    raw_config = '{"child":' * 10_000 + "{}" + "}" * 10_000
    worker_row = dict(_row(), active=True, access="mirrored", config_json=raw_config)
    native_row = dict(
        _row(), name="native", source_kind="gdrive", credential_mode="shared", active=True
    )
    damaged_row = dict(native_row, name="damaged", config_json=raw_config)
    ch = RecordingCH().on("loom.knowledge_sources FINAL", [worker_row, native_row, damaged_row])

    worker, native, damaged = await sources.all_active_sources(ch=ch)

    assert worker.config == {} and not served(worker) and not mirror_synced(worker)
    assert worker.worker_history is not None and worker.worker_history.config_json == raw_config
    assert native.name == "native" and served(native)
    # A native row whose config cannot be decoded does not stop the inventory.
    assert damaged.name == "damaged" and damaged.worker_history is None
    # It reads as its kind's defaults, with no items.
    assert damaged.config == options_in(damaged.kind, {}) and damaged.items == []


async def test_inactive_worker_rewrite_keeps_the_legacy_only_marker():
    row = dict(
        _row(),
        kind="mcp",
        source_kind="notion",
        credential_mode="connected",
        config_json=RAW_CONFIG,
        items_json=RAW_ITEMS,
    )
    ch = RecordingCH().on("loom.knowledge_sources FINAL", [row])
    source = await sources.latest_source("tenant", "docs", "selected", ch=ch)
    assert source is not None and not served(source) and not mirror_synced(source)
    await sources.insert_source(source, ch=ch)
    written = ch.calls[-1].rows[0]
    for field in ("kind", "source_kind", "credential_mode", "config_json", "items_json"):
        assert written[field] == row[field]


@pytest.mark.parametrize(("kind", "mode"), [("mcp", "shared"), ("gdrive", "worker")])
async def test_partial_worker_marker_is_never_native(kind, mode):
    row = dict(
        _row(),
        source_kind=kind,
        credential_mode=mode,
        active=True,
        access="mirrored",
        config_json='{"worker_registration":"not a current binding"}',
        items_json='[{"id":"urn:doc:unsafely-marked"}]',
    )
    ch = RecordingCH().on("loom.knowledge_sources FINAL", [row])
    source = await sources.latest_source("tenant", "docs", "selected", ch=ch)
    assert source is not None
    assert source.config == {} and source.items == []
    assert not served(replace(source, access="namespace"))
    assert not mirror_synced(replace(source, access="mirrored"))


async def test_the_worker_inventory_reads_every_replicas_writes():
    def named(_sql, _params):
        # Every replica's writes count, as for deployment restore.
        if not query_settings().get("select_sequential_consistency"):
            return []
        return [{"org": "tenant", "connection_id": str(CONNECTION), "unreadable": 0}]

    ch = RecordingCH().on("GROUP BY org, connection_id", named)
    assert await sources.worker_restore_inventory(ch=ch) == [("tenant", str(CONNECTION), 0)]
    [query] = ch.calls
    assert "FINAL" not in query.sql
    # An assignment is left out, and every connection id but a canonical UUID is marked.
    assert "AND NOT (owner_subject = '' AND credential_mode = 'worker')" in query.sql
    for shape in (
        "owner_subject = ''",
        "toUUIDOrZero(connection_id) = toUUID('00000000-0000-0000-0000-000000000000')",
        "toString(toUUIDOrZero(connection_id)) != connection_id",
    ):
        assert shape in query.sql.split(" FROM ")[0]


async def test_registrations_are_listed_erased_and_counted_by_account():
    from server.erasure.store import census

    accounts = [str(CONNECTION)]
    bound = {"org": "tenant", "connections": accounts}
    listed = [{"namespace": "docs", "name": "selected", "source_id": SOURCE}]
    ch = RecordingCH().on("GROUP BY namespace, name, source_id", _sequential(listed))
    ch.on("SELECT count() AS n", _sequential([{"n": 2}]))
    [source] = await sources.worker_account_sources("tenant", accounts, ch=ch)
    assert (source.namespace, source.name, source.source_id) == ("docs", "selected", str(SOURCE))
    await sources.erase_worker_accounts("tenant", "docs", accounts, ch=ch)
    assert await census.worker_account_residue("tenant", accounts, ch=ch) == 2
    listing, delete, residue = ch.calls
    for statement in (listing, delete, residue):
        assert "org = {org:String}" in statement.sql and "FINAL" not in statement.sql
        assert "(source_kind = 'mcp' OR kind = 'mcp' OR credential_mode = 'worker')" in (
            statement.sql
        )
        assert "owner_subject != ''" in statement.sql
        assert "connection_id IN {connections:Array(String)}" in statement.sql
    assert delete.sql.startswith("DELETE FROM loom.knowledge_sources WHERE namespace")
    assert delete.params == {**bound, "ns": "docs"}
    assert residue.params == bound and "namespace" not in residue.sql


async def test_an_unanswered_worker_account_census_refuses():
    from server.erasure.store import census

    ch = RecordingCH().on("SELECT count() AS n", [])
    with pytest.raises(RuntimeError, match="worker_source_census_unavailable"):
        await census.worker_account_residue("tenant", [str(CONNECTION)], ch=ch)


def _sequential(rows):
    def answer(_sql, _params):
        # A row another replica wrote counts too.
        return rows if query_settings().get("select_sequential_consistency") else []

    return answer


@pytest.mark.parametrize("before", [None, 300])
async def test_owner_worker_rows_are_listed_erased_and_counted_in_every_namespace(before):
    from server.erasure.store import census

    owned = {"org": "tenant", "owner": "reader", "before": before}
    ch = RecordingCH().on("SELECT DISTINCT namespace", _sequential([{"namespace": "docs"}]))
    ch.on("SELECT count() AS n", _sequential([{"n": 2}]))
    assert await sources.worker_owner_namespaces("tenant", "reader", before=before, ch=ch) == [
        "docs"
    ]
    await sources.erase_worker_owner("tenant", "docs", "reader", before=before, ch=ch)
    assert await census.worker_source_residue("tenant", "reader", before=before, ch=ch) == 2
    listing, delete, residue = ch.calls
    for statement in (listing, delete, residue):
        assert "owner_subject = {owner:String}" in statement.sql
        assert "(source_kind = 'mcp' OR kind = 'mcp' OR credential_mode = 'worker')" in (
            statement.sql
        )
        assert "FINAL" not in statement.sql
        assert ("toUnixTimestamp(created_at) < {before:Int64}" in statement.sql) == (
            before is not None
        )
    assert delete.sql.startswith("DELETE FROM loom.knowledge_sources WHERE namespace")
    assert delete.params == {**owned, "ns": "docs"}
    assert residue.params == owned
    assert "namespace" not in residue.sql


async def test_owner_worker_namespaces_refuse_past_the_bound(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_connected_registry_scan_limit", 1)
    rows = [{"namespace": "a"}, {"namespace": "b"}]
    ch = RecordingCH().on("SELECT DISTINCT namespace", _sequential(rows))
    with pytest.raises(RuntimeError, match="worker_source_owner_bound"):
        await sources.worker_owner_namespaces("tenant", "reader", before=None, ch=ch)


async def test_an_unanswered_worker_census_refuses():
    from server.erasure.store import census

    ch = RecordingCH().on("SELECT count() AS n", [])
    with pytest.raises(RuntimeError, match="worker_source_census_unavailable"):
        await census.worker_source_residue("tenant", "reader", before=None, ch=ch)


async def test_worker_owner_listing_is_bounded_and_refuses_past_the_bound(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_connected_registry_scan_limit", 2)
    rows = [{"org": "tenant", "owner_subject": f"owner-{n}"} for n in range(3)]
    ch = RecordingCH().on("SELECT DISTINCT org, owner_subject", rows)
    with pytest.raises(RuntimeError, match="worker_source_owner_bound"):
        await sources.worker_history_owners(ch=ch)
    [query] = ch.calls
    assert query.params == {"limit": 3}

    ch = RecordingCH().on("SELECT DISTINCT org, owner_subject", rows[:2])
    owners = await sources.worker_history_owners(org="tenant", ch=ch)
    assert owners == [("tenant", "owner-0"), ("tenant", "owner-1")]
    assert ch.calls[0].params == {"limit": 3, "org": "tenant"}


async def test_a_retired_worker_marked_crawl_row_keeps_no_selected_addresses():
    nested = "[" * 100_000 + "]" * 100_000
    row = dict(_row(), source_kind="mcp", credential_mode="crawl", options_json=nested)
    ch = RecordingCH().on("loom.knowledge_sources FINAL", [row])
    source = await sources.latest_source("tenant", "docs", "selected", ch=ch)
    assert source is not None and source.crawl_options == {}
    await sources.insert_source(replace(source, active=False), ch=ch)
    assert ch.calls[-1].rows[0]["options_json"] == "{}"


async def test_deployment_restore_reads_the_native_inventory_with_no_worker_read():
    """The worker step runs before the native cleanup and owns the worker rows."""
    ch = RecordingCH(strict=False)
    assert await _metadata(ch) == ([], [])
    accounts, history = ch.calls
    assert "FROM loom.connected_accounts" in accounts.sql
    assert "credential_mode = 'connected' AND NOT (source_kind = 'mcp'" in history.sql


async def test_deployment_restore_census_counts_a_native_connected_row_on_a_lagging_replica():
    def native(_sql, _params):
        return [{"n": 1 if query_settings().get("select_sequential_consistency") else 0}]

    ch = (
        RecordingCH()
        .on("FROM loom.connected_accounts", [{"n": 0}])
        .on("FROM loom.knowledge_sources", native)
    )
    with pytest.raises(OverloadedError, match="restore cleanup is incomplete"):
        await require_restore_erased(ch=ch)
    # A worker-marked row is the worker step's to verify, never this census's.
    assert ch.calls[-1].sql.endswith(
        "WHERE credential_mode = 'connected' AND NOT "
        "(source_kind = 'mcp' OR kind = 'mcp' OR credential_mode = 'worker')"
    )


async def test_the_worker_account_census_counts_a_row_on_a_lagging_replica():
    from server.erasure.app.connected_accounts import require_worker_accounts_erased

    def left(_sql, _params):
        return [{"n": 1 if query_settings().get("select_sequential_consistency") else 0}]

    ch = RecordingCH().on("FROM loom.knowledge_sources", left)
    with pytest.raises(OverloadedError, match="worker-source cleanup is incomplete; retry"):
        await require_worker_accounts_erased("tenant", [str(CONNECTION)], ch=ch)


async def test_connected_history_answers_string_source_ids_from_uuid_columns():
    # ClickHouse returns a UUID column as uuid.UUID; restore requires strings.
    row = {
        "org": "tenant",
        "namespace": "docs",
        "name": "selected",
        "source_id": SOURCE,
        "source_kind": "notion",
        "owner_subject": "reader",
        "connection_id": "abc/0def",
    }
    ch = RecordingCH().on("SELECT DISTINCT org, namespace", [row])
    [source] = await sources.connected_history(owner=("tenant", "reader", "notion"), ch=ch)
    assert source.source_id == str(SOURCE) and isinstance(source.source_id, str)
