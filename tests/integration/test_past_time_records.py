"""memory.record.query and memory.definitions.list at a past record time and about a
world time, against the server and a ClickHouse the run started.

A record test writes rows straight into `loom.memory_records` with stamps hours in the
past (the view copies each into the records' version history), as the write path does:
a replacement writes the new record and, at the same version, the `superseded` row of
the one it replaces. The instants asked then lie outside the settle window.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity, past_rate_limit
from tests.integration.test_past_time_get import (
    _ledger_row,
    _ledger_version,
    _now,
    _post,
    _stamp,
    _wire,
    admin,  # noqa: F401 — the fixture of an org admin's client, used by name
)

pytestmark = pytest.mark.usefixtures("ch_target_required")

SCHEMA = "service_owner"
_SCHEMA_ID = str(uuid.uuid4())


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "past-records")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


def _h(hours: float) -> timedelta:
    return timedelta(hours=hours)


def _record(
    ch: Any,
    me: dict[str, str],
    key: str,
    record: dict[str, Any],
    at: datetime,
    *,
    record_id: str | None = None,
    status: str = "active",
    created_at: datetime | None = None,
    valid_at: datetime | None = None,
    valid_to: datetime | None = None,
    tombstoned_at: datetime | None = None,
    user_id: str = "-",
    fields: bool = True,
) -> str:
    """One row of a record stamped `at`, with its field rows on the first write.
    Returns the record id."""
    rid = record_id or str(uuid.uuid4())
    row = {
        "record_id": rid,
        "org": me["org"],
        "namespace": me["namespace"],
        "schema_id": _SCHEMA_ID,
        "schema_name": SCHEMA,
        "memory_key": key,
        "memory_id": None,
        "identity_agent": "writer",
        "user_id": user_id,
        "session_id": "-",
        "record_json": json.dumps(record, sort_keys=True),
        "status": status,
        "valid_at": valid_at,
        "valid_to": valid_to,
        "version": _stamp(at),
        "created_at": created_at or at,
        "updated_at": at,
        "tombstoned_at": tombstoned_at,
    }
    ch.insert("loom.memory_records", [list(row.values())], column_names=list(row))
    if fields and record_id is None:
        rows = [
            {
                "org": me["org"],
                "namespace": me["namespace"],
                "schema_name": SCHEMA,
                "record_id": rid,
                "field_name": name,
                "field_type": "number" if isinstance(value, int | float) else "string",
                "value_string": "" if value is None else str(value),
                "value_number": float(value) if isinstance(value, int | float) else 0.0,
                "value_state": "unknown" if value is None else "value",
                "version": _stamp(at),
                "created_at": at,
            }
            for name, value in record.items()
        ]
        ch.insert(
            "loom.memory_record_fields",
            [list(r.values()) for r in rows],
            column_names=list(rows[0]),
        )
    return rid


def _replace(
    ch: Any,
    me: dict[str, str],
    key: str,
    old: tuple[str, dict[str, Any], datetime],
    record: dict[str, Any],
    at: datetime,
    *,
    valid_at: datetime | None = None,
    old_valid_at: datetime | None = None,
    status: str = "active",
) -> str:
    """What a write of `key` over its active record stores: the old record's
    `superseded` row closed at the new one's start, and the new record, at one version."""
    old_id, old_record, old_at = old
    _record(
        ch,
        me,
        key,
        old_record,
        at,
        record_id=old_id,
        status="superseded",
        created_at=old_at,
        valid_at=old_valid_at,
        valid_to=valid_at or at,
    )
    return _record(ch, me, key, record, at, valid_at=valid_at, status=status)


async def _query(client: httpx.AsyncClient, me: dict[str, str], **fields: Any) -> dict[str, Any]:
    body = {"org": me["org"], "namespace": me["namespace"], "schema_name": SCHEMA}
    r = await past_rate_limit(
        lambda: _post(client, "memory.record.query", {**body, **_wire(fields)})
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


def _ids(out: dict[str, Any]) -> set[str]:
    return {row["record_id"] for row in out["rows"]}


# ---------------------------------------------------------------- the record time


async def test_record_query_at_k(client, me, ch_client) -> None:
    """Three records, one replaced and one tombstoned later. At each record time the
    read returns what the query with no time field returned then: a build that filters
    today's active records returns the replacement and misses the tombstoned one."""
    now = _now()
    a = _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(9))
    b = _record(ch_client, me, "svc/b", {"owner": "bo"}, now - _h(8))
    c = _record(ch_client, me, "svc/c", {"owner": "cy"}, now - _h(7))
    b2 = _replace(
        ch_client, me, "svc/b", (b, {"owner": "bo"}, now - _h(8)), {"owner": "bea"}, now - _h(5)
    )
    _record(
        ch_client,
        me,
        "svc/c",
        {"owner": "cy"},
        now - _h(3),
        record_id=c,
        status="tombstoned",
        created_at=now - _h(7),
        tombstoned_at=now - _h(3),
        valid_to=now - _h(3),
    )
    assert _ids(await _query(client, me)) == {a, b2}
    assert _ids(await _query(client, me, known_as_of=now - _h(8.5))) == {a}
    at_6 = await _query(client, me, known_as_of=now - _h(6))
    assert _ids(at_6) == {a, b, c}
    rows = {row["record_id"]: row for row in at_6["rows"]}
    assert rows[b]["record"] == {"owner": "bo"} and rows[b]["status"] == "active"
    assert rows[b]["since"] == "changed" and rows[a]["since"] == "current"
    assert rows[c]["since"] == "deleted"
    assert rows[b]["version"] == str(_stamp(now - _h(8)))
    assert rows[b]["recorded_at"].startswith((now - _h(8)).strftime("%Y-%m-%dT%H:%M:%S"))
    assert rows[b]["superseded_at"].startswith((now - _h(5)).strftime("%Y-%m-%dT%H:%M:%S"))
    assert rows[a]["superseded_at"] is None and rows[a]["valid_basis"] is None
    # most recently recorded first, as the query with no time field orders
    assert [row["record_id"] for row in at_6["rows"]] == [c, b, a]
    assert _ids(await _query(client, me, known_as_of=now - _h(4))) == {a, b2, c}
    assert _ids(await _query(client, me, known_as_of=now - _h(1))) == {a, b2}
    cov = at_6["coverage"]
    assert cov["clock"] == "record" and cov["complete"] is True and cov["gaps"] == []
    assert cov["kinds"][0]["kind"] == "memory" and cov["kinds"][0]["level"] == "exact"
    # where the history starts is reported only with LOOM_PAST_TIME_RETAINED_FROM
    assert cov["kinds"][0]["retained_from"] is None
    assert {k["level"] for k in cov["kinds"][1:]} == {"none"}
    assert all(k["reason"] for k in cov["kinds"][1:])


async def test_record_edited_since(client, me, ch_client) -> None:
    """Nothing of a later version of a record shows at an earlier record time."""
    now = _now()
    k = now - _h(4)
    old = _record(ch_client, me, "svc/x", {"owner": "first-marker"}, now - _h(6))
    _replace(
        ch_client,
        me,
        "svc/x",
        (old, {"owner": "first-marker"}, now - _h(6)),
        {"owner": "second-marker"},
        now - _h(2),
    )
    out = await _query(client, me, known_as_of=k)
    assert "second-marker" not in json.dumps(out)
    assert [row["record"] for row in out["rows"]] == [{"owner": "first-marker"}]
    assert out["rows"][0]["valid_to"] is None  # the close was written later


async def test_record_before_retained_history_and_empty(client, me, ch_client) -> None:
    """A record time before the namespace's first record version says so; a namespace
    that holds no record answers no rows and no such gap."""
    now = _now()
    empty = await _query(client, me, known_as_of=now - _h(5))
    assert empty["rows"] == [] and empty["coverage"]["complete"] is True
    _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(3))
    out = await _query(client, me, known_as_of=now - _h(5))
    assert out["rows"] == [] and out["coverage"]["complete"] is False
    assert out["coverage"]["gaps"] == [
        {"kind": "memory", "reason": "before_retained_history", "count": None}
    ]


async def test_record_time_in_the_settle_window_is_pending(client, me) -> None:
    out = await _query(client, me, known_as_of=_now())
    assert {"kind": "memory", "reason": "pending", "count": None} in out["coverage"]["gaps"]
    assert out["coverage"]["precision"]["settled"] is False


async def test_record_future_record_time_refused(client, me) -> None:
    body = {"org": me["org"], "namespace": me["namespace"], "schema_name": SCHEMA}
    r = await _post(
        client, "memory.record.query", {**body, "known_as_of": (_now() + _h(2)).isoformat()}
    )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "KNOWN_AS_OF_IN_FUTURE"


# ---------------------------------------------------------------- the world time


async def test_record_as_of_returns_the_record_that_applied(client, me, ch_client) -> None:
    """About a date before the active record's start, the record it replaced answers. A
    build that filters today's active records by their dates returns nothing there."""
    now = _now()
    first_start, second_start = now - _h(30), now - _h(10)
    old = _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(8), valid_at=first_start)
    new = _replace(
        ch_client,
        me,
        "svc/a",
        (old, {"owner": "ana"}, now - _h(8)),
        {"owner": "abe"},
        now - _h(6),
        valid_at=second_start,
        old_valid_at=first_start,
    )
    undated = _record(ch_client, me, "svc/u", {"owner": "uma"}, now - _h(20))
    then = await _query(client, me, as_of=now - _h(15))
    assert _ids(then) == {old, undated}
    row = {r["record_id"]: r for r in then["rows"]}
    assert row[old]["record"] == {"owner": "ana"} and row[old]["status"] == "superseded"
    assert row[old]["valid_basis"] == "stated" and row[undated]["valid_basis"] == "first_write"
    cov = then["coverage"]
    assert cov["clock"] == "world" and cov["record_defaulted"] is True
    assert cov["valid_basis"] == {"stated": 1, "anchor": 0, "first_write": 1}
    assert {"kind": "memory", "reason": "date_not_stated", "count": 1} in cov["gaps"]
    assert _ids(await _query(client, me, as_of=now - _h(9))) == {new, undated}
    assert _ids(await _query(client, me, as_of=now - _h(40))) == set()
    # what was recorded by then: the replacement was not written yet
    both = await _query(client, me, as_of=now - _h(9), known_as_of=now - _h(7))
    assert _ids(both) == {old, undated} and both["coverage"]["clock"] == "both"


async def test_record_as_of_end_is_half_open(client, me, ch_client) -> None:
    """A world time equal to a record's `valid_to` is outside it."""
    now = _now()
    start, end = now - _h(20), now - _h(10)
    rid = _record(
        ch_client, me, "svc/a", {"owner": "ana"}, now - _h(5), valid_at=start, valid_to=end
    )
    assert _ids(await _query(client, me, as_of=end - timedelta(seconds=1))) == {rid}
    assert _ids(await _query(client, me, as_of=end)) == set()
    assert _ids(await _query(client, me, as_of=start)) == {rid}


async def test_rejected_record_serves_nothing_and_no_older_one_resumes(
    client, me, ch_client
) -> None:
    """A `rejected` record that decides a key serves nothing, and the record before it
    does not come back."""
    now = _now()
    old = _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(8), valid_at=now - _h(30))
    _replace(
        ch_client,
        me,
        "svc/a",
        (old, {"owner": "ana"}, now - _h(8)),
        {"owner": "nobody"},
        now - _h(6),
        valid_at=now - _h(10),
        old_valid_at=now - _h(30),
        status="rejected",
    )
    assert _ids(await _query(client, me, as_of=now - _h(9))) == set()
    assert _ids(await _query(client, me, as_of=now - _h(15))) == {old}


# ---------------------------------------------------------------- predicates


async def test_record_predicates_at_k(client, me, ch_client) -> None:
    """A filter, a typed predicate and a state predicate select among the records held
    at the record time."""
    now = _now()
    k = now - _h(4)
    a = _record(ch_client, me, "svc/a", {"owner": "ana", "tier": 1}, now - _h(6))
    b = _record(ch_client, me, "svc/b", {"owner": "bo", "tier": 3}, now - _h(6))
    c = _record(ch_client, me, "svc/c", {"owner": None, "tier": 3}, now - _h(6))
    _record(ch_client, me, "svc/d", {"owner": "bo", "tier": 3}, now - _h(2))  # after K
    assert _ids(await _query(client, me, known_as_of=k, filters={"owner": "bo"})) == {b}
    high = [{"field": "tier", "op": "gte", "number": 2}]
    assert _ids(await _query(client, me, known_as_of=k, predicates=high)) == {b, c}
    unknown = [{"field": "owner", "value_state": "unknown"}]
    out = await _query(client, me, known_as_of=k, predicates=unknown)
    assert _ids(out) == {c} and out["rows"][0]["field_states"]["owner"] == "unknown"
    assert _ids(await _query(client, me, as_of=now - _h(5), filters={"owner": "ana"})) == {a}


async def test_record_query_without_time_field_shape_unchanged(client, me, ch_client) -> None:
    """With no time field the answer has no coverage and no item field of a past-time
    read, and the request sends the statement over the current records, with no read of
    their history."""
    _record(ch_client, me, "svc/a", {"owner": "ana"}, _now() - _h(6))
    body = {"org": me["org"], "namespace": me["namespace"], "schema_name": SCHEMA}
    r = await _post(client, "memory.record.query", {**body, "filters": {"owner": "ana"}})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["coverage"] is None and len(out["rows"]) == 1
    for name in ("version", "recorded_at", "valid_basis", "since", "superseded_at"):
        assert out["rows"][0][name] is None
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    sent = [
        str(row[0])
        for row in ch_client.query(
            "SELECT query FROM system.query_log WHERE type = 'QueryFinish' "
            "AND event_time > now() - INTERVAL 10 MINUTE AND endsWith(log_comment, {rid:String})",
            parameters={"rid": r.headers["X-Request-Id"]},
        ).result_rows
    ]
    # the log holds the statement as ClickHouse formats it, with its values bound
    current = "FROM loom.memory_records AS r FINAL LEFT JOIN loom.memory_record_fields AS f FINAL"
    assert any(current in query for query in sent), sent
    assert not any("memory_record_versions" in query for query in sent)


async def test_record_query_over_the_limit_is_refused(
    me, ch_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read whose plan passes the caller-shaped row ceiling is refused whole with the
    422 of that ceiling: no partial page. Sent from this process, where the ceiling can
    be lowered, to the ClickHouse the run started."""
    from server.core.ch import get_client
    from server.core.errors import ValidationError
    from server.core.past_time import resolve_instants
    from server.memory.api.models_records import MemoryRecordQueryInput
    from server.memory.app.past_time_records import query_at
    from server.settings import settings

    now = _now()
    for n in range(40):
        _record(ch_client, me, f"svc/{n}", {"owner": f"o{n}"}, now - _h(6), fields=False)
    input = MemoryRecordQueryInput(
        org=me["org"], namespace=me["namespace"], schema_name=SCHEMA, known_as_of=now - _h(1)
    )
    instants = resolve_instants(known_as_of=input.known_as_of, now=now)
    assert instants is not None
    ch = get_client()
    await ch.connect()
    try:
        assert len((await query_at(input, instants)).rows) == 40
        monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", 10)
        with pytest.raises(ValidationError) as refused:
            await query_at(input, instants)
        assert refused.value.status_code == 422
    finally:
        await ch.disconnect()


async def test_record_history_start_is_read_only_when_asked(
    me, ch_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that serves a record sends no statement for where the namespace's record
    history starts, and reports `retained_from` only with LOOM_PAST_TIME_RETAINED_FROM.
    With it, a record of a user an unfinished erasure names is not where the history
    starts. Fails when every read computes the start, or when the start is the fenced
    user's record. Sent from this process, where the setting can be turned on."""
    from server.core.ch import get_client
    from server.core.past_time import bound_time, resolve_instants
    from server.memory.api.models_records import MemoryRecordQueryInput
    from server.memory.app import past_time_records
    from server.settings import settings

    now = _now()
    _record(ch_client, me, "svc/z", {"owner": "zed"}, now - _h(12), user_id="alice", fields=False)
    _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(9), fields=False)
    input = MemoryRecordQueryInput(
        org=me["org"], namespace=me["namespace"], schema_name=SCHEMA, known_as_of=now - _h(1)
    )
    instants = resolve_instants(known_as_of=input.known_as_of, now=now)
    assert instants is not None
    reads: list[tuple[Any, ...]] = []
    read_start = past_time_records.record_history_start

    async def counted(*args: Any, **kwargs: Any) -> int:
        reads.append(args)
        return int(await read_start(*args, **kwargs))

    monkeypatch.setattr(past_time_records, "record_history_start", counted)
    ch = get_client()
    await ch.connect()
    try:
        plain = await past_time_records.query_at(input, instants)
        assert len(plain.rows) == 2 and reads == []
        assert plain.coverage is not None and plain.coverage.kinds[0].retained_from is None
        monkeypatch.setattr(settings, "past_time_retained_from", True)
        dated = await past_time_records.query_at(input, instants)
        assert dated.coverage is not None and len(reads) == 1
        assert dated.coverage.kinds[0].retained_from == bound_time(_stamp(now - _h(12)))
        erasure_id = _ledger_row(ch_client, me, "user_id", "alice", "in_progress")
        try:
            fenced = await past_time_records.query_at(input, instants)
        finally:
            _ledger_version(ch_client, me, erasure_id, "user_id", "alice", "completed", 2)
        assert [row.record["owner"] for row in fenced.rows] == ["ana"]
        assert fenced.coverage is not None
        assert fenced.coverage.kinds[0].retained_from == bound_time(_stamp(now - _h(9)))
    finally:
        await ch.disconnect()


# ---------------------------------------------------------------- removal


async def test_record_user_erasure_then_read_before_it(client, admin, me, ch_client) -> None:  # noqa: F811
    """After a user's erasure, a read at a time before it returns no record of theirs."""
    now = _now()
    k = now - _h(2)
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _record(ch_client, me, "svc/a", {"owner": "alice-marker"}, now - _h(3), user_id=user)
    kept = _record(ch_client, me, "svc/b", {"owner": "bo"}, now - _h(3), user_id="bob")
    assert len((await _query(client, me, known_as_of=k))["rows"]) == 2
    r = await _post(
        admin,
        "erasure.request",
        {"org": me["org"], "scope_type": "user_id", "scope_value": user, "requester": "o@l.test"},
    )
    assert r.status_code == 200, r.text
    out = await _query(client, me, known_as_of=k)
    assert "alice-marker" not in json.dumps(out) and _ids(out) <= {kept}
    world = await _query(client, me, as_of=k)
    assert "alice-marker" not in json.dumps(world)


async def test_record_namespace_erasure_then_read_before_it(client, admin, me, ch_client) -> None:  # noqa: F811
    """After a namespace erasure, a read at a time before it answers as an empty one."""
    now = _now()
    k = now - _h(2)
    _record(ch_client, me, "svc/a", {"owner": "erased-marker"}, now - _h(3))
    r = await _post(
        admin,
        "erasure.request",
        {
            "org": me["org"],
            "scope_type": "namespace",
            "scope_value": me["namespace"],
            "requester": "ops@loom.test",
        },
    )
    assert r.status_code == 200, r.text
    out = await _query(client, me, known_as_of=k)
    assert out["rows"] == [] and "erased-marker" not in json.dumps(out)


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
async def test_record_read_during_running_erasure_drops_scope(
    client, me, ch_client, scope_type: str
) -> None:
    """While an erasure that may reach a record is unfinished, a read of the past drops
    it. Without the fence the record is served until the saga reaches its table. A
    dropped record is counted nowhere: `truncated` does not say a fenced namespace held
    more than the page, and a fenced user's record is not where the history starts."""
    now = _now()
    k = now - _h(2)
    user = "alice" if scope_type == "user_id" else "-"
    rid = _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(4), user_id=user)
    other = _record(ch_client, me, "svc/b", {"owner": "bo"}, now - _h(3), user_id="bob")
    assert _ids(await _query(client, me, known_as_of=k)) == {rid, other}
    value = "alice" if scope_type == "user_id" else me["namespace"]
    erasure_id = _ledger_row(ch_client, me, scope_type, value, "in_progress")
    try:
        during = await _query(client, me, known_as_of=k)
        assert _ids(during) == ({other} if scope_type == "user_id" else set())
        if scope_type == "namespace":
            cut = await _query(client, me, known_as_of=k, limit=1)
            assert cut["rows"] == [] and cut["truncated"] is False
        # Between the two writes only the older record existed. A fenced user's record
        # leaves the history starting at the other one, after the time asked; a fenced
        # namespace answers as one that holds no record.
        early = await _query(client, me, known_as_of=now - _h(3.5))
        assert early["rows"] == []
        before = {"kind": "memory", "reason": "before_retained_history", "count": None}
        assert (before in early["coverage"]["gaps"]) is (scope_type == "user_id")
    finally:
        _ledger_version(ch_client, me, erasure_id, scope_type, value, "completed", 2)


async def test_record_fence_read_failure_refuses(
    me, ch_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ledger that cannot be read fails the read: no record is served on an unread
    ledger. Fails when the read answers its records without the fence. Sent from this
    process, where the ledger read can be made to fail."""
    from server.core.ch import get_client
    from server.core.past_time import resolve_instants
    from server.erasure.app import ledger_reads
    from server.memory.api.models_records import MemoryRecordQueryInput
    from server.memory.app.past_time_records import query_at

    now = _now()
    _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(3), fields=False)
    input = MemoryRecordQueryInput(
        org=me["org"], namespace=me["namespace"], schema_name=SCHEMA, known_as_of=now - _h(1)
    )
    instants = resolve_instants(known_as_of=input.known_as_of, now=now)
    assert instants is not None

    async def _down(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        raise ConnectionError("ledger down")

    ch = get_client()
    await ch.connect()
    try:
        assert len((await query_at(input, instants)).rows) == 1
        monkeypatch.setattr(ledger_reads, "unfinished_reaching", _down)
        with pytest.raises(ConnectionError):
            await query_at(input, instants)
    finally:
        await ch.disconnect()


async def test_record_stamped_head_is_dropped(client, me, ch_client) -> None:
    """A record whose current row an erasure tombstoned in place, with its history not
    yet deleted, is not served; one with no current row is not served either."""
    now = _now()
    k = now - _h(2)
    stamped = _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(3))
    gone = _record(ch_client, me, "svc/b", {"owner": "bo"}, now - _h(3))
    kept = _record(ch_client, me, "svc/c", {"owner": "cy"}, now - _h(3))
    scope = {"org": me["org"], "ns": me["namespace"]}
    where = "org = {org:String} AND namespace = {ns:String} AND record_id = {rid:UUID}"
    ch_client.command(
        f"ALTER TABLE loom.memory_records UPDATE tombstoned_at = now() WHERE {where}",
        parameters={**scope, "rid": stamped},
        settings={"mutations_sync": 2},
    )
    ch_client.command(
        f"DELETE FROM loom.memory_records WHERE {where}", parameters={**scope, "rid": gone}
    )
    assert _ids(await _query(client, me, known_as_of=k)) == {kept}


async def test_redacted_decision_record_is_gone_and_no_neighbour_stands_in(
    client, me, ch_client
) -> None:
    """A redaction deletes a decision's record and that record's history. A read about
    a time the deleted record applied at returns nothing of it, and the record it
    replaced, whose end is closed, does not stand in."""
    now = _now()
    old = _record(ch_client, me, "svc/a", {"owner": "ana"}, now - _h(8), valid_at=now - _h(30))
    new = _replace(
        ch_client,
        me,
        "svc/a",
        (old, {"owner": "ana"}, now - _h(8)),
        {"owner": "redacted-marker"},
        now - _h(6),
        valid_at=now - _h(10),
        old_valid_at=now - _h(30),
    )
    scope = {"org": me["org"], "ns": me["namespace"], "rid": new}
    where = "org = {org:String} AND namespace = {ns:String} AND record_id = {rid:UUID}"
    for table in ("loom.memory_records", "loom.memory_record_versions"):
        ch_client.command(f"DELETE FROM {table} WHERE {where}", parameters=scope)
    for fields in ({"as_of": now - _h(5)}, {"known_as_of": now - _h(1)}):
        out = await _query(client, me, **fields)
        assert out["rows"] == [] and "redacted-marker" not in json.dumps(out)
    assert _ids(await _query(client, me, as_of=now - _h(15))) == {old}


# ---------------------------------------------------------------- definitions


def _definition(
    ch: Any, me: dict[str, str], key: str, value: dict[str, Any] | str, at: datetime, **fields: Any
) -> int:
    """One row of the shared definition `key` stamped `at`, as a promote writes it.
    Returns the version."""
    row = {
        "org": me["org"],
        "namespace": me["namespace"],
        "memory_key": key,
        "value": value if isinstance(value, str) else json.dumps(value),
        "memory_type": "definition",
        "confidence": 1.0,
        "promoted_from": [f"{me['org']}/{me['namespace']}/-/-/-/{key}"],
        "promotion_event": str(uuid.uuid4()),
        "promoted_by": "explicit",
        "promoted_at": at,
        "reversible_until": at + timedelta(days=7),
        "tombstoned_at": None,
        "version": _stamp(at),
        **fields,
    }
    ch.insert("loom.shared", [list(row.values())], column_names=list(row))
    return int(row["version"])


async def _definitions(ops: httpx.AsyncClient, me: dict[str, str], **fields: Any) -> dict[str, Any]:
    body = {"org": me["org"], "namespace": me["namespace"]}
    r = await past_rate_limit(
        lambda: _post(ops, "memory.definitions.list", {**body, **_wire(fields)})
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _ok(ops: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await past_rate_limit(lambda: _post(ops, op, body))
    assert r.status_code == 200, f"{op}: {r.text}"
    return dict(r.json())


def _verdicts(listed: dict[str, Any]) -> list[tuple[Any, Any]]:
    return [(d["verdict"], d["lapse_reason"]) for d in listed["definitions"]]


async def test_definitions_at_k(admin, me) -> None:  # noqa: F811
    """A definition promoted, then its source revised, then demoted, through the server.
    The list at each record time is the list the op returned then, verdicts included: a
    build that grades today's copies answers the same at all three."""
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": "-"}
    key, value = "definition/arr", {"term": "ARR", "body": "Annual recurring revenue."}
    write = {**scope, "memory_key": key, "memory_type": "definition"}

    async def listed_now() -> tuple[dict[str, Any], datetime]:
        listed = await _definitions(admin, me)
        return listed, datetime.now(_now().tzinfo)

    await _ok(admin, "memory.set", {**write, "value": value})
    got = await _ok(admin, "memory.get", {**scope, "memory_key": key})
    approved = {"approved_sha256": got["content_sha256"]}
    await _ok(admin, "memory.promote", {**scope, "memory_key": key, **approved})
    promoted, k1 = await listed_now()
    await _ok(admin, "memory.set", {**write, "value": {**value, "body": "Edited."}})
    revised, k2 = await listed_now()
    await _ok(admin, "memory.demote", {**scope, "memory_key": key})
    demoted, k3 = await listed_now()
    assert _verdicts(promoted) == [("governed", None)]
    assert _verdicts(revised) == [("lapsed", "changed")]
    assert demoted["definitions"] == [] and demoted["count"] == 0
    for then, k in ((promoted, k1), (revised, k2), (demoted, k3)):
        at = await _definitions(admin, me, known_as_of=k)
        assert at["definitions"] == then["definitions"], k
        assert (at["count"], at["ceiling"]) == (then["count"], then["ceiling"])
        cov = at["coverage"]
        assert cov["clock"] == "record"
        assert [(kind["kind"], kind["level"]) for kind in cov["kinds"]] == [
            ("shared", "exact"),
            ("memory", "exact"),
        ]
        assert then["coverage"] is None


async def test_definitions_before_first_shared_version(admin, me, ch_client) -> None:  # noqa: F811
    """A record time before the namespace's first shared version lists nothing and says
    the time is before the retained history of shared copies."""
    now = _now()
    _definition(ch_client, me, "definition/arr", {"term": "ARR", "body": "Revenue."}, now - _h(3))
    out = await _definitions(admin, me, known_as_of=now - _h(5))
    assert out["definitions"] == [] and out["count"] == 0
    gap = {"kind": "shared", "reason": "before_retained_history", "count": None}
    assert gap in out["coverage"]["gaps"] and out["coverage"]["complete"] is False
    later = await _definitions(admin, me, known_as_of=now - _h(2))
    assert [d["term"] for d in later["definitions"]] == ["ARR"] and later["count"] == 1
    # the memory history holds no source row of the copy: it is listed, and lapsed
    assert later["definitions"][0]["lapse_reason"] == "gone"


async def test_definitions_namespace_erasure_then_read_before_it(admin, me, ch_client) -> None:  # noqa: F811
    """A definition erased with its namespace is not listed at a time before the
    erasure: no entry, no term and no count names it."""
    now = _now()
    _definition(ch_client, me, "definition/arr", {"term": "ARR-marker", "body": "x"}, now - _h(3))
    k = now - _h(2)
    assert (await _definitions(admin, me, known_as_of=k))["count"] == 1
    request = {
        "org": me["org"],
        "scope_type": "namespace",
        "scope_value": me["namespace"],
        "requester": "ops@loom.test",
    }
    await _ok(admin, "erasure.request", request)
    out = await _definitions(admin, me, known_as_of=k)
    assert out["definitions"] == [] and out["count"] == 0
    assert "ARR-marker" not in json.dumps(out)


async def test_definitions_user_erasure_then_read_before_it(admin, me, ch_client) -> None:  # noqa: F811
    """A definition promoted from a user's row is erased with that user: a read at a
    time before the erasure lists no entry, no term and no count of it."""
    now = _now()
    user = f"alice-{uuid.uuid4().hex[:6]}"
    source = f"{me['org']}/{me['namespace']}/-/{user}/-/definition/arr"
    _definition(
        ch_client,
        me,
        "definition/arr",
        {"term": "ARR-marker", "body": "x"},
        now - _h(3),
        promoted_from=[source],
    )
    k = now - _h(2)
    listed = await _definitions(admin, me, known_as_of=k)
    assert [d["term"] for d in listed["definitions"]] == ["ARR-marker"] and listed["count"] == 1
    request = {"org": me["org"], "scope_type": "user_id", "scope_value": user}
    await _ok(admin, "erasure.request", {**request, "requester": "ops@loom.test"})
    held = ch_client.query(
        "SELECT count() FROM loom.shared_versions WHERE org = {org:String}"
        " AND namespace = {ns:String}",
        parameters={"org": me["org"], "ns": me["namespace"]},
    ).result_rows
    assert held == [(0,)]  # the erasure finished and removed the copy's history
    out = await _definitions(admin, me, known_as_of=k)
    assert out["definitions"] == [] and out["count"] == 0
    assert "ARR-marker" not in json.dumps(out)


async def test_definitions_coverage_counts_no_other_shared_copy(admin, me, ch_client) -> None:  # noqa: F811
    """A shared copy that is not a definition is not read: a namespace that shares one
    and no definition answers a complete, empty list at a time before that copy. Fails
    when the gaps of the list count copies outside the `definition/` prefix."""
    now = _now()
    _definition(ch_client, me, "note/office", "opens at nine", now - _h(3), memory_type="semantic")
    out = await _definitions(admin, me, known_as_of=now - _h(5))
    assert out["definitions"] == [] and out["count"] == 0
    assert [gap for gap in out["coverage"]["gaps"] if gap["kind"] == "shared"] == []
    assert out["coverage"]["complete"] is True


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
async def test_definitions_read_during_running_erasure_lists_nothing(
    admin,  # noqa: F811
    me,
    ch_client,
    scope_type: str,
) -> None:
    """While an erasure that may reach the namespace is unfinished, no definition is
    listed: a copy is tied to its users through its sources, so a user's erasure may
    remove any of them."""
    now = _now()
    _definition(ch_client, me, "definition/arr", {"term": "ARR-marker", "body": "x"}, now - _h(3))
    k = now - _h(2)
    value = "alice" if scope_type == "user_id" else me["namespace"]
    erasure_id = _ledger_row(ch_client, me, scope_type, value, "in_progress")
    try:
        out = await _definitions(admin, me, known_as_of=k)
        assert out["definitions"] == [] and out["count"] == 0
        assert "ARR-marker" not in json.dumps(out)
    finally:
        _ledger_version(ch_client, me, erasure_id, scope_type, value, "completed", 2)


async def test_definitions_scrubbed_copy_is_not_listed(admin, me, ch_client) -> None:  # noqa: F811
    """A copy whose value a redaction scrubbed is not listed and not counted."""
    now = _now()
    _definition(ch_client, me, "definition/arr", '"[REDACTED]"', now - _h(3))
    _definition(ch_client, me, "definition/mrr", {"term": "MRR", "body": "Monthly."}, now - _h(3))
    out = await _definitions(admin, me, known_as_of=now - _h(2))
    assert [d["memory_key"] for d in out["definitions"]] == ["definition/mrr"]
    assert out["count"] == 1


async def test_definitions_refused_term_is_withheld(admin, me, ch_client) -> None:  # noqa: F811
    """A copy whose text its writer deleted since is listed by its key with no term, no
    alias and no verdict."""
    now = _now()
    secret = {"term": f"Tangerine-{uuid.uuid4().hex[:8]}", "body": "The vault code word."}
    _definition(ch_client, me, "definition/vault", secret, now - _h(3))
    k = now - _h(2)
    served = await _definitions(admin, me, known_as_of=k)
    assert [d["term"] for d in served["definitions"]] == [secret["term"]]
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": "-"}
    await _ok(admin, "memory.set", {**scope, "memory_key": "original", "value": secret})
    deleted = await _ok(admin, "memory.delete", {**scope, "memory_key": "original"})
    assert deleted["tombstoned"] is True
    out = await _definitions(admin, me, known_as_of=k)
    (entry,) = out["definitions"]
    shown = (entry["memory_key"], entry["term"], entry["aliases"], entry["verdict"])
    assert shown == ("definition/vault", None, [], None)
    assert secret["term"] not in json.dumps(out)
