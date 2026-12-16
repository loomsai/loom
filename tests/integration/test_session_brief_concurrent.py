"""Concurrent `session.brief_save` against a live server: two saves of one brief sent at
once keep both sessions' decisions, dead ends and done items; a save reads the brief's
head again under the brief's claim; and a save without the model stays within its
latency budget. Needs LOOM_BASE_URL (skips otherwise)."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from typing import Any

import httpx
import pytest

from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS
from tests.integration._op_timing import count, statements_by_call, time_op
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


async def _call(c: httpx.AsyncClient, tok: str, op: str, body: dict[str, Any]) -> httpx.Response:
    r = await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200, (op, r.status_code, r.text[:400])
    return r


def _writer(mint_test_token: Any, label: str) -> tuple[str, dict[str, str]]:
    org = unique_org(label)
    tok = mint_test_token(org=org, namespaces=["coding"], roles=["writer"], subject="alice")
    return tok, {"org": org, "namespace": "coding", "agent": "claude-code"}


def _manual(base: dict[str, str], key: str, n: int) -> dict[str, Any]:
    # No events: no model call and no extraction policy read. A new status each time keeps
    # the row one size, where history items would grow it.
    return {**base, "brief_key": key, "trigger": "manual", "sections": {"status": f"step {n}"}}


async def test_two_concurrent_saves_keep_both_histories(
    control_plane_url: str, mint_test_token: Any
) -> None:
    tok, base = _writer(mint_test_token, "brief-concurrent")
    key = f"work/both-{uuid.uuid4().hex[:8]}"

    def save(tag: str, session_id: str) -> dict[str, Any]:
        sections = {
            "decisions": [{"what": f"{tag} decision", "why": "w"}],
            "dead_ends": [{"tried": f"{tag} dead end", "why_not": "n"}],
            "done": [{"what": f"{tag} done"}],
        }
        return {
            **base,
            "session_id": session_id,
            "brief_key": key,
            "trigger": "model",
            "sections": sections,
        }

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        first, second = await asyncio.gather(
            _call(c, tok, "session.brief_save", save("first", "s1")),
            _call(c, tok, "session.brief_save", save("second", "s2")),
        )
        assert sorted([first.json()["revision"], second.json()["revision"]]) == [1, 2]
        got = (
            await _call(
                c,
                tok,
                "session.brief_get",
                {**base, "brief_key": key, "include_sections": True},
            )
        ).json()
    sections = got["sections"]
    assert got["revision"] == 2
    assert {d["what"] for d in sections["decisions"]} == {"first decision", "second decision"}
    assert {d["tried"] for d in sections["dead_ends"]} == {"first dead end", "second dead end"}
    assert {d["what"] for d in sections["done"]} == {"first done", "second done"}
    assert sorted(got["source_sessions"]) == ["s1", "s2"]


async def test_a_brief_save_reads_its_head_again_under_the_claim(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    tok, base = _writer(mint_test_token, "brief-claim")
    key = f"work/claim-{uuid.uuid4().hex[:8]}"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _call(c, tok, "session.brief_save", _manual(base, key, 1))
        second = await _call(c, tok, "session.brief_save", _manual(base, key, 2))
    rid = second.headers["X-Request-Id"]
    stmts = statements_by_call(ch_client, "session.brief_save", [rid])[rid]
    # The base read and the head read under the claim; the claim's own statements are on
    # the lease store and left out.
    assert count(stmts, "Select", "loom.session_briefs") == 2, stmts
    assert count(stmts, "Insert", "loom.session_briefs") == 1, stmts
    clock = [
        s for s in stmts if s.kind == "Select" and "toUnixTimestamp64Milli(now64(3))" in s.query
    ]
    assert len(clock) == 1, stmts


@pytest.mark.slow
async def test_brief_save_within_its_budget(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    tok, base = _writer(mint_test_token, "brief-budget")
    key = f"budget-{uuid.uuid4().hex[:8]}"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        timing = await time_op(c, tok, "session.brief_save", lambda n: _manual(base, key, n))
    by_call = statements_by_call(ch_client, "session.brief_save", timing.request_ids)
    per_call = Counter(len(s) for s in by_call.values()).most_common(1)[0][0]
    print(
        f"\nsession.brief_save p50 {timing.p50_ms:.1f} ms p99 {timing.p99_ms:.1f} ms"
        f" statements per call {per_call}"
    )
    budget = OP_BUDGETS_P99_MS["session.brief_save"] * settings.latency_budget_multiplier
    assert timing.p99_ms <= budget, (timing.p99_ms, budget)
