"""The finding counts of the curator's scheduled pass against a live Loom + ClickHouse:
a pass stores, for its namespace and UTC day, the counts `namespace.audit`,
`namespace.validate`, `namespace.worklist` and the document check of `knowledge.inspect`
answer an admin at their default inputs;
a later pass of the day replaces the day's row; two writers of one day leave one row,
the later pass's; a pass stopped before it stored leaves none and the next pass stores
its own; and a tick over twenty namespaces stores twenty rows.

`namespace.findings_history` answers the stored days newest first, each compared with
the stored day before it, and says whether a count is stored from now on; ninety days
read by fifty callers at once stay inside the op's budget, one statement a call. The
weekly reminder carries the newest row's critical audit findings and validation errors,
and says so when the counts stopped being stored.

The tick runs in-process, as the supervisor would call it, on the store the server
under test writes to, and the ops are called over HTTP as the org's admin. A pass's row
is read through `ch_client`; a row of an earlier day is stored through it, since a pass
stores today's.
"""

from __future__ import annotations

import asyncio
import functools
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import naive_utc_now
from server.identity.api.models_findings_history import NamespaceFindingsHistoryInput
from server.identity.app.namespace_findings_history import handle_namespace_findings_history
from server.knowledge.domain import check_rules
from server.memory.app import curator_gates, finding_counts
from server.memory.domain import curator as codes
from server.memory.domain import reminders as reminder_rules
from server.memory.domain.finding_counts import SOURCES, Counts
from server.memory.domain.worklist import KINDS
from server.memory.store import finding_counts as counts_store
from server.memory.workers import curator as worker
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.tasks.domain.reminders import REMINDER_KIND
from server.workers import pass_context
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration.test_curator_pass import OWNER, _Org, _propose
from tests.integration.test_namespace_reminder import (  # noqa: F401 — fixtures
    NOTHING_ELSE,
    Pass,
    _Api,
    _reminded,
    api,
    own_passes,
    server_ch,
)

pytestmark = pytest.mark.asyncio

_COLUMNS = (
    "day",
    "version",
    "counts",
    "severity",
    "rule_versions",
    "rules_run",
    "rules_skipped",
    "complete",
)


@pytest.fixture
async def org(control_plane_url: str, mint_test_token: Any):
    """A fresh org over HTTP, with the in-process client the tick reads through."""
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
            yield _Org(client, mint_test_token)
    finally:
        await ch.disconnect()


def _rows(ch_client: Any, org: _Org, namespace: str) -> list[dict[str, Any]]:
    """The namespace's rows as a read of a day finds them: the newest version of each
    day, oldest day first."""
    found = ch_client.query(
        f"SELECT {', '.join(_COLUMNS)}, computed_at FROM loom.namespace_finding_counts FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY day",
        parameters={"org": org.org, "ns": namespace},
    )
    return [dict(zip(found.column_names, row, strict=True)) for row in found.result_rows]


def _started(row: dict[str, Any]) -> int:
    """The epoch second a pass row's pass started."""
    return int(row["run_id"].removeprefix("cur-"))


def _day(started_s: int) -> Any:
    return datetime.fromtimestamp(started_s, UTC).date()


async def _answers(org: _Org, namespace: str) -> dict[str, Any]:
    """What the four reports answer the org's admin at their default inputs, as a pass
    stores it: the document check is the part of `knowledge.inspect` under its codes."""
    audit = await org.call("namespace.audit", namespace=namespace)
    validate = await org.call("namespace.validate", namespace=namespace)
    worklist = await org.call("namespace.worklist", namespace=namespace)
    inspect = await org.call("knowledge.inspect", namespace=namespace)
    knowledge = {
        "findings": [f for f in inspect["findings"] if f["code"] in check_rules.CODES],
        "coverage": {
            key: [code for code in inspect["coverage"][key] if code in check_rules.CODES]
            for key in ("rules_run", "rules_skipped")
        },
    }
    findings = [(f"audit.{f['code']}", f) for f in audit["findings"]]
    findings += [(f"validate.{f['check']}", f) for f in validate["findings"]]
    findings += [(f"knowledge.{f['code']}", f) for f in knowledge["findings"]]
    kinds = {f"worklist.{k['kind']}": k["total"] for k in worklist["kinds"]}
    reports = (("audit", audit), ("validate", validate), ("knowledge", knowledge))
    rules = {
        f"{source}.{name}" for source, report in reports for name in report["coverage"]["rules_run"]
    }
    skipped = [
        f"{source}.{name}"
        for source, report in reports
        for name in report["coverage"]["rules_skipped"]
    ]
    skipped += [
        f"worklist.{n['kind']}" for n in worklist["not_listed"] if n["cause"] == "unavailable"
    ]
    # A kind's rule version is not on the wire: the server's table holds it.
    versions = {f"worklist.{k.kind}": k.rule_version for k in KINDS}
    return {
        "counts": {key: f["count"] for key, f in findings} | kinds,
        "severity": {key: f["severity"] for key, f in findings},
        "rule_versions": {key: f["rule_version"] for key, f in findings}
        | {key: versions[key] for key in kinds},
        "rules_run": sorted(rules | set(kinds)),
        "rules_skipped": sorted(skipped),
        "complete": int(not skipped),
    }


async def _settled(org: _Org, namespace: str) -> dict[str, Any]:
    """The ops' answers once two reads in a row agree: the usage report counts ledger
    rows, which the server writes a moment after the call they record."""
    last = await _answers(org, namespace)
    for _ in range(20):
        await asyncio.sleep(0.5)
        now = await _answers(org, namespace)
        if now == last:
            return now
        last = now
    raise AssertionError(f"the reports of {namespace} did not settle: {last}")


def _as_stored(row: dict[str, Any]) -> dict[str, Any]:
    """A stored row in the shape of `_answers`."""
    return {
        "counts": dict(row["counts"]),
        "severity": dict(row["severity"]),
        "rule_versions": dict(row["rule_versions"]),
        "rules_run": sorted(row["rules_run"]),
        "rules_skipped": sorted(row["rules_skipped"]),
        "complete": row["complete"],
    }


async def _after(started_s: int) -> None:
    """Wait for the clock second after `started_s`: a row is abandoned by whole seconds
    of its age, so the wait is for that instant of the clock and no longer."""
    await asyncio.sleep(max(0.0, started_s + 1.01 - time.time()))


async def test_the_stored_counts_equal_the_ops_answers_at_their_default_inputs(
    org: _Org, ch_client: Any
) -> None:
    """Fails when the pass runs a report at other inputs than the op's defaults, reads
    the worklist below admin, drops or renames a code, or stores a row under another
    namespace or day: a stored count would not be the number a person gets from the
    op."""
    team, other = await org.namespace("findings"), await org.namespace("findings")
    for n in range(3):
        await org.call(
            "memory.set",
            namespace=team,
            agent="bot",
            memory_key=f"fact-{n}",
            value=f"The deploy window of service {n} opens on Tuesday.",
        )
    await _propose(org, team, "deploy-freeze", "Deploys stop on the last day of a quarter.")
    await _propose(org, team, "review-rule", "Every deploy waits for a second review.")
    await _settled(org, team)

    began = int(time.time())
    assert (await worker.run_pass())["failed"] == 0
    (row,) = await org.passes(team)
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
    assert row["metadata"]["findings_stored"] is True
    (stored,) = _rows(ch_client, org, team)
    assert (stored["day"], stored["version"]) == (_day(_started(row)), _started(row))
    assert began <= stored["version"] <= int(time.time())
    assert stored["computed_at"].replace(tzinfo=UTC).timestamp() >= began

    expected = await _settled(org, team)
    assert _as_stored(stored) == expected
    # The seeded namespace is not an empty one: each source is there, and what waits is
    # counted.
    assert {key.split(".")[0] for key in stored["counts"]} == set(SOURCES)
    assert stored["counts"]["worklist.proposal"] == 2
    assert len(stored["counts"]) > 10 and all(v >= 0 for v in stored["counts"].values())
    # The pass row holds none of the counts.
    assert not any(key in row["metadata"]["counts"] for key in stored["counts"])

    # The other namespace's row is its own: nothing waits in it.
    (empty,) = _rows(ch_client, org, other)
    assert empty["counts"]["worklist.proposal"] == 0
    assert _as_stored(empty) == await _settled(org, other)


async def test_a_second_pass_on_the_same_day_replaces_the_days_row(
    org: _Org, ch_client: Any
) -> None:
    """Fails when a later pass of a day leaves the earlier pass's counts as the day's
    row, or adds a second row for the day: a read of the day would find stale counts,
    or two answers."""
    team = await org.namespace("findings")
    assert (await worker.run_pass())["failed"] == 0
    (first,) = await org.passes(team)
    (before,) = _rows(ch_client, org, team)
    assert before["counts"]["worklist.proposal"] == 0

    await _propose(org, team, "deploy-freeze", "Deploys stop on the last day of a quarter.")
    # Set to `assist`, the namespace is due at the next tick, inside the cadence. With
    # no guide the pass calls no model.
    await org.call("namespace.register", namespace=team, owner_email=OWNER, curator_mode="assist")
    assert (await worker.run_pass())["failed"] == 0
    _, second = await org.passes(team)
    assert (second["metadata"]["mode"], second["metadata"]["outcome"]) == ("assist", "ok")
    assert second["metadata"]["findings_stored"] is True

    rows = _rows(ch_client, org, team)
    # One row a day: two when the passes fell either side of midnight UTC.
    assert [r["day"] for r in rows] == sorted({_day(_started(first)), _day(_started(second))})
    newest = rows[-1]
    assert newest["version"] == _started(second) > _started(first)
    assert newest["counts"]["worklist.proposal"] == 1


async def test_two_replicas_storing_one_day_leave_one_row(org: _Org, ch_client: Any) -> None:
    """Fails when the day's row is the last one written and not the later pass's: two
    replicas whose inserts land out of order would leave the older pass's counts. Both
    orders are written, each for its own namespace, and each write is repeated."""
    started = int(time.time())
    at = datetime.fromtimestamp(started, UTC).replace(tzinfo=None)
    older = Counts(
        {"worklist.proposal": 1}, {}, {"worklist.proposal": 1}, ["worklist.proposal"], []
    )
    newer = Counts(
        {"worklist.proposal": 2}, {}, {"worklist.proposal": 1}, ["worklist.proposal"], []
    )
    in_order, out_of_order = f"team-{uuid.uuid4().hex[:8]}", f"team-{uuid.uuid4().hex[:8]}"
    for namespace, passes in (
        (in_order, [(started, older), (started + 1, newer)]),
        (out_of_order, [(started + 1, newer), (started, older)]),
    ):
        for started_s, counts in passes:
            # The same pass stored twice, at once, is one row.
            await asyncio.gather(
                counts_store.store(org.org, namespace, started_s, at, counts),
                counts_store.store(org.org, namespace, started_s, at, counts),
            )
    for namespace in (in_order, out_of_order):
        (row,) = _rows(ch_client, org, namespace)
        assert (row["version"], dict(row["counts"])) == (started + 1, {"worklist.proposal": 2})
        assert row["day"] == _day(started + 1)


async def test_a_pass_stopped_after_computing_stores_on_the_next_pass(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass the supervisor stopped after its reports still writes the
    table, or when the pass that follows it stores nothing: a stopped pass may no
    longer hold its lease, and the day would be left without counts."""
    team = await org.namespace("findings")
    reports = finding_counts.reports
    computed: list[Counts] = []

    async def stopped_after(o: str, namespace: str) -> Counts:
        found = await reports(o, namespace)
        if (o, namespace) == (org.org, team):
            computed.append(found)
            raise pass_context.PassStopped
        return found

    with monkeypatch.context() as m:
        m.setattr(finding_counts, "reports", stopped_after)
        with pytest.raises(pass_context.PassStopped):
            await worker.run_pass()
    (dead,) = await org.passes(team)
    assert dead["status"] == "active" and len(computed) == 1
    assert _rows(ch_client, org, team) == []

    # The next tick closes the dead pass and runs the namespace's pass again.
    monkeypatch.setattr(codes, "PASS_ABANDONED_SECONDS", 0)
    await _after(_started(dead))
    assert (await worker.run_pass())["failed"] == 0
    closed, again = await org.passes(team)
    assert (closed["status"], closed["metadata"]["outcome"]) == ("failed", "abandoned")
    assert closed["metadata"]["findings_stored"] is False
    assert (again["status"], again["metadata"]["findings_stored"]) == ("completed", True)
    (row,) = _rows(ch_client, org, team)
    assert row["version"] == _started(again)
    assert dict(row["counts"]) == computed[0].counts


async def test_twenty_namespaces_in_one_tick_store_twenty_rows(org: _Org, ch_client: Any) -> None:
    """Fails when a tick over many namespaces stores a row for only some of them, or a
    pass with its three reports no longer fits the time a pass has."""
    names = [f"team-{uuid.uuid4().hex[:8]}" for _ in range(20)]
    for name in names:
        registered = await past_rate_limit(
            functools.partial(
                org.client.post,
                "/v1/namespace.register",
                json={
                    "org": org.org,
                    "namespace": name,
                    "owner_email": OWNER,
                    "curator_mode": "findings",
                },
                headers={"Authorization": f"Bearer {org.token}"},
            )
        )
        assert registered.status_code == 200, registered.text[:400]
    done = await worker.run_pass()
    assert done["failed"] == 0 and done["passes"] >= len(names), done
    for name in names:
        (row,) = await org.passes(name)
        meta = row["metadata"]
        assert (row["status"], meta["outcome"], meta["findings_stored"]) == (
            "completed",
            "ok",
            True,
        )
        assert meta["duration_ms"] < codes.PASS_SECONDS * 1000
        (stored,) = _rows(ch_client, org, name)
        assert stored["version"] == _started(row)
        # Each report answered inside its bound: none is skipped by its source name.
        assert not set(SOURCES) & set(stored["rules_skipped"])
        assert {key.split(".")[0] for key in stored["counts"]} == set(SOURCES)


# ---------------------------------------------------------------- the stored days read

HISTORY = "namespace.findings_history"
_A, _V = "audit.hash_keys", "validate.orphan_vectors"


def _counted(
    counts: dict[str, int],
    *,
    versions: dict[str, int] | None = None,
    severity: dict[str, str] | None = None,
    skipped: tuple[str, ...] = (),
) -> Counts:
    """The counts of one pass: every key at rule version 1 and every audit and validation
    key a warning, unless given."""
    graded = {k: "warning" for k in counts if not k.startswith("worklist.")}
    return Counts(
        counts,
        graded if severity is None else severity,
        {**dict.fromkeys(counts, 1), **(versions or {})},
        sorted(counts),
        list(skipped),
    )


def _store_days(
    ch_client: Any, org: str, namespace: str, today: date, days: dict[int, Counts]
) -> None:
    """One stored row for each day of `days`, keyed by how many days before `today`, as
    the pass that started at three in the morning of that day stores it."""
    rows = []
    for ago, counts in days.items():
        started = datetime(today.year, today.month, today.day, 3, tzinfo=UTC) - timedelta(days=ago)
        rows.append(counts_store.row(org, namespace, int(started.timestamp()), started, counts))
    ch_client.insert(
        "loom.namespace_finding_counts",
        [[row[column] for column in counts_store.COLUMNS] for row in rows],
        column_names=list(counts_store.COLUMNS),
    )


def _shown(day: dict[str, Any]) -> dict[str, Any]:
    """An answered day without the moment its pass started."""
    return {k: v for k, v in day.items() if k != "computed_at"}


async def test_history_answers_the_days_stored_newest_first(org: _Org, ch_client: Any) -> None:
    """Fails when a stored day is missing or out of order, a day with no row is answered,
    a count is compared with a row other than the stored day before it or across a rule
    version, a rule that did not run reads as zero, or `days` answers a day outside the
    window."""
    team = await org.namespace("off")
    today = datetime.now(UTC).date()
    _store_days(
        ch_client,
        org.org,
        team,
        today,
        {
            0: _counted({_A: 12, _V: 1}, versions={_A: 2}),
            # The integrity report did not answer in this pass.
            1: _counted({_A: 10}, versions={_A: 2}, skipped=("validate",)),
            2: _counted({_A: 9, _V: 2}, versions={_A: 2}),
            3: _counted({_A: 4, _V: 0}),
            # No row four and five days ago.
            6: _counted({_A: 1, _V: 0}),
        },
    )
    out = await org.call(HISTORY, namespace=team)

    def at(ago: int, **held: Any) -> dict[str, Any]:
        empty = {"not_run": [], "rules_skipped": [], "rose": [], "rule_changed": []}
        return {"day": str(today - timedelta(days=ago)), "complete": True, **empty, **held}

    assert [_shown(d) for d in out["days"]] == [
        # The integrity check did not run the day before, so its count did not rise.
        at(0, counts={_A: 12, _V: 1}, rose=[_A]),
        at(1, counts={_A: 10}, complete=False, not_run=[_V], rules_skipped=["validate"], rose=[_A]),
        at(2, counts={_A: 9, _V: 2}, rule_changed=[_A], rose=[_V]),
        # Compared with the stored day before it, three days earlier.
        at(3, counts={_A: 4}, rose=[_A]),
        at(6, counts={_A: 1}),
    ]
    assert out["days"][0]["computed_at"].startswith(f"{today}T03:00:00")
    assert (out["window_days"], out["not_shown"]) == (30, [])
    assert [(c["key"], c["severity"], c["rule_version"]) for c in out["codes"]] == [
        (_A, "warning", 2),
        (_V, "warning", 1),
    ]
    assert all(c["meaning"] for c in out["codes"])
    # The curator worker of the server under test is off, or the namespace's mode is.
    assert (out["scheduled"], out["cadence_seconds"]) == (False, settings.curator_cadence_seconds)

    # Two days: today and yesterday, the day before them read as yesterday's base only.
    two = await org.call(HISTORY, namespace=team, days=2)
    assert [_shown(d) for d in two["days"]] == [_shown(d) for d in out["days"][:2]]
    assert two["window_days"] == 2
    assert [c["key"] for c in two["codes"]] == [_A, _V]
    # Another namespace of the org stored nothing.
    other = await org.namespace("off")
    empty = await org.call(HISTORY, namespace=other)
    assert (empty["codes"], empty["days"], empty["not_shown"]) == ([], [], [])


async def test_scheduled_follows_the_curator_mode_and_the_worker_switch(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `scheduled` is true with the curator worker off or the namespace's mode
    off, false with both on, or when the stored days are withheld where it is false."""
    on, off = await org.namespace("findings"), await org.namespace("off")
    today = datetime.now(UTC).date()
    for namespace in (on, off):
        _store_days(ch_client, org.org, namespace, today, {0: _counted({_A: 3})})
    enabled: set[str] = set()
    monkeypatch.setattr(curator_gates, "enabled_worker_names", lambda: enabled)
    answered = {}
    for workers in ((), ("curator",)):
        enabled.clear()
        enabled.update(workers)
        for namespace in (on, off):
            out = await handle_namespace_findings_history(
                NamespaceFindingsHistoryInput(org=org.org, namespace=namespace)
            )
            assert [d.counts for d in out.days] == [{_A: 3}]
            answered[bool(workers), namespace == on] = out.scheduled
    # (the worker is enabled, the mode is on) to `scheduled`.
    assert answered == {
        (False, False): False,
        (False, True): False,
        (True, False): False,
        (True, True): True,
    }


# not a setting: the size of the load test
_DAYS, _CODES, _READERS = 90, 60, 50
# Stored days long before the window, which a read with a day bound leaves alone.
_OLDER = range(125, 390)


async def _timed_history(
    org: _Org, namespace: str, request_id: str
) -> tuple[dict[str, Any], float]:
    """The answer to one call with `days=90` and the milliseconds it took. A call the
    namespace's rate limit refuses waits the time the refusal names and is sent again;
    only the answered call is timed."""
    took = 0.0

    async def send() -> httpx.Response:
        nonlocal took
        started = time.perf_counter()
        response = await org.client.post(
            f"/v1/{HISTORY}",
            json={"org": org.org, "namespace": namespace, "days": _DAYS},
            headers={"Authorization": f"Bearer {org.token}", "X-Request-Id": request_id},
        )
        took = (time.perf_counter() - started) * 1000
        return response

    response = await past_rate_limit(send)
    assert response.status_code == 200, response.text[:300]
    return response.json(), took


def _read_of_every_day(ch_client: Any, org: str, namespace: str, since: datetime) -> int:
    """The rows a read of the namespace with no day bound reads: its stored days in
    every partition, and the rows of other namespaces that share their granules."""
    comment = f"fh-every-day-{uuid.uuid4().hex}"
    ch_client.query(
        "SELECT day, counts FROM loom.namespace_finding_counts FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": namespace},
        settings={"log_comment": comment},
    )
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    ((read_rows,),) = ch_client.query(
        "SELECT read_rows FROM system.query_log "
        "WHERE type = 'QueryFinish' AND event_time >= {since:DateTime} "
        "AND log_comment = {comment:String}",
        parameters={"since": since, "comment": comment},
    ).result_rows
    return int(read_rows)


async def test_ninety_days_for_fifty_parallel_readers_stay_inside_the_budget(
    org: _Org, ch_client: Any
) -> None:
    """A namespace with 90 stored days of 60 codes each, the day before them, and 265
    days long before. One caller at a time answers inside the op's budget. Fifty at
    once wait for a turn in the server's processes and for a core in ClickHouse, so
    their latency and their statements' durations hold the wait and follow the host's
    free cores. What is held for each of the fifty is the processor time ClickHouse
    logs for its statement, which holds no wait: it stays inside the budget. And the
    slowest of them answers no later than fifty such calls made one after another
    would, which a call that held the others up would not.
    Fails when a call fails or answers fewer days, when a call makes more than one
    statement on the table, when a statement's work passes the budget, or when a
    statement reads the namespace's days before the window. Those days are in other
    monthly partitions than the window, so a read that leaves them alone reads at least
    265 rows fewer than a read of the namespace with no day bound, whatever other
    namespaces the table holds."""
    team = await org.namespace("off")
    today = datetime.now(UTC).date()
    keys = [f"audit.code_{n:02d}" for n in range(_CODES - 20)]
    keys += [f"validate.check_{n:02d}" for n in range(15)]
    keys += [f"worklist.kind_{n:02d}" for n in range(5)]
    assert len(keys) == _CODES
    stored = {
        ago: _counted({key: (ago * 7 + n) % 50 for n, key in enumerate(keys)})
        for ago in (*range(_DAYS + 1), *_OLDER)
    }
    _store_days(ch_client, org.org, team, today, stored)
    (since,) = ch_client.query("SELECT now()").result_rows[0]
    since = since.replace(tzinfo=None)

    # Read before and after the calls: a row another namespace stores in between is in
    # the later number, and a version a merge drops in between is in the earlier one.
    every_day = _read_of_every_day(ch_client, org.org, team, since)
    mark = uuid.uuid4().hex[:8]
    await _timed_history(org, team, f"fh-{mark}-warm")  # warm the grant caches
    alone = sorted([(await _timed_history(org, team, f"fh-{mark}-one-{n}"))[1] for n in range(5)])
    requests = [f"fh-{mark}-{n:02d}" for n in range(_READERS)]
    answers = await asyncio.gather(*(_timed_history(org, team, rid) for rid in requests))
    # A call that ran across midnight UTC answers one day fewer.
    whole = _DAYS if datetime.now(UTC).date() == today else _DAYS - 1
    for answer, _ in answers:
        assert len(answer["days"]) >= whole, len(answer["days"])
        assert len(answer["codes"]) == _CODES
    timings = sorted(ms for _, ms in answers)
    p99 = timings[len(timings) * 99 // 100 - 1]
    budget = OP_BUDGETS_P99_MS[HISTORY]
    median = alone[len(alone) // 2]

    ch_client.command("SYSTEM FLUSH LOGS query_log")
    logged = ch_client.query(
        "SELECT splitByChar(' ', log_comment)[2] AS request, count(), max(read_rows), "
        "max(query_duration_ms), "
        "max(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds'])"
        " / 1000 "
        "FROM system.query_log "
        "WHERE type = 'QueryFinish' AND query_kind = 'Select' "
        "AND event_time >= {since:DateTime} "
        "AND has(tables, 'loom.namespace_finding_counts') "
        "AND startsWith(log_comment, {op:String}) AND request IN {requests:Array(String)} "
        "GROUP BY request",
        parameters={"since": since, "op": f"{HISTORY} ", "requests": requests},
    ).result_rows
    print(
        "\nfindings-history-load "
        f"one caller p50={median:.0f}ms; fifty callers "
        f"p50={timings[len(timings) // 2]:.0f}ms p99={p99:.0f}ms max={timings[-1]:.0f}ms, "
        f"statement max={max((ms for *_, ms, _ in logged), default=0)}ms "
        f"cpu max={max((cpu for *_, cpu in logged), default=0):.0f}ms"
    )
    assert budget == 300
    assert median < budget, alone
    assert p99 <= _READERS * median, (timings[-5:], alone)
    assert sorted(request for request, *_ in logged) == requests
    every_day = max(every_day, _read_of_every_day(ch_client, org.org, team, since))
    bound = every_day - len(_OLDER)
    for request, statements, read_rows, _, cpu_ms in logged:
        assert statements == 1, (request, statements)
        assert read_rows <= bound, (request, read_rows, bound)
        # A statement with no processor time logged would pass the budget unmeasured.
        assert 0 < cpu_ms < budget, (request, cpu_ms)


# ---------------------------------------------------------------- the weekly reminder


async def test_the_weekly_task_carries_the_critical_count(
    api: _Api,  # noqa: F811
    ch_client: Any,
    own_passes: Pass,  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a critical audit finding and a validation error of the newest stored
    row do not post the week's task or are missing from it, when a second pass posts
    again, when a token of another organization reads the task, or when a row older than
    two cadences is sent as today's counts instead of as counts that stopped."""
    monkeypatch.setattr(curator_gates, "enabled_worker_names", lambda: {"curator"})
    org, team = api.org, "findings-team"
    inbox = await _reminded(api, team)
    await api.post(
        "namespace.register",
        namespace=team,
        owner_email=OWNER,
        reminder_inbox=inbox,
        curator_mode="findings",
    )
    now = naive_utc_now()
    row = _counted(
        {"audit.exact_key_store": 9000, _A: 4, _V: 3, "validate.aged": 7, "worklist.proposal": 50},
        severity={
            "audit.exact_key_store": "critical",
            _A: "warning",
            _V: "error",
            "validate.aged": "warning",
        },
    )
    _store_days(ch_client, org, team, now.date(), {0: row})
    # The row is fresh at `now`, whatever the hour: its pass started at this moment.
    started = int(now.replace(tzinfo=UTC).timestamp())
    fresh = counts_store.row(org, team, started, now.replace(tzinfo=UTC), row)
    columns = list(counts_store.COLUMNS)
    ch_client.insert(
        "loom.namespace_finding_counts", [[fresh[c] for c in columns]], column_names=columns
    )

    quiet = {"namespaces": 1, "posted": 0, "cancelled": 0, "skipped": 0, "busy": 0, "failed": 0}
    assert await own_passes(now) == {**quiet, "posted": 1}
    listed = await api.post("task.list", namespace=team, inbox=inbox, kinds=[REMINDER_KIND])
    (task,) = listed["tasks"]
    counts = {"audit_critical": 1, "validate_errors": 3, "findings_not_stored": 0}
    assert task["brief"]["waiting"] == {**NOTHING_ELSE, **counts}
    assert task["brief"]["objective"] == (
        f"Waiting in {team}: 1 critical audit finding, 3 validation errors."
    )
    read = await api.post("task.get", namespace=team, task_id=task["task_id"])
    assert read["task"]["brief"]["waiting"] == task["brief"]["waiting"]
    assert await own_passes(now) == quiet

    far = mint_test_token(org=unique_org("findings-far"), namespaces=["*"], roles=["admin"])
    for op, body in (
        ("task.get", {"namespace": team, "task_id": task["task_id"]}),
        ("task.list", {"namespace": team, "inbox": inbox, "kinds": [REMINDER_KIND]}),
    ):
        refused = await api.send(op, far, **body)
        assert refused.status_code in (403, 404), refused.text
        assert "critical" not in refused.text and task["task_id"] not in refused.text

    # The next week the newest row is three cadences old: its counts are not today's.
    later = now + timedelta(days=7)
    cadence = timedelta(seconds=settings.curator_cadence_seconds)
    stale_at = (later - 3 * cadence).replace(tzinfo=UTC)
    stale = counts_store.row(org, team, int(stale_at.timestamp()), stale_at, row)
    ch_client.insert(
        "loom.namespace_finding_counts", [[stale[c] for c in columns]], column_names=columns
    )
    assert await own_passes(later) == {**quiet, "posted": 1, "cancelled": 1}
    listed = await api.post("task.list", namespace=team, inbox=inbox, kinds=[REMINDER_KIND])
    week = reminder_rules.week_key(later)
    (stopped,) = [t for t in listed["tasks"] if t["brief"]["week"] == week]
    assert stopped["brief"]["waiting"] == {**NOTHING_ELSE, "findings_not_stored": 1}
    assert stopped["brief"]["objective"] == (
        f"Waiting in {team}: daily findings are no longer stored."
    )
