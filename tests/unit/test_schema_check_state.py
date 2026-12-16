"""knowledge.schema_checks.get and knowledge.schema_checks.list over an in-memory
table read the way the two statements read it: the state a read derives, what an
answer carries and what it never does. The namespace statement itself runs on
clickhouse-local at the end of the file, and both run on a server in
tests/integration/test_schema_checks.py."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.errors import LoomServerError, OverloadedError, ValidationError
from server.knowledge.api.models_schema_checks import (
    SchemaCheckGetInput,
    SchemaCheckGetOutput,
    SchemaCheckListInput,
    SchemaCheckListOutput,
)
from server.knowledge.app import schema_checks as app
from server.knowledge.domain import schema_checks as rules
from server.knowledge.store import schema_checks as store
from server.memory.domain.stewardship import ABSENT, Head
from server.settings.catalog import OP_BUDGETS_P99_MS
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
SHA, OTHER_SHA = "a" * 64, "b" * 64
KEY, URI = "recipes/orders", "wiki://recipes/orders"
OBJECTS = [
    {"database": "sales", "table": "orders", "column": "id", "type": ""},
    {"database": "sales", "table": "orders", "column": "total", "type": "Float"},
]
T0 = datetime(2026, 1, 1)
VIEWER = principal("viewer", namespaces=(NS,))
_HASH = re.compile(r"[0-9a-f]{64}")


class _World:
    """The table as a list of rows, read the way the two statements read it, with the
    heads a read consults and a registration no read may reach."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.registration = {
            "name": "warehouse",
            "host": "db.internal.example",
            "port": 9440,
            "user": "reader_account",
            "source_id": str(uuid.uuid4()),
        }
        self.memory: dict[tuple[str, str], Head] = {("-", KEY): Head(content_sha256=SHA, version=7)}
        self.documents: dict[str, tuple[int, str, str, int]] = {URI: (3, SHA, "-", 1)}
        self.trailing = False

    def seed(
        self,
        key: str = KEY,
        *,
        kind: str = "memory",
        agent: str = "-",
        event: str = "define",
        at: datetime = T0,
        sha: str = SHA,
    ) -> dict[str, Any]:
        """A stored row of the target. A `define` row is its own event."""
        event_id = str(uuid.UUID(int=len(self.rows) + 1))
        row = {
            "org": ORG,
            "namespace": NS,
            "target_kind": kind,
            "target_key": key,
            "agent": agent,
            "at": at,
            "event": event,
            "event_id": event_id,
            "definition_id": event_id,
            "target_sha256": sha if event == "define" else "",
            "target_version": 7 if event == "define" else 0,
            "source_name": "warehouse" if event == "define" else "",
            "objects": json.dumps(OBJECTS, separators=(",", ":")) if event == "define" else "[]",
            "actor": "human:ana@example.com",
        }
        self.rows.append(row)
        return row

    def _newest(self, org: str, ns: str) -> dict[tuple[str, str, str], dict[str, Any]]:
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
        return self._newest(org, ns).get((kind, key, agent))

    async def attached(self, org: str, ns: str, cap: int, **_: Any) -> list[dict[str, Any]]:
        """The namespace statement's rows: the target and `d`, its newest definition."""
        self.calls.append("attached")
        out = [
            {
                "target_kind": kind,
                "target_key": key,
                "agent": agent,
                "d": (
                    r["event"],
                    uuid.UUID(r["event_id"]),
                    r["at"],
                    r["target_sha256"],
                    r["target_version"],
                    r["source_name"],
                ),
                # No target of this file was run: the statement's default tuple.
                "r": (uuid.UUID(int=0), datetime(1970, 1, 1), uuid.UUID(int=0), "", "", ""),
            }
            for (kind, key, agent), r in sorted(self._newest(org, ns).items())
            if r["event"] == "define"
        ]
        return out[:cap]

    async def results(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        self.calls.append("results")
        return []

    async def find(self, *_: Any, **__: Any) -> dict[str, Any]:
        self.calls.append("registration")
        return self.registration

    async def stewardship_heads(
        self, org: str, ns: str, targets: list[tuple[str, str]]
    ) -> dict[tuple[str, str], Head]:
        self.calls.append("memory heads")
        if self.trailing:
            raise OverloadedError("a memory changed while its state was read; retry")
        return {t: self.memory.get(t, ABSENT) for t in targets}

    async def document_heads(
        self, org: str, ns: str, uris: list[str]
    ) -> dict[str, tuple[int, str, str, int]]:
        self.calls.append("document heads")
        return {u: self.documents[u] for u in uris if u in self.documents}

    def heads_read(self) -> list[str]:
        return [c for c in self.calls if c.endswith("heads")]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    for name in ("newest_definition_event", "attached", "results"):
        monkeypatch.setattr(app.store, name, getattr(w, name))
    monkeypatch.setattr(app.registrations, "find", w.find)
    monkeypatch.setattr(app, "stewardship_heads", w.stewardship_heads)
    monkeypatch.setattr(app.document_reads, "document_heads", w.document_heads)
    return w


async def _get(key: str = KEY, kind: str = "memory", **fields: Any) -> SchemaCheckGetOutput:
    with acting_as(VIEWER):
        return await app.handle_schema_checks_get(
            SchemaCheckGetInput(org=ORG, namespace=NS, target_kind=kind, target_key=key, **fields)
        )


async def _list(*state: str) -> SchemaCheckListOutput:
    with acting_as(VIEWER):
        return await app.handle_schema_checks_list(
            SchemaCheckListInput(org=ORG, namespace=NS, state=list(state))
        )


def _states(out: SchemaCheckListOutput) -> dict[str, str]:
    return {i.target_key: i.state for i in out.items}


async def test_a_changed_target_is_out_of_date(world: _World) -> None:
    """Fails when a definition attached to earlier content reads `never_run`."""
    world.seed()
    assert (await _get()).item.state == "never_run"  # type: ignore[union-attr]
    world.memory[("-", KEY)] = Head(content_sha256=OTHER_SHA, version=8)
    got = (await _get()).item
    assert got is not None and (got.state, got.of_current_content) == ("out_of_date", False)
    [listed] = (await _list()).items
    assert (listed.state, listed.of_current_content) == ("out_of_date", False)
    assert rules.state_of(Head(content_sha256=SHA), SHA) == "never_run"
    assert rules.state_of(Head(content_sha256=OTHER_SHA), SHA) == "out_of_date"


async def test_a_deleted_target_is_missing(world: _World) -> None:
    """A deleted memory, one user's document, a document without a hash and a memory
    whose hash is withheld are each `missing`, and none is of the current content."""
    world.seed("deleted")
    world.seed("sensitive")
    world.seed("oversize")
    world.memory[("-", "sensitive")] = Head(unavailable="high")
    world.memory[("-", "oversize")] = Head(unavailable="size")
    for uri, head in (
        ("wiki://gone", None),
        ("wiki://hers", (3, SHA, "u1", 1)),
        ("wiki://bare", (3, "", "-", 1)),
    ):
        world.seed(uri, kind="document")
        if head is not None:
            world.documents[uri] = head
    out = await _list()
    assert _states(out) == dict.fromkeys(
        ["wiki://bare", "wiki://gone", "wiki://hers", "deleted", "oversize", "sensitive"],
        "missing",
    )
    assert not any(i.of_current_content for i in out.items)
    assert out.counts.by_state == {"missing": 6}
    for kind, key in (
        ("memory", "deleted"),
        ("memory", "sensitive"),
        ("memory", "oversize"),
        ("document", "wiki://gone"),
        ("document", "wiki://hers"),
        ("document", "wiki://bare"),
    ):
        item = (await _get(key, kind)).item
        assert item is not None and (item.state, item.of_current_content) == ("missing", False)


async def test_a_detached_check_is_not_listed(world: _World) -> None:
    """Fails when a target whose newest row is `remove` is listed, counted, or found by
    `get`."""
    world.seed()
    world.seed(event="remove", at=T0 + timedelta(seconds=1))
    world.seed("other")
    world.memory[("-", "other")] = Head(content_sha256=SHA, version=1)
    out = await _list()
    assert _states(out) == {"other": "never_run"}
    assert (out.counts.total, out.counts.by_state) == (1, {"never_run": 1})
    assert await _get() == SchemaCheckGetOutput(found=False, item=None)


async def test_get_with_no_check_answers_found_false(world: _World) -> None:
    """Fails when the answer is an error or carries an item, or when a head was read."""
    assert await _get() == SchemaCheckGetOutput(found=False, item=None)
    assert await _get(URI, "document") == SchemaCheckGetOutput(found=False, item=None)
    assert (await _get()).model_dump()["results"] == []
    assert world.calls == ["newest", "newest", "newest"]
    empty = await _list()
    assert (empty.items, empty.counts.total, empty.counts.by_state) == ([], 0, {})
    assert world.calls == ["newest", "newest", "newest", "attached"]


async def test_the_state_filter_takes_a_list(world: _World) -> None:
    """Two states keep both, an empty list keeps all, and the counts are those of every
    attached check whatever the filter."""
    world.seed("current")
    world.seed("edited", sha=OTHER_SHA)
    world.seed("gone")
    world.memory[("-", "current")] = Head(content_sha256=SHA, version=1)
    world.memory[("-", "edited")] = Head(content_sha256=SHA, version=2)
    everything = await _list()
    assert _states(everything) == {
        "current": "never_run",
        "edited": "out_of_date",
        "gone": "missing",
    }
    assert [i.target_key for i in everything.items] == ["current", "edited", "gone"]
    two = await _list("missing", "out_of_date")
    assert _states(two) == {"edited": "out_of_date", "gone": "missing"}
    one = await _list("never_run")
    assert _states(one) == {"current": "never_run"}
    counts = {"never_run": 1, "out_of_date": 1, "missing": 1}
    for out in (everything, two, one):
        assert (out.counts.total, out.counts.by_state) == (3, counts)
    with pytest.raises(ValueError, match="state"):
        SchemaCheckListInput(org=ORG, namespace=NS, state=["broken"])  # type: ignore[list-item]


async def test_a_list_item_carries_no_objects(world: _World) -> None:
    """Fails when `objects` or `defined_by` is in a list item, or missing from `get`."""
    row = world.seed()
    [listed] = (await _list()).model_dump(mode="json")["items"]
    assert listed == {
        "target_kind": "memory",
        "target_key": KEY,
        "agent": "-",
        "source": "warehouse",
        "definition_id": row["definition_id"],
        "defined_at": "2026-01-01T00:00:00Z",
        "of_current_content": True,
        "state": "never_run",
        "last_result": None,
    }
    got = (await _get()).model_dump(mode="json")
    assert got == {
        "found": True,
        "item": {**listed, "objects": OBJECTS, "defined_by": "human:ana@example.com"},
        "results": [],
        "next_before": None,
    }


async def test_a_viewer_reads_the_source_name_and_nothing_else_of_the_registration(
    world: _World,
) -> None:
    """Fails when the registration's host, port, account or id is in a `get` or `list`
    answer, or when either handler read the registration."""
    world.seed()
    world.seed(URI, kind="document")
    answers = [
        (await _get()).model_dump_json(),
        (await _get(URI, "document")).model_dump_json(),
        (await _list()).model_dump_json(),
    ]
    for text in answers:
        assert '"source":"warehouse"' in text
        for secret in ("host", "port", "user", "source_id"):
            assert str(world.registration[secret]) not in text
    assert "registration" not in world.calls


async def test_no_answer_carries_a_hash(world: _World) -> None:
    """Fails when a 64-character hex string is in any 2xx answer."""
    world.seed()
    world.seed("edited", sha=OTHER_SHA)
    world.seed(URI, kind="document")
    world.memory[("-", "edited")] = Head(content_sha256=SHA, version=2)
    for out in (await _get(), await _get("edited"), await _get(URI, "document"), await _list()):
        assert not _HASH.search(out.model_dump_json())


async def test_a_document_target_is_one_row_whatever_agent_the_call_carries(
    world: _World,
) -> None:
    world.seed(URI, kind="document")
    plain, labelled = await _get(URI, "document"), await _get(URI, "document", agent="docs")
    assert plain.found and plain == labelled
    assert plain.item is not None and plain.item.agent == "-"
    # A memory is addressed with its agent: another agent's key is another target.
    world.seed()
    assert (await _get()).found and not (await _get(agent="docs")).found


async def test_an_empty_target_key_names_the_field(world: _World) -> None:
    """422 for both kinds, each naming what the key of its kind is."""
    with pytest.raises(ValidationError, match="^target_key: a memory target names its key$"):
        await _get("")
    with pytest.raises(
        ValidationError, match="^target_key: a document target names its source_uri$"
    ):
        await _get("", "document")
    assert world.calls == []


async def test_a_list_that_reaches_its_bound_fails(world: _World) -> None:
    """501 attached checks: fails when a cut list is served. 500 are served whole."""
    for i in range(rules.MAX_CHECKS):
        world.seed(f"k{i:03d}")
    whole = await _list()
    assert (len(whole.items), whole.counts.total) == (rules.MAX_CHECKS, rules.MAX_CHECKS)
    world.seed("one-more")
    with pytest.raises(
        LoomServerError, match="^team holds more schema checks than one list reads$"
    ):
        await _list()


async def test_a_row_of_a_kind_this_build_does_not_know_is_dropped(world: _World) -> None:
    """A newer build's target kind is neither listed nor counted, and no head is read
    for it."""
    world.seed("skills/deploy", kind="skill")
    world.seed()
    out = await _list()
    assert [(i.target_kind, i.target_key) for i in out.items] == [("memory", KEY)]
    assert out.counts.total == 1
    assert world.heads_read() == ["memory heads"]


async def test_the_heads_of_a_list_are_two_reads(world: _World) -> None:
    """Every memory head in one read and every document head in another, however many
    targets the namespace holds."""
    for i in range(5):
        world.seed(f"k{i}")
        world.seed(f"wiki://{i}", kind="document")
    await _list()
    assert world.calls == ["attached", "memory heads", "document heads"]


async def test_a_head_clickhouse_trails_is_503_and_never_a_state(world: _World) -> None:
    """The head read raises the retry: fails when `get` or `list` answers a state."""
    world.seed()
    world.trailing = True
    with pytest.raises(OverloadedError):
        await _get()
    with pytest.raises(OverloadedError):
        await _list()


def test_the_two_reads_are_viewer_ops_that_write_nothing() -> None:
    """Fails when either op is missing from the registry, is not `read_only`, is not
    experimental, or has no budget."""
    from server.operations.registry import OPERATIONS_BY_NAME

    for name, budget in (
        ("knowledge.schema_checks.get", 300),
        ("knowledge.schema_checks.list", 1500),
    ):
        op = OPERATIONS_BY_NAME[name]
        assert op.read_only and op.maturity == "experimental"
        assert OP_BUDGETS_P99_MS[name] == budget


_AT = "2026-01-01 00:00:00.000"


def _stored(key: str, event: str, at: str, event_id: str, **cols: Any) -> str:
    row = {
        "org": ORG,
        "namespace": NS,
        "target_kind": "memory",
        "target_key": key,
        "at": at,
        "event": event,
        "event_id": event_id,
        "definition_id": event_id,
        "source_id": str(uuid.UUID(int=0)),
        "actor": "a",
        "source_class": "asserted",
        **cols,
    }
    values = ", ".join(repr(v) for v in row.values())
    return f"INSERT INTO loom.knowledge_schema_checks ({', '.join(row)}) VALUES ({values})"


def _id(n: int) -> str:
    return str(uuid.UUID(int=n))


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_list_statement_reads_the_newest_definition_of_each_target(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """On the production table: a target defined twice reads its newer definition, one
    defined then removed is not listed, one removed then defined is, two rows of one
    millisecond read the one with the greater event id, a `result` row newer than the
    definition changes none of it, its newest result is the one listed, a target never
    run lists the zero UUID, and another namespace's rows are not read."""
    db = KeptCH(tmp_path_factory.mktemp("schema-checks"), ddl("knowledge_schema_checks"))
    define = {"target_sha256": SHA, "target_version": 7, "source_name": "warehouse"}
    db.create(
        _stored("twice", "define", _AT, _id(1), **define),
        _stored(
            "twice", "define", "2026-01-02 00:00:00.000", _id(2), **{**define, "source_name": "new"}
        ),
        _stored("detached", "define", _AT, _id(3), **define),
        _stored("detached", "remove", "2026-01-02 00:00:00.000", _id(4)),
        _stored("again", "remove", _AT, _id(5)),
        _stored("again", "define", "2026-01-02 00:00:00.000", _id(6), **define),
        # One millisecond: the greater event id is the newer row, in both orders.
        _stored("tie-define", "remove", _AT, _id(7)),
        _stored("tie-define", "define", _AT, _id(8), **define),
        _stored("tie-remove", "remove", _AT, _id(10)),
        _stored("tie-remove", "define", _AT, _id(9), **define),
        _stored(
            "twice",
            "result",
            "2026-01-03 00:00:00.000",
            _id(11),
            definition_id=_id(2),
            target_sha256=OTHER_SHA,
            outcome="drift",
            reason="",
        ),
        # An older result with the greater event id: the newest is picked by time.
        _stored(
            "twice",
            "result",
            "2026-01-02 12:00:00.000",
            _id(13),
            definition_id=_id(2),
            target_sha256=SHA,
            outcome="passed",
            reason="",
        ),
        _stored("elsewhere", "define", _AT, _id(12), **define).replace("'team'", "'other'"),
    )
    rows = await store.attached(ORG, NS, 501, ch=db)  # type: ignore[arg-type]
    by_key = {r["target_key"]: r for r in rows}
    assert list(by_key) == ["again", "tie-define", "twice"]
    assert by_key["twice"]["d"] == [
        "define",
        _id(2),
        "2026-01-02 00:00:00.000",
        SHA,
        7,
        "new",
    ]
    assert by_key["again"]["d"][:2] == ["define", _id(6)]
    assert by_key["tie-define"]["d"][:2] == ["define", _id(8)]
    assert by_key["twice"]["r"] == [
        _id(11),
        "2026-01-03 00:00:00.000",
        _id(2),
        OTHER_SHA,
        "drift",
        "",
    ]
    assert by_key["again"]["r"][0] == _id(0)
    assert len(await store.attached(ORG, NS, 2, ch=db)) == 2  # type: ignore[arg-type]
    # The read of one target agrees with the list on the newest row of each.
    newest = {
        key: await store.newest_definition_event(ORG, NS, "memory", key, "-", ch=db)  # type: ignore[arg-type]
        for key in ("twice", "detached", "again", "tie-define", "tie-remove")
    }
    assert {key: (r["event"], r["event_id"]) for key, r in newest.items()} == {
        "twice": ("define", _id(2)),
        "detached": ("remove", _id(4)),
        "again": ("define", _id(6)),
        "tie-define": ("define", _id(8)),
        "tie-remove": ("remove", _id(10)),
    }
