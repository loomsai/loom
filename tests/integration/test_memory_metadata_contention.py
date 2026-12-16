"""Two ClickHouse clients exercise metadata copies over an intervening write."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import timedelta
from uuid import uuid4

import pytest

from server.core import pg
from server.core.ch import CHClient
from server.core.datetimes import naive_utc_now_seconds
from server.core.hashing import served_content_sha256
from server.memory.api.models_crud import MemoryVerifyInput
from server.memory.api.models_lock import MemoryLockInput, MemoryUnlockInput
from server.memory.app import lock, verify
from server.memory.store.inserts import insert_memory_versions
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import MemoryRow, build_memory_version_row, identity_key, version_over
from tests.integration._resources import as_person, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["lock", "unlock", "verify", "revoke"])
@pytest.mark.parametrize("same_version", [False, True])
async def test_metadata_copy_refuses_a_committed_intervening_update(
    monkeypatch, operation, same_version
):
    if pg.enabled():
        pytest.skip("exercises the ClickHouse authority")
    now = naive_utc_now_seconds()
    source = MemoryRow(
        memory_id=str(uuid4()),
        org=unique_org("metadata-copy"),
        namespace="notes",
        agent="writer",
        user_id="-",
        session_id="-",
        memory_key="review",
        memory_type="episodic",
        value="proposed",
        confidence=0.8,
        version=version_over(0) + 10_000_000_000,
        pinned=False,
        created_at=now,
        updated_at=now,
        last_reinforced_at=now,
        expires_at=now + timedelta(days=1),
        lock_mode="no_delete" if operation == "unlock" else "",
        verified_by="human:reviewer" if operation == "revoke" else "",
        verified_sha256=served_content_sha256("proposed") if operation == "revoke" else "",
        verified_at=now if operation == "revoke" else None,
    )
    first, second = CHClient(), CHClient()
    paused, resume = asyncio.Event(), asyncio.Event()
    task = None
    mirrors = []
    key = identity_key(source)
    try:
        await first.connect()
        await second.connect()
        await insert_memory_versions([build_memory_version_row(source)], ch=first)

        async def captured_head(*args, **kw):
            head = (await memory_rows_by_identity_keys([key], ch=first, sequential=True))[key]
            paused.set()
            await resume.wait()
            return head

        monkeypatch.setattr(lock, "_head", captured_head)
        monkeypatch.setattr(verify, "_resolve_row", captured_head)
        monkeypatch.setattr(lock, "get_client", lambda: first)
        monkeypatch.setattr(verify, "get_client", lambda: first)
        monkeypatch.setattr(verify, "_schedule_mirror", lambda *args, **kw: mirrors.append(kw))
        ident = dict(
            org=source.org,
            namespace=source.namespace,
            agent=source.agent,
            memory_key=source.memory_key,
        )
        person = nullcontext()
        if operation == "lock":
            call = lock.handle_memory_lock(MemoryLockInput(**ident, reason="hold"))
        elif operation == "unlock":
            call = lock.handle_memory_unlock(MemoryUnlockInput(**ident))
        else:
            call = verify.handle_memory_verify(
                MemoryVerifyInput(
                    org=source.org, memory_id=source.memory_id, revoke=operation == "revoke"
                )
            )
            person = as_person("reviewer", source.org, source.namespace)
        with person:  # the task copies the caller's context when it is created
            task = asyncio.create_task(call)
        async with asyncio.timeout(30):
            await paused.wait()
            update = build_memory_version_row(
                source,
                value="rejected",
                version=source.version if same_version else version_over(source),
            )
            await insert_memory_versions([update], ch=second)
            committed = (await memory_rows_by_identity_keys([key], ch=second, sequential=True))[key]
            resume.set()
            with pytest.raises(AdmissionContendedError):
                await task
        final = (await memory_rows_by_identity_keys([key], ch=first, sequential=True))[key]
        assert final.model_dump() == committed.model_dump()
        assert final.value == "rejected"
        assert mirrors == []
        history = await first.query_one(
            "SELECT uniqExact(version) AS versions, countIf(version > {version:UInt64}) AS copies "
            "FROM loom.memory_versions WHERE org = {org:String}",
            {"org": source.org, "version": committed.version},
        )
        # Equal-version history rows may already have merged into one row.
        assert history == {"versions": 1 if same_version else 2, "copies": 0}
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await first.disconnect()
        await second.disconnect()


# One update and one verify a round: eight racing calls, inside both ops' rate buckets.
ROUNDS = 4


@pytest.mark.asyncio
async def test_update_racing_a_verify_is_the_head_or_is_refused(
    control_plane_url, mint_test_token, ch_client
):
    """Each round sends memory.update_by_id and memory.verify for one key together, over
    HTTP. Fails when an acknowledged write is not in the key's head: an update that
    answered 200 under a verify's copy of the old value, or a verify that answered 200
    under an update built from the head before it. A refused update leaves no version
    row and no search document."""
    if pg.enabled():
        pytest.skip("exercises the ClickHouse authority")
    import httpx

    org, actor = unique_org("update-race"), "process:test-suite"
    key = {"namespace": "notes", "agent": "writer", "memory_key": "deploy_window"}
    token = mint_test_token(org=org, namespaces=[key["namespace"]])
    landed: list[str] = []
    refused: list[str] = []
    async with httpx.AsyncClient(
        base_url=control_plane_url, timeout=60.0, headers={"Authorization": f"Bearer {token}"}
    ) as http:

        async def call(op: str, **body):
            return await http.post(f"/v1/{op}", json={"org": org, **body})

        async def update(value: str):
            return await call("memory.update_by_id", memory_id=memory_id, value=value)

        created = await call("memory.set", **key, memory_type="semantic", value=uuid4().hex)
        assert created.status_code == 200, created.text
        memory_id = created.json()["memory_id"]
        head = (await call("memory.get", **key)).json()
        for _ in range(ROUNDS):
            # The opposite of what the head holds, so each verify has a row to write.
            revoke = head["verification"] != "none"
            value = uuid4().hex
            updated, verified = await asyncio.gather(
                update(value), call("memory.verify", memory_id=memory_id, revoke=revoke)
            )
            head = (await call("memory.get", **key)).json()
            if updated.status_code == 200:
                assert updated.json()["updated"] and head["value"] == value, (updated.text, head)
                landed.append(value)
            else:
                assert updated.status_code == 503, updated.text
                assert updated.json()["detail"]["code"] == "ADMISSION_CONTENDED", updated.text
                assert head["value"] != value
                refused.append(value)
            if verified.status_code == 200:
                assert verified.json()["changed"], verified.text
                assert head["verified_by"] == ("" if revoke else actor), (verified.text, head)
            else:
                assert verified.status_code == 503, verified.text
                assert verified.json()["detail"]["code"] == "ADMISSION_CONTENDED", verified.text
            # One of the two reached the key's fence over the head both read.
            assert 200 in (updated.status_code, verified.status_code)
        # A write that lands shows both tables hold what an update writes.
        sentinel = uuid4().hex
        last = await update(sentinel)
        assert last.status_code == 200 and last.json()["updated"], last.text
    stored = {"select_sequential_consistency": 1}
    versions = ch_client.query(
        "SELECT value FROM loom.memory_versions WHERE org = {org:String}",
        parameters={"org": org},
        settings=stored,
    ).result_rows
    documents = ch_client.query(
        "SELECT content_excerpt FROM loom.memory_embeddings WHERE org = {org:String}",
        parameters={"org": org},
        settings=stored,
    ).result_rows
    written = " ".join(str(value) for (value,) in versions)
    searchable = " ".join(str(excerpt) for (excerpt,) in documents)
    assert sentinel in written and sentinel in searchable
    assert all(value in written for value in landed)
    assert not [value for value in refused if value in written or value in searchable]
