"""Cost op calls the integration tests share: the window they read, a writer that posts
ops to the running server, and the store a handler run in this process reads."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import ch as ch_module
from server.core.ch import CHClient
from server.insights.app import cost as handlers


def window() -> tuple[date, date]:
    """Yesterday and today (UTC), so a row written just before midnight still reads."""
    today = datetime.now(UTC).date()
    return today - timedelta(days=1), today


class Writer:
    """Posts ops to the server as a writer of `namespace` in `org`, declaring a prompt id
    when asked."""

    def __init__(self, http: httpx.AsyncClient, token: str, org: str, namespace: str) -> None:
        self.http, self.token, self.org, self.namespace = http, token, org, namespace

    async def __call__(self, op: str, body: dict[str, Any], prompt_id: str = "") -> Any:
        headers = {"Authorization": f"Bearer {self.token}"}
        if prompt_id:
            headers["X-Loom-Prompt-Id"] = prompt_id
        r = await self.http.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": self.namespace, "agent": "turns", **body},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        return r.json()

    async def record(self, session_id: str, *turns: dict[str, Any]) -> Any:
        return await self("cost.record_turns", {"session_id": session_id, "turns": list(turns)})

    async def by(self, dim: str, op: str = "cost.summary") -> dict[str, Any]:
        """The namespace's `op` answer grouped by `dim` over the window, every agent's
        rows."""
        start, end = window()
        body = {
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "group_by": [dim],
            "agent": None,
        }
        return await self(op, body)


@contextlib.asynccontextmanager
async def writer(base_url: str, mint_token: Any, org: str) -> AsyncIterator[Writer]:
    """A writer of a fresh namespace of `org`."""
    ns = f"turns-{uuid.uuid4().hex[:8]}"
    token = mint_token(org=org, namespaces=[ns], roles=["writer"], subject="turns")
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as http:
        yield Writer(http, token, org, ns)


@contextlib.asynccontextmanager
async def handler_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    """This process's ClickHouse client, which the cost handlers read."""
    client = CHClient()
    await client.connect()
    monkeypatch.setattr(handlers, "get_client", lambda: client)
    # The org-wide scope reads the caller's grants through the shared client.
    monkeypatch.setattr(ch_module, "get_client", lambda: client)
    try:
        yield client
    finally:
        await client.disconnect()
