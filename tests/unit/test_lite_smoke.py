"""The packaged Lite smoke exercise requires both a search hit and a ready document,
and returns the ingestion's id for the restored copy to look up."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts.gates import lite_smoke


@pytest.mark.parametrize(
    ("hit", "state", "failure"),
    [
        ("deploy_window", "ready", ""),
        ("other_memory", "ready", "other_memory"),
        ("deploy_window", "failed", "failed"),
    ],
)
async def test_lite_smoke_requires_the_written_memory_and_ingested_document(
    monkeypatch: pytest.MonkeyPatch, hit: str, state: str, failure: str
) -> None:
    ingest_file = AsyncMock(return_value={"state": state, "ingestion_id": "ingestion-1"})

    @asynccontextmanager
    async def agent(**kwargs):
        yield SimpleNamespace(
            memory=SimpleNamespace(
                set=AsyncMock(),
                search=AsyncMock(return_value=[SimpleNamespace(memory_key=hit)]),
            ),
            knowledge=SimpleNamespace(ingest_file=ingest_file),
        )

    monkeypatch.setattr(lite_smoke, "Agent", agent)
    expected = pytest.raises(AssertionError, match=failure) if failure else nullcontext()
    with expected:
        ingestion_id = await lite_smoke.exercise("http://127.0.0.1:1")
    if not failure:
        assert ingestion_id == "ingestion-1"
    if hit == "deploy_window":
        ingest_file.assert_awaited_once_with(lite_smoke.DOCUMENT, timeout_s=300)
    else:
        ingest_file.assert_not_awaited()
