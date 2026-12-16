"""`check: false` under the Postgres authority, against a server run with
LOOM_STORAGE_AUTHORITY=postgres: the switch is held by the document's head and published
to ClickHouse's loom.documents, and a later text write keeps it. Skipped against a server
of the ClickHouse authority (the ClickHouse case is in test_document_check.py)."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration.test_knowledge_pg_heads import _ch_published, _head
from tests.integration.test_knowledge_pg_heads import call as call
from tests.integration.test_knowledge_pg_heads import ns as ns
from tests.integration.test_knowledge_pg_heads import org as org
from tests.integration.test_knowledge_pg_heads import pg_conn as pg_conn

pytestmark = pytest.mark.asyncio


async def _stored(pg_conn: Any, org: str, ns: str, uri: str) -> dict[str, Any]:
    """The head's row, after checking ClickHouse holds the same row."""
    from server.knowledge.store.pg_documents import decode_row

    head = await _head(pg_conn, org, ns, uri)
    assert head is not None and not head["deleted"]
    stored = decode_row(head["row"])
    assert await _ch_published(org, ns, uri, list(stored)) == stored
    return stored


async def test_check_off_survives_a_write_under_the_postgres_authority(
    call: Any, pg_conn: Any, org: str, ns: str
) -> None:
    uri = "guide/ops.md"
    await call("knowledge.upsert", {"source_uri": uri, "content": "# Ops\n\nFirst text.\n"})
    assert (await _stored(pg_conn, org, ns, uri))["check_off"] == 0
    out = await call("knowledge.update_metadata", {"source_uri": uri, "check": False})
    assert out["check"] is False
    assert (await _stored(pg_conn, org, ns, uri))["check_off"] == 1
    await call("knowledge.upsert", {"source_uri": uri, "content": "# Ops\n\nSecond text.\n"})
    stored = await _stored(pg_conn, org, ns, uri)
    assert stored["content"] == "# Ops\n\nSecond text.\n" and stored["check_off"] == 1
    out = await call("knowledge.update_metadata", {"source_uri": uri, "check": True})
    assert out["check"] is True
    assert (await _stored(pg_conn, org, ns, uri))["check_off"] == 0
