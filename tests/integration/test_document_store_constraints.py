"""loom.documents refuses, by its own CHECK constraint, an insert of a row that holds an
access list outside a mirror, whatever wrote it, and stores the same row in a mirror
(docs/architecture/document-sources.md, The mirror)."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest

from tests.integration._resources import unique_org

LISTED = (
    '{"anyone":false,"domains":[],"emails":["a@example.com"],"groups":[],"owner":"","unread":false}'
)


async def test_an_access_list_is_stored_in_a_mirror_and_refused_elsewhere() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from clickhouse_connect.driver.exceptions import DatabaseError

    from server.core.ch import get_client, set_query_tag
    from server.core.ch_errors import error_code
    from server.core.naming import new_mirror_name
    from server.knowledge.store import documents as documents_repo

    ch = get_client()
    set_query_tag("test.document_store_constraints")
    org, mirror = unique_org("access-home"), new_mirror_name()
    row = documents_repo.build_document_row(
        prior=None,
        org=org,
        namespace=mirror,
        source_uri="gdrive:file#00000000-0000-0000-0000-000000000001",
        title="Plan",
        content="The plan.",
        version=documents_repo.version_past(),
        ingested_at=datetime.now(UTC).replace(microsecond=0, tzinfo=None),
        access_json=LISTED,
    )
    keep = {"async_insert": 0, "wait_for_async_insert": 1}
    try:
        await ch.connect()
        await ch.insert("loom.documents", [dict(row)], settings=keep)
        [stored] = await ch.query_all(
            f"SELECT {', '.join(documents_repo.DOCUMENT_COLUMNS)} FROM loom.documents FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            {"org": org, "ns": mirror},
        )
        assert {**stored, "doc_id": str(stored["doc_id"])} == row

        # The same row in an ordinary namespace, sent past the row builder's refusal.
        with pytest.raises(DatabaseError) as refused:
            await ch.insert("loom.documents", [{**row, "namespace": "team"}], settings=keep)
        assert error_code(refused.value) == 469
        assert "access_list_in_mirror_only" in str(refused.value)
        # A row without a list is stored in an ordinary namespace.
        await ch.insert(
            "loom.documents", [{**row, "namespace": "team", "access_json": ""}], settings=keep
        )
        held = await ch.query_all(
            "SELECT namespace, access_json FROM loom.documents FINAL WHERE org = {org:String}"
            " ORDER BY namespace",
            {"org": org},
        )
        assert held == [
            {"namespace": mirror, "access_json": LISTED},
            {"namespace": "team", "access_json": ""},
        ]
    finally:
        await ch.disconnect()
