"""`GET /v1/health` over a ClickHouse that answers, for the tests of what it advertises."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def health_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """A client of the health router alone, its ClickHouse ping answered and no migration
    pending."""
    from server import boot
    from server.health import health_router

    class _Answering:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            return {"one": 1}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Answering())
    monkeypatch.setattr(boot, "SKIPPED_PENDING_MIGRATIONS", ())
    app = FastAPI()
    app.include_router(health_router)
    return TestClient(app)
