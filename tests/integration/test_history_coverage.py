"""namespace.history_coverage against a live Loom + ClickHouse.

Rows are written straight into `loom.memory` with the version stamp the test picks, as
the past-time read tests write them. Each test names the defect that fails it.
"""

from __future__ import annotations

import math
import os
import statistics
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit
from tests.integration.test_past_time_get import (
    AGENT,
    _drop_history,
    _ledger_row,
    _ledger_version,
    _now,
    _put,
    _put_history_only,
    _register,
    _stamp,
    _wire,
)

pytestmark = pytest.mark.usefixtures("ch_target_required")

OP = "namespace.history_coverage"
KINDS = ("added", "revised", "retired", "deleted", "restored")
EVERY_KIND = (
    "memory",
    "shared",
    "documents",
    "skills",
    "guides",
    "receipts",
    "graph",
    "conversations",
    "code",
    "tracker",
)
# The fields of the block that a read of content at the same scope and time carries
# alike. `kinds` is compared by its memory entry: this op names every kind.
TIED = (
    "clock",
    "known_as_of",
    "record_defaulted",
    "as_of",
    "namespace",
    "complete",
    "gaps",
    "todays",
    "precision",
    "retention_days",
)
# The keys of the budget run: 5,000 unless the environment sizes it, ten versions each.
BUDGET_KEYS = int(os.environ.get("LOOM_PAST_TIME_KEYS") or 5_000)
# The budget of an instant, at p95.
INSTANT_BUDGET_S = 0.5


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "histcov")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=120,
    ) as c:
        yield c


async def _call(
    client: httpx.AsyncClient, me: dict[str, str], op: str = OP, **fields: Any
) -> httpx.Response:
    body = {"org": me["org"], "namespace": me["namespace"], **_wire(fields)}
    return await past_rate_limit(lambda: client.post(f"/v1/{op}", json=body))


async def _coverage(client: httpx.AsyncClient, me: dict[str, str], **fields: Any) -> dict[str, Any]:
    r = await _call(client, me, **fields)
    assert r.status_code == 200, r.text
    out = dict(r.json())
    assert set(out) == {"coverage", "coverage_start", "changes"}, out
    return out


async def _read(
    client: httpx.AsyncClient, me: dict[str, str], op: str, **fields: Any
) -> dict[str, Any]:
    r = await _call(client, me, op, **fields)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _memory(block: dict[str, Any]) -> dict[str, Any]:
    return dict(block["kinds"][0])


def _tied(block: dict[str, Any]) -> dict[str, Any]:
    return {name: block[name] for name in TIED}


def _same_block(content: dict[str, Any], stated: dict[str, Any]) -> None:
    """The block of a read of content is the one this op states. A read of content
    reports where the history starts only with `LOOM_PAST_TIME_RETAINED_FROM`; this op
    always does."""
    assert _tied(content) == _tied(stated)
    read, named = _memory(content), _memory(stated)
    assert read["retained_from"] in (None, named["retained_from"])
    assert {**read, "retained_from": None} == {**named, "retained_from": None}


def _reasons(block: dict[str, Any]) -> list[str]:
    return [g["reason"] for g in block["gaps"]]


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


async def test_block_equals_the_one_on_get(client, me, ch_client) -> None:
    """For one settled record time, the block is the `coverage` of a `memory.get` of an
    existing key, of a `memory.list` and, for a period that ends there, of
    `memory.changes`. Fails on any difference in the clock, the instants, the namespace,
    `complete`, the memory entry of `kinds`, `gaps`, `todays`, `precision` or
    `retention_days`."""
    now = _now()
    first, k = now - timedelta(hours=6), now - timedelta(hours=2)
    _register(ch_client, me, retention_days=30, age_days=400)
    _put(ch_client, me, "plan", "ship on Tuesday", first)
    _put(ch_client, me, "plan", "ship on Friday", now - timedelta(hours=3), created_at=first)
    stated = await _coverage(client, me, known_as_of=k)
    block = stated["coverage"]
    assert (stated["coverage_start"], stated["changes"]) == (None, None)
    assert _reasons(block) == ["retention_window"] and block["retention_days"] == 30
    got = await _read(client, me, "memory.get", agent=AGENT, memory_key="plan", known_as_of=k)
    assert got["value"] == "ship on Friday"
    _same_block(got["coverage"], block)
    listed = await _read(client, me, "memory.list", agent=AGENT, known_as_of=k)
    assert [e["memory_key"] for e in listed["entries"]] == ["plan"]
    _same_block(listed["coverage"], block)

    since = now - timedelta(hours=4)
    period = await _coverage(client, me, since=since, until=k)
    changed = await _read(client, me, "memory.changes", since=since, until=k)
    assert period["coverage"] == block
    _same_block(changed["coverage"], period["coverage"])
    assert period["changes"] == changed["counts"]

    # About a world time: the same block as the read by key but for the counted basis.
    world = now - timedelta(hours=5)
    both = await _coverage(client, me, known_as_of=k, as_of=world)
    by_key = await _read(
        client, me, "memory.get", agent=AGENT, memory_key="plan", known_as_of=k, as_of=world
    )
    assert both["coverage"]["clock"] == "both" and both["coverage"]["valid_basis"] is None
    _same_block(
        {
            **by_key["coverage"],
            "gaps": [g for g in by_key["coverage"]["gaps"] if g["count"] is None],
        },
        {**both["coverage"], "complete": by_key["coverage"]["complete"]},
    )


async def test_before_retained_history(client, me, ch_client) -> None:
    """An instant before the first write lists the gap, is not complete, and the
    sentence says from when history is retained. A namespace that holds nothing lists
    no gap and names no start."""
    now = _now()
    empty = (await _coverage(client, me, known_as_of=now - timedelta(hours=10)))["coverage"]
    assert (empty["complete"], empty["gaps"], _memory(empty)["retained_from"]) == (True, [], None)
    first = now - timedelta(hours=3)
    _put(ch_client, me, "plan", "ship on Tuesday", first)
    early = (await _coverage(client, me, known_as_of=now - timedelta(hours=10)))["coverage"]
    assert early["gaps"] == [{"kind": "memory", "reason": "before_retained_history", "count": None}]
    assert early["complete"] is False
    assert _at(_memory(early)["retained_from"]) == first
    assert f"before retained history, which starts {first:%Y-%m-%d}" in early["summary"]
    later = (await _coverage(client, me, known_as_of=now - timedelta(hours=2)))["coverage"]
    assert later["complete"] is True and _at(_memory(later)["retained_from"]) == first
    assert f"complete from {first:%Y-%m-%d}" in later["summary"]


async def test_retained_from_follows_the_data(client, me, ch_client) -> None:
    """Where the history starts is read from the rows on every request: after the oldest
    versions are removed it moves to the oldest one left, and a retention window set on
    the namespace does not move it. Fails when the start is kept anywhere but in the
    version rows."""
    now = _now()
    oldest, middle, newest = (now - timedelta(days=d) for d in (40, 20, 5))
    _put_history_only(ch_client, me, "gone", "the first write", oldest)
    _put(ch_client, me, "kept", "a later write", middle)
    _put(ch_client, me, "kept", "the newest write", newest, created_at=middle)

    async def start() -> datetime:
        return _at(_memory((await _coverage(client, me))["coverage"])["retained_from"])

    assert await start() == oldest
    _drop_history(ch_client, me, "gone")
    assert await start() == middle
    _register(ch_client, me, retention_days=7, age_days=1)
    windowed = (await _coverage(client, me))["coverage"]
    assert windowed["retention_days"] == 7
    assert _at(_memory(windowed)["retained_from"]) == middle
    _drop_history(ch_client, me, "kept", _stamp(middle))
    assert await start() == newest


async def test_retention_window_named(
    client, me, ch_client, mint_test_token, control_plane_url
) -> None:
    """With a window in force `retention_days` carries it. A namespace older than the
    window lists `retention_window` for an instant inside the window and for one before
    it; a namespace younger than the window does not."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    _put(ch_client, me, "plan", "ship on Tuesday", now - timedelta(days=90))
    for days in (5, 60):
        block = (await _coverage(client, me, known_as_of=now - timedelta(days=days)))["coverage"]
        assert block["retention_days"] == 30, days
        assert _reasons(block) == ["retention_window"] and block["complete"] is False, days

    young = minted_identity(mint_test_token, "histcov-young")
    _register(ch_client, young, retention_days=30, age_days=3)
    _put(ch_client, young, "plan", "ship on Tuesday", now - timedelta(days=2))
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {young['token']}"},
        timeout=60,
    ) as other:
        block = (await _coverage(other, young, known_as_of=now - timedelta(days=1)))["coverage"]
    assert block["retention_days"] == 30 and block["gaps"] == [] and block["complete"] is True


async def test_recent_instant_is_not_settled(client, me, ch_client) -> None:
    """A record time one second ago is inside the settle window: the block says so and
    lists `pending`. No time field reads now, which is settled."""
    _put(ch_client, me, "plan", "ship on Tuesday", _now() - timedelta(hours=3))
    recent = await _coverage(client, me, known_as_of=datetime.now(UTC) - timedelta(seconds=1))
    block = recent["coverage"]
    assert block["precision"]["settled"] is False and _reasons(block) == ["pending"]
    assert block["record_defaulted"] is False and block["complete"] is False
    now = (await _coverage(client, me))["coverage"]
    assert (now["clock"], now["record_defaulted"]) == ("record", True)
    assert now["precision"]["settled"] is True and now["complete"] is True


async def test_period_counts_equal_changes(client, me, ch_client) -> None:
    """`changes` is `counts` of `memory.changes` for the same bounds, and the two blocks
    are those of the two ends: the start's lists that it is before the retained history,
    the end's does not."""
    now = _now()
    t0, since, tw, until = (now - timedelta(hours=h) for h in (12, 14, 5, 1))
    _put(ch_client, me, "revised", "old text", t0)
    _put(ch_client, me, "revised", "new text", tw, created_at=t0)
    _put(ch_client, me, "added", "first text", tw)
    _put(ch_client, me, "deleted", "deleted text", t0)
    _put(ch_client, me, "deleted", "", tw, created_at=t0, tombstoned_at=tw, status="tombstoned")
    period = await _coverage(client, me, since=since, until=until)
    listed = await _read(client, me, "memory.changes", since=since, until=until)
    assert set(period["changes"]) == set(KINDS)
    assert period["changes"] == listed["counts"]
    assert period["changes"] == {**dict.fromkeys(KINDS, 0), "added": 2, "deleted": 1}
    start = (await _coverage(client, me, known_as_of=since))["coverage"]
    end = (await _coverage(client, me, known_as_of=until))["coverage"]
    assert period["coverage_start"] == start and period["coverage"] == end
    assert _reasons(start) == ["before_retained_history"] and end["gaps"] == []
    # With no `until` the period ends now, as the change list's does.
    open_ended = await _coverage(client, me, since=since)
    assert open_ended["coverage"]["record_defaulted"] is True
    assert open_ended["changes"] == period["changes"]
    for text in ("old text", "new text", "first text", "deleted text", "revised", "added"):
        assert text not in str({**period, "changes": None}), text


async def test_kinds_not_read_are_named_none(client, me, ch_client) -> None:
    """Every kind is named once. Fails when one of the ten is missing, when a kind no
    read reconstructs is at another level than `none` (`graph`: `today_only`), when
    such a kind has no reason, or when one is listed as a gap. A shared copy, a skill
    and a guide are read at a past time: `exact`, and undated in a namespace that holds
    none. Documents are read by their passages of then: `identified`, undated in one
    that stores none."""
    _put(ch_client, me, "plan", "ship on Tuesday", _now() - timedelta(hours=3))
    block = (await _coverage(client, me, known_as_of=_now() - timedelta(hours=1)))["coverage"]
    kinds = {k["kind"]: k for k in block["kinds"]}
    assert tuple(k["kind"] for k in block["kinds"]) == EVERY_KIND
    assert (kinds["memory"]["level"], kinds["memory"]["reason"]) == ("exact", None)
    assert kinds["graph"]["level"] == "today_only"
    assert kinds["graph"]["reason"] == "the graph is read as projected today"
    for kind in ("shared", "skills", "guides"):
        held = (kinds[kind]["level"], kinds[kind]["reason"], kinds[kind]["retained_from"])
        assert held == ("exact", None, None), kind
    documents = kinds["documents"]
    assert (documents["level"], documents["reason"], documents["retained_from"]) == (
        "identified",
        "the passages recorded then, with today's title and tags",
        None,
    )
    read = {"memory", "shared", "graph", "skills", "guides", "documents"}
    for kind in set(EVERY_KIND) - read:
        assert kinds[kind]["level"] == "none", kind
        assert kinds[kind]["reason"] == "this kind is not read at a past time", kind
        assert kinds[kind]["retained_from"] is None, kind
    assert block["gaps"] == [] and block["complete"] is True
    assert block["todays"] == ["access"] and block["valid_basis"] is None


async def test_instant_and_period_are_exclusive(client, me) -> None:
    """A request names one instant or one period: `until` alone, a period beside an
    instant, and a period that ends at or before its start are refused with 422
    VALIDATION_FAILED."""
    now = _now()
    hour = now - timedelta(hours=1)
    for fields in (
        {"until": hour},
        {"since": now - timedelta(hours=2), "known_as_of": hour},
        {"since": now - timedelta(hours=2), "as_of": hour},
        {"since": hour, "until": now - timedelta(hours=2)},
        {"since": hour, "until": hour},
    ):
        r = await _call(client, me, **fields)
        assert r.status_code == 422, (fields, r.text)
        assert r.json()["detail"]["code"] == "VALIDATION_FAILED", (fields, r.text)


async def test_future_record_time_refused(client, me) -> None:
    """A record time after now plus the clock margin is 422 KNOWN_AS_OF_IN_FUTURE, as an
    instant and as either bound of a period."""
    later = _now() + timedelta(hours=1)
    for fields in (
        {"known_as_of": later},
        {"since": later},
        {"since": _now() - timedelta(hours=1), "until": later},
    ):
        r = await _call(client, me, **fields)
        assert r.status_code == 422, (fields, r.text)
        assert r.json()["detail"]["code"] == "KNOWN_AS_OF_IN_FUTURE", (fields, r.text)


async def test_bounds_follow_the_read_scope(
    client, me, ch_client, control_plane_url, mint_test_token
) -> None:
    """A caller scoped to its own user gets the first write of the rows it may read and
    the counts of their changes. Fails when the bound or a count is the namespace's."""
    now = _now()
    theirs, mine, tw = (now - timedelta(hours=h) for h in (30, 8, 5))
    _put(ch_client, me, "theirs", "u2's note", theirs, user_id="u2")
    _put(ch_client, me, "theirs-later", "u2's later note", tw, user_id="u2")
    _put(ch_client, me, "mine", "u1's note", mine, user_id="u1")
    _put(ch_client, me, "mine", "u1's edit", tw, user_id="u1", created_at=mine)
    asked = {"since": now - timedelta(hours=20), "until": now - timedelta(hours=1)}
    wide = await _coverage(client, me, **asked)
    assert _at(_memory(wide["coverage"])["retained_from"]) == theirs
    assert wide["changes"] == {**dict.fromkeys(KINDS, 0), "added": 2}
    assert wide["coverage_start"]["gaps"] == []
    token = mint_test_token(
        org=me["org"], namespaces=[me["namespace"]], roles=["viewer"], read_user_id="u1"
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as narrowed:
        own = await _coverage(narrowed, me, **asked)
        listed = await _read(narrowed, me, "memory.changes", **asked)
    assert _at(_memory(own["coverage"])["retained_from"]) == mine
    assert _reasons(own["coverage_start"]) == ["before_retained_history"]
    assert own["changes"] == listed["counts"] == {**dict.fromkeys(KINDS, 0), "added": 1}
    assert "u2" not in str(own)


@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
async def test_unfinished_erasure_discloses_nothing(
    client, me, ch_client, mint_test_token, control_plane_url, scope_type: str
) -> None:
    """With an erasure pending, the bounds and counts are those of the namespace
    without the rows it may reach: for a user, without that user's rows and without
    rows tagged `consolidated`; for the namespace, those of a namespace with no
    history. Fails when a bound or a count still includes such a row, or a field names
    the erasure."""
    now = _now()
    asked = {"since": now - timedelta(hours=20), "until": now - timedelta(hours=1)}

    def seed(who: dict[str, str], *, erased: bool) -> None:
        _put(ch_client, who, "steady", "someone else's", now - timedelta(hours=8))
        _put(ch_client, who, "other", "written in the period", now - timedelta(hours=5))
        if erased:
            _put(
                ch_client, who, "theirs", "being erased", now - timedelta(hours=30), user_id="alice"
            )
            _put(
                ch_client,
                who,
                "merged",
                "from several users",
                now - timedelta(hours=25),
                tags=["consolidated"],
            )

    seed(me, erased=True)
    without = minted_identity(mint_test_token, "histcov-without")
    if scope_type == "user_id":
        seed(without, erased=False)
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {without['token']}"},
        timeout=60,
    ) as other:
        expected = await _coverage(other, without, **asked)
    before = await _coverage(client, me, **asked)
    assert _at(_memory(before["coverage"])["retained_from"]) == now - timedelta(hours=30)
    assert before["changes"]["added"] == 2 and before["coverage_start"]["gaps"] == []

    value = "alice" if scope_type == "user_id" else me["namespace"]
    erasure_id = _ledger_row(ch_client, me, scope_type, value, "in_progress")
    try:
        during = await _coverage(client, me, **asked)
    finally:
        _ledger_version(ch_client, me, erasure_id, scope_type, value, "completed", 2)

    def unnamed(answer: dict[str, Any], who: dict[str, str]) -> str:
        return str(answer).replace(who["namespace"], "<namespace>")

    assert unnamed(during, me) == unnamed(expected, without)
    if scope_type == "user_id":
        assert _at(_memory(during["coverage"])["retained_from"]) == now - timedelta(hours=8)
        assert during["changes"] == {**dict.fromkeys(KINDS, 0), "added": 2}
        assert _reasons(during["coverage_start"]) == ["before_retained_history"]
    else:
        assert _memory(during["coverage"])["retained_from"] is None
        assert during["changes"] == dict.fromkeys(KINDS, 0)
    assert "eras" not in str(during).lower() and "alice" not in str(during)


async def test_coverage_writes_nothing(client, me, ch_client) -> None:
    """The read touches no row: no insert under the request's tag, no receipt and no
    exposure-ledger row, for an instant and for a period. It is asserted once the
    exposure row of a change list sent after it has landed."""
    now = _now()
    since, tw, until = (now - timedelta(hours=h) for h in (10, 5, 1))
    _put(ch_client, me, "k1", "read only", tw)
    instant = await _call(client, me, known_as_of=until)
    period = await _call(client, me, since=since, until=until)
    assert instant.status_code == 200 and period.status_code == 200, period.text
    sentinel = await _call(client, me, "memory.changes", since=since, until=until)
    assert sentinel.status_code == 200, sentinel.text

    async def _exposed() -> list[Any] | None:
        rows = ch_client.query(
            "SELECT operation FROM loom.memory_exposures WHERE org = {org:String}",
            parameters={"org": me["org"]},
        ).result_rows
        return list(rows) or None

    exposed = await eventually(_exposed, description="the exposure row of the change list")
    assert [op for (op,) in exposed] == ["memory.changes"]
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    for answer in (instant, period):
        logged = ch_client.query(
            "SELECT query_kind, query FROM system.query_log WHERE type = 'QueryFinish'"
            " AND position(log_comment, {rid:String}) > 0",
            parameters={"rid": answer.headers["X-Request-Id"]},
        ).result_rows
        assert logged, "the request's statements are tagged with its id"
        assert [q for kind, q in logged if kind == "Insert"] == []
        # No statement of the read names a content column.
        assert not any(" value" in q or "content_sha256" in q for _, q in logged), logged
    for table in ("loom.memory_usage_events", "loom.read_receipts"):
        held = ch_client.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}}",
            parameters={"org": me["org"]},
        ).result_rows[0][0]
        assert held == 0, table
    counts = ch_client.query(
        "SELECT count(), max(recall_count) FROM loom.memory WHERE org = {org:String}",
        parameters={"org": me["org"]},
    ).result_rows[0]
    assert tuple(counts) == (1, 0)


_BUDGET_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, updated_at, actor, source_class, status"
)
# Key `k` holds ten versions, an hour apart.
_BUDGET_ROWS = """
    SELECT {org:String}, {ns:String},
           concat('agent-', toString(k % 5)),
           concat('u', leftPad(toString(k % 100), 3, '0')), '-',
           concat('key/', leftPad(toString(k), 7, '0')),
           toUUID(concat('00000000-0000-4000-8000-', leftPad(lower(hex(k)), 12, '0'))),
           'semantic', concat('text ', toString(k), ' at version ', toString(v)) AS text,
           lower(hex(SHA256(text))),
           {base:UInt64} + v * 3600000000000 + k * 1000,
           toDateTime({created:UInt32}, 'UTC'), toDateTime({created:UInt32}, 'UTC'),
           'human:first-writer', 'asserted', 'active'
    FROM (SELECT number % {keys:UInt64} AS k, intDiv(number, {keys:UInt64}) AS v
          FROM numbers({rows:UInt64}))
"""


@pytest.mark.slow
async def test_coverage_within_budget(client, me, ch_client) -> None:
    """An instant on a namespace of many keys with ten versions each. Fails when the
    answer does not name the oldest version, or an instant is over its budget at p95."""
    base = _now() - timedelta(days=3)
    ch_client.command(
        f"INSERT INTO loom.memory_versions ({_BUDGET_COLUMNS}) {_BUDGET_ROWS}",
        parameters={
            "org": me["org"],
            "ns": me["namespace"],
            "keys": BUDGET_KEYS,
            "rows": BUDGET_KEYS * 10,
            "base": _stamp(base),
            "created": int(base.timestamp()),
        },
    )
    took: list[float] = []
    for _ in range(40):
        started = time.perf_counter()
        out = await _coverage(client, me, known_as_of=base + timedelta(days=1))
        took.append(time.perf_counter() - started)
        assert _at(_memory(out["coverage"])["retained_from"]) == base
        assert out["coverage"]["complete"] is True
    p95 = sorted(took)[math.ceil(len(took) * 0.95) - 1]
    print(
        f"\nnamespace.history_coverage: {BUDGET_KEYS:,} keys, {BUDGET_KEYS * 10:,} versions,"
        f" {len(took)} instants: median {statistics.median(took) * 1000:.0f} ms,"
        f" p95 {p95 * 1000:.0f} ms"
    )
    assert p95 <= INSTANT_BUDGET_S, f"an instant took {p95:.2f} s at p95"
