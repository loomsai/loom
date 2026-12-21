"""The request pool's shed shares through the live settings route of a running server:
both are listed as live settings, and a change that would shed background requests
before batch ones is refused with 422 and changes nothing.

A defect this fails on: a share read once at startup, a share missing from the listing,
or a live change that skips the rule joining the two shares.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest

BATCH = "admission_share_batch"
BACKGROUND = "admission_share_background"


def _admin(base: str) -> httpx.AsyncClient:
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return httpx.AsyncClient(base_url=base, headers=headers, timeout=30)


async def _shares(admin: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    listed = await admin.post("/v1/admin/settings.list", json={"prefix": "admission_share"})
    assert listed.status_code == 200, listed.text[:300]
    return {row["name"]: row for row in listed.json()["settings"]}


async def test_a_background_share_below_the_batch_share_is_refused() -> None:
    base = os.environ.get("LOOM_BASE_URL") or pytest.skip("needs LOOM_BASE_URL")
    async with _admin(base) as admin:
        before = await _shares(admin)
        assert set(before) == {BATCH, BACKGROUND}
        assert before[BATCH]["live"] and before[BACKGROUND]["live"]
        assert (before[BATCH]["default"], before[BACKGROUND]["default"]) == (0.5, 0.8)
        # A background share below a batch share of 0 does not exist: nothing to refuse.
        assert before[BATCH]["value"] > 0, before[BATCH]
        refused = await admin.post(
            "/v1/admin/settings.set",
            json={"name": BACKGROUND, "value": before[BATCH]["value"] / 2},
        )
        assert refused.status_code == 422, refused.text[:300]
        detail = refused.json()["detail"]
        assert detail["code"] == "VALIDATION_FAILED"
        assert "LOOM_ADMISSION_SHARE_BATCH" in detail["message"]
        assert await _shares(admin) == before
