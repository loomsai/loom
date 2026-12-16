"""Default memory reads exclude rejected and out-of-validity neighbours."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.core.ch import CHClient, get_client
from server.core.datetimes import naive_utc_now
from server.memory.app.retrieval.summaries import fetch_session_summaries
from server.memory.domain.summary_provenance import render_summary
from server.memory.store import lifecycle
from server.memory.store.history import fetch_version_rows
from server.memory.store.lifecycle import bulk_tombstone_scope
from server.memory.store.rows import MEMORY_PERSISTED_COLS, build_memory_version_row, next_version
from tests.integration._resources import minted_identity, past_rate_limit


@pytest.fixture
async def connected_blacklist_policy():
    """Direct retrieval also reads the process's blacklist store."""
    client = get_client()
    await client.connect()
    yield
    await client.disconnect()


def _memory(ch: Any, me: dict[str, str], key: str, **fields: Any) -> None:
    row = {
        "org": me["org"],
        "namespace": me["namespace"],
        "agent": "writer",
        "user_id": "reader",
        "session_id": "session",
        "memory_key": key,
        "value": json.dumps(key),
        "files": ["src/read.py"],
        **fields,
    }
    ch.insert("loom.memory", [list(row.values())], column_names=list(row))


@pytest.mark.parametrize("sort_by", ["recency", "score"])
async def test_default_listing_and_counts_exclude_rejected_rows(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, sort_by: str
) -> None:
    me = minted_identity(mint_test_token, "list-rejected")
    for status in ("active", "conflicted", "rejected", "proposed", "superseded", "duplicate"):
        _memory(ch_client, me, status, status=status)
    body = {
        "org": me["org"],
        "namespace": me["namespace"],
        "agent": "*",
        "user_id": "reader",
        "session_id": "*",
        "sort_by": sort_by,
    }
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=30,
    ) as client:
        response = await client.post("/v1/memory.list", json=body)
        assert response.status_code == 200, response.text
        out = response.json()
        assert {r["memory_key"] for r in out["entries"]} == {"active", "conflicted"}, out
        if sort_by == "recency":
            assert out["total"] == 2, out
            response = await client.post("/v1/memory.list", json={**body, "count_only": True})
            assert response.status_code == 200, response.text
            assert response.json()["total"] == 2


async def test_file_context_excludes_a_fact_past_its_validity_end(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    me = minted_identity(mint_test_token, "file-validity")
    now = naive_utc_now()
    _memory(ch_client, me, "past", valid_to=now - timedelta(days=1))
    _memory(ch_client, me, "future", valid_to=now + timedelta(days=1))
    _memory(ch_client, me, "open")
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=30,
    ) as client:
        response = await client.post(
            "/v1/memory.for_file",
            json={"org": me["org"], "namespace": me["namespace"], "path": "src/read.py"},
        )
    assert response.status_code == 200, response.text
    out = response.json()
    assert {r["memory_key"] for r in out["hits"]} == {"future", "open"}, out


async def test_session_summaries_inherit_known_source_state_and_version(
    mint_test_token: Any, ch_client: Any, connected_blacklist_policy
) -> None:
    me = minted_identity(mint_test_token, "summary-sources")
    vector = [1.0] + [0.0] * 3071
    states = ["active", "conflicted", "rejected", "proposed", "superseded", "tombstoned"]
    for status in [*states, "rewritten", "high", "expired", "past", "standalone", "missing"]:
        fields: dict[str, Any] = {"version": 100, "session_id": status, "value": json.dumps(status)}
        if status in states:
            fields["status"] = status
        if status == "tombstoned":
            fields["tombstoned_at"] = naive_utc_now()
        if status == "rewritten":
            fields["version"] = 300
            fields["value"] = json.dumps("a replacement fact")
        if status == "high":
            fields["sensitivity"] = "high"
        if status in ("past", "expired"):
            fields["valid_to" if status == "past" else "expires_at"] = naive_utc_now() - timedelta(
                days=1
            )
        if status not in ("standalone", "missing"):
            _memory(ch_client, me, "shared-key", **fields)
        row = {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": "writer",
            "user_id": "reader",
            "session_id": status,
            "version": 200,
            "summary_text": render_summary([status]),
            "key_facts": [status],
            "summary_embedding": vector,
            "embedding_model": "fixture-model",
            "embedding_dim": len(vector),
            "derived_from": ["shared-key"] if status != "standalone" else [],
        }
        ch_client.insert("loom.session_summaries", [list(row.values())], column_names=list(row))
    # The same key under another user must neither suppress nor revive this user's digest.
    _memory(ch_client, me, "shared-key", session_id="active", user_id="outsider", status="rejected")
    _memory(ch_client, me, "shared-key", session_id="rejected", user_id="outsider", status="active")
    ch = CHClient()
    await ch.connect()
    try:
        hits = await fetch_session_summaries(
            ch,
            org=me["org"],
            namespace=me["namespace"],
            agent="writer",
            user_id="reader",
            query_vec=vector,
            embedding_model="fixture-model",
            n=20,
        )
    finally:
        await ch.disconnect()
    assert {h.content_excerpt for h in hits} == {"active", "conflicted"}


async def test_clear_keeps_a_complete_tombstone_in_version_history(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    me = minted_identity(mint_test_token, "clear-history")
    me["token"] = mint_test_token(org=me["org"], namespaces=["*"], roles=["admin"])
    _memory(
        ch_client,
        me,
        "clear-me",
        version=100,
        tags=["retained"],
        actor="human:writer",
        expires_at=naive_utc_now() + timedelta(days=1),
        updated_at=naive_utc_now() - timedelta(hours=1),
    )
    _memory(ch_client, me, "locked", version=100, lock_mode="read_only", locked_by="owner")
    _memory(ch_client, me, "outside", version=100, user_id="other")
    query = (
        f"SELECT {', '.join(MEMORY_PERSISTED_COLS)} FROM loom.memory_versions FINAL "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        "AND memory_key = 'clear-me' ORDER BY version"
    )
    before = list(ch_client.query(query, parameters=me).named_results())
    assert len(before) == 1
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=30,
    ) as client:
        body = {
            "org": me["org"],
            "namespace": me["namespace"],
            "user_id": "reader",
            "confirm_subject": "reader",
        }
        response = await client.post("/v1/memory.clear", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["locked_skipped"] == 1
        after = list(ch_client.query(query, parameters=me).named_results())
        assert len(after) == 2, after
        original, tombstone = after
        assert original == before[0]
        assert tombstone["version"] > original["version"]
        assert tombstone["tombstoned_at"] is not None
        changed = {"version", "tombstoned_at"}
        assert {k: v for k, v in tombstone.items() if k not in changed} == {
            k: v for k, v in original.items() if k not in changed
        }
        response = await client.post("/v1/memory.clear", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["rows_affected"]["loom.memory"] == 0
        assert list(ch_client.query(query, parameters=me).named_results()) == after
    live = ch_client.query(
        "SELECT memory_key FROM loom.memory FINAL WHERE org = {org:String} "
        "AND namespace = {namespace:String} AND tombstoned_at IS NULL",
        parameters=me,
    ).result_rows
    assert {row[0] for row in live} == {"locked", "outside"}


async def test_clear_tombstones_every_value_type(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the clear builds its tombstones from a row whose `value_json` is the
    client's dict: the insert refuses the dict's text with a 500, and the namespace's
    next write waits out the fences the failed insert left."""
    me = minted_identity(mint_test_token, "clear-values")
    me["token"] = mint_test_token(org=me["org"], namespaces=["*"], roles=["admin"])
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": "clearer"}
    values: dict[str, Any] = {
        "object": {"v": 1},
        "nested": {"service": {"owners": ["ada", {"team": "storage", "on_call": True}]}},
        "members": {"whole": 1.0, "none": None, "empty": {}, "kept": "x"},
        "array": ["first", 2, {"third": 3}],
        "string": "the deploy window opens on tuesday",
    }
    query = (
        f"SELECT {', '.join(MEMORY_PERSISTED_COLS)} FROM loom.memory_versions FINAL "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        "AND memory_key = {key:String} ORDER BY version"
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=30,
    ) as client:

        async def call(op: str, **body: Any) -> dict[str, Any]:
            response = await past_rate_limit(
                lambda: client.post(f"/v1/{op}", json={**scope, **body})
            )
            assert response.status_code == 200, response.text
            answer: dict[str, Any] = response.json()
            return answer

        for key, value in values.items():
            await call("memory.set", memory_key=key, value=value)
        cleared = await call("memory.clear", confirm_subject="clearer")
        assert cleared["rows_affected"]["loom.memory"] == len(values), cleared
        for key in values:
            assert (await call("memory.get", memory_key=key))["found"] is False, key
            original, tombstone = ch_client.query(
                query, parameters={**me, "key": key}
            ).named_results()
            assert original["tombstoned_at"] is None and tombstone["tombstoned_at"] is not None
            assert tombstone["version"] > original["version"]
            changed = {"version", "tombstoned_at"}
            assert {k: v for k, v in tombstone.items() if k not in changed} == {
                k: v for k, v in original.items() if k not in changed
            }, key
        history = (await call("memory.history", memory_key="object"))["rows"]
        assert [row["tombstoned_at"] is not None for row in history] == [True, False], history
        assert history[1]["value"] == {"v": 1}
        # A clear that failed at its insert left its fences to expire, and this write
        # waited on them past the client's timeout.
        assert (await call("memory.set", memory_key="after", value="written after"))["version"]


async def test_a_version_row_read_to_be_written_again_carries_its_object_as_json_text(
    mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when `fetch_version_rows` hands back `value_json` as the client's dict: the
    row a rollback or a delete's recovery writes again carries the dict's text, which the
    insert refuses."""
    me = minted_identity(mint_test_token, "version-object")
    stored = json.dumps({"v": 1, "service": {"owners": ["ada", {"on_call": True}]}})
    _memory(ch_client, me, "object", version=100, value=stored, value_json=stored)
    ch = CHClient()
    await ch.connect()
    try:
        rows = await fetch_version_rows(me["org"], me["namespace"], [("object", 100)], ch=ch)
    finally:
        await ch.disconnect()
    assert len(rows) == 1
    again = build_memory_version_row(rows[0], version=200)
    assert again["value"] == stored
    assert json.loads(again["value_json"]) == json.loads(stored)
    ch_client.insert("loom.memory", [list(again.values())], column_names=list(again))
    head = ch_client.query(
        "SELECT version, value, value_json FROM loom.memory FINAL WHERE org = {org:String} "
        "AND namespace = {namespace:String} AND memory_key = 'object'",
        parameters=me,
    ).result_rows
    assert head == [(200, stored, json.loads(stored))]


@pytest.mark.parametrize("when", ["before", "after"])
async def test_clear_yields_to_a_write_above_its_cutoff(
    mint_test_token: Any, ch_client: Any, monkeypatch: Any, when: str
) -> None:
    me = minted_identity(mint_test_token, "clear-concurrent")
    _memory(ch_client, me, "shared-key", version=100)
    ch = CHClient()
    await ch.connect()
    read = ch.query_all
    advanced = False

    def write_new_value(version: int) -> None:
        _memory(ch_client, me, "shared-key", version=version, value=json.dumps("new value"))
        vector = [1.0] + [0.0] * 3071
        row = {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": "writer",
            "user_id": "reader",
            "session_id": "session",
            "memory_key": "shared-key",
            "version": version,
            "embedding_model": "fixture-model",
            "embedding_dim": 3072,
            "embedding": vector,
            "memory_key_embedding": vector,
        }
        ch_client.insert("loom.memory_embeddings", [list(row.values())], column_names=list(row))

    async def advance(sql: str, params: Any = None) -> list[dict[str, Any]]:
        nonlocal advanced
        if "LIMIT {clear_limit:UInt32}" in sql and not advanced and when == "before":
            advanced = True
            write_new_value(params["clear_version"] + 100)
        rows = await read(sql, params=params)
        if "LIMIT {clear_limit:UInt32}" in sql and rows and not advanced and when == "after":
            advanced = True
            write_new_value(next_version())
        return rows

    monkeypatch.setattr(ch, "query_all", advance)
    announced: list[Any] = []

    async def announce(rows: list[dict[str, Any]]) -> None:
        announced.extend(rows)

    try:
        counts = await bulk_tombstone_scope(
            org=me["org"],
            namespace=me["namespace"],
            user_id="reader",
            ch=ch,
            on_tombstoned=announce,
        )
        memory = ch_client.query(
            "SELECT value, tombstoned_at FROM loom.memory FINAL WHERE org = {org:String} "
            "AND namespace = {namespace:String}",
            parameters=me,
        ).result_rows
        vectors = ch_client.query(
            "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {org:String} "
            "AND namespace = {namespace:String} AND tombstoned_at IS NULL",
            parameters=me,
        ).result_rows
    finally:
        await ch.disconnect()
    assert advanced
    assert memory == [(json.dumps("new value"), None)]
    assert vectors == [(1,)]
    assert counts["loom.memory"] == 0
    assert announced == []


async def test_clear_pages_heads_and_removes_orphan_vectors(
    mint_test_token: Any, ch_client: Any, monkeypatch: Any
) -> None:
    me = minted_identity(mint_test_token, "clear-pages")
    monkeypatch.setattr(lifecycle, "CLEAR_PAGE_ROWS", 2)
    keys = [f"row-{i}" for i in range(5)]
    for key in keys:
        _memory(ch_client, me, key, version=100)
    _memory(ch_client, me, "locked", version=100, lock_mode="read_only")
    vector = [1.0] + [0.0] * 3071
    for key in [*keys, "orphan", "locked"]:
        row = {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": "writer",
            "user_id": "reader",
            "session_id": "session",
            "memory_key": key,
            "version": 100,
            "embedding_model": "fixture-model",
            "embedding_dim": 3072,
            "embedding": vector,
            "memory_key_embedding": vector,
        }
        ch_client.insert("loom.memory_embeddings", [list(row.values())], column_names=list(row))
    pages: list[list[str]] = []

    async def announce(rows: list[dict[str, Any]]) -> None:
        pages.append([r["memory_key"] for r in rows])

    ch = CHClient()
    await ch.connect()
    try:
        counts = await bulk_tombstone_scope(
            org=me["org"],
            namespace=me["namespace"],
            user_id="reader",
            ch=ch,
            on_tombstoned=announce,
        )
    finally:
        await ch.disconnect()
    assert counts == {"loom.memory": 5, "loom.memory_embeddings": 6, "locked_skipped": 1}
    assert pages == [keys[:2], keys[2:4], keys[4:]]
    live = ch_client.query(
        "SELECT memory_key FROM loom.memory_embeddings FINAL WHERE org = {org:String} "
        "AND namespace = {namespace:String} AND tombstoned_at IS NULL",
        parameters=me,
    ).result_rows
    assert live == [("locked",)]


@pytest.mark.parametrize("retry", [False, True])
async def test_clear_includes_a_visible_head_from_an_ahead_writer_clock(
    mint_test_token: Any, ch_client: Any, monkeypatch: Any, retry: bool
) -> None:
    me = minted_identity(mint_test_token, "clear-clock")
    _memory(ch_client, me, "ahead", version=200)
    vector = [1.0] + [0.0] * 3071
    row = {
        "org": me["org"],
        "namespace": me["namespace"],
        "agent": "writer",
        "user_id": "reader",
        "session_id": "session",
        "memory_key": "ahead",
        "version": 200,
        "embedding_model": "fixture-model",
        "embedding_dim": 3072,
        "embedding": vector,
        "memory_key_embedding": vector,
    }
    ch_client.insert("loom.memory_embeddings", [list(row.values())], column_names=list(row))
    monkeypatch.setattr(lifecycle, "next_version", lambda: 100)
    ch = CHClient()
    await ch.connect()
    try:
        if retry:

            async def fail_retire(*args: Any, **kwargs: Any) -> int:
                raise TimeoutError("vector retirement interrupted")

            with monkeypatch.context() as interrupted:
                interrupted.setattr(lifecycle, "reemit_embedding_rows_for_keys", fail_retire)
                with pytest.raises(TimeoutError):
                    await bulk_tombstone_scope(
                        org=me["org"], namespace=me["namespace"], user_id="reader", ch=ch
                    )
        counts = await bulk_tombstone_scope(
            org=me["org"], namespace=me["namespace"], user_id="reader", ch=ch
        )
    finally:
        await ch.disconnect()
    assert counts["loom.memory"] == (0 if retry else 1)
    assert counts["loom.memory_embeddings"] == 1
    rows = ch_client.query(
        "SELECT version, tombstoned_at IS NOT NULL FROM loom.memory FINAL "
        "WHERE org = {org:String} AND namespace = {namespace:String}",
        parameters=me,
    ).result_rows
    assert rows == [(202, 1)]
    live_vectors = ch_client.query(
        "SELECT count() FROM loom.memory_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        "AND tombstoned_at IS NULL",
        parameters=me,
    ).result_rows
    assert live_vectors == [(0,)]


async def test_a_lock_that_overtakes_clear_keeps_its_old_vector(
    mint_test_token: Any, ch_client: Any, monkeypatch: Any
) -> None:
    me = minted_identity(mint_test_token, "clear-lock-race")
    _memory(ch_client, me, "target", version=100)
    _memory(ch_client, me, "locked", version=100, lock_mode="read_only")
    vector = [1.0] + [0.0] * 3071
    row = {
        "org": me["org"],
        "namespace": me["namespace"],
        "agent": "writer",
        "user_id": "reader",
        "session_id": "session",
        "memory_key": "target",
        "version": 100,
        "embedding_model": "fixture-model",
        "embedding_dim": 3072,
        "embedding": vector,
        "memory_key_embedding": vector,
    }
    ch_client.insert("loom.memory_embeddings", [list(row.values())], column_names=list(row))
    ch = CHClient()
    await ch.connect()
    read = ch.query_all
    locked = False

    async def lock_after_read(sql: str, params: Any = None) -> list[dict[str, Any]]:
        nonlocal locked
        rows = await read(sql, params=params)
        if "LIMIT {clear_limit:UInt32}" in sql and rows and not locked:
            locked = True
            _memory(
                ch_client,
                me,
                "target",
                version=params["clear_version"] + 100,
                lock_mode="read_only",
            )
        return rows

    monkeypatch.setattr(ch, "query_all", lock_after_read)
    try:
        counts = await bulk_tombstone_scope(
            org=me["org"], namespace=me["namespace"], user_id="reader", ch=ch
        )
    finally:
        await ch.disconnect()
    assert locked
    assert counts == {"loom.memory": 0, "loom.memory_embeddings": 0, "locked_skipped": 1}
    rows = ch_client.query(
        "SELECT memory_key FROM loom.memory_embeddings FINAL WHERE org = {org:String} "
        "AND namespace = {namespace:String} AND tombstoned_at IS NULL",
        parameters=me,
    ).result_rows
    assert rows == [("target",)]


async def test_nearest_stale_summary_does_not_hide_the_next_valid_digest(
    mint_test_token: Any, ch_client: Any, connected_blacklist_policy
) -> None:
    me = minted_identity(mint_test_token, "summary-next")
    query = [1.0] + [0.0] * 3071
    for session, status, vector in (
        ("stale", "rejected", query),
        ("fresh", "active", [0.7, 0.2] + [0.0] * 3070),
    ):
        _memory(
            ch_client,
            me,
            "source",
            session_id=session,
            status=status,
            version=100,
            value=json.dumps(session),
        )
        row = {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": "writer",
            "user_id": "reader",
            "session_id": session,
            "version": 200,
            "summary_text": render_summary([session]),
            "key_facts": [session],
            "summary_embedding": vector,
            "embedding_dim": 3072,
            "embedding_model": "fixture-model",
            "derived_from": ["source"],
        }
        ch_client.insert("loom.session_summaries", [list(row.values())], column_names=list(row))
    ch = CHClient()
    await ch.connect()
    try:
        hits = await fetch_session_summaries(
            ch,
            org=me["org"],
            namespace=me["namespace"],
            agent="writer",
            user_id="reader",
            query_vec=query,
            embedding_model="fixture-model",
            n=1,
        )
    finally:
        await ch.disconnect()
    assert [h.content_excerpt for h in hits] == ["fresh"]
