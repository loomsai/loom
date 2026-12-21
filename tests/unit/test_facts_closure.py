"""`facts.traverse` with `closure` (`server.memory.app.facts_closure`): the refusals, the
hop statement each frontier chunk sends, the hop default, the walk memo's key, hidden
names, a full chunk read again when its names fold, and the chain behind each node."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.identity.app import namespace_ontology
from server.identity.domain.relations import RelationDef, RelationIndex
from server.memory.api.models_facts import FactsTraverseInput, FactsTraverseOutput
from server.memory.app import facts as facts_handlers
from server.memory.app import facts_closure
from server.memory.app import identity as identity_app
from server.memory.app.facts_closure import not_transitive_text
from tests.unit.ch_fake import identity_answers_nothing

SCOPE: dict[str, Any] = {"org": "o", "namespace": "n"}
T0 = datetime(2026, 3, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test walks afresh, every name is its own entity, and `depends_on` is the
    namespace's one transitive relation."""
    from server.memory.app import graph_write_marks

    facts_handlers.reset_traverse_cache()

    async def never_written(org: str, ns: str, *, wait_s: float) -> graph_write_marks.LastWrite:
        return graph_write_marks.LastWrite(written=None, started=datetime.now(UTC))

    async def transitive(org: str, ns: str) -> frozenset[str]:
        return frozenset({"depend_on"})

    monkeypatch.setattr(graph_write_marks, "last_write", never_written)
    monkeypatch.setattr(namespace_ontology, "load_transitive", transitive)
    identity_answers_nothing(monkeypatch)


class ClosureCH:
    """Answers a closure hop from `edges` (subject -> [(object, weight)]) as the statement
    does: the half its direction reads, the visited names left out, each new name once
    through its strongest edge, at most `cap` rows."""

    def __init__(self, edges: dict[str, list[tuple[str, int]]]) -> None:
        self.edges = edges
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        p = params or {}
        self.calls.append((sql, p))
        if "frontier" not in p:
            return []
        if "subject IN {frontier" in sql:
            out = [(s, o, w, "out") for s, objs in self.edges.items() for o, w in objs]
        else:
            out = [(o, s, w, "in") for s, objs in self.edges.items() for o, w in objs]
        best: dict[str, dict[str, Any]] = {}
        rows = sorted(
            (r for r in out if r[0] in p["frontier"] and r[1] not in p["visited"]),
            key=lambda r: (-r[2], r[0], r[1]),
        )
        for src, dst, w, direction in rows:
            best.setdefault(dst, _row(src, dst, w, direction))
        return list(best.values())[: p["cap"]]

    def hops(self) -> list[dict[str, Any]]:
        return [p for _, p in self.calls if "frontier" in p]


def _row(src: str, dst: str, w: int, direction: str = "out") -> dict[str, Any]:
    return {
        "src": src,
        "dst": dst,
        "relation": "depend_on",
        "direction": direction,
        "pair_co_occur": w,
        "provenance": "extracted",
        "valid_from": T0,
        "valid_to": None,
    }


async def _closure(monkeypatch: pytest.MonkeyPatch, ch: Any, **kw: Any) -> FactsTraverseOutput:
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    args: dict[str, Any] = {
        "seed_entity": "checkout",
        "relations": ["depends_on"],
        "closure": "out",
        **kw,
    }
    return await facts_handlers.handle_facts_traverse(FactsTraverseInput(**SCOPE, **args))


# checkout -> cart -> pricing -> tax -> checkout (a cycle); payment is a sibling that
# only depends on checkout.
GRAPH = {
    "checkout": [("cart", 5), ("ledger", 1)],
    "cart": [("pricing", 3)],
    "pricing": [("tax", 2)],
    "tax": [("checkout", 4)],
    "payment": [("checkout", 7)],
}


@pytest.mark.asyncio
async def test_out_lists_what_the_seed_reaches_with_the_chain_behind_each_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = ClosureCH(GRAPH)
    out = await _closure(monkeypatch, ch)
    assert out.seed == "checkout" and not out.truncated
    got = {n.entity: (n.hop, n.path) for n in out.nodes}
    assert got == {
        "cart": (1, ["checkout", "cart"]),
        "ledger": (1, ["checkout", "ledger"]),
        "pricing": (2, ["checkout", "cart", "pricing"]),
        "tax": (3, ["checkout", "cart", "pricing", "tax"]),
    }
    tax = next(n for n in out.nodes if n.entity == "tax")
    assert [(e.entity_a, e.entity_b, e.relation, e.direction, e.co_occur) for e in tax.chain] == [
        ("checkout", "cart", "depend_on", "out", 5),
        ("cart", "pricing", "depend_on", "out", 3),
        ("pricing", "tax", "depend_on", "out", 2),
    ]
    assert all(e.valid_from == T0 and e.valid_to is None for e in tax.chain)
    assert (tax.via_relation, tax.via_direction, tax.via_co_occur) == ("depend_on", "out", 2)
    assert tax.via_provenance == "extracted" and tax.cumulative_weight == pytest.approx(1 / 3)
    assert (tax.valid_from, tax.valid_to) == ("2026-03-01T00:00:00.000Z", "")
    # The cycle back to checkout ends the walk: hop 4 reads tax's edges and finds none new.
    hops = ch.hops()
    assert [h["frontier"] for h in hops] == [["checkout"], ["cart", "ledger"], ["pricing"], ["tax"]]
    assert all(h["rels"] == ["depend_on"] for h in hops)


@pytest.mark.asyncio
async def test_in_lists_what_reaches_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = ClosureCH(GRAPH)
    out = await _closure(monkeypatch, ch, closure="in")
    got = {n.entity: (n.hop, n.path) for n in out.nodes}
    assert got == {
        "payment": (1, ["checkout", "payment"]),
        "tax": (1, ["checkout", "tax"]),
        "pricing": (2, ["checkout", "tax", "pricing"]),
        "cart": (3, ["checkout", "tax", "pricing", "cart"]),
    }
    cart = next(n for n in out.nodes if n.entity == "cart")
    assert [(e.entity_a, e.entity_b, e.direction) for e in cart.chain] == [
        ("checkout", "tax", "in"),
        ("tax", "pricing", "in"),
        ("pricing", "cart", "in"),
    ]
    assert all("object IN {frontier" in sql for sql, p in ch.calls if "frontier" in p)


@pytest.mark.asyncio
async def test_a_closure_walks_four_hops_unless_max_hops_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain = {f"n{i}": [(f"n{i + 1}", 1)] for i in range(8)}
    out = await _closure(monkeypatch, ClosureCH(chain), seed_entity="n0")
    assert [n.entity for n in out.nodes] == ["n1", "n2", "n3", "n4"]
    facts_handlers.reset_traverse_cache()
    out = await _closure(monkeypatch, ClosureCH(chain), seed_entity="n0", max_hops=2)
    assert [n.entity for n in out.nodes] == ["n1", "n2"]
    plain = FactsTraverseInput(**SCOPE, seed_entity="n0")
    assert facts_handlers.walk_hops(plain) == 2


def test_the_memo_keys_a_closure_by_the_hops_it_walks() -> None:
    # Fails when a closure that sent no max_hops shares an entry with a 2-hop one, or
    # misses the entry of one that sent 4, or a plain walk's key changes.
    def key(**kw: Any) -> tuple[Any, ...]:
        return facts_handlers._traverse_key(
            FactsTraverseInput(**SCOPE, seed_entity="checkout", relations=["depends_on"], **kw)
        )

    assert key(closure="out") == key(closure="out", max_hops=4)
    assert key(closure="out") != key(closure="out", max_hops=2)
    assert key(closure="out") != key(closure="in")
    assert key() == key(max_hops=2) != key(closure="out", max_hops=2)


def test_the_memo_keys_a_closure_without_the_fields_it_ignores() -> None:
    # Fails when two closures that differ only in the per-hop top-K, the hub policy or the
    # rank each walk again, or when a plain walk stops keying by them.
    def key(**kw: Any) -> tuple[Any, ...]:
        return facts_handlers._traverse_key(
            FactsTraverseInput(**SCOPE, seed_entity="checkout", relations=["depends_on"], **kw)
        )

    ignored: list[dict[str, Any]] = [
        {"top_k_per_hop": 3},
        {"hub_degree": 5},
        {"hub_share": 0.5},
        {"rank_by": "specificity"},
    ]
    for kw in ignored:
        assert key(closure="out", **kw) == key(closure="out")
        assert key(**kw) != key()
    assert key(closure="out", min_co_occur=2) != key(closure="out")
    assert key(closure="out", max_nodes=10) != key(closure="out")


@pytest.mark.asyncio
async def test_max_nodes_bounds_the_closure_and_flags_it(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = ClosureCH({"s": [(f"n{i}", 10 - i) for i in range(6)]})
    out = await _closure(monkeypatch, ch, seed_entity="s", max_nodes=3)
    assert [n.entity for n in out.nodes] == ["n0", "n1", "n2"] and out.truncated
    # One past the room, nothing visited the statement could not bind.
    assert [h["cap"] for h in ch.hops()] == [4]
    facts_handlers.reset_traverse_cache()
    out = await _closure(monkeypatch, ClosureCH(ch.edges), seed_entity="s", max_nodes=6)
    assert len(out.nodes) == 6 and not out.truncated


@pytest.mark.asyncio
async def test_a_hidden_name_is_left_out_and_not_walked_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hide_cart(identity: Any, names: Any, **_kw: Any) -> frozenset[str]:
        return frozenset({"cart"} & set(names))

    monkeypatch.setattr(identity_app, "hidden_among", hide_cart)
    ch = ClosureCH(GRAPH)
    out = await _closure(monkeypatch, ch)
    assert [n.entity for n in out.nodes] == ["ledger"]
    hops = ch.hops()
    assert [h["frontier"] for h in hops] == [["checkout"], ["ledger"]]
    assert "cart" in hops[1]["visited"]


@pytest.mark.asyncio
async def test_a_full_hop_whose_names_make_room_nodes_or_fewer_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the hop's cut counts the names the statement returned: h1 and h2 are
    # hidden, so the first read (cap 3) holds one node, and only a second read with twice
    # the cap says whether a third node exists.
    async def hide_h(identity: Any, names: Any, **_kw: Any) -> frozenset[str]:
        return frozenset(n for n in names if n.startswith("h"))

    monkeypatch.setattr(identity_app, "hidden_among", hide_h)
    edges = [("h1", 9), ("h2", 8), ("a", 7), ("b", 6)]
    for extra, truncated in (([], False), ([("c", 5)], True)):
        facts_handlers.reset_traverse_cache()
        ch = ClosureCH({"s": edges + extra})
        out = await _closure(monkeypatch, ch, seed_entity="s", max_nodes=2)
        assert [n.entity for n in out.nodes] == ["a", "b"] and out.truncated is truncated
        assert [h["cap"] for h in ch.hops()][:2] == [3, 6]


@pytest.mark.asyncio
async def test_only_a_full_chunk_whose_names_make_room_nodes_or_fewer_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the hop decides on the names of every chunk at once: chunk A's first read
    # holds one node (h1 and h2 are hidden) and cuts a2, chunk B adds b1 and b2, and the
    # three would end the hop with a and b1 kept in place of a and a2.
    async def hide_h(identity: Any, names: Any, **_kw: Any) -> frozenset[str]:
        return frozenset(n for n in names if n.startswith("h"))

    monkeypatch.setattr(identity_app, "hidden_among", hide_h)
    monkeypatch.setattr(facts_closure, "chunks", lambda names: ([n] for n in names))
    ch = ClosureCH(
        {
            "s": [("A", 2), ("B", 1)],
            "A": [("h1", 9), ("h2", 8), ("a", 7), ("a2", 6)],
            "B": [("b1", 5), ("b2", 4)],
        }
    )
    out = await _closure(monkeypatch, ch, seed_entity="s", max_nodes=4)
    assert [n.entity for n in out.nodes] == ["A", "B", "a", "a2"] and out.truncated
    # Hop 2 reads each chunk at cap 3 (room 2), then A alone at cap 6; B is not read again.
    assert [(h["frontier"], h["cap"]) for h in ch.hops()[1:]] == [
        (["A"], 3),
        (["B"], 3),
        (["A"], 6),
    ]


@pytest.mark.asyncio
async def test_under_the_support_test_each_chunk_is_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a closure goes through the windowed support read, which keeps a
    # per-parent top-K and may read a hop twice.
    from server.memory.app import graph_support

    async def applies(org: str, namespace: str) -> bool:
        return True

    monkeypatch.setattr(graph_support, "applies", applies)
    ch = ClosureCH(GRAPH)
    await _closure(monkeypatch, ch, max_hops=2)
    reads = [sql for sql, p in ch.calls if "frontier" in p]
    assert len(reads) == 2
    assert all("loom.entity_triple_rows" in sql and "LIMIT 1 BY dst" in sql for sql in reads)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kw",
    [{"relations": []}, {"relations": ["depends_on", "calls"]}, {"labeled": True}],
)
async def test_a_closure_follows_exactly_one_relation(
    monkeypatch: pytest.MonkeyPatch, kw: dict[str, Any]
) -> None:
    ch = ClosureCH(GRAPH)
    with pytest.raises(ValidationError) as refused:
        await _closure(monkeypatch, ch, **kw)
    assert refused.value.extra["reason"] == "closure_needs_one_relation"
    assert "relations=[<name>]" in str(refused.value) and not ch.calls


def _index(*defs: RelationDef) -> RelationIndex:
    return RelationIndex(relations={d.name: d for d in defs}, spellings={})


@pytest.mark.asyncio
async def test_a_remembered_closure_is_refused_once_its_relation_is_unmarked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the relation check runs after the memo lookup: the second call would
    # serve the closure remembered a moment before.
    ch = ClosureCH(GRAPH)
    assert (await _closure(monkeypatch, ch)).nodes

    async def none_transitive(org: str, ns: str) -> frozenset[str]:
        return frozenset()

    async def relations(org: str, ns: str) -> RelationIndex:
        return _index(RelationDef("depends_on"))

    monkeypatch.setattr(namespace_ontology, "load_transitive", none_transitive)
    monkeypatch.setattr(namespace_ontology, "load_relations", relations)
    with pytest.raises(ValidationError) as refused:
        await _closure(monkeypatch, ch)
    assert refused.value.extra["reason"] == "relation_not_transitive"


@pytest.mark.asyncio
async def test_a_relation_not_marked_transitive_is_refused_before_the_seed_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def relations(org: str, ns: str) -> RelationIndex:
        return _index(RelationDef("calls"))

    async def resolve(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("the seed was read")

    monkeypatch.setattr(namespace_ontology, "load_relations", relations)
    monkeypatch.setattr(identity_app, "resolve", resolve)
    ch = ClosureCH(GRAPH)
    with pytest.raises(ValidationError) as refused:
        await _closure(monkeypatch, ch, relations=["Calls"])
    assert refused.value.extra["reason"] == "relation_not_transitive"
    assert refused.value.extra["relation"] == "calls"
    assert str(refused.value) == (
        "relation calls is not marked transitive in namespace n; an admin marks it with "
        "`loom ontology set calls --kind relation_verb --transitive --namespace n --apply` "
        "(namespace.register_ontology transitive=true)"
    )
    assert not ch.calls


def test_each_cause_of_a_refusal_names_its_command_for_the_namespace() -> None:
    # Fails when a command reads the shell's default namespace, or a name the shell would
    # split is not quoted.
    ns = "team a"
    accepted = _index(RelationDef("calls"))
    text, name = not_transitive_text("call", "calls", accepted, ns)
    assert name == "calls"
    assert "--transitive --namespace 'team a' --apply`" in text

    retired = _index(RelationDef("calls", status="tombstoned"))
    text, name = not_transitive_text("call", "calls", retired, ns)
    assert name == "calls" and text == (
        "relation calls is retired in namespace team a; an admin restores it with "
        "`loom ontology restore calls --kind relation_verb --namespace 'team a' --apply`, "
        "then marks it with "
        "`loom ontology set calls --kind relation_verb --transitive --namespace 'team a' "
        "--apply`"
    )
    retired = _index(RelationDef("calls", status="tombstoned", transitive=True))
    text, _ = not_transitive_text("call", "calls", retired, ns)
    assert text.endswith("--namespace 'team a' --apply`") and "then marks" not in text

    for index in (_index(), _index(RelationDef("calls", status="pending"))):
        text, name = not_transitive_text("call", "calls", index, ns)
        assert name == "calls" and text == (
            "no relation calls in namespace team a; its relations are listed by "
            "`loom ontology list --kind relation_verb --namespace 'team a'`"
        )
