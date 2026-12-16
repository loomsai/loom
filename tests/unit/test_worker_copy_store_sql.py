"""The registry and document reads a worker source's copy needs, run on clickhouse-local
against schema.sql: every selected copy past a page of documents, and only copy-mode
worker rows in the mirror read gate's registration read."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import UUID

import pytest

from server.knowledge.domain.mcp_identity import ResourceIdentity
from server.knowledge.domain.mcp_worker_source import WorkerSourceConfig, encode_worker_source
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import source_access
from server.knowledge.store import sources as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

_MIRROR = "acl-" + "1" * 24
_TAG = "source-id:" + str(UUID(int=5))


def _seed_documents(ch: KeptCH, count: int) -> list[str]:
    """`count` live copies under the tag, then one another writer holds and one superseded."""
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, "
            "actor) SELECT 'org', {mirror:String}, concat('copy-', leftPad(toString(number), "
            "4, '0')), 'text', [{tag:String}], 1, {actor:String} FROM numbers({n:UInt32})",
            {"mirror": _MIRROR, "tag": _TAG, "actor": SYNC_WORKER_ACTOR, "n": count},
        )
    )
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, "
            "actor, superseded_at) VALUES ('org', {mirror:String}, 'other', 't', "
            "[{tag:String}], 1, 'someone', NULL), ('org', {mirror:String}, 'gone', 't', "
            "[{tag:String}], 1, {actor:String}, now())",
            {"mirror": _MIRROR, "tag": _TAG, "actor": SYNC_WORKER_ACTOR},
        )
    )
    return [f"copy-{n:04d}" for n in range(count)]


def test_every_selected_copy_is_found_past_a_page_of_documents(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("documents"))
    uris = _seed_documents(ch, store.DOCUMENTS_LIMIT + 41)
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, "
            "actor, metadata) VALUES ('org', {mirror:String}, 'named', 't', [{tag:String}], 1, "
            "{actor:String}, {named:String}), ('org', {mirror:String}, 'unnamed', 't', "
            "[{tag:String}], 1, {actor:String}, {unnamed:String})",
            {
                "mirror": _MIRROR,
                "tag": _TAG,
                "actor": SYNC_WORKER_ACTOR,
                "named": json.dumps({"source_document_id": "doc:one"}),
                "unnamed": json.dumps({"source_document_id": ""}),
            },
        )
    )
    asked = [*uris[1:], "never-written", "other", "gone", "named", "unnamed"]
    found = asyncio.run(store.copies_at("org", _MIRROR, _TAG, asked, ch=ch))
    # Each copy says whether its metadata names the host's document: only a non-empty id.
    assert found == {**dict.fromkeys(uris[1:], False), "named": True, "unnamed": False}
    assert asyncio.run(store.copies_at("org", _MIRROR, _TAG, [], ch=ch)) == {}


def _worker_row(name: str, source_id: int, **fields: object) -> dict[str, object]:
    values: dict[str, object] = {
        "version": 1,
        "worker_id": UUID(int=3),
        "profile_digest": "b" * 64,
        "approval_generation": 7,
        "owner_connection_id": UUID(int=4),
        "owner_connection_generation": 9,
        "selection_generation": 1,
        "mode": "snapshot",
        "reader_policy": "owner_only",
    }
    row = encode_worker_source(
        org="org",
        namespace="team",
        name=name,
        source_id=UUID(int=source_id),
        owner="alice",
        config=WorkerSourceConfig(**(values | fields)),
        selection=(ResourceIdentity(type="resource", id="doc:one"),),
    )
    history = row.worker_history
    assert history is not None
    return {
        "org": "org",
        "namespace": "team",
        "name": name,
        "source_id": row.source_id,
        "kind": "",
        "source_kind": "mcp",
        "credential_mode": "worker",
        "access": "mirrored",
        "owner_subject": "alice",
        "connection_id": row.connection_id,
        "config_json": history.config_json,
        "items_json": history.items_json,
    }


def test_the_gate_reads_only_owner_only_copy_mode_worker_rows(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("knowledge_sources"))
    rows = [
        _worker_row("live", 11, mode="live"),
        _worker_row("snap", 12),
        _worker_row("refresh", 13, mode="selected_refresh", interval_seconds=600),
        _worker_row("team", 14, reader_policy="current_team_access"),
        {**_worker_row("damaged", 15), "config_json": json.dumps({"unknown": 1})},
        {
            "org": "org",
            "namespace": "team",
            "name": "native",
            "source_id": str(UUID(int=16)),
            "kind": "gdrive",
            "access": "mirrored",
        },
    ]
    asyncio.run(ch.insert("loom.knowledge_sources", rows))
    names = [r["name"] for r in asyncio.run(source_access.active_sources("org", ["team"], ch=ch))]
    assert names == ["native"]
    found = asyncio.run(source_access.active_sources("org", ["team"], workers=True, ch=ch))
    assert [(r["name"], r["credential_mode"]) for r in found] == [
        ("native", "shared"),
        ("refresh", "worker"),
        ("snap", "worker"),
    ]
