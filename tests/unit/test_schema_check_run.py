"""knowledge.schema_checks.run, and the reads once results exist, over an in-memory
table read the way the statements read it. The source is a scripted client behind the
real read, and time goes through `naive_utc_now`. The table holds a sentinel row of
another target from the start, so "writes nothing" is read against a table that takes
writes. A real source answers in tests/integration/test_schema_check_runs.py."""

from __future__ import annotations

import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import leases
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.knowledge.api.models_schema_checks import (
    SchemaCheckGetInput,
    SchemaCheckGetOutput,
    SchemaCheckListInput,
    SchemaCheckListOutput,
    SchemaCheckRunInput,
    SchemaCheckRunOutput,
    SchemaCheckSetInput,
    SchemaCheckSetOutput,
)
from server.knowledge.app import schema_checks as app
from server.knowledge.domain import schema_checks as rules
from server.knowledge.store import query_history_remote
from server.memory.domain.stewardship import ABSENT, Head
from server.operations.base import Role
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.tracker.domain.source_circuit import SourceCircuit
from tests.unit.definition_queue_fake import install
from tests.unit.principals import acting_as, principal
from tests.unit.schema_check_source_fake import ScriptedSource

ORG, NS = "acme", "team"
SHA, OTHER_SHA = "a" * 64, "b" * 64
KEY, URI = "recipes/orders", "wiki://recipes/orders"
OBJECTS = [
    {"database": "sales", "table": "orders", "column": "id", "type": ""},
    {"database": "sales", "table": "orders", "column": "total", "type": "Float"},
]
HELD = {("sales", "orders", "id"): "UInt64", ("sales", "orders", "total"): "Float64"}
T0 = datetime(2026, 1, 1)
ZERO = str(uuid.UUID(int=0))
RUNNER = principal("writer", subject="Rui@Example.com", service_account=False, namespaces=(NS,))
ADMIN = principal("admin", subject="Bo@Example.com", service_account=False, namespaces=(NS,))


class _World:
    """The table as a list of rows, read the way the statements read it, with the
    registrations, heads, fleet, claims, erasure ledger and clock a call consults."""

    def __init__(self, source: ScriptedSource) -> None:
        self.rows: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.source = source
        self.sources: dict[str, dict[str, Any]] = {"warehouse": self.registration()}
        self.memory: dict[tuple[str, str], Head] = {("-", KEY): Head(content_sha256=SHA, version=7)}
        self.documents: dict[str, tuple[int, str, str, int]] = {URI: (3, SHA, "-", 1)}
        self.fleet = app.SCHEMA_CHECKS_MIGRATION
        self.busy = False
        self.erasure = False
        self.trailing = False
        self.insert_error: Exception | None = None
        self.claims: list[tuple[str, float]] = []
        self.now = T0 + timedelta(hours=1)
        self.define("sentinel")

    def registration(self, databases: tuple[str, ...] = ("sales",)) -> dict[str, Any]:
        return {
            "name": "warehouse",
            "source_id": str(uuid.uuid4()),
            "host": "db.internal.example",
            "port": 9440,
            "user": "reader_account",
            "databases": list(databases),
            "tombstoned_at": None,
            "query_log": 0,
        }

    def _append(self, key: str, kind: str, event: str, at: datetime, **columns: Any) -> Any:
        row = {
            "org": ORG,
            "namespace": NS,
            "target_kind": kind,
            "target_key": key,
            "agent": "-",
            "at": at,
            "event": event,
            "event_id": str(uuid.uuid4()),
            "target_sha256": "",
            "target_version": 0,
            "source_name": "",
            "source_id": ZERO,
            "objects": "[]",
            "outcome": "",
            "reason": "",
            "ok_count": 0,
            "evidence": "[]",
            "actor": "human:ana@example.com",
            **columns,
        }
        row.setdefault("definition_id", row["event_id"])
        self.rows.append(row)
        return row

    def define(
        self, key: str = KEY, *, kind: str = "memory", sha: str = SHA, at: datetime = T0
    ) -> dict[str, Any]:
        """A stored definition of the target, written for the content `sha`."""
        return self._append(
            key,
            kind,
            "define",
            at,
            target_sha256=sha,
            target_version=7,
            source_name="warehouse",
            objects=json.dumps(OBJECTS, separators=(",", ":")),
        )

    def result(
        self, definition: dict[str, Any], *, at: datetime, outcome: str = "passed", **columns: Any
    ) -> dict[str, Any]:
        """A stored result of `definition`, of the content it was written for."""
        return self._append(
            definition["target_key"],
            definition["target_kind"],
            "result",
            at,
            definition_id=definition["definition_id"],
            target_sha256=definition["target_sha256"],
            target_version=7,
            source_name="warehouse",
            outcome=outcome,
            **columns,
        )

    def written(self) -> list[dict[str, Any]]:
        """Every row a handler inserted."""
        return [r for r in self.rows if r.get("inserted")]

    async def insert_event(self, row: dict[str, Any], **_: Any) -> None:
        self.calls.append("insert")
        if self.insert_error is not None:
            raise self.insert_error
        defaults = {"objects": "[]", "outcome": "", "reason": "", "ok_count": 0, "evidence": "[]"}
        self.rows.append({**defaults, **row, "inserted": True})

    def _of(self, org: str, ns: str, events: tuple[str, ...]) -> dict[Any, dict[str, Any]]:
        """Each target's newest row among `events`."""
        newest: dict[Any, dict[str, Any]] = {}
        for r in self.rows:
            if (r["org"], r["namespace"]) != (org, ns) or r["event"] not in events:
                continue
            target = (r["target_kind"], r["target_key"], r["agent"])
            held = newest.get(target)
            if held is None or (r["at"], r["event_id"]) > (held["at"], held["event_id"]):
                newest[target] = r
        return newest

    async def newest_definition_event(
        self, org: str, ns: str, kind: str, key: str, agent: str, **_: Any
    ) -> dict[str, Any] | None:
        self.calls.append("newest")
        return self._of(org, ns, ("define", "remove")).get((kind, key, agent))

    async def results(
        self,
        org: str,
        ns: str,
        kind: str,
        key: str,
        agent: str,
        *,
        before: datetime | None,
        limit: int,
        **_: Any,
    ) -> list[dict[str, Any]]:
        self.calls.append("results")
        rows = [
            r
            for r in self.rows
            if (r["org"], r["namespace"], r["target_kind"], r["target_key"], r["agent"])
            == (org, ns, kind, key, agent)
            and r["event"] == "result"
            and (before is None or r["at"] < before)
        ]
        rows.sort(key=lambda r: (r["at"], r["event_id"]), reverse=True)
        return rows[:limit]

    async def attached(self, org: str, ns: str, cap: int, **_: Any) -> list[dict[str, Any]]:
        self.calls.append("attached")
        results = self._of(org, ns, ("result",))
        out = []
        for target, d in sorted(self._of(org, ns, ("define", "remove")).items()):
            if d["event"] != "define":
                continue
            r = results.get(target)
            out.append(
                {
                    "target_kind": target[0],
                    "target_key": target[1],
                    "agent": target[2],
                    "d": (
                        d["event"],
                        d["event_id"],
                        d["at"],
                        d["target_sha256"],
                        d["target_version"],
                        d["source_name"],
                    ),
                    "r": (
                        r["event_id"],
                        r["at"],
                        r["definition_id"],
                        r["target_sha256"],
                        r["outcome"],
                        r["reason"],
                    )
                    if r is not None
                    else (ZERO, datetime(1970, 1, 1), ZERO, "", "", ""),
                }
            )
        return out[:cap]

    async def find(self, org: str, ns: str, name: str, **_: Any) -> dict[str, Any] | None:
        self.calls.append("registration")
        return self.sources.get(name) if (org, ns) == (ORG, NS) else None

    async def stewardship_heads(
        self, org: str, ns: str, targets: list[tuple[str, str]]
    ) -> dict[tuple[str, str], Head]:
        self.calls.append("head")
        if self.trailing:
            raise OverloadedError("a memory changed while its state was read; retry")
        return {t: self.memory.get(t, ABSENT) for t in targets}

    async def document_heads(
        self, org: str, ns: str, uris: list[str]
    ) -> dict[str, tuple[int, str, str, int]]:
        self.calls.append("head")
        return {u: self.documents[u] for u in uris if u in self.documents}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World(ScriptedSource(HELD).install(monkeypatch))
    install(monkeypatch)

    async def fleet_at(_ch: object, required: int) -> bool:
        w.calls.append("fleet")
        return w.fleet >= required

    @asynccontextmanager
    async def claim(name: str, *, ttl_s: float, **_: Any) -> Any:
        w.claims.append((name, ttl_s))
        w.calls.append("lease")
        yield not w.busy

    async def erasure_since(org: str, ns: str, since_s: int, askers: set[str]) -> bool:
        w.calls.append("erasure")
        return w.erasure

    for name in ("insert_event", "newest_definition_event", "attached", "results"):
        monkeypatch.setattr(app.store, name, getattr(w, name))
    monkeypatch.setattr(app.registrations, "find", w.find)
    monkeypatch.setattr(app, "stewardship_heads", w.stewardship_heads)
    monkeypatch.setattr(app.document_reads, "document_heads", w.document_heads)
    monkeypatch.setattr(app, "get_client", lambda: object())
    monkeypatch.setattr("server.auth.machines.fleet_at", fleet_at)
    monkeypatch.setattr(leases, "holding", claim)
    monkeypatch.setattr(app, "erasure_since", erasure_since)
    monkeypatch.setattr(app, "naive_utc_now", lambda: w.now)
    return w


def _address(key: str, kind: str) -> dict[str, str]:
    return {"org": ORG, "namespace": NS, "target_kind": kind, "target_key": key}


async def _run(key: str = KEY, kind: str = "memory") -> SchemaCheckRunOutput:
    with acting_as(RUNNER):
        return await app.handle_schema_checks_run(SchemaCheckRunInput(**_address(key, kind)))


async def _get(key: str = KEY, kind: str = "memory", **fields: Any) -> SchemaCheckGetOutput:
    with acting_as(RUNNER):
        return await app.handle_schema_checks_get(
            SchemaCheckGetInput(**_address(key, kind), **fields)
        )


async def _list(*state: str) -> SchemaCheckListOutput:
    with acting_as(RUNNER):
        return await app.handle_schema_checks_list(
            SchemaCheckListInput(org=ORG, namespace=NS, state=list(state))
        )


async def _set(sha: str = SHA, objects: list[dict[str, str]] | None = None) -> SchemaCheckSetOutput:
    body = {"if_match_sha256": sha, "source": "warehouse", "objects": objects or OBJECTS}
    with acting_as(ADMIN):
        return await app.handle_schema_checks_set(
            SchemaCheckSetInput(**_address(KEY, "memory"), **body)
        )


async def test_a_run_with_no_check_is_422(world: _World) -> None:
    """Fails when a target with no check, or a detached one, is run or answers a
    result."""
    message = (
        "recipes/orders has no schema check; a namespace admin attaches one with "
        "knowledge.schema_checks.set"
    )
    with pytest.raises(ValidationError) as refused:
        await _run()
    assert refused.value.message == message
    world._append(KEY, "memory", "remove", T0 + timedelta(seconds=1), definition_id=ZERO)
    world.define(at=T0 - timedelta(days=1))
    with pytest.raises(ValidationError) as refused:
        await _run()
    assert refused.value.message == message
    with pytest.raises(ValidationError, match="^target_key: a memory target names its key$"):
        await _run("")
    assert world.written() == [] and world.source.connections == 0
    assert "lease" not in world.calls


async def test_a_run_of_an_out_of_date_definition_is_409_and_writes_nothing(
    world: _World,
) -> None:
    """Fails when a check written for earlier content, or for a target that is gone,
    is run against the source, or when the refusal carries a hash."""
    world.define(sha=OTHER_SHA)
    with pytest.raises(PreconditionFailedError) as refused:
        await _run()
    assert refused.value.message == (
        "the check is attached to earlier content; a namespace admin attaches it to the "
        "current content"
    )
    assert refused.value.extra == {"current_sha256": ""}
    world.define("deleted")
    world.define("wiki://hers", kind="document")
    world.documents["wiki://hers"] = (3, SHA, "u1", 1)
    for key, kind in (("deleted", "memory"), ("wiki://hers", "document")):
        with pytest.raises(PreconditionFailedError) as refused:
            await _run(key, kind)
        assert refused.value.message == (
            "the checked item has no content to check; a namespace admin detaches the check "
            "or restores the item"
        )
        assert refused.value.extra == {"current_sha256": ""}
    assert world.written() == [] and world.source.connections == 0
    # The table takes a write: the same run of current content stores its result.
    world.memory[("-", KEY)] = Head(content_sha256=OTHER_SHA, version=8)
    assert (await _run()).result.outcome == "passed" and len(world.written()) == 1


async def test_a_run_inside_10_seconds_is_503_with_the_seconds_to_wait(world: _World) -> None:
    """Three seconds after a result the answer names seven: fails when the source is
    contacted or a row written inside the interval, or the run is still refused at ten
    seconds."""
    definition = world.define()
    world.result(definition, at=world.now - timedelta(seconds=3))
    with pytest.raises(OverloadedError) as refused:
        await _run()
    assert refused.value.message == "this check ran a moment ago; run it again in 7 seconds"
    assert refused.value.extra == {"retry_after_s": 7}
    assert world.written() == [] and world.source.connections == 0
    assert "registration" not in world.calls
    # A fraction of a second rounds up, and a result stamped ahead of this replica's
    # clock waits the whole interval and no longer.
    for age, wait in ((9.5, 1), (0.0, 10), (-30.0, 10)):
        world.now = world.rows[-1]["at"] + timedelta(seconds=age)
        with pytest.raises(OverloadedError) as refused:
            await _run()
        assert refused.value.extra == {"retry_after_s": wait}
    world.now = world.rows[-1]["at"] + timedelta(seconds=10)
    out = await _run()
    assert out.result.outcome == "passed" and len(world.written()) == 1


async def test_a_busy_target_lease_is_503(world: _World) -> None:
    """Fails when two runs of one target can both reach the source, or the claim's
    work share does not cover the source deadline and Loom's own statements."""
    world.define()
    world.busy = True
    with pytest.raises(OverloadedError) as refused:
        await _run()
    assert refused.value.message == "this check is running; retry"
    assert refused.value.extra == {"retry_after_s": 1}
    [(name, ttl_s)] = world.claims
    assert name == rules.run_claim_name(ORG, NS, ("memory", KEY, "-"))
    assert ttl_s == leases.claim_ttl_s(30 + 15) == 112.5
    assert world.written() == [] and world.source.connections == 0
    assert "results" not in world.calls and "registration" not in world.calls


async def test_an_older_replica_refuses_the_run(world: _World) -> None:
    """Fails when a result is written while a live replica predates the table, whose
    erasure has no step for the row; the fleet is read before anything stored."""
    world.fleet = app.SCHEMA_CHECKS_MIGRATION - 1
    for key in (KEY, "no-check"):
        with pytest.raises(OverloadedError) as refused:
            await _run(key)
        assert refused.value.extra == {"retry_after_s": 30}
    assert world.calls == ["fleet", "fleet"] and world.written() == []


async def test_an_erasure_in_flight_refuses_the_result(world: _World) -> None:
    """Fails when a result is written into a namespace, or for a runner, an erasure
    reached since the run began."""
    world.define()
    world.erasure = True
    with pytest.raises(ValidationError) as refused:
        await _run()
    assert refused.value.message == (
        "an erasure reached this namespace or the caller; retry the check"
    )
    assert world.written() == [] and world.calls[-1] == "erasure"
    world.erasure = False
    assert (await _run()).result.outcome == "passed"


async def test_a_failed_insert_stores_nothing_and_is_not_passed(world: _World) -> None:
    """Fails when a run whose row was not stored answers a result."""
    world.define()
    world.insert_error = RuntimeError("the insert was refused")
    with pytest.raises(RuntimeError, match="the insert was refused"):
        await _run()
    assert world.written() == []
    assert (await _get()).item.state == "never_run"  # type: ignore[union-attr]


async def test_a_tripped_breaker_of_the_drafting_worker_changes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open circuit for the registration in the drafting worker's process state:
    fails when the run skips the source or changes the circuit."""
    world.define()
    source_id = world.sources["warehouse"]["source_id"]
    circuit = SourceCircuit(state="OPEN", consecutive_failures=9, opened_at=1e18)
    query_history_remote._BREAKERS.put(source_id, circuit)
    assert not circuit.allow()
    out = await _run()
    assert out.result.outcome == "passed" and world.source.connections == 1
    assert (circuit.state, circuit.consecutive_failures) == ("OPEN", 9)
    assert len(query_history_remote._BREAKERS) == 1
    assert query_history_remote._BREAKERS.get(source_id) is circuit


async def test_no_driver_text_reaches_the_row_the_answer_or_the_log(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """The source fails with a host and an account in its message: fails when either
    is in the stored row, the answer or the captured log."""
    world.define()
    secrets = ("db.internal.example", "reader_account", "Authentication failed")
    for stage, reason in (
        ("connect", "access_refused"),
        ("grants", "grants_unreadable"),
        ("columns", "source_unavailable"),
    ):
        world.source.fail = {
            stage: DatabaseError(
                "Code: 516. DB::Exception: reader_account: Authentication failed "
                "(for url https://db.internal.example:9440)"
            )
        }
        world.now += timedelta(seconds=10)
        with caplog.at_level(logging.DEBUG):
            out = await _run()
        assert (out.result.outcome, out.result.reason) == ("unable", reason)
        texts = (json.dumps(world.rows[-1], default=str), out.model_dump_json(), caplog.text)
        for secret in secrets:
            assert all(secret not in text for text in texts), (stage, secret)
    assert len(world.written()) == 3


async def test_a_result_row_holds_every_field(world: _World) -> None:
    """Fails when a result lacks the identity tuple, takes its actor from anything but
    the caller's label, is not `derived`, or when a read follows the insert."""
    definition = world.define()
    world.source.columns[("sales", "orders", "total")] = "String"
    out = await _run()
    [row] = world.written()
    finding = {
        "database": "sales",
        "table": "orders",
        "column": "total",
        "finding": "type_changed",
        "expected": "Float",
        "live_type": "String",
    }
    assert row == {
        "org": ORG,
        "namespace": NS,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "target_kind": "memory",
        "target_key": KEY,
        "at": world.now,
        "event": "result",
        "event_id": out.result.result_id,
        "definition_id": definition["definition_id"],
        "target_sha256": SHA,
        "target_version": 7,
        "source_name": "warehouse",
        "source_id": world.sources["warehouse"]["source_id"],
        "objects": "[]",
        "outcome": "drift",
        "reason": "",
        "ok_count": 1,
        "evidence": json.dumps([finding], separators=(",", ":")),
        "actor": "human:rui@example.com",
        "source_class": "derived",
        "inserted": True,
    }
    assert uuid.UUID(row["event_id"]).version == 4 and row["event_id"] != row["definition_id"]
    result = out.result.model_dump(mode="json")
    assert result == {
        "result_id": row["event_id"],
        "definition_id": definition["definition_id"],
        "source": "warehouse",
        "source_id": world.sources["warehouse"]["source_id"],
        "outcome": "drift",
        "reason": None,
        "checked_at": "2026-01-01T01:00:00Z",
        "checked_by": "human:rui@example.com",
        "of_current_content": True,
        "of_current_definition": True,
        "target_version": 7,
        "target_version_text": "7",
        "ok_count": 1,
        "findings": [finding],
    }
    item = out.item.model_dump(mode="json")
    assert (item["state"], item["of_current_content"]) == ("drift", True)
    assert item["objects"] == OBJECTS and item["defined_by"] == "human:ana@example.com"
    assert item["last_result"] == {
        "result_id": row["event_id"],
        "outcome": "drift",
        "reason": None,
        "checked_at": "2026-01-01T01:00:00Z",
        "of_current_content": True,
        "of_current_definition": True,
    }
    assert SHA not in out.model_dump_json()
    assert world.calls == [
        "fleet",
        "newest",
        "head",
        "lease",
        "results",
        "registration",
        "erasure",
        "insert",
    ]
    # The stored row reads back as the answer said.
    got = await _get()
    assert got.results == [out.result] and got.item == out.item and got.next_before is None


async def test_a_result_is_stamped_past_the_targets_newest_result(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a replica whose clock is behind stores a result that sorts before
    the one it follows. The interval is off, as it refuses such a run first."""
    monkeypatch.setattr(rules, "MIN_RUN_INTERVAL_S", 0)
    definition = world.define()
    ahead = world.now + timedelta(minutes=5)
    world.result(definition, at=ahead)
    await _run()
    assert world.rows[-1]["at"] == ahead + timedelta(milliseconds=1)
    await _run()
    assert world.rows[-1]["at"] == ahead + timedelta(milliseconds=2)


async def test_no_live_registration_is_source_removed_and_nothing_is_contacted(
    world: _World,
) -> None:
    """Fails when a run whose registration was removed contacts a source, reads as
    drift, or stores an id of a registration."""
    world.define()
    world.sources["warehouse"]["tombstoned_at"] = T0
    out = await _run()
    assert (out.result.outcome, out.result.reason) == ("unable", "source_removed")
    assert (out.result.source, out.result.source_id) == ("warehouse", "")
    assert (out.result.findings, out.result.ok_count) == ([], 0)
    assert world.rows[-1]["source_id"] == ZERO and world.rows[-1]["evidence"] == "[]"
    assert (world.source.connections, world.source.sent) == (0, [])
    world.sources.clear()
    world.now += timedelta(seconds=10)
    assert (await _run()).result.reason == "source_removed"
    assert world.source.connections == 0 and (await _get()).item.state == "unable"  # type: ignore[union-attr]


async def test_a_registration_added_again_under_the_name_is_used(world: _World) -> None:
    """Fails when a registration removed and added again under its name is not the one
    a run uses, or the result does not hold its id."""
    world.define()
    first = await _run()
    again = world.registration(("sales", "ops"))
    world.sources["warehouse"] = again
    world.now += timedelta(seconds=10)
    second = await _run()
    assert second.result.outcome == "passed"
    assert second.result.source_id == again["source_id"] != first.result.source_id
    assert world.source.registrations[-1] is not None
    assert world.source.registrations[-1]["source_id"] == again["source_id"]
    assert second.result.definition_id == first.result.definition_id


async def test_a_result_of_earlier_content_or_definition_is_history(world: _World) -> None:
    """Fails when a result of earlier content, or of an earlier definition of the same
    content, reads as the state."""
    world.define()
    passed = (await _run()).result
    assert (await _get()).item.state == "passed"  # type: ignore[union-attr]
    # The same content under a changed definition: the result is history.
    changed = await _set(objects=OBJECTS[:1])
    assert changed.changed and changed.item is not None
    assert changed.item.state == "never_run" and changed.item.of_current_content
    last = changed.item.last_result
    assert last is not None and last.result_id == passed.result_id
    assert (last.of_current_content, last.of_current_definition) == (True, False)
    # An unchanged definition answers the state it has.
    world.now += timedelta(seconds=10)
    again = (await _run()).result
    same = await _set(objects=OBJECTS[:1])
    assert not same.changed and same.item is not None and same.item.state == "passed"
    # The content changes: out_of_date, then a definition of the new content.
    world.memory[("-", KEY)] = Head(content_sha256=OTHER_SHA, version=8)
    stale = (await _get()).item
    assert stale is not None and (stale.state, stale.of_current_content) == ("out_of_date", False)
    assert stale.last_result is not None and not stale.last_result.of_current_content
    rebound = await _set(sha=OTHER_SHA, objects=OBJECTS[:1])
    assert rebound.item is not None and rebound.item.state == "never_run"
    got = await _get()
    assert got.item is not None and got.item.state == "never_run"
    assert [(r.result_id, r.of_current_content, r.of_current_definition) for r in got.results] == [
        (again.result_id, False, False),
        (passed.result_id, False, False),
    ]
    [listed] = [i for i in (await _list()).items if i.target_key == KEY]
    assert listed.state == "never_run" and listed.last_result == got.item.last_result


async def test_get_pages_results_with_before_and_limit(world: _World) -> None:
    """45 results in pages of 20: fails when a result is served twice or skipped, when
    `next_before` is set on the last page, when the state follows the page, or when a
    result with a finding this build does not know is served or fails the call."""
    definition = world.define()
    stored = [
        world.result(
            definition,
            at=T0 + timedelta(seconds=10 * i, milliseconds=i),
            outcome="drift" if i == 44 else "passed",
        )
        for i in range(45)
    ]
    seen: list[str] = []
    before = None
    sizes = []
    for _ in range(3):
        page = await _get(before=before, limit=20)
        assert page.item is not None and page.item.state == "drift"
        assert page.item.last_result is not None
        assert page.item.last_result.result_id == stored[-1]["event_id"]
        seen += [r.result_id for r in page.results]
        sizes.append(len(page.results))
        before = page.next_before
    assert sizes == [20, 20, 5] and before is None
    assert seen == [r["event_id"] for r in reversed(stored)]
    exact = await _get(limit=45)
    assert len(exact.results) == 45 and exact.next_before is None
    assert (await _get(limit=44)).next_before == exact.results[43].checked_at
    # A result that holds a finding a later build wrote is left out, and the call answers.
    later = [{"database": "sales", "table": "orders", "column": "total", "finding": "view_changed"}]
    unread = world.result(
        definition, at=T0 + timedelta(hours=1), outcome="drift", evidence=json.dumps(later)
    )
    newest = await _get(limit=2)
    assert [r.result_id for r in newest.results] == [stored[-1]["event_id"]]
    assert newest.next_before == newest.results[0].checked_at
    assert newest.item is not None and newest.item.last_result is not None
    assert newest.item.last_result.result_id == unread["event_id"]
    # A detached check serves no result; the rows stay stored.
    world._append(KEY, "memory", "remove", T0 + timedelta(days=1), definition_id=ZERO)
    assert await _get() == SchemaCheckGetOutput(
        found=False, item=None, results=[], next_before=None
    )
    assert len([r for r in world.rows if r["event"] == "result"]) == 46
    with pytest.raises(ValueError, match="limit"):
        SchemaCheckGetInput(**_address(KEY, "memory"), limit=101)


async def test_a_list_item_carries_last_result_without_findings(world: _World) -> None:
    """Fails when a list item carries findings, lacks its newest result, or the counts
    miss the states a result gives."""
    world.define()
    world.source.columns.pop(("sales", "orders", "total"))
    drift = (await _run()).result
    assert drift.findings and drift.outcome == "drift"
    world.define("wiki://recipes/orders", kind="document")
    world.define("never")
    world.memory[("-", "never")] = Head(content_sha256=SHA, version=1)
    world.result(world.define("refused"), at=T0, outcome="unable", reason="access_refused")
    world.memory[("-", "refused")] = Head(content_sha256=SHA, version=1)
    world.result(world.define("newer-build"), at=T0, outcome="skipped")
    world.memory[("-", "newer-build")] = Head(content_sha256=SHA, version=1)
    out = await _list()
    by_key = {i.target_key: i for i in out.items}
    assert {k: i.state for k, i in by_key.items()} == {
        KEY: "drift",
        "wiki://recipes/orders": "never_run",
        "never": "never_run",
        "refused": "unable",
        "newer-build": "never_run",
        "sentinel": "missing",
    }
    assert out.counts.by_state == {"drift": 1, "never_run": 3, "unable": 1, "missing": 1}
    listed = by_key[KEY].model_dump(mode="json")
    assert listed["last_result"] == {
        "result_id": drift.result_id,
        "outcome": "drift",
        "reason": None,
        "checked_at": "2026-01-01T01:00:00Z",
        "of_current_content": True,
        "of_current_definition": True,
    }
    assert "findings" not in json.dumps(listed) and "total" not in json.dumps(listed)
    assert by_key["refused"].last_result.reason == "access_refused"  # type: ignore[union-attr]
    assert by_key["never"].last_result is None and by_key["newer-build"].last_result is None
    assert [i.target_key for i in (await _list("drift", "unable")).items] == [KEY, "refused"]


async def test_a_run_writes_one_row_and_nothing_else(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run inserts anything but its one result row, or builds a model
    client."""
    from server.llm import client as llm_client

    built: list[object] = []
    monkeypatch.setattr(llm_client, "get_llm_client", lambda *a, **k: built.append(a))
    world.define()
    before = len(world.rows)
    await _run()
    assert world.calls.count("insert") == 1 and len(world.rows) == before + 1
    assert world.rows[-1]["event"] == "result" and built == []
    assert world.memory == {("-", KEY): Head(content_sha256=SHA, version=7)}


async def test_set_run_and_list_answer_503_while_clickhouse_trails_the_postgres_authority(
    world: _World,
) -> None:
    """The head read raises as it does while ClickHouse trails: fails when any of the
    three answers a state or writes a row."""
    world.define()
    world.trailing = True
    for call in (_set(), _run(), _list(), _get()):
        with pytest.raises(OverloadedError):
            await call
    assert world.written() == [] and world.source.connections == 0


def test_the_run_is_a_writer_op_that_is_not_audited() -> None:
    """Fails when the op is missing from the registry, is open to a viewer, is audited
    or idempotent, or its client timeout or budget is under what a run can take."""
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["knowledge.schema_checks.run"]
    assert (op.required_role, op.maturity) == (Role.WRITER, "experimental")
    assert (op.idempotent, op.audit, op.read_only) == (False, False, False)
    assert op.client_timeout_s == 135
    assert OP_BUDGETS_P99_MS["knowledge.schema_checks.run"] == 32000
    assert rules.MIN_RUN_INTERVAL_S == 10
