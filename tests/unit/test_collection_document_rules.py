"""A collection's document rules: `collection.document_rules_set` sets them for one
collection, a person's act alone, and `collection.create` copies the parent's onto a new
child.

A defect these fail on: `namespace.register` taking a collection's rules, an agent token
or an MCP call changing them, a null field clearing a rule or an empty call stored, the
prefixes resent in another order audited as a change, the answer leaving out a grandchild
without the rule or naming one that holds it or more, or one the caller does not reach, a
new child in the tree before it holds its parent's rules, a rule column the copy leaves
out, a new collection keeping a row a create of its name cut short left, or Agent drafts
turned on before every replica holds drafts."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.auth import sharing
from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.identity.api.models_collections import CollectionDocumentRulesSetInput
from server.identity.app import collection_document_rules as h
from server.identity.app import collections
from server.identity.app.namespace import refuse_unwritable_name
from server.knowledge.app import anchor_reconcile, document_rules
from server.knowledge.domain import mark_notes
from server.knowledge.store import document_rules as rules_store
from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS
from server.operations.toolsets import _MCP_HIDDEN_OPS

ORG, COL = "acme", "col-arch"
PERSON, AGENT = "human:dana", "process:ci-bot"
AT = datetime(2026, 12, 1, 9, 0)


class _World:
    """The collection's directory and tree rows, the rules table, the fleet and the
    audit log, as the handler and `set_namespace_rules` read and write them."""

    def __init__(self) -> None:
        self.directory: dict[str, Any] | None = {"kind": "collection", "active": True}
        self.live = True
        self.rules: dict[str, dict[str, Any]] = {}
        self.written: list[dict[str, Any]] = []
        self.audits: list[tuple[str, str, dict[str, Any]]] = []
        self.fleet = True
        self.actor = PERSON
        self.transport = "http"
        self.tree = sharing.Tree(parent={})

    async def read(self, org: str, namespaces: Sequence[str], **_: Any) -> dict[str, Any]:
        return {ns: dict(self.rules[ns]) for ns in namespaces if ns in self.rules}

    async def write(self, row: dict[str, Any], **_: Any) -> None:
        self.written.append(dict(row))
        self.rules[row["namespace"]] = dict(row)

    async def emit(self, kind: str, *, namespace: str, subject: Any, **_: Any) -> None:
        self.audits.append((kind, namespace, subject))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    @contextlib.asynccontextmanager
    async def claim(org: str, namespace: str) -> AsyncIterator[None]:
        yield

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> AsyncIterator[bool]:
        yield True

    async def fetch_row(org: str, namespace: str, **_: Any) -> dict[str, Any] | None:
        return w.directory

    async def fetch(org: str, namespace: str, **_: Any) -> dict[str, Any] | None:
        return {"namespace": namespace} if w.live else None

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return w.fleet

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def tree(org: str) -> sharing.Tree:
        return w.tree

    monkeypatch.setattr(h, "account_change", claim)
    monkeypatch.setattr(h.namespaces_repo, "fetch_row", fetch_row)
    monkeypatch.setattr(h.collections_repo, "fetch", fetch)
    monkeypatch.setattr(rules_store, "read", w.read)
    monkeypatch.setattr(rules_store, "write", w.write)
    monkeypatch.setattr(document_rules.leases, "holding", lease)
    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)
    monkeypatch.setattr(document_rules, "get_client", lambda: None)
    monkeypatch.setattr(type(document_rules.settings), "auth_actually_required", lambda _s: True)
    monkeypatch.setattr(document_rules.audit, "emit", w.emit)
    monkeypatch.setattr(h.audit, "emit", w.emit)
    monkeypatch.setattr(anchor_reconcile, "focus", nothing)
    monkeypatch.setattr(document_rules.provenance, "acting_actor", lambda: w.actor)
    monkeypatch.setattr(document_rules.invocation, "call_transport", lambda: w.transport)
    monkeypatch.setattr(h.client_channel, "call_transport", lambda: w.transport)
    monkeypatch.setattr(sharing, "tree", tree)
    return w


def _set(**fields: Any) -> CollectionDocumentRulesSetInput:
    return CollectionDocumentRulesSetInput(org=ORG, namespace=COL, **fields)


def _row(namespace: str, **fields: Any) -> dict[str, Any]:
    return dict(rules_store.rules_row(ORG, namespace, None, updated_at=AT, **fields))


def test_namespace_register_refuses_a_collection_name() -> None:
    with pytest.raises(ValidationError, match="collection operations only"):
        refuse_unwritable_name(COL)
    ops = {op.name: op for op in ALL_OPERATIONS}
    assert "document_review" not in ops["collection.create"].input_model.model_fields
    assert {"document_review", "protected_prefixes"} <= set(
        ops["collection.document_rules_set"].input_model.model_fields
    )


@pytest.mark.parametrize(("actor", "transport"), [(AGENT, "http"), (PERSON, "mcp")])
async def test_rules_set_needs_a_person_admin_not_over_mcp(
    world: _World, actor: str, transport: str
) -> None:
    op = next(op for op in ALL_OPERATIONS if op.name == "collection.document_rules_set")
    assert op.required_role == Role.ADMIN and op.audit and op.idempotent
    assert op.name in _MCP_HIDDEN_OPS and not op.read_only
    world.actor, world.transport = actor, transport
    with pytest.raises(AuthInsufficientError) as refused:
        await h.handle_collection_document_rules_set(_set(document_review="agent_drafts"))
    assert refused.value.extra == {"reason": "person_only", "refused_action": "rules"}
    assert refused.value.message == mark_notes.REFUSALS["rules_person_only"]
    assert world.written == [] and world.audits == []


async def test_none_keeps_and_an_empty_call_is_422(world: _World) -> None:
    for empty in (_set(), _set(document_review=None, protected_prefixes=None)):
        with pytest.raises(ValidationError, match="at least one"):
            await h.handle_collection_document_rules_set(empty)
    with pytest.raises(ValidationError) as namespace:
        await h.handle_collection_document_rules_set(
            CollectionDocumentRulesSetInput(org=ORG, namespace="team-arch", document_repo="")
        )
    assert namespace.value.extra["reason"] == "not_a_collection"
    world.live = False
    with pytest.raises(ValidationError) as gone:
        await h.handle_collection_document_rules_set(_set(document_auto_anchors=False))
    assert gone.value.extra["reason"] == "not_a_collection"
    assert world.written == []

    world.live = True
    stored = [{"prefix": "rfc/", "set_by": PERSON, "set_at": AT}]
    world.rules[COL] = _row(COL, protected_prefixes=stored)
    out = await h.handle_collection_document_rules_set(_set(document_review="agent_drafts"))
    # the prefixes the call did not name are kept
    assert [p.prefix for p in out.rules.protected_prefixes] == ["rfc/"]
    assert out.rules.document_review == "agent_drafts" and out.rules.review_set_by == PERSON
    [diff] = [s for kind, _, s in world.audits if kind == "collection.document_rules"]
    assert diff == {
        "from": {"document_review": "off"},
        "to": {"document_review": "agent_drafts"},
        "channel": "http",
    }
    # the same value again changes nothing and writes no diff row, nor the same prefixes
    # in another order
    adr = {**stored[0], "prefix": "adr/"}
    world.rules[COL] = _row(COL, document_review="agent_drafts", protected_prefixes=[*stored, adr])
    world.audits.clear()
    await h.handle_collection_document_rules_set(_set(document_review="agent_drafts"))
    await h.handle_collection_document_rules_set(_set(protected_prefixes=["adr/", "rfc/"]))
    assert [kind for kind, _, _ in world.audits if kind == "collection.document_rules"] == []


async def test_children_without_lists_descendants(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = sharing.Tree(
        parent={
            COL: "",
            "col-b": COL,
            "col-a": COL,
            "col-a1": "col-a",
            "col-b1": "col-b",
            "col-b1x": "col-b1",
            "col-other": "",
        }
    )
    world.tree = nested
    world.rules["col-a"] = _row("col-a", document_review="agent_drafts")
    world.rules["col-b1"] = _row("col-b1", document_review="agent_drafts", document_auto_anchors=0)
    out = await h.handle_collection_document_rules_set(_set(document_review="agent_drafts"))
    # nearest first, then by name; col-a and col-b1 hold the rule; col-other is no child
    assert out.children_without == ["col-b", "col-a1", "col-b1x"]
    both = await document_rules.children_without(
        ORG, COL, out.rules, ["document_review", "document_auto_anchors"]
    )
    assert both == ["col-b", "col-a1", "col-b1", "col-b1x"]

    # Holding more than the call set lacks nothing: Agent drafts on where the call turned
    # them off, the call's prefixes and one of its own. A prefix it does not hold is lacked.
    def prefixes(*names: str) -> list[dict[str, Any]]:
        return [{"prefix": n, "set_by": PERSON, "set_at": AT} for n in names]

    world.rules["col-a"] = _row(
        "col-a", document_review="agent_drafts", protected_prefixes=prefixes("rfc/")
    )
    world.rules["col-a1"] = _row("col-a1", protected_prefixes=prefixes("rfc/", "adr/"))
    world.rules["col-b"] = _row("col-b", protected_prefixes=prefixes("adr/"))
    off = await h.handle_collection_document_rules_set(
        _set(document_review="off", protected_prefixes=["rfc/"])
    )
    assert off.children_without == ["col-b", "col-b1", "col-b1x"]

    world.tree = sharing.Tree(parent={COL: "", **{f"col-k{i:03}": COL for i in range(150)}})
    capped = await document_rules.children_without(ORG, COL, out.rules, ["document_review"])
    assert capped == [f"col-k{i:03}" for i in range(document_rules.CHILDREN_WITHOUT_MAX)]

    # Only the collections the caller's token reaches are named.
    world.tree, reached = nested, {"col-b", "col-a", "col-a1"}

    async def roles(auth: Any, org: str, names: list[str]) -> dict[str, Role | None]:
        return {ns: Role.ADMIN if ns in reached else None for ns in names}

    monkeypatch.setattr("server.auth.context.current_auth", lambda: object())
    monkeypatch.setattr(sharing, "roles", roles)
    scoped = await document_rules.children_without(ORG, COL, off.rules, ["protected_prefixes"])
    assert scoped == ["col-b"]


async def test_create_copies_the_parent_rules(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefixes = [{"prefix": "rfc/", "set_by": "human:ada", "set_at": AT}]
    parent = _row(
        COL,
        document_repo="r1",
        document_repo_ref="acme/widgets",
        document_auto_anchors=0,
        auto_anchors_set_by="human:ada",
        auto_anchors_set_at=AT,
        auto_anchors_channel="cli",
        protected_prefixes=prefixes,
        document_review="agent_drafts",
        review_set_by="human:ada",
        review_set_at=AT,
        review_channel="dashboard",
    )
    defaults = rules_store.default_rules()
    assert all(parent[c] != v for c, v in defaults.items())
    world.rules[COL] = parent
    copied = await document_rules.copy_rules(ORG, COL, "col-new", actor=PERSON, channel="dashboard")
    assert copied
    # every rule and who set it is the parent's; the row is the creator's
    [row] = world.written
    own = {"namespace", "version", "updated_by", "updated_at"}
    assert {c: v for c, v in row.items() if c not in own} == {
        c: v for c, v in parent.items() if c not in own
    }
    assert (row["namespace"], row["updated_by"]) == ("col-new", PERSON)
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    kinds = {kind: s for kind, ns, s in world.audits if ns == "col-new"}
    assert kinds["knowledge.protected_prefixes"]["added"] == ["rfc/"]
    assert kinds["knowledge.document_review"]["copied_from"] == COL
    # a parent without rules gives none
    assert not await document_rules.copy_rules(ORG, "col-bare", "col-x", actor=PERSON, channel="")
    assert not await document_rules.copy_rules(ORG, "", "col-x", actor=PERSON, channel="")
    assert len(world.written) == 1

    # A create cut short after its copy left the name a rules row: the name's next create,
    # at the top level or under a parent without rules, writes the defaults over it.
    for bare in ("", "col-bare"):
        world.rules["col-new"], world.written, world.audits = dict(row), [], []
        assert await document_rules.copy_rules(ORG, bare, "col-new", actor=PERSON, channel="")
        [reset] = world.written
        assert {c: reset[c] for c in defaults} == defaults
        assert sorted(world.audits, key=lambda a: a[0]) == [
            (
                "knowledge.document_review",
                "col-new",
                {"from": "agent_drafts", "to": "off", "copied_from": bare, "channel": ""},
            ),
            (
                "knowledge.protected_prefixes",
                "col-new",
                {"added": [], "removed": ["rfc/"], "copied_from": bare, "channel": ""},
            ),
        ]

    # the child takes them before its tree row, which lists it and lets the parent's
    # grants reach it
    steps: list[str] = []

    async def copy(org: str, parent: str, namespace: str) -> None:
        steps.append(f"copy {parent}->{namespace}")

    class _CH:
        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            steps.append(f"insert {table}")

    async def noop(*_: Any, **__: Any) -> Any:
        return 0

    async def tree_row(*_: Any, **__: Any) -> None:
        steps.append("tree row")

    async def loaded(org: str) -> sharing.Tree:
        return sharing.Tree(parent={COL: ""})

    monkeypatch.setattr(collections, "_copy_parent_rules", copy)
    monkeypatch.setattr(collections, "get_client", lambda: _CH())
    monkeypatch.setattr(collections.sharing, "load_tree", loaded)
    monkeypatch.setattr(collections.collections_repo, "write", tree_row)
    monkeypatch.setattr(collections.collections_repo, "stored_version", noop)
    monkeypatch.setattr(collections.grant_cache, "changed", noop)
    monkeypatch.setattr(collections, "insert_admin_grant", noop)
    monkeypatch.setattr("server.auth.authz.identity_write", lambda _org: contextlib.nullcontext())
    from server.identity.api.models_collections import CollectionCreateInput

    create = CollectionCreateInput(org=ORG, namespace="col-new", parent=COL)
    await collections._write_new(create, "col-new", "dana")
    assert steps == [f"copy {COL}->col-new", "tree row", "insert loom.namespaces"]
    # a top-level create takes the defaults over a row left under its name
    await collections._write_new(
        CollectionCreateInput(org=ORG, namespace="col-top"), "col-top", "dana"
    )
    assert steps[3:] == ["copy ->col-top", "tree row", "insert loom.namespaces"]


async def test_fleet_gate(world: _World) -> None:
    world.fleet = False
    for fields in ({"document_review": "agent_drafts"}, {"protected_prefixes": ["rfc/"]}):
        with pytest.raises(OverloadedError) as rolling:
            await h.handle_collection_document_rules_set(_set(**fields))
        assert rolling.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert world.written == [] and world.audits == []
    # a rule that turns nothing on needs no gate
    out = await h.handle_collection_document_rules_set(_set(document_auto_anchors=False))
    assert out.rules.document_auto_anchors is False
