"""knowledge.list and knowledge.search date a document whose metadata names a time
before 1970 by its write time on every ClickHouse release Loom runs on: at second
precision ClickHouse 26.8 parses such a time as the epoch."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration.test_knowledge_date_filters import _entry, _listed, _search, _uris, _write

pytestmark = pytest.mark.oldest_clickhouse


@pytest.mark.asyncio
async def test_a_metadata_date_before_1970_is_filtered_by_the_write_time(
    control_plane_url: str,
) -> None:
    """Fails when a document whose metadata names a date before 1970, or the zero time,
    is dated 1970-01-01 instead of its write time: at second precision ClickHouse 26.8
    parses such a date as the epoch, which the range check passes. A date inside
    `metadata` is stored unchecked, so only `dated_at` reads it."""
    org = unique_org("date-filters")
    old = {
        "zero": "0001-01-01T00:00:00+00:00",
        "last-second": "1969-12-31T23:59:59+00:00",
        "half-second": "1969-12-31T23:59:59.500000+00:00",
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        written = {"since": (datetime.now(UTC) - timedelta(seconds=5)).isoformat()}
        await _write(
            c, org, [_entry(uri, metadata={"source_modified_at": at}) for uri, at in old.items()]
        )
        assert await _listed(c, org, **written) == set(old)
        assert _uris(await _search(c, org, top_k=20, **written)) == set(old)
