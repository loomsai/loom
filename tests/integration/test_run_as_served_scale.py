"""The cost of run.reliance with content on a namespace of many keys.

The namespace holds `LOOM_PAST_TIME_KEYS` keys (5,000 when unset) with ten versions each,
seeded as the list's scale test seeds them. One run holds a receipt of 200 of those keys:
half name the version and the hash of a past version, half the version alone. The test
reads the run with its content, checks that every item is served the text of that
version, and prints what each statement of one request read and the times of twenty
requests beside the budget (`pytest -s` shows them).

The run's keys lie in the namespace in one of two ways. `beside`: 200 keys next to each
other in key order, each under another identity, so they lie apart in the table's own
order and together in the order of its `by_key` projection. `apart`: every
`KEYS // 200`th key, under few identities, so they lie together in the table's order and
an index granule apart in the projection's.

Asserted for both: the number of statements, which does not grow with the items; the
rows each statement reads, against the rows of the index granules that hold the run's
items; and the p95 of the requests against the budget times
`latency_budget_multiplier`. For `beside` the bound is below the namespace's rows at
every size, so a statement that reads the namespace fails, and ClickHouse answers the
read by key from the projection, which the query log shows. For `apart` on a namespace
of a few thousand keys the granules of 200 keys are most of the namespace, the bound
does not bind, and ClickHouse reads the table's own order.
"""

from __future__ import annotations

import hashlib
import statistics
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.core.ch_names import database
from server.settings import settings
from tests.integration.test_past_time_get import _now, _stamp
from tests.integration.test_past_time_list_scale import (
    AGENTS,
    KEYS,
    USERS,
    VERSIONS,
    _measure,
    _p95,
    _seed,
    client,  # noqa: F401
    me,  # noqa: F401
)
from tests.integration.test_run_as_served import _run_with

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

ITEMS = 200
# The version of each key the run was served: one the history holds below the head.
SERVED = 4
# The budget of a run of 200 items with content on 250,000 keys, at p95.
BUDGET_S = 0.3
REQUESTS = 20
# The most statements one request sends: the run, its receipts, then the ladder, the
# versions, the bounds and heads, the ledger and today's rows. They do not grow with
# the items, nor with the identities the items are filed under.
STATEMENTS = 12
# A statement reads whole index granules, and one more at the start of a range, so it
# may read this many times the rows of the granules that hold the items.
EDGES = 2
# Only the ladder's statement reads the content hash under this name.
_LADDER = "AS sha256"

_IDS = (
    "(agent, user_id, session_id, memory_key) IN {ids:Array(Tuple(String, String, String, String))}"
)
# The rows of the index granules that hold the run's items, as a read of exactly those
# items reads them: the versions in the table's order, the keys in the projection's,
# and the heads. Each names the order it reads, so none is answered from another.
_HELD = {
    "versions": "SELECT count() FROM loom.memory_versions"
    " WHERE org = {org:String} AND namespace = {ns:String} AND "
    + _IDS
    + " SETTINGS optimize_use_projections = 0",
    "keys": "SELECT count() FROM mergeTreeProjection(/*db*/, memory_versions, by_key)"
    " WHERE org = {org:String} AND namespace = {ns:String}"
    " AND memory_key IN {keys:Array(String)}",
    "heads": "SELECT count() FROM loom.memory"
    " WHERE org = {org:String} AND namespace = {ns:String} AND "
    + _IDS
    + " SETTINGS optimize_use_projections = 0",
}


def _text(k: int) -> str:
    return f"text {k} at version {SERVED}"


def _keys(layout: str) -> list[int]:
    """The numbers of the keys the run was served."""
    step = 1 if layout == "beside" else KEYS // ITEMS
    return list(range(0, step * ITEMS, step))


def _held_rows(ch: Any, org: str, namespace: str, numbers: list[int]) -> int:
    """The rows of the index granules that hold the items of the run, in each order a
    statement of the read reads them in."""
    params = {
        "org": org,
        "ns": namespace,
        "keys": [f"key/{k:07d}" for k in numbers],
        "ids": [(f"agent-{k % AGENTS}", f"u{k % USERS:03d}", "-", f"key/{k:07d}") for k in numbers],
    }
    return sum(
        _measure(ch, sql.replace("/*db*/", database()), params)[1]["rows"] for sql in _HELD.values()
    )


def _statements(ch: Any, org: str, since: Any) -> list[tuple[int, int, int, str, bool, list[str]]]:
    """What `system.query_log` recorded of each read statement the call sent for `org`
    from `since` on: the rows and bytes it read, its duration in milliseconds, the
    table it reads, whether it is the ladder's, and the projections it read. The
    statements that read the content carry the call's tag and no request id, so the org
    and the time select them."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    return [
        (int(rows), int(size), int(ms), str(table), bool(ladder), [str(p) for p in projections])
        for rows, size, ms, table, ladder, projections in ch.query(
            "SELECT read_rows, read_bytes, query_duration_ms,"
            " extract(query, 'FROM (loom\\\\.\\\\w+)'), position(query, {ladder:String}) > 0,"
            " projections FROM system.query_log"
            " WHERE type = 'QueryFinish' AND query_kind = 'Select'"
            " AND startsWith(log_comment, 'run.reliance') AND position(query, {org:String}) > 0"
            " AND query_start_time_microseconds >= {since:DateTime64(6)}"
            " ORDER BY query_start_time_microseconds",
            parameters={"org": org, "since": since, "ladder": _LADDER},
        ).result_rows
    ]


@pytest.mark.parametrize("layout", ["beside", "apart"])
async def test_two_hundred_items_with_content_measured(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
    layout: str,
) -> None:
    """A run that was served 200 keys of the namespace answers the text of each in a
    fixed number of statements. Fails when an item is not served the version its
    receipt names or today's text beside it, when the answer is not complete, when
    the statements grow with the items or with the identities they are filed under,
    when a statement reads more than twice the rows of the index granules that hold the
    run's items, or when the p95 of the requests passes the budget times
    `latency_budget_multiplier`. For keys that lie beside each other it fails too when
    that bound reaches the namespace's rows, so a statement that reads the namespace
    cannot pass, and when the ladder's read by key is not answered from the `by_key`
    projection. Prints the rows, the bytes and the time of each statement of one
    request, and the time of the requests beside the budget."""
    assert KEYS >= ITEMS
    base = _now() - timedelta(days=VERSIONS + 2)
    _seed(ch_client, me, base)
    numbers = _keys(layout)
    served = {f"key/{k:07d}": k for k in numbers}
    identities = {(k % AGENTS, k % USERS) for k in numbers}
    receipts = [
        (
            key,
            _stamp(base) + SERVED * 86_400_000_000_000 + k * 1000,
            # Every other receipt names no hash: the version alone finds its text.
            hashlib.sha256(_text(k).encode()).hexdigest() if i % 2 == 0 else "",
        )
        for i, (key, k) in enumerate(served.items())
    ]
    run = await _run_with(client, me, ch_client, receipts)
    body = {
        "org": me["org"],
        "namespace": me["namespace"],
        "run_id": run,
        "include_content": True,
    }

    times = []
    for _ in range(REQUESTS):
        started = time.monotonic()
        r = await client.post("/v1/run.reliance", json=body)
        times.append(time.monotonic() - started)
        assert r.status_code == 200, r.text
    since = ch_client.query("SELECT now64(6)").result_rows[0][0]
    r = await client.post("/v1/run.reliance", json=body)
    assert r.status_code == 200, r.text
    out = r.json()

    assert len(out["items"]) == ITEMS and out["coverage"]["complete"], out["coverage"]
    matches = {"hash": 0, "version": 0}
    for item in out["items"]:
        k = served[item["key"]]
        [revision] = item["revisions"]
        matches[revision["match"]] += 1
        assert revision["served"]["value"] == _text(k), item
        assert revision["served"]["since"] == "changed", item
        assert item["now"]["value"] == f"text {k} at version {VERSIONS - 1}", item
    assert matches == {"hash": ITEMS // 2, "version": ITEMS // 2}

    sent = _statements(ch_client, me["org"], since)
    bound = EDGES * _held_rows(ch_client, me["org"], me["namespace"], numbers)
    print(
        f"\n{layout}: {KEYS:,} keys, {KEYS * VERSIONS:,} version rows, {ITEMS} items with"
        f" content under {len(identities)} identities; a statement may read {bound:,} rows"
    )
    for rows, size, ms, table, _, projections in sent:
        print(
            f"{table:<24} read_rows {rows:>10,}  read_bytes {size:>12,}"
            f"  query_duration_ms {ms:>5}  {' '.join(projections)}"
        )
    print(
        f"{len(sent)} statements  read_rows {sum(s[0] for s in sent):,}"
        f"  read_bytes {sum(s[1] for s in sent):,}"
        f"  query_duration_ms {sum(s[2] for s in sent)}"
    )
    held = BUDGET_S * settings.latency_budget_multiplier
    print(
        f"request  median {statistics.median(times):.3f} s  p95 {_p95(times):.3f} s"
        f"  max {max(times):.3f} s  budget {BUDGET_S:.3f} s at p95, held to {held:.3f} s"
    )
    assert len(sent) <= STATEMENTS, sent
    over = [s for s in sent if s[0] > bound]
    assert not over, f"a statement reads more than {bound} rows, twice what the items hold: {over}"
    if layout == "beside":
        # The bound is the items', below the namespace's rows at every size.
        assert bound < KEYS * VERSIONS, (bound, KEYS * VERSIONS)
        ladders = [s for s in sent if s[4]]
        assert [s[5] for s in ladders] == [[f"{database()}.memory_versions.by_key"]], ladders
    assert _p95(times) <= held, times
