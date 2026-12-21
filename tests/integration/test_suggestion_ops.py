"""`memory.suggestions` over suggestions put through the store, as the suggestion pass
writes them: it lists each pending suggestion whose ends it can read, with the ends' text
and the hash an accept sends back, counts as its page does, answers a viewer, and answers
a namespace with no suggestion with nothing. At the most a namespace's table holds, 44
days of a busy namespace's suggestions, a page and a count hold their latency budgets and
make a fixed number of statements. Needs LOOM_BASE_URL (and LOOM_CH_HOST for the store)."""

from __future__ import annotations

import statistics
import time
import uuid
from datetime import UTC, timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import naive_utc_now_ms
from server.memory.domain import link_suggestions as domain
from server.memory.store import link_suggestions as store
from server.memory.store.rows import MemoryRow
from tests.integration import _in_process
from tests.integration._resources import as_person, unique_org
from tests.integration._suggestions import pending, written

ORG = unique_org("suggest")
WARM_UP, MEASURED = 4, 40
# The most a namespace holds (HLD 5.2's bound): 44 days at 300 suggestions a day.
DAYS, PER_DAY = 44, 300
# Of those, the newest 14 days' are pending and live, the next 7 days' pending past their
# expiry, and the rest decided.
LIVE, EXPIRED = 14 * PER_DAY, 7 * PER_DAY


def _call(base: str, token: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/memory.suggestions",
        json={"org": ORG, **body},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


def _seeded(namespace: str) -> tuple[list[MemoryRow], list[dict[str, Any]]]:
    """Three rows and the suggestions on them, newest first: a link from the first to the
    second, a kind for the third, and a link to a row that is not there."""

    async def seed() -> tuple[list[MemoryRow], list[dict[str, Any]]]:
        rows = await written(ORG, namespace, 3)
        gone = rows[1].model_copy(update={"memory_id": str(uuid.uuid4()), "memory_key": "gone"})
        now = naive_utc_now_ms()
        suggestions = [
            pending(rows[0], rows[1], at=now - timedelta(minutes=1), said_by="user"),
            pending(rows[2], at=now - timedelta(minutes=2), kind="hypothesis", status="open"),
            pending(rows[0], gone, at=now - timedelta(minutes=3)),
        ]
        await store.put_suggestions(suggestions)
        return rows, suggestions

    return _in_process.run(seed)


def _expected(row: dict[str, Any], memory: MemoryRow, target: MemoryRow | None) -> dict[str, Any]:
    """The listed suggestion of a stored one whose ends are `memory` and `target`."""
    return {
        "id": row["id"],
        "content_sha256": domain.content_sha256(row),
        "type": row["type"],
        "memory_key": memory.memory_key,
        "memory_excerpt": memory.value,
        "suggested_kind": row["suggested_kind"],
        "suggested_status": row["suggested_status"],
        "relation": row["relation"],
        "direction": "out" if target is not None else None,
        "target_key": target.memory_key if target else "",
        "target_excerpt": target.value if target else "",
        "target_kind": "",
        "target_status": "",
        "target_set_aside": "",
        "reason": row["reason"],
        "quote": row["quote"],
        "said_by": row["said_by"],
        "said_by_person": "ana@example.test" if row["said_by"] != "assistant" else "",
        "said_by_you": False,
        "workstream": "",
        "held": False,
        "needs_kind": [],
        "suggested_at": row["suggested_at"].replace(tzinfo=UTC).isoformat(),
        "expires_at": row["expires_at"].replace(tzinfo=UTC).isoformat(),
    }


def _times(listed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The listed suggestions with their instants read as aware datetimes' ISO text."""
    from datetime import datetime

    return [
        s
        | {
            k: datetime.fromisoformat(s[k].replace("Z", "+00:00")).isoformat()
            for k in ("suggested_at", "expires_at")
        }
        for s in listed
    ]


def test_list_answers_seeded_suggestions(control_plane_url: str, mint_test_token: Any) -> None:
    ns = f"sugg-{uuid.uuid4().hex[:8]}"
    rows, stored = _seeded(ns)
    writer = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    r = _call(control_plane_url, writer, {"namespace": ns})
    assert r.status_code == 200, r.text
    answer = r.json()
    assert _times(answer["suggestions"]) == [
        _expected(stored[0], rows[0], rows[1]),
        _expected(stored[1], rows[2], None),
    ]
    # The link to a row that is not there is counted and never named.
    assert (answer["total"], answer["hidden"], answer["next_cursor"]) == (3, 1, "")
    assert "gone" not in r.text


def test_count_only_matches_the_page_total(control_plane_url: str, mint_test_token: Any) -> None:
    ns = f"sugg-{uuid.uuid4().hex[:8]}"
    _seeded(ns)
    writer = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    page = _call(control_plane_url, writer, {"namespace": ns, "limit": 1}).json()
    count = _call(control_plane_url, writer, {"namespace": ns, "count_only": True}).json()
    # Both say alike whether the pass makes suggestions here (`off` on a server without the
    # pass's model).
    assert count == {
        "suggestions": [],
        "total": page["total"],
        "next_cursor": "",
        "hidden": 0,
        "paused_reason": page["paused_reason"],
    }
    assert page["total"] == 3 and len(page["suggestions"]) == 1 and page["next_cursor"]


def test_viewer_may_list(control_plane_url: str, mint_test_token: Any) -> None:
    ns = f"sugg-{uuid.uuid4().hex[:8]}"
    _, stored = _seeded(ns)
    viewer = mint_test_token(org=ORG, namespaces=[ns], roles=["viewer"])
    r = _call(control_plane_url, viewer, {"namespace": ns})
    assert r.status_code == 200, r.text
    assert [s["id"] for s in r.json()["suggestions"]] == [stored[0]["id"], stored[1]["id"]]


def test_unknown_namespace_is_empty(control_plane_url: str, mint_test_token: Any) -> None:
    ns = f"sugg-none-{uuid.uuid4().hex[:8]}"
    writer = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    paused = set()
    for body in ({}, {"count_only": True}, {"memory_keys": ["row/000"]}):
        r = _call(control_plane_url, writer, {"namespace": ns, **body})
        assert r.status_code == 200, r.text
        answer = r.json()
        paused.add(answer.pop("paused_reason"))
        assert answer == {"suggestions": [], "total": 0, "next_cursor": "", "hidden": 0}
    assert len(paused) == 1


async def _seed_the_bound(org: str, namespace: str) -> None:
    """DAYS days of suggestions at PER_DAY a day between 200 rows, spread evenly back from
    now: the newest LIVE pending, the next EXPIRED pending past their expiry, the rest
    decided, each a pending version and then its decision, as a live table holds them.
    Every fifth is a `supports` link to a row of no kind, so every page reads the kind
    suggestions its links need. The live rows sit an hour later and the rest an hour
    earlier, so no row crosses its expiry while the test runs."""
    rows = await written(org, namespace, 200)
    now = naive_utc_now_ms()
    step = timedelta(days=DAYS) / (DAYS * PER_DAY)
    margin = timedelta(hours=1)
    pairs = ((a, b) for a in rows for b in rows if a is not b)
    batch: list[dict[str, Any]] = []
    for k, (a, b) in zip(range(DAYS * PER_DAY), pairs, strict=False):
        at = now - step * k + (margin if k < LIVE else -margin)
        row = pending(a, b, at=at, relation="supports" if k % 5 == 0 else "depends_on")
        batch.append(row)
        if k >= LIVE + EXPIRED:
            state = ("accepted", "rejected", "dropped")[k % 3]
            batch.append(store.suggestion_version(row, state=state, now=now))
        if len(batch) >= 2000:
            await store.put_suggestions(batch)
            batch = []
    await store.put_suggestions(batch)


async def _statements(ch: Any, tag: str) -> list[dict[str, Any]]:
    """The statements logged under `tag`: their tables, result rows and text."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return await ch.query_all(
        "SELECT tables, result_rows, query FROM system.query_log "
        "WHERE type = 'QueryFinish' "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
        params={"tag": tag, "tag_sp": f"{tag} "},
    )


def _on(statements: list[dict[str, Any]], table: str) -> list[dict[str, Any]]:
    return [s for s in statements if table in s["tables"]]


@pytest.mark.usefixtures("ch_target_required")
async def test_list_holds_its_budget_at_the_44_day_bound() -> None:
    from server.core.ch import query_tag
    from server.memory.api.models_suggestions import MemorySuggestionsInput
    from server.memory.app.suggestions_ops import handle_memory_suggestions
    from server.settings import settings
    from server.settings.catalog import OP_BUDGETS_P99_MS

    org, ns = unique_org("suggest-bound"), "busy"
    first = MemorySuggestionsInput(org=org, namespace=ns, limit=100)
    count = MemorySuggestionsInput(org=org, namespace=ns, count_only=True)
    async with _in_process.stores() as ch:
        with as_person("writer@example.test", org, ns):
            await _seed_the_bound(org, ns)
            taken: dict[str, list[float]] = {"page": [], "count_only": []}
            cursor = ""
            for n in range(WARM_UP + MEASURED):
                started = time.perf_counter()
                out = await handle_memory_suggestions(first.model_copy(update={"cursor": cursor}))
                took = (time.perf_counter() - started) * 1000
                assert (len(out.suggestions), out.total, out.hidden) == (100, LIVE, 0)
                # A first page, then the page after it, in turn.
                cursor = "" if cursor else out.next_cursor
                started = time.perf_counter()
                counted = await handle_memory_suggestions(count)
                counted_took = (time.perf_counter() - started) * 1000
                assert counted.total == LIVE
                if n >= WARM_UP:
                    taken["page"].append(took)
                    taken["count_only"].append(counted_took)
            tag = f"it.suggest.{uuid.uuid4().hex[:8]}"
            with query_tag(tag):
                await handle_memory_suggestions(first)
            with query_tag(f"{tag}.count"):
                await handle_memory_suggestions(count)
        page_statements = await _statements(ch, tag)
        count_statements = await _statements(ch, f"{tag}.count")
    p50 = {k: statistics.median(v) for k, v in taken.items()}
    p99 = {k: statistics.quantiles(v, n=100, method="inclusive")[98] for k, v in taken.items()}
    suggestion_reads = _on(page_statements, "loom.memory_suggestions")
    memory_reads = _on(page_statements, "loom.memory")
    print(
        f"memory.suggestions page p50 {p50['page']:.1f} ms p99 {p99['page']:.1f} ms;"
        f" count_only p50 {p50['count_only']:.1f} ms p99 {p99['count_only']:.1f} ms;"
        f" a page reads loom.memory_suggestions {len(suggestion_reads)} times and"
        f" loom.memory {len(memory_reads)} times; a count reads them"
        f" {len(_on(count_statements, 'loom.memory_suggestions'))} and"
        f" {len(_on(count_statements, 'loom.memory'))} times"
    )
    multiplier = settings.latency_budget_multiplier
    budget = OP_BUDGETS_P99_MS["memory.suggestions"] * multiplier
    assert p99["page"] <= budget, taken
    assert p99["count_only"] <= budget, taken
    # The page, its count and the kind suggestions its links need; the ends by id.
    assert len(suggestion_reads) == 3, suggestion_reads
    assert len(memory_reads) <= 2, memory_reads
    (scan,) = [s for s in suggestion_reads if "fingerprint DESC" in s["query"]]
    assert scan["result_rows"] <= domain.LIST_SCAN
    assert len(_on(count_statements, "loom.memory_suggestions")) == 1, count_statements
    assert _on(count_statements, "loom.memory") == [], count_statements
