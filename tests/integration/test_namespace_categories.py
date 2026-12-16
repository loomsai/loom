"""Category search ranks only vectors in the query's embedding space, and a register
that names what its caller read is refused once the live category is another one."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from server.core.leases import LOCK_TABLE
from tests.integration._resources import past_rate_limit, unique_org

ORG = unique_org("category-search")
_HOUR_NS = 3_600_000_000_000


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@asynccontextmanager
async def _writer(
    control_plane_url: str, mint_test_token: Any, ns: str, subject: str
) -> AsyncIterator[httpx.AsyncClient]:
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject=subject)
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as client:
        yield client


def _rows(ch_client: Any, ns: str, name: str, final: bool = True) -> list[dict[str, Any]]:
    """The stored rows of one category name: the live one, or every row still on disk."""
    return list(
        ch_client.query(
            f"SELECT * FROM loom.categories {'FINAL' if final else ''} "
            "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}",
            parameters={"org": ORG, "ns": ns, "name": name},
        ).named_results()
    )


async def _register(client: httpx.AsyncClient, ns: str, **body: Any) -> httpx.Response:
    """One register, past the namespace's rate limit."""
    payload = {"org": ORG, "namespace": ns, "name": "billing", **body}
    return await past_rate_limit(
        lambda: client.post("/v1/namespace.register_category", json=payload)
    )


@pytest.mark.asyncio
async def test_a_category_changed_after_it_was_read_is_not_overwritten(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a replacement made from a description that is no longer the live one
    lands, when its refusal carries stored text, or when a replacement made from the
    live description does not."""
    ns = f"cats-{uuid.uuid4().hex[:8]}"
    async with (
        _writer(control_plane_url, mint_test_token, ns, "first") as first,
        _writer(control_plane_url, mint_test_token, ns, "second") as second,
    ):
        created = await _register(first, ns, description="invoices", if_match_sha256="absent")
        assert created.status_code == 200, created.text
        assert created.json()["written"] is True and created.json()["embedded"] is True
        listed = await first.post(
            "/v1/namespace.list_categories", json={"org": ORG, "namespace": ns}
        )
        (read,) = listed.json()["categories"]
        assert read["description"] == "invoices"

        theirs = await _register(second, ns, description="refunds", summary="their summary")
        assert theirs.status_code == 200, theirs.text

        stale = await _register(
            first, ns, description="mine", if_match_sha256=_sha(read["description"])
        )
        assert stale.status_code == 409, stale.text
        detail = stale.json()["detail"]
        assert detail["code"] == "PRECONDITION_FAILED"
        assert detail["message"] == (
            "category 'billing' changed since it was read; read the categories again"
        )
        assert "refunds" not in stale.text and "their summary" not in stale.text
        assert not detail.get("current_sha256")
        again = await _register(first, ns, description="mine", if_match_sha256="absent")
        assert again.status_code == 409, again.text
        (row,) = _rows(ch_client, ns, "billing")
        assert (row["description"], row["summary"]) == ("refunds", "their summary")
        held = int(row["version"])

        # The same text sent again writes nothing, whatever its precondition names.
        same = await _register(
            first, ns, description="refunds", summary="their summary", if_match_sha256="absent"
        )
        assert same.status_code == 200, same.text
        answer = same.json()
        assert (answer["category_id"], answer["embedded"], answer["written"]) == (
            row["category_id"],
            True,
            False,
        )
        assert int(_rows(ch_client, ns, "billing")[0]["version"]) == held

        fresh = await _register(
            first, ns, description="mine", summary="my summary", if_match_sha256=_sha("refunds")
        )
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["written"] is True
        (row,) = _rows(ch_client, ns, "billing")
        assert {k: row[k] for k in ("org", "namespace", "name", "description", "summary")} == {
            "org": ORG,
            "namespace": ns,
            "name": "billing",
            "description": "mine",
            "summary": "my summary",
        }
        assert row["category_id"] == fresh.json()["category_id"] == created.json()["category_id"]
        assert int(row["embedding_dim"]) == len(row["embedding"]) > 0 and row["embedding_model"]
        assert int(row["version"]) > held and row["tombstoned_at"] is None

        unregistered = await _register(
            first, ns, name="never-registered", if_match_sha256=_sha("anything")
        )
        assert unregistered.status_code == 409, unregistered.text
        assert _rows(ch_client, ns, "never-registered") == []
        malformed = await _register(first, ns, description="x", if_match_sha256="present")
        assert malformed.status_code == 422, malformed.text


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["", "hash"], ids=["unguarded", "guarded"])
async def test_a_register_lands_over_a_row_stamped_ahead_of_the_clock(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, guard: str
) -> None:
    """A row another host stamped an hour ahead is the live one until a register replaces
    it. Fails when the register's row carries a version at or below that row's, which
    leaves the older text live."""
    ns = f"cats-{uuid.uuid4().hex[:8]}"
    async with _writer(control_plane_url, mint_test_token, ns, "writer") as client:
        first = await _register(client, ns, description="invoices")
        assert first.status_code == 200, first.text
        (row,) = _rows(ch_client, ns, "billing")
        ahead = {**row, "description": "stamped ahead", "version": int(row["version"]) + _HOUR_NS}
        ch_client.insert("loom.categories", [list(ahead.values())], column_names=list(ahead))

        precondition = {"if_match_sha256": _sha("stamped ahead")} if guard else {}
        replaced = await _register(client, ns, description="replacement", **precondition)
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["written"] is True
        (live,) = _rows(ch_client, ns, "billing")
        assert live["description"] == "replacement"
        assert int(live["version"]) > int(ahead["version"])


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["", "absent"], ids=["unguarded", "guarded"])
async def test_a_register_against_a_lease_another_holds_is_overloaded_and_writes_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, guard: str
) -> None:
    """Fails when a register writes while another holder keeps the claim on its name, or
    answers anything but a 503 OVERLOADED."""
    ns = f"cats-{uuid.uuid4().hex[:8]}"
    lease = "namespace-category:" + json.dumps([ORG, ns, "billing"])
    holder = f"test-{uuid.uuid4().hex}"
    ch_client.command(
        f"INSERT INTO {LOCK_TABLE} (name, holder, acquired_at, renewed_at, ttl_s, build_commit) "
        "VALUES ({name:String}, {holder:String}, now64(3), now64(3), 120, '')",
        parameters={"name": lease, "holder": holder},
    )
    try:
        async with _writer(control_plane_url, mint_test_token, ns, "writer") as client:
            body = {"if_match_sha256": guard} if guard else {}
            busy = await _register(client, ns, description="mine", **body)
            assert busy.status_code == 503, busy.text
            detail = busy.json()["detail"]
            assert detail["code"] == "OVERLOADED" and detail["retry_after_s"] >= 1
            assert detail["retryable"] is False
            assert _rows(ch_client, ns, "billing", final=False) == []
    finally:
        ch_client.command(
            f"ALTER TABLE {LOCK_TABLE} DELETE WHERE name = {{name:String}} "
            "AND holder = {holder:String}",
            parameters={"name": lease, "holder": holder},
        )
    async with _writer(control_plane_url, mint_test_token, ns, "writer") as client:
        freed = await _register(client, ns, description="mine", if_match_sha256="absent")
        assert freed.status_code == 200, freed.text
        assert freed.json()["written"] is True


@pytest.mark.asyncio
async def test_twenty_guarded_and_twenty_unguarded_registers_of_one_name_never_lose_a_write(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Twenty `absent` and twenty unguarded registers of one name at once, each with its
    own description. Fails when two `absent` calls both write, when the live row holds
    text no caller sent, or when two stored rows of the name share a version."""
    ns = f"cats-{uuid.uuid4().hex[:8]}"

    async def call(client: httpx.AsyncClient, description: str, guard: str) -> httpx.Response:
        body = {"if_match_sha256": guard} if guard else {}
        # A 503 wrote nothing: the claim on the name stayed taken past the wait.
        for _ in range(60):
            r = await _register(client, ns, description=description, **body)
            if r.status_code != 503:
                return r
            assert r.json()["detail"]["code"] == "OVERLOADED", r.text
            await asyncio.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
        return r

    async with _writer(control_plane_url, mint_test_token, ns, "writer") as client:
        guarded = [f"absent {n}" for n in range(20)]
        unguarded = [f"unguarded {n}" for n in range(20)]
        answers = await asyncio.gather(
            *(call(client, d, "absent") for d in guarded),
            *(call(client, d, "") for d in unguarded),
        )
    by_description = dict(zip(guarded + unguarded, answers, strict=True))
    for description, r in by_description.items():
        allowed = {200, 409} if description in guarded else {200}
        assert r.status_code in allowed, f"{description}: {r.status_code} {r.text}"
    wrote = [d for d, r in by_description.items() if r.status_code == 200 and r.json()["written"]]
    assert len([d for d in wrote if d in guarded]) <= 1, wrote
    assert set(unguarded) <= set(wrote)

    (live,) = _rows(ch_client, ns, "billing")
    assert live["description"] in wrote
    stored = _rows(ch_client, ns, "billing", final=False)
    versions = [int(r["version"]) for r in stored]
    assert len(set(versions)) == len(versions), "two rows of one name share a version"
    assert {r["description"] for r in stored} <= set(wrote)
    assert int(live["version"]) == max(versions)


@pytest.mark.asyncio
@pytest.mark.parametrize("incompatible", ["model", "declared-dimension"])
async def test_category_search_excludes_incompatible_embeddings(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, incompatible: str
) -> None:
    ns = f"cats-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="writer")
    base = {"org": ORG, "namespace": ns}
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    ) as client:
        registered = await client.post(
            "/v1/namespace.register_category", json={**base, "name": "billing"}
        )
        assert registered.status_code == 200, registered.text
        assert registered.json()["embedded"] is True
        (row,) = list(
            ch_client.query(
                "SELECT * FROM loom.categories FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String}",
                parameters={"org": ORG, "ns": ns},
            ).named_results()
        )
        other = {**row, "category_id": uuid.uuid4().hex, "name": "incompatible"}
        if incompatible == "model":
            other["embedding_model"] = f"other-{row['embedding_model']}"
        else:
            # The codec fixes the physical width; reads must also honor dimension metadata.
            other["embedding_dim"] = int(row["embedding_dim"]) + 1
        ch_client.insert("loom.categories", [list(other.values())], column_names=list(other))

        response = await client.post(
            "/v1/namespace.search_categories", json={**base, "query": "billing", "top_k": 20}
        )
        assert response.status_code == 200, response.text
        results = response.json()["results"]
        assert [hit["category_id"] for hit in results] == [registered.json()["category_id"]]
        assert results[0]["similarity"] == pytest.approx(1.0, abs=1e-5)
