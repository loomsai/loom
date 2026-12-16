"""Concurrent writes to one working-memory block against a live server: every write that
answered 200 is in the block. A write refused at the block's lease wait (503 with
`outcome_unknown` false) wrote nothing and is sent again; a 503 with `outcome_unknown`
true fails the test. Needs LOOM_BASE_URL (skips otherwise).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org


async def _call(c: httpx.AsyncClient, tok: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    # A lease that is never released fails the test here instead of hanging it.
    deadline = time.monotonic() + 30
    while True:
        r = await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {tok}"})
        if r.status_code != 503:
            assert r.status_code == 200, (op, r.status_code, r.text[:400])
            return r.json()
        detail = r.json()["detail"]
        assert detail["outcome_unknown"] is False, detail
        assert time.monotonic() < deadline, ("still refused after 30 s", op, detail)
        await asyncio.sleep(float(detail.get("retry_after_s") or 1))


def _block(org: str) -> dict[str, Any]:
    return {"org": org, "namespace": "wm", "agent": "a", "block_key": uuid.uuid4().hex[:12]}


@pytest.fixture
def writer(mint_test_token: Any) -> tuple[str, str]:
    org = unique_org("wm")
    return org, mint_test_token(org=org, namespaces=["wm"], roles=["writer"])


@pytest.mark.asyncio
async def test_concurrent_appends_keep_every_addition(
    control_plane_url: str, writer: tuple[str, str]
) -> None:
    org, tok = writer
    block = _block(org)
    additions = [f"note-{i:02d}" for i in range(16)]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        written = await asyncio.gather(
            *(_call(c, tok, "working_memory.append", {**block, "addition": a}) for a in additions)
        )
        got = await _call(c, tok, "working_memory.get", block)

    assert got["found"]
    assert sorted(got["content"].split("\n")) == additions
    assert got["version"] == max(int(w["version"]) for w in written)


@pytest.mark.asyncio
async def test_a_replace_racing_appends_keeps_both(
    control_plane_url: str, writer: tuple[str, str]
) -> None:
    org, tok = writer
    block = _block(org)
    additions = [f"note-{i}" for i in range(8)]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _call(c, tok, "working_memory.set", {**block, "content": "h"})
        await asyncio.gather(
            _call(c, tok, "working_memory.replace", {**block, "old": "h", "new": "H"}),
            *(_call(c, tok, "working_memory.append", {**block, "addition": a}) for a in additions),
        )
        got = await _call(c, tok, "working_memory.get", block)

    lines = got["content"].split("\n")
    assert lines[0] == "H"
    assert sorted(lines[1:]) == additions


@pytest.mark.asyncio
async def test_an_append_over_a_tombstone_from_a_clock_ahead_is_kept(
    control_plane_url: str, writer: tuple[str, str], ch_client: Any
) -> None:
    org, tok = writer
    block = _block(org)
    now = datetime.now(UTC).replace(tzinfo=None)
    # A deleter whose clock ran an hour ahead.
    ch_client.insert(
        "loom.working_memory",
        [
            [
                org,
                "wm",
                "a",
                "-",
                "-",
                "-",
                block["block_key"],
                "gone",
                4096,
                now,
                now,
                now,
                time.time_ns() + 3600 * 10**9,
            ]
        ],
        column_names=[
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "run_id",
            "block_key",
            "content",
            "char_limit",
            "created_at",
            "updated_at",
            "tombstoned_at",
            "version",
        ],
    )
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _call(c, tok, "working_memory.append", {**block, "addition": "kept"})
        got = await _call(c, tok, "working_memory.get", block)

    assert got["found"] and got["content"] == "kept"
