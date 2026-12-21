"""Every ledger read that feeds a resume or a status answer carries `reference` and
`detail`: a resume that wrote its next checkpoint without them would blank the request's
ticket id and a speaker saga's counts."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.app import saga
from server.erasure.store import ledger


class _Recorder:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sql.append(sql)
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.sql.append(sql)
        return None


async def _reads(ch: _Recorder) -> None:
    await ledger.list_stuck_in_progress(
        stale_threshold_seconds=60, max_attempts=3, batch_size=10, ch=ch
    )
    await ledger.list_unabandoned_exhausted(
        stale_threshold_seconds=60, max_attempts=3, batch_size=10, ch=ch
    )
    await ledger.list_failed_requests(org="o", ch=ch)
    await ledger.list_completed_requests(since=datetime(2026, 1, 1, tzinfo=UTC), ch=ch)
    await ledger.fetch_request_status("00000000-0000-0000-0000-000000000001", ch=ch)


@pytest.mark.asyncio
async def test_every_resume_read_selects_reference_and_detail() -> None:
    ch = _Recorder()
    await _reads(ch)
    assert len(ch.sql) == 5
    for sql in ch.sql:
        select = sql.split("FROM", 1)[0]
        assert "reference" in select and "detail" in select, select


@pytest.mark.asyncio
async def test_the_list_read_selects_the_reference() -> None:
    ch = _Recorder()
    await ledger.list_requests("o", status=None, limit=10, scope_where="", scope_params={}, ch=ch)
    assert "e.reference AS reference" in ch.sql[0]


def test_the_row_template_has_no_default_for_reference_or_detail() -> None:
    params = inspect.signature(saga.request_row_template).parameters
    for name in ("reference", "detail"):
        assert params[name].default is inspect.Parameter.empty, name
