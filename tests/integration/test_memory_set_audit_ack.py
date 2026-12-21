"""Receipt storage failure is visible after a real committed point write."""

import uuid

import httpx
import pytest

from server.core import pg
from server.core.ch import get_client
from server.core.errors import BackendUnavailableError
from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import after_write
from server.memory.app.write import handle_memory_set
from server.observability import audit
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

IDENTITY = {"namespace": "facts", "agent": "writer", "memory_key": "key"}


@pytest.fixture
async def connected():
    ch = get_client()
    await ch.connect()
    if pg.enabled():
        await pg.open_pool()
    try:
        yield ch
    finally:
        if pg.enabled():
            await pg.close_pool()
        await ch.disconnect()


KINDS = pytest.mark.parametrize(
    "kind,high",
    [
        ("episodic", False),
        ("profile", False),
        ("semantic", True),
        ("semantic", False),
    ],
)


def _write(org, kind, high):
    return MemorySetInput(
        **IDENTITY,
        org=org,
        memory_type=kind,
        sensitivity="high" if high else "low",
        value=f"replacement content {uuid.uuid4().hex}",
        entities=["NewName"],
        relations=[],
    )


async def _seed(client, ch, org, kind):
    """An earlier row under the key, and for a semantic one its graph facts."""
    graph_seed = (
        {
            "value": "OldName works with OtherName",
            "entities": ["OldName", "OtherName"],
            "relations": [["OldName", "works_with", "OtherName"]],
        }
        if kind == "semantic"
        else {"value": "old public content"}
    )
    seed = await client.post(
        "/v1/memory.set", json={**IDENTITY, "org": org, "memory_type": kind, **graph_seed}
    )
    assert seed.status_code == 200, seed.text
    if kind == "semantic":

        async def seeded():
            counts = await graph_counts(ch, org)
            return counts if counts["edges"] and counts["triples"] else None

        await eventually(seeded, description="the seeded row's graph facts")


def _receipt_unavailable(monkeypatch):
    original = audit.emit_strict

    async def unavailable(event_type, **kwargs):
        if event_type == "memory.set":
            raise TimeoutError("receipt storage unavailable")
        return await original(event_type, **kwargs)

    monkeypatch.setattr(audit, "emit_strict", unavailable)
    return original


def _client(control_plane_url, token):
    return httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    )


@KINDS
@pytest.mark.skipif(pg.enabled(), reason="the ClickHouse authority's receipt")
async def test_failed_receipt_reports_committed_memory_and_retry_recovers(
    control_plane_url, mint_test_token, connected, monkeypatch, kind, high
):
    org = unique_org("set-audit-ack")
    identity = {**IDENTITY, "org": org}
    token = mint_test_token(org=org, namespaces=["facts"], roles=["writer"])
    inp = _write(org, kind, high)
    value = inp.value
    async with _client(control_plane_url, token) as client:
        await _seed(client, connected, org, kind)
        original = _receipt_unavailable(monkeypatch)
        with pytest.raises(BackendUnavailableError) as error:
            await handle_memory_set(inp)
        assert error.value.status_code == 503
        assert error.value.extra["operation"] == "memory.set.audit"
        assert error.value.extra["outcome_unknown"]
        current = await client.post("/v1/memory.get", json=identity)
        assert current.status_code == 200, current.text
        assert current.json()["found"] and current.json()["value"] == value
        await after_write.drain(timeout_s=60)
        if kind == "semantic":
            counts = await graph_counts(connected, org)
            assert counts["triples"] == 0
            if high:
                assert counts["edges"] == 0
        if high:
            assert (
                await connected.query_all(
                    "SELECT memory_key FROM loom.memory_embeddings FINAL "
                    "WHERE org={org:String} AND namespace='facts' AND memory_key='key' "
                    "AND tombstoned_at IS NULL",
                    params={"org": org},
                )
                == []
            )
        params = {"org": org, "sha": sha256_value(value)}
        count_sql = (
            "SELECT count() AS n FROM loom.audit_log WHERE org={org:String} "
            "AND namespace='facts' AND event_type='memory.set' "
            "AND JSONExtractString(subject,'content_sha256')={sha:String}"
        )
        assert (await connected.query_one(count_sql, params=params))["n"] == 0
        monkeypatch.setattr(audit, "emit_strict", original)
        retried = await handle_memory_set(inp)
        assert retried.content_sha256 == sha256_value(value)
        assert (await connected.query_one(count_sql, params=params))["n"] == 1


@KINDS
@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's receipt")
async def test_a_postgres_write_keeps_its_receipt_when_the_audit_emit_fails(
    control_plane_url, mint_test_token, connected, monkeypatch, kind, high
):
    org = unique_org("set-audit-ack")
    token = mint_test_token(org=org, namespaces=["facts"], roles=["writer"])
    inp = _write(org, kind, high)
    async with _client(control_plane_url, token) as client:
        await _seed(client, connected, org, kind)
    _receipt_unavailable(monkeypatch)
    out = await handle_memory_set(inp)
    assert out.content_sha256 == sha256_value(inp.value)
    rows = await pg.fetch(
        "SELECT payload->'audit'->>'event_type' AS kind, payload->'audit'->>'row_hash' AS hash "
        "FROM loom.memory_journal WHERE org=$1 AND namespace=$2 AND content_sha256=$3",
        inp.org,
        inp.namespace,
        out.content_sha256,
    )
    assert rows and all(row["kind"] == "memory.revision" and len(row["hash"]) == 64 for row in rows)
    await after_write.drain(timeout_s=60)


async def graph_counts(ch, org):
    return await ch.query_one(
        "SELECT (SELECT count() FROM loom.entity_edges WHERE org={org:String} "
        "AND namespace='facts' AND valid_to IS NULL AND invalid_at IS NULL) AS edges, "
        "(SELECT count() FROM loom.entity_triples WHERE org={org:String} "
        "AND namespace='facts' AND valid_to IS NULL AND invalid_at IS NULL) AS triples",
        params={"org": org},
    )
