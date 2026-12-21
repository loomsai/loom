"""A memory row stored under a namespace of more than 128 characters, as a build that
admitted such a call stored it: no call that names the namespace is served, a read by its
id answers as for a missing row, and an org admin's erasure of that namespace removes it,
with a status the org admin reads and a writer of the org does not."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio


def _stored_under(ch_client: Any, org: str, source: str, namespace: str) -> str:
    """Copy the one memory row of `source` to `namespace` with the store's row builder,
    under a new id: the row a build that admitted the name stored. Its id."""
    from server.memory.store.rows import build_memory_version_row, next_version

    read = ch_client.query(
        "SELECT * FROM loom.memory FINAL WHERE org = {o:String} AND namespace = {n:String}",
        parameters={"o": org, "n": source},
    )
    (existing,) = list(read.named_results())
    memory_id = str(uuid.uuid4())
    row = build_memory_version_row(
        SimpleNamespace(**existing),
        memory_id=memory_id,
        namespace=namespace,
        version=next_version(),
    )
    ch_client.insert("loom.memory", [list(row.values())], column_names=list(row))
    return memory_id


def _rows_under(ch_client: Any, org: str, namespace: str) -> int:
    counted = ch_client.query(
        "SELECT count() FROM loom.memory WHERE org = {o:String} AND namespace = {n:String}",
        parameters={"o": org, "n": namespace},
    )
    return int(counted.result_rows[0][0])


def _but_its_id(answer: httpx.Response) -> dict[str, Any]:
    """An `erasure.status` answer without the id the call sent, which it repeats."""
    return {key: value for key, value in answer.json().items() if key != "erasure_id"}


async def test_rows_under_a_namespace_past_the_bound_are_unserved_and_erasable(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a call that names a 129-character namespace is served, when a read by
    id confirms a row stored under it, when an org admin cannot erase it, or when the
    status of that erasure is hidden from the org admin or shown to a writer."""
    org = unique_org("sent-bound")
    source, past = f"stored-{uuid.uuid4().hex[:6]}", "n" * 129
    writer = mint_test_token(org=org, namespaces=["*"], roles=["writer"])
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject="org-admin"
    )
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=300) as http:

        async def call(op: str, token: str, **body: Any) -> httpx.Response:
            headers = {"Authorization": f"Bearer {token}"}
            return await past_rate_limit(
                lambda: http.post(f"/v1/{op}", json={"org": org, **body}, headers=headers)
            )

        ident = {"agent": "a", "memory_key": "k"}
        written = await call("memory.set", writer, namespace=source, value="kept", **ident)
        assert written.status_code == 200, written.text
        memory_id = _stored_under(ch_client, org, source, past)
        assert _rows_under(ch_client, org, past) == 1

        named = await call("memory.get", writer, namespace=past, **ident)
        assert named.status_code == 422, named.text
        detail = named.json()["detail"]
        assert (detail["code"], detail["field"]) == ("VALIDATION_FAILED", "namespace")
        assert detail["message"] == (
            "`namespace`: namespace name is 129 characters; the maximum is 128"
        )

        by_id = await call("memory.get_by_id", writer, memory_id=memory_id)
        missing = await call("memory.get_by_id", writer, memory_id=str(uuid.uuid4()))
        assert by_id.status_code == missing.status_code
        assert by_id.json() == missing.json()

        erased = await call(
            "erasure.request", admin, scope_type="namespace", scope_value=past, requester="ops"
        )
        assert erased.status_code == 200, erased.text
        assert erased.json()["status"] == "completed", erased.text
        assert _rows_under(ch_client, org, past) == 0
        assert _rows_under(ch_client, org, source) >= 1

        erasure_id = erased.json()["erasure_id"]
        seen = await call("erasure.status", admin, erasure_id=erasure_id)
        assert seen.status_code == 200 and seen.json()["found"] is True, seen.text
        assert seen.json()["status"] == "completed"
        hidden = await call("erasure.status", writer, erasure_id=erasure_id)
        unknown = await call("erasure.status", writer, erasure_id=str(uuid.uuid4()))
        assert hidden.status_code == unknown.status_code
        assert hidden.json()["found"] is False
        assert _but_its_id(hidden) == _but_its_id(unknown)
