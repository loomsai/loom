"""`facts.traverse` with `closure` against ClickHouse: the relation a namespace marks
transitive, followed from a seed in each direction through the facts memories state, with
the chain behind each node, and with and without the support test. A relation the
namespace does not mark transitive is refused with the command that marks it. Each test
writes through the handlers in its own org."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.memory.domain.graph_relink import Cursor
from tests.integration._resources import unique_org

NS = "closure"
DEPENDS = "depend_on"  # what the triple writer stores for depends_on


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("closure")


@pytest.fixture(params=[False, True], ids=["unswept", "swept"])
def support(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[bool]:
    """The relink worker's cursor as this process reads it: none, or one finished sweep
    that keyed links, so the walk applies the support test."""
    from server.memory.app import graph_support
    from server.workers import status_store

    cursor = [Cursor(1, keyed=1).text()] if request.param else []

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        return cursor

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    monkeypatch.setattr(graph_support, "_REFRESH_SECONDS", 0.0)
    graph_support.forget()
    yield bool(request.param)
    graph_support.forget()


@pytest.fixture(autouse=True)
def fresh(ch: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A fresh walk memo, and the fleet gates of a register answered as upgraded: this
    process is no replica of a fleet."""
    from server.auth import machines
    from server.memory.app import facts, graph_write_marks

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    graph_write_marks._reset_for_tests()
    facts.reset_traverse_cache()
    yield
    facts.reset_traverse_cache()


@contextlib.contextmanager
def _admin(org: str) -> Iterator[None]:
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="it@example.com",
            org=org,
            namespaces=(NS,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _relation(org: str, name: str, *, transitive: bool) -> None:
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology

    with _admin(org):
        await handle_namespace_register_ontology(
            NamespaceRegisterOntologyInput(
                org=org, namespace=NS, kind="relation_verb", name=name, transitive=transitive
            )
        )


async def _states(org: str, key: str, *facts: tuple[str, str, str]) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import after_write
    from server.memory.app.write import handle_memory_set

    value = "; ".join(" ".join(f) for f in facts)
    await handle_memory_set(
        MemorySetInput(
            org=org, namespace=NS, agent="bot", memory_key=key, value=value, relations=list(facts)
        )
    )
    await after_write.drain()


async def _closure(org: str, direction: str, relation: str = "depends_on") -> Any:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app.facts import handle_facts_traverse, reset_traverse_cache

    reset_traverse_cache()
    return await handle_facts_traverse(
        FactsTraverseInput(
            org=org,
            namespace=NS,
            seed_entity="checkout",
            relations=[relation],
            closure=direction,
        )
    )


async def _graph(org: str) -> None:
    """checkout -> cart -> pricing -> checkout, a cycle; payment depends on checkout and
    is reached only by `in`; cart calls logger, another relation."""
    await _relation(org, "depends_on", transitive=True)
    await _relation(org, "calls", transitive=False)
    await _states(org, "deps/checkout", ("checkout", "depends_on", "cart"))
    await _states(org, "deps/cart", ("cart", "depends_on", "pricing"), ("cart", "calls", "logger"))
    await _states(org, "deps/pricing", ("pricing", "depends_on", "checkout"))
    await _states(org, "deps/payment", ("payment", "depends_on", "checkout"))


def _reached(out: Any) -> dict[str, tuple[int, list[str], list[tuple[str, str, str, str]]]]:
    return {
        n.entity: (
            n.hop,
            n.path,
            [(e.entity_a, e.entity_b, e.relation, e.direction) for e in n.chain],
        )
        for n in out.nodes
    }


async def test_a_closure_follows_one_relation_in_each_direction(org: str, support: bool) -> None:
    # Fails when a closure reads the other direction, follows another relation, lists the
    # seed again through the cycle, or a node's chain is not the facts that reached it.
    await _graph(org)
    out = await _closure(org, "out")
    assert out.seed == "checkout" and not out.truncated
    assert _reached(out) == {
        "cart": (1, ["checkout", "cart"], [("checkout", "cart", DEPENDS, "out")]),
        "pricing": (
            2,
            ["checkout", "cart", "pricing"],
            [("checkout", "cart", DEPENDS, "out"), ("cart", "pricing", DEPENDS, "out")],
        ),
    }
    reaching = await _closure(org, "in")
    assert _reached(reaching) == {
        "payment": (1, ["checkout", "payment"], [("checkout", "payment", DEPENDS, "in")]),
        "pricing": (1, ["checkout", "pricing"], [("checkout", "pricing", DEPENDS, "in")]),
        "cart": (
            2,
            ["checkout", "pricing", "cart"],
            [("checkout", "pricing", DEPENDS, "in"), ("pricing", "cart", DEPENDS, "in")],
        ),
    }
    # One memory states each fact, with no time: each edge counts one and is open.
    assert {(e.co_occur, e.valid_from, e.valid_to) for n in out.nodes for e in n.chain} == {
        (1, None, None)
    }
    assert [(n.via_relation, n.via_direction, n.via_co_occur) for n in out.nodes] == [
        (DEPENDS, "out", 1),
        (DEPENDS, "out", 1),
    ]


async def test_a_relation_not_marked_transitive_is_refused(org: str) -> None:
    await _graph(org)
    with pytest.raises(ValidationError) as refused:
        await _closure(org, "out", relation="calls")
    assert refused.value.extra == {"reason": "relation_not_transitive", "relation": "calls"}
    assert "`loom ontology set calls --kind relation_verb --transitive --namespace closure" in (
        refused.value.message
    )
    with pytest.raises(ValidationError) as unknown:
        await _closure(org, "out", relation="owns")
    assert unknown.value.message.startswith("no relation owns in namespace closure;")
