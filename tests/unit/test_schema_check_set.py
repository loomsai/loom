"""knowledge.schema_checks.set over an in-memory table: what a definition binds, what a
call refuses, and that a refusal writes nothing. The table holds a sentinel row of
another target from the start, so "writes nothing" is read against a table that takes
writes. The statements run on a server in tests/integration/test_schema_checks.py."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import leases
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_schema_checks import SchemaCheckSetInput, SchemaCheckSetOutput
from server.knowledge.app import schema_checks as app
from server.knowledge.domain import schema_checks as rules
from server.memory.domain.stewardship import ABSENT, Head
from tests.unit.definition_queue_fake import install
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
SHA, OTHER_SHA = "a" * 64, "b" * 64
KEY, URI = "recipes/orders", "wiki://recipes/orders"
OBJECTS = [
    {"database": "sales", "table": "orders", "column": "total", "type": "Float"},
    {"database": "sales", "table": "orders", "column": "id"},
]
BO = principal("admin", subject="Bo@Example.com", service_account=False, namespaces=(NS,))


class _World:
    """The table as a list of rows, read the way the two statements read it, with the
    registrations, heads, fleet, leases and erasure ledger a call consults."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.sources: dict[str, dict[str, Any]] = {
            "warehouse": {"databases": ["sales"], "tombstoned_at": None, "query_log": 1},
            "checks": {"databases": ["sales", "ops"], "tombstoned_at": None, "query_log": 0},
            "gone": {"databases": ["sales"], "tombstoned_at": datetime(2026, 1, 1)},
        }
        self.memory: dict[tuple[str, str], Head] = {("-", KEY): Head(content_sha256=SHA, version=7)}
        self.documents: dict[str, tuple[int, str, str, int]] = {URI: (3, SHA, "-", 1)}
        self.fleet = app.SCHEMA_CHECKS_MIGRATION
        self.busy = False
        self.erasure = False
        self.claims: list[str] = []
        self.askers: list[set[str]] = []
        self.seed("sentinel", at=datetime(2026, 1, 1))

    def seed(self, key: str, *, at: datetime, event: str = "define") -> dict[str, Any]:
        """A stored row of another call: a `define` of the memory `key`."""
        event_id = str(uuid.uuid4())
        row = {
            "org": ORG,
            "namespace": NS,
            "target_kind": "memory",
            "target_key": key,
            "agent": "-",
            "at": at,
            "event": event,
            "event_id": event_id,
            "definition_id": event_id,
            "target_sha256": SHA,
            "target_version": 7,
            "source_name": "warehouse",
            "objects": "[]",
            "actor": "human:ana@example.com",
        }
        self.rows.append(row)
        return row

    async def insert_event(self, row: dict[str, Any], **_: Any) -> None:
        """A row with the table's defaults for the columns its event leaves out."""
        self.calls.append("insert")
        defaults = {"target_sha256": "", "target_version": 0, "source_name": "", "objects": "[]"}
        self.rows.append({**defaults, **row})

    def _definition_events(self, org: str, ns: str) -> dict[tuple[str, str, str], dict[str, Any]]:
        """Each target's newest `define` or `remove` row."""
        newest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in self.rows:
            if (r["org"], r["namespace"]) != (org, ns) or r["event"] not in ("define", "remove"):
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
        return self._definition_events(org, ns).get((kind, key, agent))

    async def attached(self, org: str, ns: str, cap: int, **_: Any) -> list[dict[str, Any]]:
        self.calls.append("attached")
        targets = sorted(
            t for t, r in self._definition_events(org, ns).items() if r["event"] == "define"
        )
        return [{"target_kind": k, "target_key": key, "agent": a} for k, key, a in targets][:cap]

    async def results(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        """No target of this file was run."""
        self.calls.append("result")
        return []

    async def find(self, org: str, ns: str, name: str, **_: Any) -> dict[str, Any] | None:
        self.calls.append("registration")
        return self.sources.get(name) if (org, ns) == (ORG, NS) else None

    async def stewardship_heads(
        self, org: str, ns: str, targets: list[tuple[str, str]]
    ) -> dict[tuple[str, str], Head]:
        self.calls.append("head")
        return {t: self.memory.get(t, ABSENT) for t in targets}

    async def document_heads(
        self, org: str, ns: str, uris: list[str]
    ) -> dict[str, tuple[int, str, str, int]]:
        self.calls.append("head")
        return {u: self.documents[u] for u in uris if u in self.documents}

    def written(self) -> list[dict[str, Any]]:
        """Every row but the sentinel."""
        return self.rows[1:]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    install(monkeypatch)

    async def fleet_at(_ch: object, required: int) -> bool:
        w.calls.append("fleet")
        return w.fleet >= required

    @asynccontextmanager
    async def claim(name: str, **_: Any) -> Any:
        w.claims.append(name)
        w.calls.append("lease")
        yield not w.busy

    async def erasure_since(org: str, ns: str, since_s: int, askers: set[str]) -> bool:
        w.calls.append("erasure")
        w.askers.append(set(askers))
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
    return w


async def _set(key: str = KEY, **fields: Any) -> SchemaCheckSetOutput:
    body = {
        "target_kind": "memory",
        "target_key": key,
        "if_match_sha256": SHA,
        "source": "warehouse",
        "objects": OBJECTS,
        **fields,
    }
    with acting_as(BO):
        return await app.handle_schema_checks_set(
            SchemaCheckSetInput(org=ORG, namespace=NS, **body)
        )


async def _detach(key: str = KEY, **fields: Any) -> SchemaCheckSetOutput:
    return await _set(key, objects=[], if_match_sha256=None, source="", **fields)


async def test_a_stale_hash_is_409_and_writes_nothing(world: _World) -> None:
    """Fails when a check can be attached to content its author did not read, or when
    the refusal does not carry the live hash."""
    with pytest.raises(PreconditionFailedError) as refused:
        await _set(if_match_sha256=OTHER_SHA)
    assert refused.value.message == (
        "the content changed since it was read; read it again and attach the check to what it says"
    )
    assert refused.value.extra == {"current_sha256": SHA}
    assert world.written() == []
    assert (await _set()).changed and len(world.written()) == 1


async def test_one_users_document_is_not_a_target(world: _World) -> None:
    """Fails when a document one user owns takes a check: its refusal reads as for a
    document that does not exist."""
    world.documents["wiki://mine"] = (1, SHA, "u1", 1)
    for uri in ("wiki://mine", "wiki://nowhere"):
        with pytest.raises(NotFoundError) as refused:
            await _set(uri, target_kind="document")
        assert refused.value.message == f"no live document {uri} in team"
    world.documents["wiki://unhashed"] = (1, "", "-", 1)
    with pytest.raises(ValidationError, match="without a content hash takes no check"):
        await _set("wiki://unhashed", target_kind="document")
    assert world.written() == []
    # A document the namespace owns takes one, stored with agent '-' whatever was sent.
    out = await _set(URI, target_kind="document", agent="planner")
    assert out.changed and out.item is not None and out.item.agent == "-"
    assert [(r["target_kind"], r["agent"], r["target_version"]) for r in world.written()] == [
        ("document", "-", 3)
    ]


async def test_a_sensitive_memory_is_not_a_target(world: _World) -> None:
    """Fails when a sensitive memory, one over the size bound, or one user's or one
    session's memory takes a check."""
    world.memory[("-", "secret")] = Head(unavailable="high")
    world.memory[("-", "long")] = Head(unavailable="size")
    with pytest.raises(ValidationError) as refused:
        await _set("secret")
    assert refused.value.message == "a sensitive memory takes no check"
    with pytest.raises(ValidationError, match="a memory over 16384 bytes takes no check"):
        await _set("long")
    with pytest.raises(NotFoundError) as absent:
        await _set("one-users-key")
    assert absent.value.message == "no live memory one-users-key in team"
    assert world.written() == []


async def test_an_equal_definition_writes_no_second_row(world: _World) -> None:
    """Fails when a repeat of a definition, in any order of its objects, appends a row
    or answers another definition than the stored one."""
    first = await _set()
    again = await _set(objects=list(reversed(OBJECTS)))
    assert first.changed and not again.changed
    assert again.item == first.item and len(world.written()) == 1
    # Another source, other objects or other content is a new definition.
    world.sources["warehouse"]["databases"] = ["sales", "ops"]
    changed = await _set(objects=[{"database": "ops", "table": "runs", "column": "id"}])
    assert changed.changed and changed.item is not None and first.item is not None
    assert changed.item.definition_id != first.item.definition_id
    assert [r["event"] for r in world.written()] == ["define", "define"]
    assert world.written()[1]["at"] > world.written()[0]["at"]


async def test_a_check_on_a_missing_target_is_detached(world: _World) -> None:
    """Fails when a detach reads the head, so a check whose target is gone, or whose
    registration was removed, could never be ended."""
    first = await _set()
    del world.memory[("-", KEY)]
    world.sources["warehouse"]["tombstoned_at"] = datetime(2026, 2, 1)
    world.calls.clear()
    out = await _detach()
    assert (out.changed, out.item) == (True, None)
    assert "head" not in world.calls and "registration" not in world.calls
    define, remove = world.written()
    assert first.item is not None and remove["definition_id"] == first.item.definition_id
    assert (remove["event"], remove["event_id"] != remove["definition_id"]) == ("remove", True)
    assert (remove["target_sha256"], remove["source_name"], remove["objects"]) == ("", "", "[]")
    assert remove["at"] > define["at"]


async def test_a_detach_of_nothing_writes_nothing(world: _World) -> None:
    """Fails when a detach of a target with no check, or of one already detached,
    appends a row."""
    assert (await _detach()).model_dump() == {"changed": False, "item": None}
    await _set()
    assert (await _detach()).changed
    assert (await _detach()).model_dump() == {"changed": False, "item": None}
    assert [r["event"] for r in world.written()] == ["define", "remove"]


def _fill(world: _World, checks: int) -> None:
    """Seed attached checks until the namespace holds `checks`, the sentinel included."""
    for i in range(checks - 1):
        world.seed(f"seeded/{i}", at=datetime(2026, 1, 2))


async def test_the_501st_check_is_refused(world: _World) -> None:
    """Fails when a namespace can hold more than 500 attached checks; the 500th is
    accepted, and a detach frees a place."""
    _fill(world, rules.MAX_CHECKS - 1)
    assert (await _set()).changed
    world.memory[("-", "one-more")] = Head(content_sha256=SHA, version=1)
    rows = len(world.rows)
    with pytest.raises(ValidationError) as refused:
        await _set("one-more")
    assert refused.value.message == "team has 500 schema checks; detach one first"
    assert len(world.rows) == rows
    assert (await _detach()).changed
    assert (await _set("one-more")).changed


async def test_changing_an_attached_check_at_the_ceiling_is_accepted(world: _World) -> None:
    """Fails when the ceiling counts a change of an attached check as a new one."""
    _fill(world, rules.MAX_CHECKS - 1)
    assert (await _set()).changed
    world.calls.clear()
    changed = await _set(objects=OBJECTS[:1])
    assert changed.changed and "attached" not in world.calls


async def test_a_busy_namespace_lease_is_503(world: _World) -> None:
    """Fails when two sets of one namespace can interleave their reads and writes."""
    world.busy = True
    with pytest.raises(OverloadedError) as refused:
        await _set()
    assert refused.value.extra["retry_after_s"] == 1
    assert world.claims == ["schema_checks.set/acme/team"]
    # The lease is asked for before any read of the table, so the ceiling and the
    # equal-definition answer are never read outside it.
    assert world.written() == [] and world.calls == ["fleet", "lease"]


async def test_an_older_replica_refuses_the_write(world: _World) -> None:
    """Fails when a set or a detach writes while a live replica predates the table:
    that replica's erasure has no step for the row."""
    await _set()
    world.fleet = app.SCHEMA_CHECKS_MIGRATION - 1
    for call in (_set(objects=OBJECTS[:1]), _detach()):
        with pytest.raises(OverloadedError) as refused:
            await call
        assert refused.value.extra["retry_after_s"] == 30
        assert refused.value.message == (
            "not every replica records schema checks; retry after the rollout"
        )
    assert len(world.written()) == 1


async def test_the_fleet_is_read_again_under_the_lease(world: _World) -> None:
    """Fails when a replica that joined while the call waited for the lease is missed."""
    seen = 0

    async def fleet_at(_ch: object, required: int) -> bool:
        nonlocal seen
        seen += 1
        return seen == 1

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.auth.machines.fleet_at", fleet_at)
        with pytest.raises(OverloadedError):
            await _set()
    assert seen == 2 and world.claims and world.written() == []


async def test_an_erasure_in_flight_refuses_the_write(world: _World) -> None:
    """Fails when a row is written into a namespace, or for a caller, an erasure
    reached since the call began."""
    world.erasure = True
    with pytest.raises(ValidationError) as refused:
        await _set()
    assert refused.value.message == (
        "an erasure reached this namespace or the caller; retry the change"
    )
    assert world.written() == [] and world.askers == [{"Bo@Example.com"}]
    world.erasure = False
    assert (await _set()).changed


async def test_a_registration_of_either_form_is_accepted(world: _World) -> None:
    """Fails when a check can name only a drafting source, or only a source registered
    for schema checks."""
    assert (await _set(source="warehouse")).changed
    world.memory[("-", "other")] = Head(content_sha256=SHA, version=1)
    out = await _set("other", source="checks")
    assert out.changed and out.item is not None and out.item.source == "checks"
    assert [r["source_name"] for r in world.written()] == ["warehouse", "checks"]


async def test_a_removed_registration_is_refused_as_a_source(world: _World) -> None:
    """Fails when a check can name a removed registration, one of another namespace, or
    none."""
    for name in ("gone", "unknown"):
        with pytest.raises(ValidationError) as refused:
            await _set(source=name)
        assert refused.value.message == f"source: {name} is not a registered source of team"
    with pytest.raises(ValidationError, match="^source: a check names a registered source"):
        await _set(source="")
    with pytest.raises(ValidationError, match="^if_match_sha256: a check binds"):
        await _set(if_match_sha256=None)
    with pytest.raises(ValidationError, match=r"^objects\[0\]\.database: ops is not a database"):
        await _set(objects=[{"database": "ops", "table": "runs", "column": "id"}])
    assert world.written() == []


async def test_the_row_carries_the_callers_label_and_asserted(world: _World) -> None:
    """Fails when a row lacks the identity tuple, takes its actor or class from the
    request, or when a read follows the insert."""
    out = await _set(objects=[{**OBJECTS[0], "type": "Nullable(Float64)"}])
    [row] = world.written()
    assert out.item is not None
    assert row == {
        "org": ORG,
        "namespace": NS,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "target_kind": "memory",
        "target_key": KEY,
        "at": row["at"],
        "event": "define",
        "event_id": out.item.definition_id,
        "definition_id": out.item.definition_id,
        "target_sha256": SHA,
        "target_version": 7,
        "source_name": "warehouse",
        "source_id": str(uuid.UUID(int=0)),
        "objects": '[{"database":"sales","table":"orders","column":"total","type":"Float64"}]',
        "actor": "human:bo@example.com",
        "source_class": "asserted",
    }
    assert row["at"].microsecond % 1000 == 0
    assert out.item.model_dump() == {
        "target_kind": "memory",
        "target_key": KEY,
        "agent": "-",
        "source": "warehouse",
        "objects": [{"database": "sales", "table": "orders", "column": "total", "type": "Float64"}],
        "definition_id": row["event_id"],
        "defined_by": "human:bo@example.com",
        "defined_at": row["at"].replace(tzinfo=out.item.defined_at.tzinfo),
        "of_current_content": True,
        "state": "never_run",
        "last_result": None,
    }
    assert world.calls == [
        "fleet",
        "lease",
        "fleet",
        "registration",
        "head",
        "newest",
        "result",
        "attached",
        "erasure",
        "insert",
    ]
    await _detach()
    remove = world.written()[1]
    assert (remove["actor"], remove["source_class"]) == ("human:bo@example.com", "asserted")
    assert (remove["user_id"], remove["session_id"]) == ("-", "-")


async def test_a_row_is_stamped_past_the_targets_newest_when_the_clock_is_behind(
    world: _World,
) -> None:
    """Fails when a replica whose clock is behind writes a row that sorts before the
    one it replaces."""
    ahead = app._now_ms() + timedelta(hours=1)
    world.seed(KEY, at=ahead)
    out = await _set(objects=OBJECTS[:1])
    assert out.changed and world.rows[-1]["at"] == ahead + timedelta(milliseconds=1)
    assert (await _detach()).changed
    assert world.rows[-1]["at"] == ahead + timedelta(milliseconds=2)


def test_the_fleet_gate_names_this_migration() -> None:
    """Fails when the table's migration is renumbered and the gate still opens at the
    old number."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [made] = [
        p.name for p in migrations.glob("*.sql") if "knowledge_schema_checks" in p.read_text()
    ]
    assert made == f"{app.SCHEMA_CHECKS_MIGRATION}_knowledge_schema_checks.sql"
