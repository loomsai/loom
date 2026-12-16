"""U24, a read changes no belief: fifty reads at other times write nothing, earn no
credit and leave no precedent.

What-if branches (a write tried against the state of another time) are not built, so
this scenario has no fixture for them: every read here is of what was recorded.

Under the Postgres memory authority a write commits to Postgres, its delivery inserts
into ClickHouse under no request's id, and the recall counters are Postgres rows. The
control write and the comparison of ClickHouse's rows run under the ClickHouse authority
alone; the inserts of the reads, the credit and `memory.changes` are checked under both.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.integration._eventually import eventually
from tests.integration._resources import ch_client_from_env
from tests.integration.past_time_scenarios._harness import AGENT, Place, Scenario, Store, World

KEYS = {
    "crane-limit": ("the crane lifts forty tonnes", "the crane lifts forty five tonnes"),
    "pilot-channel": ("pilots answer on channel nine", "pilots answer on channel fourteen"),
    "fog-rule": ("fog closes the bar at two cables", "fog closes the bar at three cables"),
}
SCHEMA = "berth_depth"
READS = 50
QUESTION = "what does the crane lift"
# A named consumer: with a run, a search with no time field credits its recall.
CONSUMER = "u24-reader"
# The tables a read that touched, credited or cached something would insert into.
WRITTEN_BY_A_TOUCH = (
    "loom.memory",
    "loom.memory_embeddings",
    "loom.memory_usage_events",
    "loom.memory_records",
    "loom.memory_ask_precedents",
    "loom.llm_response_cache",
)


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    recorded = []
    for key, texts in KEYS.items():
        for text in texts:
            recorded.append((await store.set(place, key, text))["recorded_at"])
    await store.record_schema(place, SCHEMA, "berth", "depth")
    await store.record(place, SCHEMA, {"berth": "north", "depth": "eleven metres"})
    run = await store.ok("run.begin", namespace=place.namespace, agent=AGENT, goal="plan a lift")
    key = next(iter(KEYS))
    read = await store.post(
        "memory.get", store.key(place, key), headers={"X-Loom-Run-Id": run["run_id"]}
    )
    assert read.status_code == 200 and read.json()["found"], read.text
    await store.ok(
        "run.complete", namespace=place.namespace, run_id=run["run_id"], status="completed"
    )
    return {"recorded": recorded, "run_id": run["run_id"]}


def _recalls(client: Any, store: Store, place: Place) -> list[tuple[Any, ...]]:
    """Each key's recall count and version, read from the rows."""
    return list(
        client.query(
            "SELECT memory_key, recall_count, version FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY memory_key",
            parameters={"org": store.org, "ns": place.namespace},
        ).result_rows
    )


def _inserts(client: Any, request_ids: Sequence[str], since: datetime) -> int:
    """The inserts into a memory table that ran under one of `request_ids`, which were
    sent after `since`."""
    client.command("SYSTEM FLUSH LOGS query_log")
    return int(
        client.query(
            "SELECT count() FROM system.query_log"
            " WHERE event_time >= fromUnixTimestamp({since:UInt32})"
            " AND type = 'QueryFinish'"
            " AND query_kind = 'Insert' AND hasAny(tables, {tables:Array(String)})"
            " AND multiSearchAny(log_comment, {rids:Array(String)})",
            parameters={
                "since": int((since - timedelta(minutes=1)).timestamp()),
                "tables": list(WRITTEN_BY_A_TOUCH),
                "rids": list(request_ids),
            },
        ).result_rows[0][0]
    )


def _credited(facts: dict[str, Any]) -> dict[str, str]:
    """The run a read is sent under: with `CONSUMER` in its body, a search with no
    time field is one whose recall is credited."""
    return {"X-Loom-Run-Id": facts["run_id"]}


def _credit(client: Any, store: Store, place: Place) -> int:
    """The recall credit written for the namespace's keys: the sum of its usage
    events. The server writes them in batches, under its own statement tag, so the
    query log does not name the request that earned one."""
    return int(
        client.query(
            "SELECT sum(event_count) FROM loom.memory_usage_events"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": store.org, "ns": place.namespace},
        ).result_rows[0][0]
    )


async def _control(client: Any, store: Store, place: Place, facts: dict[str, Any]) -> int:
    """One search with no time field, sent as the reads at another time are sent: it
    is credited, and its credit lands. Answers the namespace's credit once it has. The
    server sends its credits every half second, so a credit earned before this search
    has landed by then too."""
    base = _credit(client, store, place)
    today = await store.post(
        "memory.search",
        {**store.scope(place), "query": KEYS[next(iter(KEYS))][0], "consumer": CONSUMER},
        headers=_credited(facts),
    )
    assert today.status_code == 200, today.text
    assert today.json()["reinforcement"] == "credited", today.json()

    async def landed() -> int:
        return max(_credit(client, store, place) - base, 0)

    await eventually(landed, description="the control search's credit")
    await asyncio.sleep(1.5)  # every row of that credit, whichever insert carried it
    return _credit(client, store, place)


async def _reads(store: Store, place: Place, facts: dict[str, Any]) -> list[str]:
    """Fifty reads over six ops at record times drawn from the scenario's writes;
    answers the request id of each."""
    rng = random.Random(24)
    scope = store.scope(place)
    key = next(iter(KEYS))
    ops = (
        ("memory.get", lambda: {**store.key(place, rng.choice(list(KEYS)))}),
        ("memory.list", lambda: {**scope}),
        ("memory.search", lambda: {**scope, "query": KEYS[key][0], "consumer": CONSUMER}),
        ("memory.ask", lambda: {**scope, "query": QUESTION, "consumer": CONSUMER}),
        ("memory.record.query", lambda: {"namespace": place.namespace, "schema_name": SCHEMA}),
        (
            "run.reliance",
            lambda: {
                "namespace": place.namespace,
                "run_id": facts["run_id"],
                "include_content": True,
            },
        ),
    )
    request_ids = []
    for i in range(READS):
        op, body = ops[i % len(ops)]
        when = {} if op == "run.reliance" else {"known_as_of": rng.choice(facts["recorded"])}
        r = await store.post(op, {**body(), **when}, headers=_credited(facts))
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        assert r.json().get("reinforcement") is None, f"{op} says it was credited: {r.text[:300]}"
        request_ids.append(r.headers["X-Request-Id"])
    return request_ids


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    client = ch_client_from_env()
    try:
        # The control: a search with no time field by the consumer and under the run
        # the reads below are sent with is credited. So a credit the reads earned
        # would be written, and the checks below can see one.
        earned = _credit(client, store, place)
        credited = await _control(client, store, place, facts)
        assert credited > earned, (earned, credited)
        before = _recalls(client, store, place)
        since = datetime.now(UTC)
        request_ids = await _reads(store, place, facts)
        # A write of the same run lands and is logged: the checks below can see one.
        sentinel = await store.post(
            "memory.set",
            {
                **store.key(Place(f"{place.namespace}-sentinel", place.user_id), "sentinel"),
                "value": "a sentinel write",
            },
        )
        assert sentinel.status_code == 200, sentinel.text
        await asyncio.sleep(1.5)  # a deferred write of a read would have been sent by now
        # Under the Postgres authority the query log names no request's write of a
        # memory row and the recall counters are Postgres rows: the control write and
        # the comparison of ClickHouse's rows run under the ClickHouse authority alone.
        on_clickhouse = await store.authority() == "clickhouse"
        if on_clickhouse:
            assert _inserts(client, [sentinel.headers["X-Request-Id"]], since) >= 1
        assert _inserts(client, request_ids, since) == 0
        if on_clickhouse:
            assert _recalls(client, store, place) == before
        changed = await store.ok("memory.changes", namespace=place.namespace, since=since)
        assert changed["changes"] == [], changed
        # The control again: once its credit has landed, so has any the reads earned.
        # The namespace's credit grew by one control's worth and nothing more.
        again = await _control(client, store, place, facts)
        assert again - credited == credited - earned, (earned, credited, again)
    finally:
        client.close()
    return {}


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    key = next(iter(KEYS))
    k = facts["recorded"][0]
    one = await store.search(place, KEYS[key][0], None, k)
    two = await store.search(place, KEYS[key][0], None, k)
    # A search at another time is answered again from the store: the same hits twice.
    assert one["hits"] == two["hits"] and [h["memory_key"] for h in one["hits"]] == [key], one
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    k = facts["recorded"][-1]
    answers = [await store.ask(place, QUESTION, None, k) for _ in range(2)]
    for out in answers:
        # Neither answer is a precedent of the other, and neither came from a cache.
        assert out["source"] == "synthesized" and out["llm_cache_hits"] == 0, out
    assert answers[0]["memory_keys"] == answers[1]["memory_keys"]
    return {}


SCENARIO = Scenario(
    id="U24",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask},
)
