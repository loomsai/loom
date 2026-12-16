"""The cost of memory.list at another time on a namespace of many keys.

The namespace holds `LOOM_PAST_TIME_KEYS` keys (5,000 when unset) with ten versions each,
under five agents and a thousand users. The test measures the statement that names a
page's keys against each alternative form it could take, and a page of 100 end to end,
and prints the figures (`pytest -s` shows them).
"""

from __future__ import annotations

import os
import statistics
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app.past_time import _UNLISTED_KEYS_MAX
from server.memory.domain.past_time import list_served_statuses
from server.memory.store import past_time as store
from tests.integration._resources import minted_identity
from tests.integration.test_past_time_get import _ledger_row, _ledger_version, _now, _stamp

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

KEYS = int(os.environ.get("LOOM_PAST_TIME_KEYS") or 5_000)
VERSIONS = 10
AGENTS, USERS = 5, 1000
# The budget of a page of 100 at another time, at p95.
PAGE_BUDGET_S = 1.5
# Where the sent form is held to be no slower than its alternative, its median may be
# over the other's by this share of the other's, or by the spread of the runs when that
# is more.
SLOWER_BY = 0.25
# One statement's runs differ in the bytes they read by hundredths of a percent.
BYTES_JITTER = 1.01
RUNS = 5
REQUESTS = 20

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, updated_at, actor, source_class"
)
# Version `v` of key `k` is stamped `v` days and `k` microseconds after the base.
_ROWS = """
    SELECT {org:String}, {ns:String},
           concat('agent-', toString(k % {agents:UInt32})),
           concat('u', leftPad(toString(k % {users:UInt32}), 3, '0')), '-',
           concat('key/', leftPad(toString(k), 7, '0')),
           toUUID(concat('00000000-0000-4000-8000-', leftPad(lower(hex(k)), 12, '0'))),
           'semantic', concat('text ', toString(k), ' at version ', toString(v)) AS text,
           lower(hex(SHA256(text))),
           {base:UInt64} + v * 86400000000000 + k * 1000,
           toDateTime({created:UInt32}, 'UTC'), toDateTime({created:UInt32}, 'UTC'),
           'human:first-writer', 'asserted'
    FROM (SELECT number % {keys:UInt64} AS k, {first:UInt64} + intDiv(number, {keys:UInt64}) AS v
          FROM numbers({rows:UInt64}))
"""


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "past-scale")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=120,
    ) as c:
        yield c


def _seed(ch: Any, me: dict[str, str], base: datetime) -> None:
    """Nine versions a key in the history alone, then the tenth as the head, which the
    history view copies: every key has a head and ten versions."""
    params = {
        "org": me["org"],
        "ns": me["namespace"],
        "agents": AGENTS,
        "users": USERS,
        "keys": KEYS,
        "base": _stamp(base),
        "created": int(base.timestamp()),
    }
    older = {**params, "first": 0, "rows": KEYS * (VERSIONS - 1)}
    ch.command(f"INSERT INTO loom.memory_versions ({_COLUMNS}) {_ROWS}", parameters=older)
    head = {**params, "first": VERSIONS - 1, "rows": KEYS}
    ch.command(f"INSERT INTO loom.memory ({_COLUMNS}) {_ROWS}", parameters=head)


def _measure(ch: Any, sql: str, params: dict[str, Any]) -> tuple[list[Any], dict[str, int]]:
    """The rows of one run of `sql` and what `system.query_log` recorded of it, found by
    its `log_comment`: an embedded engine (Loom Lite) names each statement's query id
    itself."""
    tag = f"past-scale-{uuid.uuid4().hex}"
    rows = ch.query(sql, parameters=params, settings={"log_comment": tag}).result_rows
    return rows, _logged(ch, tag)


def _logged(ch: Any, tag: str) -> dict[str, int]:
    """What `system.query_log` recorded of the one statement sent with the comment `tag`:
    the rows and bytes it read, its time in microseconds and its peak memory."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    logged = ch.query(
        "SELECT read_rows, read_bytes, dateDiff('microsecond', query_start_time_microseconds,"
        " event_time_microseconds), memory_usage FROM system.query_log"
        " WHERE type = 'QueryFinish' AND log_comment = {tag:String}",
        parameters={"tag": tag},
    ).result_rows
    assert len(logged) == 1, (tag, logged)
    read_rows, read_bytes, micros, memory = (int(n) for n in logged[0])
    return {"rows": read_rows, "bytes": read_bytes, "us": micros, "memory": memory}


def _pair(
    ch: Any,
    name: str,
    sent: str,
    other: str,
    params: dict[str, Any],
    *,
    reads_no_more: bool = True,
    no_slower: bool = False,
) -> None:
    """`sent`, the statement the code sends, against `other`: each is run once to warm
    it, then `RUNS` times in turn, and the rows and bytes read, the peak memory and the
    times of each are printed. Fails when the two return different rows. With
    `reads_no_more`, fails when `sent` read more rows than `other`, or more bytes by
    over a hundredth, in most of the turns: a merge between the two runs of a turn
    moves what the later one reads by a granule, and it lands in one turn. With
    `no_slower`, fails when the median time of `sent` is over that of `other` by more
    than a quarter and by more than the spread of either form's runs with its fastest
    and slowest left out: under that spread a difference between two medians is the
    noise of the runs."""
    forms = (("sent", sent), ("other", other))
    answers = {form: _measure(ch, sql, params)[0] for form, sql in forms}
    assert answers["sent"] == answers["other"], f"{name}: the two forms return different rows"
    runs: dict[str, list[dict[str, int]]] = {"sent": [], "other": []}
    for _ in range(RUNS):
        for form, sql in forms:
            rows, cost = _measure(ch, sql, params)
            assert rows == answers[form], f"{name}: {form} is not stable"
            runs[form].append(cost)
    times = {form: sorted(c["us"] for c in costs) for form, costs in runs.items()}
    median = {form: statistics.median(us) for form, us in times.items()}
    for form, costs in runs.items():
        print(
            f"{name:<28} {form:<6} rows {costs[0]['rows']:>10,}  "
            f"bytes {costs[0]['bytes']:>12,}  memory {max(c['memory'] for c in costs):>11,}  "
            f"median {median[form] / 1000:>7.1f} ms  "
            f"({times[form][0] / 1000:.1f} to {times[form][-1] / 1000:.1f})"
        )
    if reads_no_more:
        turns = list(zip(runs["sent"], runs["other"], strict=True))
        for unit, allowed in (("rows", 1.0), ("bytes", BYTES_JITTER)):
            more = sum(ours[unit] > theirs[unit] * allowed for ours, theirs in turns)
            assert more * 2 < RUNS, f"{name}: the sent form reads more {unit}: {runs}"
    if no_slower:
        over = median["sent"] - median["other"]
        spread = max(us[-2] - us[1] for us in times.values())
        slower = over > median["other"] * SLOWER_BY and over > spread
        assert not slower, f"{name}: the form the code sends is slower past the noise: {times}"


def _granules(ch: Any, sql: str, params: dict[str, Any]) -> tuple[int, int]:
    """The granules the primary key selects for `sql`, and those of the parts read."""
    plan = [
        str(row[0]) for row in ch.query(f"EXPLAIN indexes = 1 {sql}", parameters=params).result_rows
    ]
    at = next(i for i, line in enumerate(plan) if "PrimaryKey" in line)
    line = next(line for line in plan[at:] if "Granules:" in line)
    selected, total = line.split("Granules:")[1].strip().split("/")
    return int(selected), int(total)


def _p95(times: Sequence[float]) -> float:
    return sorted(times)[max(0, int(len(times) * 0.95) - 1)]


async def _page_times(client: httpx.AsyncClient, body: dict[str, Any]) -> tuple[list[float], Any]:
    times, out = [], None
    for _ in range(REQUESTS):
        started = time.monotonic()
        r = await client.post("/v1/memory.list", json=body)
        times.append(time.monotonic() - started)
        assert r.status_code == 200, r.text
        out = r.json()
    return times, out


async def _each_deletes_one(
    client: httpx.AsyncClient, ch: Any, me: dict[str, str], users: Sequence[str]
) -> None:
    """Each of `users` writes one memory and deletes it, which leaves a refusal of that
    text in the user's scope. The keys sort after every seeded key, and are written
    after the record time the pages read."""
    body = {"org": me["org"], "namespace": me["namespace"], "agent": "agent-9"}
    for user in users:
        mine = {**body, "user_id": user, "memory_key": f"left/{user}"}
        r = await client.post("/v1/memory.set", json={**mine, "value": f"a note {user} took back"})
        assert r.status_code == 200, r.text
        r = await client.post("/v1/memory.delete", json=mine)
        assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text
    holders = ch.query(
        "SELECT uniqExact(user_id) FROM loom.memory_refusals WHERE org = {org:String}"
        " AND scope_value = {ns:String} AND kind = 'value' AND user_id IN {users:Array(String)}",
        parameters={"org": me["org"], "ns": me["namespace"], "users": list(users)},
    ).result_rows
    assert int(holders[0][0]) == len(users), holders


async def test_final_cost_measured(client, me, ch_client) -> None:
    """The statement that names a page's keys is measured against the four forms it
    could take instead: with no fence leg, with `FINAL`, with the aggregation in key
    order, and with the cursor as a tuple comparison. Fails when the form the code sends
    returns other rows than its alternative or reads more rows or bytes than it, when
    it is slower than the form with `FINAL` or with no fence leg past the noise of the
    runs, when the cursor form sent selects more granules than the tuple form, or when
    a page of 100 takes more than 1.5 s at p95, also when each of its hundred users
    holds a deletion. The times against the forms in key order and with the tuple
    cursor are printed and not held: nothing claims the sent form is the faster."""
    base = _now() - timedelta(days=VERSIONS + 2)
    _seed(ch_client, me, base)
    known = base + timedelta(days=VERSIONS // 2, hours=12)  # five versions a key count
    record_ns = _stamp(known) + 999
    query = store.ScopeQuery(
        me["org"],
        me["namespace"],
        "*",
        "*",
        "*",
        head=store.HeadFilters(served=list_served_statuses()),
    )
    print(f"\n{KEYS:,} keys, {KEYS * VERSIONS:,} version rows")
    fence = {"since_s": int(time.time()), "margin_s": 60}
    sent, params = store.scope_reduction(
        query, record_ns, scope=WHOLE_NAMESPACE, after=None, limit=101, **fence
    )
    # The statement leaves out the users an erasure's fence holds: with no such erasure
    # it returns the rows it returns without that leg, and the pair shows what it costs,
    # the rows of the erasure ledger among it.
    assert sent.count(store._UNFENCED) == 1
    unfenced = sent.replace(store._UNFENCED, "")
    _pair(
        ch_client,
        "with the fence's leg",
        sent,
        unfenced,
        params,
        reads_no_more=False,
        no_slower=True,
    )
    table = "FROM loom.memory_versions\n"
    assert sent.count(table) == 1
    with_final = sent.replace(table, "FROM loom.memory_versions FINAL\n")
    _pair(ch_client, "FINAL", sent, with_final, params, no_slower=True)
    # In key order the aggregation reads the same rows on this namespace; a larger one
    # (`LOOM_PAST_TIME_KEYS`) shows whether the setting stops it early.
    _pair(
        ch_client,
        "aggregation in key order",
        sent,
        sent + " SETTINGS optimize_aggregation_in_order = 1",
        params,
    )
    # A page from the middle of the namespace: the cursor, in each of its two forms.
    middle = ("agent-2", "u500", "-", "key/0000000")
    after, after_params = store.scope_reduction(
        query, record_ns, scope=WHOLE_NAMESPACE, after=middle, limit=101, **fence
    )
    assert after.count(store._AFTER) == 1
    as_tuple = after.replace(
        store._AFTER,
        " AND (agent, user_id, session_id, memory_key) > ({c_agent:String},"
        " {c_user:String}, {c_session:String}, {c_key:String})",
    )
    _pair(ch_client, "cursor, column by column", after, as_tuple, after_params)
    expanded, total = _granules(ch_client, after, after_params)
    tupled, _ = _granules(ch_client, as_tuple, after_params)
    print(f"cursor granules: column by column {expanded}/{total}, tuple {tupled}/{total}")
    assert expanded <= tupled, (expanded, tupled)

    wide = {"org": me["org"], "namespace": me["namespace"], "agent": "*"}
    wide |= {"user_id": "*", "session_id": "*", "limit": 100, "known_as_of": known.isoformat()}
    first, out = await _page_times(client, wide)
    assert len(out["entries"]) == 100 and out["coverage"]["complete"], out["coverage"]
    assert out["truncated"] == (KEYS > 100)
    # A hundred keys under a hundred users: the refusal scopes of a page of many users.
    users, spread = await _page_times(client, {**wide, "prefix": "key/00000"})
    assert len({e["user_id"] for e in spread["entries"]}) == 100
    # The same page once every one of its users deleted a memory: no refusal scope of
    # the page is empty, so the text of every entry is matched against a deletion.
    await _each_deletes_one(
        client, ch_client, me, sorted({e["user_id"] for e in spread["entries"]})
    )
    deleters, held = await _page_times(client, {**wide, "prefix": "key/00000"})
    assert held["entries"] == spread["entries"]
    pages = {
        "first page": first,
        "100 keys of 100 users": users,
        "each user holds a deletion": deleters,
    }
    for name, times in pages.items():
        print(
            f"{name:<28} median {statistics.median(times):.3f} s  p95 {_p95(times):.3f} s  "
            f"max {max(times):.3f} s"
        )
    over = {name: _p95(times) for name, times in pages.items() if _p95(times) > PAGE_BUDGET_S}
    assert not over, f"a page of 100 over {PAGE_BUDGET_S} s at p95 with {KEYS:,} keys: {over}"


class _Sent:
    """Takes the statement a store read sends, and answers it with no rows."""

    sql = ""
    params: dict[str, Any]

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql, self.params = sql, dict(params or {})
        return []


def _key_at(ch: Any, me: dict[str, str], order: str, offset: int) -> tuple[str, ...]:
    """The key `offset` keys from one end of the namespace, in key order `order`."""
    by = ", ".join(
        f"{column} {order}" for column in ("agent", "user_id", "session_id", "memory_key")
    )
    rows = ch.query(
        "SELECT agent, user_id, session_id, memory_key FROM loom.memory"
        f" WHERE org = {{org:String}} AND namespace = {{ns:String}} ORDER BY {by}"
        " LIMIT 1 OFFSET {offset:UInt32}",
        parameters={"org": me["org"], "ns": me["namespace"], "offset": offset},
    ).result_rows
    return tuple(str(part) for part in rows[0])


async def test_the_heads_the_history_lacks_measured(me, ch_client) -> None:
    """The statement that reads the heads the history holds no version of
    (`store.heads_behind`), in the three ranges it is sent with: up to the last key of a
    first page of 100, after the cursor of the last page of 100, and the whole scope, as
    a search and a list that ends on its first page send it. Fails when it names a key
    of a namespace whose every head has its history, when it is refused under the
    ceilings of a caller-shaped read, when a page of 100 reads more than a tenth of the
    rows the whole scope does, when the whole scope answers under a row limit that
    holds its version rows and not its rows with them or is refused under one that
    holds both, or when the statement reads more rows or bytes than it does with the set
    of the history's keys built as a key condition, or is slower than that form past the
    noise of the runs. Prints the rows and bytes read, the memory and the time of each."""
    from server.core.ch import caller_shaped_ceilings

    assert KEYS >= 2_000
    base = _now() - timedelta(days=VERSIONS + 2)
    _seed(ch_client, me, base)
    known = base + timedelta(days=VERSIONS // 2, hours=12)
    record_ns = _stamp(known) + 999
    query = store.ScopeQuery(
        me["org"],
        me["namespace"],
        "*",
        "*",
        "*",
        head=store.HeadFilters(served=list_served_statuses()),
    )
    ranges = {
        "first page of 100": (None, _key_at(ch_client, me, "ASC", 99)),
        "last page of 100": (_key_at(ch_client, me, "DESC", 100), None),
        "whole scope": (None, None),
    }
    ceilings = {k: int(v) for k, v in caller_shaped_ceilings().items() if v > 0}
    print(f"\n{KEYS:,} keys, {KEYS * VERSIONS:,} version rows")
    statements: dict[str, _Sent] = {}
    figures = {}
    for name, (after, up_to) in ranges.items():
        sent = statements[name] = _Sent()
        await store.heads_behind(
            query,
            record_ns,
            scope=WHOLE_NAMESPACE,
            after=after,
            up_to=up_to,
            since_s=int(time.time()),
            margin_s=60,
            ch=sent,  # type: ignore[arg-type]
        )
        runs = []
        for _ in range(RUNS):
            tag = f"past-scale-{uuid.uuid4().hex}"
            settings = {"log_comment": tag, "read_overflow_mode": "throw", **ceilings}
            rows = ch_client.query(sent.sql, parameters=sent.params, settings=settings).result_rows
            assert rows == [], f"{name}: every head has its history, and the read names {rows[:3]}"
            runs.append(_logged(ch_client, tag))
        figures[name] = cost = {
            **runs[0],
            "us": int(statistics.median(c["us"] for c in runs)),
            "memory": max(c["memory"] for c in runs),
        }
        print(
            f"{name:<20} rows {cost['rows']:>10,}  bytes {cost['bytes']:>12,}  "
            f"memory {cost['memory']:>12,}  median {cost['us'] / 1000:>8.1f} ms"
        )
    for page in ("first page of 100", "last page of 100"):
        assert figures[page]["rows"] * 10 <= figures["whole scope"]["rows"], figures
    whole, off = statements["whole scope"], "use_index_for_in_with_subqueries = 0"
    # The rows and the version rows count together against a caller-shaped read's limit:
    # a limit half the scope's keys below the rows the statement read refuses it. `FINAL`
    # reads some granules of the rows twice, so both limits are taken from that figure.
    throw = {"read_overflow_mode": "throw"}
    read = figures["whole scope"]["rows"]
    assert read >= KEYS * (VERSIONS + 1), figures
    # Either leg alone reads at most `read - KEYS` rows: this limit holds each and not both.
    with pytest.raises(Exception, match="TOO_MANY_ROWS"):
        ch_client.query(
            whole.sql,
            parameters=whole.params,
            settings={**throw, "max_rows_to_read": read - KEYS // 2},
        )
    inside = {**throw, "max_rows_to_read": read + 1024}
    assert ch_client.query(whole.sql, parameters=whole.params, settings=inside).result_rows == []
    assert whole.sql.count(off) == 1
    _pair(
        ch_client,
        "set as a key condition",
        whole.sql,
        whole.sql.replace(off, off[:-1] + "1"),
        whole.params,
        no_slower=True,
    )


# The keys a run of dropped keys holds, and the most statements a page behind it sends:
# behind a run the head check drops, and behind one the fence drops after the walk.
DROPPED = 1_000
RUN_STATEMENTS = 40
FENCED_RUN_STATEMENTS = 80
# The most statements of a page that lists nothing of the keys it judges.
WORLD_PAGE_STATEMENTS = 40


def _statements(ch: Any, request_id: str) -> list[tuple[int, int, int]]:
    """What `system.query_log` recorded of each read statement of one request: the rows
    and bytes it read and its time in microseconds."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    return [
        (int(rows), int(size), int(micros))
        for rows, size, micros in ch.query(
            "SELECT read_rows, read_bytes, dateDiff('microsecond', query_start_time_microseconds,"
            " event_time_microseconds) FROM system.query_log WHERE type = 'QueryFinish'"
            " AND query_kind = 'Select' AND position(log_comment, {rid:String}) > 0",
            parameters={"rid": request_id},
        ).result_rows
    ]


async def _timed_page(
    client: httpx.AsyncClient, body: dict[str, Any]
) -> tuple[dict[str, Any], str, float]:
    """One list request: its answer, its request id and its time at the client."""
    started = time.monotonic()
    r = await client.post("/v1/memory.list", json=body)
    assert r.status_code == 200, r.text
    return r.json(), r.headers["X-Request-Id"], time.monotonic() - started


def _print_request(name: str, sent: Sequence[tuple[int, int, int]], seconds: float) -> None:
    print(
        f"{name:<10} statements {len(sent):>4}  rows read {sum(s[0] for s in sent):>11,}"
        f"  bytes {sum(s[1] for s in sent):>13,}  statement time"
        f" {sum(s[2] for s in sent) / 1000:>9.1f} ms  request {seconds:.3f} s"
    )


async def test_a_page_behind_a_run_of_dropped_keys_measured(client, me, ch_client) -> None:
    """The first 1,000 keys of the namespace, in key order, lose their heads, as a purge
    leaves them: the head check drops each. The first page of the namespace is then the
    page the list gave after those keys before, with a limit of one and of a hundred,
    and it is read in a number of statements that grows with the logarithm of the run.
    Prints the statements, the rows read and the time of each request."""
    assert KEYS >= DROPPED + 200
    base = _now() - timedelta(days=VERSIONS + 2)
    _seed(ch_client, me, base)
    known = base + timedelta(days=VERSIONS // 2, hours=12)
    wide = {"org": me["org"], "namespace": me["namespace"], "agent": "*"}
    wide |= {"user_id": "*", "session_id": "*", "known_as_of": known.isoformat()}

    run, _, _ = await _timed_page(client, {**wide, "limit": DROPPED})
    assert len(run["entries"]) == DROPPED and run["next_cursor"]
    expected = {}
    for limit in (1, 100):
        after, _, _ = await _timed_page(
            client, {**wide, "limit": limit, "cursor": run["next_cursor"]}
        )
        assert len(after["entries"]) == limit and after["next_cursor"]
        expected[limit] = after["entries"]
    ch_client.command(
        "ALTER TABLE loom.memory DELETE WHERE org = {org:String} AND namespace = {ns:String}"
        " AND memory_key IN {keys:Array(String)} SETTINGS mutations_sync = 2",
        parameters={
            "org": me["org"],
            "ns": me["namespace"],
            "keys": [e["memory_key"] for e in run["entries"]],
        },
    )
    print(f"\n{KEYS:,} keys, a run of {DROPPED:,} dropped keys before the page")
    for limit in (1, 100):
        out, request_id, seconds = await _timed_page(client, {**wide, "limit": limit})
        assert out["entries"] == expected[limit] and out["next_cursor"]
        assert out["coverage"]["complete"], out["coverage"]
        sent = _statements(ch_client, request_id)
        _print_request(f"limit {limit}", sent, seconds)
        assert len(sent) <= RUN_STATEMENTS, sent


async def test_a_page_behind_a_run_of_keys_the_fence_drops_measured(client, me, ch_client) -> None:
    """The users of the first 1,000 keys of the namespace, in key order, are each under
    an unfinished erasure that names the user in another case than the rows do. The
    statement that names the keys matches the id as the erasure spells it, so it names
    their keys, and the fence drops each after its versions are read. The first page
    of the namespace is then the first entries of the other users, with a limit of one
    and of a hundred, read in walks that grow fourfold. Prints the statements, the
    rows read and the time of each request."""
    assert KEYS >= DROPPED + 400
    base = _now() - timedelta(days=VERSIONS + 2)
    _seed(ch_client, me, base)
    known = base + timedelta(days=VERSIONS // 2, hours=12)
    wide = {"org": me["org"], "namespace": me["namespace"], "agent": "*"}
    wide |= {"user_id": "*", "session_id": "*", "known_as_of": known.isoformat()}
    run, _, _ = await _timed_page(client, {**wide, "limit": DROPPED})
    assert len(run["entries"]) == DROPPED and run["next_cursor"]
    users = sorted({e["user_id"] for e in run["entries"]})
    held = int(
        ch_client.query(
            "SELECT uniqExact(agent, user_id, session_id, memory_key) FROM loom.memory_versions"
            " WHERE org = {org:String} AND namespace = {ns:String} AND user_id IN {u:Array(String)}",
            parameters={"org": me["org"], "ns": me["namespace"], "u": users},
        ).result_rows[0][0]
    )
    # The entries after the run that are of no user of the run: the page to come.
    rest, _, _ = await _timed_page(
        client, {**wide, "limit": 100 + held - DROPPED, "cursor": run["next_cursor"]}
    )
    expected = [e for e in rest["entries"] if e["user_id"] not in users][:100]
    assert len(expected) == 100
    erasures = {
        user: _ledger_row(ch_client, me, "user_id", user.upper(), "in_progress") for user in users
    }
    print(f"\n{KEYS:,} keys, {held:,} keys of {len(users)} users the fence drops before the page")
    try:
        for limit in (1, 100):
            out, request_id, seconds = await _timed_page(client, {**wide, "limit": limit})
            assert out["entries"] == expected[:limit] and out["next_cursor"]
            assert out["coverage"]["complete"], out["coverage"]
            sent = _statements(ch_client, request_id)
            _print_request(f"limit {limit}", sent, seconds)
            assert len(sent) <= FENCED_RUN_STATEMENTS, len(sent)
    finally:
        for user, erasure_id in erasures.items():
            _ledger_version(ch_client, me, erasure_id, "user_id", user.upper(), "completed", 2)


async def test_a_world_time_at_which_no_key_applies_measured(client, me, ch_client) -> None:
    """A list about a world time before the first write of every key lists nothing. The
    rule leaves each key out once its versions are read, and a page judges at most
    `_UNLISTED_KEYS_MAX` such keys, so each request reads a bounded part of the scope
    and the list ends after as many pages as the scope holds such parts. Prints the
    statements, the rows read and the time of the first request, which names the most
    keys, and the pages and the time of the whole list."""
    base = _now() - timedelta(days=VERSIONS + 2)
    _seed(ch_client, me, base)
    known = base + timedelta(days=VERSIONS // 2, hours=12)
    wide = {"org": me["org"], "namespace": me["namespace"], "agent": "*"}
    wide |= {"user_id": "*", "session_id": "*", "known_as_of": known.isoformat()}
    wide |= {"as_of": (base - timedelta(days=30)).isoformat(), "limit": 100}
    print(f"\n{KEYS:,} keys, a world time at which no key applies")
    cursor, times = None, []
    while True:
        out, request_id, seconds = await _timed_page(client, wide | {"cursor": cursor})
        assert out["entries"] == [] and out["truncated"] == (out["next_cursor"] is not None)
        if not times:
            sent = _statements(ch_client, request_id)
            _print_request("first page", sent, seconds)
            assert len(sent) <= WORLD_PAGE_STATEMENTS, len(sent)
        times.append(seconds)
        cursor = out["next_cursor"]
        if cursor is None:
            break
    print(
        f"{len(times)} pages  median {statistics.median(times):.3f} s  max {max(times):.3f} s"
        f"  the whole list {sum(times):.1f} s"
    )
    assert len(times) == -(-KEYS // _UNLISTED_KEYS_MAX)
