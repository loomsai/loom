"""A keyed write that the idempotency store cannot check is refused and runs nothing.

The application runs in this process over the suite's stores, with one part of the
idempotency store made to fail: the read of stored answers, or the in-progress claim.
A keyed memory.update then answers 503 BACKEND_UNAVAILABLE with
`reason: "idempotency_unavailable"` and leaves the memory's history as it was, and the
same update sent with no key, which consults neither, applies.
"""

from __future__ import annotations

import contextlib
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402


def _fail(monkeypatch: pytest.MonkeyPatch, part: str) -> None:
    """Make `part` of the idempotency store fail: "answers", the read of stored answers,
    or "claims", the key's in-progress claim. Under the Postgres memory authority both
    are the key's row, read and claimed in one transaction."""
    from server.core import idempotency, leases, pg

    if pg.enabled():

        async def refused(*_args: Any, **_kwargs: Any) -> bool:
            raise pg.PostgresUnavailableError("connection refused")

        monkeypatch.setattr(pg, "try_claim_lock", refused)
    elif part == "answers":

        async def unread(_key: str) -> None:
            raise OSError("connection reset by peer")

        monkeypatch.setattr(idempotency, "_stored", unread)
    else:
        take = leases.take

        async def claim(name: str, **kwargs: Any) -> Any:
            if name.startswith("idem:"):  # the key's claim alone: the write's own fences hold
                raise leases.LeaseUnavailable("the lease store did not answer")
            return await take(name, **kwargs)

        monkeypatch.setattr(leases, "take", claim)


@contextlib.asynccontextmanager
async def _app(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch, org: str, ns: str
) -> AsyncIterator[tuple[httpx.AsyncClient, dict[str, str]]]:
    """The application in process, and a writer's headers in (`org`, `ns`)."""
    from server.core.ch import set_query_tag
    from server.main import app
    from server.settings import settings

    set_query_tag("test.idempotency_fail_closed")
    monkeypatch.setattr(settings, "auth_required", True)
    token = mint_test_token(org=org, namespaces=[ns])
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
        ) as client:
            yield client, {"Authorization": f"Bearer {token}"}


async def _versions(
    client: httpx.AsyncClient, headers: dict[str, str], memory: dict[str, Any]
) -> list[int]:
    """Every recorded version of `memory`, newest first (`loom.memory_versions`)."""
    r = await client.post("/v1/memory.history", json=memory, headers=headers)
    assert r.status_code == 200, r.text
    return [int(row["version"]) for row in r.json()["rows"]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("ch_target_required")
@pytest.mark.parametrize("part", ["answers", "claims"])
async def test_a_keyed_update_is_refused_while_the_idempotency_store_cannot_answer(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    from server.core import pg

    if part == "claims" and pg.enabled():
        pytest.skip("under Postgres the stored answer and the claim are one row")
    org, ns = unique_org("idem-closed"), f"idem-{uuid.uuid4().hex[:8]}"
    memory = {"org": org, "namespace": ns, "agent": "t", "memory_key": "k"}
    update = {**memory, "value": "Thursday"}
    async with _app(mint_test_token, monkeypatch, org, ns) as (client, headers):
        made = await client.post(
            "/v1/memory.set", json={**memory, "value": "Tuesday"}, headers=headers
        )
        assert made.status_code == 200, made.text
        before = await _versions(client, headers, memory)
        assert len(before) == 1
        _fail(monkeypatch, part)

        keyed = {**headers, "Idempotency-Key": str(uuid.uuid4())}
        refused = await client.post("/v1/memory.update", json=update, headers=keyed)
        assert (refused.status_code, refused.headers.get("Retry-After")) == (503, "1"), refused.text
        detail = refused.json()["detail"]
        assert (detail["code"], detail["reason"], detail["retryable"]) == (
            "BACKEND_UNAVAILABLE",
            "idempotency_unavailable",
            True,
        )
        assert await _versions(client, headers, memory) == before, "the refusal wrote nothing"

        applied = await client.post("/v1/memory.update", json=update, headers=headers)
        assert applied.status_code == 200, applied.text
        assert applied.json()["updated"] is True
        assert await _versions(client, headers, memory) == [
            int(applied.json()["new_version"]),
            *before,
        ]
