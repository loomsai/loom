"""When a decision was made, on the real schema: a decision mined from a meeting
transcript today is made when its outcome was said (`made_at` on `decision.precedents`
is its `valid_at`), and `memory.search` and `search.query` with `since` and `until` keep
it by that time, not by its write time. The transcript itself, dated by its recording,
is kept and dropped by the same window on `search.query`'s knowledge section.

A defect these fail on: a `made_at` read from the record's write time, a window compared
with the row's `created_at` when it has a `valid_at`, a bound one leg of `search.query`
does not take, an `until` compared with the time a row's search copy was written rather
than the row's own first write, a run's decisions capped by their write time but served
by when they were made.

Documents and mining run in-process; the reads a client makes go to the server. Runs
under both authorities (the `integration-postgres` job names the file). Skips without
LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration import _lineage as lineage
from tests.integration._eventually import eventually, wait_until
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

SAID_AT = lineage.MEETING_SAID_AT
# The Monday of the meeting's week, the day before the meeting, a week after it.
MONDAY = datetime(2026, 11, 2, tzinfo=UTC)
DAY_BEFORE_END = MONDAY + timedelta(days=1) - timedelta(seconds=1)
WEEK_AFTER = datetime(2026, 11, 10, tzinfo=UTC)
# The outcome as the meeting said it, without its speaker.
QUERY = lineage.MEETING_OUTCOME.removeprefix("Ben: ")


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("decision-time")


def _utc(text: str) -> datetime:
    """A served time as UTC: a time with no zone is UTC on the wire."""
    at = datetime.fromisoformat(text)
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


def _window(since: datetime | None, until: datetime | None) -> dict[str, str]:
    bounds = {"since": since, "until": until}
    return {k: v.isoformat() for k, v in bounds.items() if v is not None}


def _caller(base: str, token: str, org: str) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = httpx.post(
            f"{base}/v1/{op}",
            json={"org": org, **body},
            headers={"Authorization": f"Bearer {token}"},
            timeout=120,
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out

    return call


async def test_a_meeting_decision_is_made_and_found_by_when_it_was_said(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision mined today from last month's meeting has a `made_at` other
    than when its outcome was said, or when `memory.search` or `search.query` keep or drop
    it by its write time: a window around the meeting keeps it, one that starts after the
    meeting or ends the day before it drops it, and the transcript follows the same
    windows on `search.query`."""
    assert datetime.now(UTC) > WEEK_AFTER, "the decision is mined after every window"
    ns = "meetings"
    uri = await lineage.add_meeting(org, ns)
    (key,) = await lineage.mine(org, ns, uri)

    call = _caller(
        control_plane_url, mint_test_token(org=org, namespaces=[ns], roles=["writer"]), org
    )
    body = {"namespace": ns, "query": QUERY, "top_k": 5}

    def precedent() -> dict[str, Any] | None:
        found = call("decision.precedents", body)["precedents"]
        return next((p for p in found if p["memory_key"] == key), None)

    made = wait_until(precedent, max_wait=60, description="the decision to be a precedent")
    assert made is not None and _utc(made["made_at"]) == SAID_AT, made

    def searched(window: dict[str, str]) -> bool:
        hits = call("memory.search", {**body, "agent": "*", **window})["results"]
        return any(h["memory_key"] == key for h in hits)

    assert wait_until(
        lambda: searched({}) or None, max_wait=60, description="the decision to be served"
    )
    around = _window(MONDAY, WEEK_AFTER)
    after = _window(SAID_AT + timedelta(days=1), None)
    before = _window(None, DAY_BEFORE_END)
    assert searched(around), "a window around the meeting dropped the decision"
    assert not searched(after), "a window after the meeting kept the decision"
    assert not searched(before), "a window ending the day before the meeting kept it"

    def unified(window: dict[str, str]) -> tuple[bool, bool]:
        out = call("search.query", {**body, **window})
        memory = any(h.get("memory_key") == key for h in out["memory"].get("results", []))
        knowledge = any(h.get("source_uri") == uri for h in out["knowledge"].get("results", []))
        return memory, knowledge

    assert unified(around) == (True, True)
    assert unified(after) == (False, False)
    assert unified(before) == (False, False)


async def test_an_undated_row_revised_after_until_is_dated_by_its_first_write(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `until` is compared with the search copy's write time: a revision writes
    the row's copy again, so a row with no `valid_at`, first written before the bound and
    revised after it, would fall out of the legs though it is dated by its first write.
    Both `memory.search` and `search.query` serve it."""
    ns = "notes"
    call = _caller(
        control_plane_url, mint_test_token(org=org, namespaces=[ns], roles=["writer"]), org
    )
    key = "export-day"
    body = {"namespace": ns, "query": "The export runs on", "top_k": 5}

    def write(value: str) -> None:
        call(
            "memory.set",
            {"namespace": ns, "agent": "a", "memory_key": key, "value": value},
        )

    def served(window: dict[str, str], text: str) -> bool:
        hits = call("memory.search", {**body, "agent": "*", **window})["results"]
        return any(h["memory_key"] == key and text in h["content_excerpt"] for h in hits)

    write("The export runs on Fridays.")
    assert wait_until(
        lambda: served({}, "Fridays") or None, max_wait=60, description="the first write"
    )
    # Each bound compares to the second: it falls a second after the first write and a
    # second before the revision.
    await asyncio.sleep(1.1)
    until = _window(None, datetime.now(UTC))
    await asyncio.sleep(1.1)
    write("The export runs on Mondays.")
    assert wait_until(
        lambda: served({}, "Mondays") or None, max_wait=60, description="the revision"
    )
    assert served(until, "Mondays"), "a revision after `until` dropped a row written before it"
    memory = call("search.query", {**body, **until})["memory"].get("results", [])
    assert any(h.get("memory_key") == key for h in memory), memory
    # The window still judges the row's own date: one that ends before its first write
    # drops it.
    assert not served(_window(None, datetime(2026, 1, 1, tzinfo=UTC)), "Mondays")


async def test_a_runs_decisions_are_capped_by_when_they_were_made(org: str) -> None:
    """Fails when `decisions_for_runs` keeps a run's newest decisions by their write time
    and serves them by when they were made: of two decisions, the one recorded first but
    said last is the run's newest, and a cap of one keeps it. In process: no server."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import decisions_for_runs, handle_decision_record

    ns, run_id = "runs", "run-said-order"
    said = SAID_AT.replace(tzinfo=None)
    for scenario, at in (("said last", said), ("said first", said - timedelta(days=7))):
        await handle_decision_record(
            DecisionRecordInput(
                org=org,
                namespace=ns,
                agent="a",
                run_id=run_id,
                category="deploy",
                scenario=scenario,
                reasoning="The window is quiet.",
                outcome=f"Ship on Tuesday, {scenario}",
                valid_at=at,
            )
        )
        # A write time is to the second: the second record is written strictly later.
        await asyncio.sleep(1.1)

    async def served(per_run: int) -> list[str]:
        found = await decisions_for_runs(org, ns, [run_id], per_run=per_run)
        return [d.scenario for d in found.get(run_id, [])]

    async def both_read() -> bool:
        return len(await served(2)) == 2

    await eventually(both_read, max_wait=30, description="both decisions to be read")
    assert await served(2) == ["said last", "said first"]
    assert await served(1) == ["said last"], "the cap kept the decision written last"
