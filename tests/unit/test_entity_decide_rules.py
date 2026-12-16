"""The rules `entity.decide` and `entity.history` apply on the cluster algebra
(`server.memory.domain.entity_identity`): the decisions that refuse another, the
decision a join is shaped by, the identifier pairs no person joins, deterministic ids
and the residue a separation cannot reach."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from server.core.errors import ValidationError
from server.memory.api.models_entity import EntityDecideInput
from server.memory.app.entity_decide import handle_entity_decide
from server.memory.domain.entity_identity import (
    Decision,
    Facts,
    MapRow,
    blocking_for_different,
    blocking_for_same,
    clusters,
    confidence_band,
    decision_id,
    decisions,
    identifiers_differ,
    is_residue,
    join_decision,
    names_in_text,
    strategy_label,
    with_decisions,
)

_T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _decision(kind: str, entity: str, other: str = "", *, at: int = 0) -> Decision:
    return Decision(
        f"{kind}-{entity}-{other}-{at}",
        kind,
        entity,
        other,
        "other" if kind == "same" else "",
        "admin@example.com",
        _T0 + timedelta(seconds=at),
    )


def _facts(joins: dict[str, str], *made: Decision) -> Facts:
    return Facts(forward={m: MapRow(m, c) for m, c in joins.items()}, decisions=decisions(made))


def _clusters(facts: Facts, *names: str) -> dict:
    universe = {*names, *facts.forward, *(r.canonical for r in facts.forward.values())}
    for d in facts.decisions.ordered:
        universe.update(d.names())
    return clusters(facts, sorted(universe))


@pytest.mark.parametrize(
    ("a", "b", "differ"),
    [
        ("commit:abc1234", "commit:abc1234def", False),
        ("commit:abc1234", "commit:abd9999", True),
        ("v1.2", "1.2.0", False),
        ("v1.2", "v1.3", True),
        # not two commits or two versions: the identifier gate's acknowledgement decides
        ("issue-123", "issue-124", False),
        ("payments", "payments-ledger", False),
    ],
)
def test_two_different_commits_or_versions_are_never_one_entity(
    a: str, b: str, differ: bool
) -> None:
    assert identifiers_differ(a, b) is differ


def test_a_same_is_refused_across_a_different_and_on_a_hidden_name() -> None:
    # x -> h, and a person said y is not x
    different = _decision("different", "x", "y")
    facts = _facts({"x": "h"}, different)
    by_name = _clusters(facts, "h", "y")
    assert blocking_for_same(facts, by_name, "h", "y") == [different]
    hidden = _decision("not_entity", "todo")
    facts = _facts({}, hidden)
    by_name = _clusters(facts, "todo", "to-do")
    assert blocking_for_same(facts, by_name, "to-do", "todo") == [hidden]
    # names already one cluster: nothing to refuse
    facts = _facts({"a": "b"})
    assert blocking_for_same(facts, _clusters(facts, "a"), "a", "b") == []


def test_a_different_names_the_same_it_would_undo() -> None:
    same = _decision("same", "billing", "payments", at=1)
    facts = _facts({}, same)
    by_name = _clusters(facts, "billing", "payments")
    different = _decision("different", "billing", "payments", at=2)
    assert blocking_for_different(facts, by_name, different) == [same]
    # an automatic join is cut by the different, never refused
    facts = _facts({"payment": "payments"})
    by_name = _clusters(facts, "payment")
    assert (
        blocking_for_different(facts, by_name, _decision("different", "payment", "payments")) == []
    )


def test_a_revoke_restores_the_clusters_before_the_decision() -> None:
    same = _decision("same", "billing", "payments")
    facts = _facts({}, same)
    assert set(_clusters(facts, "billing", "payments")["billing"].names) == {
        "billing",
        "payments",
    }
    revoked = with_decisions(facts, removed=same.decision_id)
    assert _clusters(revoked, "billing", "payments")["billing"].names == ("billing",)


def test_a_join_carries_the_person_decision_that_shapes_it() -> None:
    # sarah -> sarah chen, and a person said sarah is not sarah chen
    different = _decision("different", "sarah", "sarah chen")
    facts = _facts({"sarah": "sarah chen"}, different)
    assert join_decision(facts, "sarah", "sarah chen") == different
    hidden = _decision("not_entity", "sarah chen", at=1)
    facts = _facts({"sarah": "sarah chen"}, different, hidden)
    assert join_decision(facts, "sarah", "sarah chen") == hidden
    assert join_decision(_facts({"sarah": "sarah chen"}), "sarah", "sarah chen") is None


def test_a_decision_id_is_one_per_decision_and_the_next_after_a_revoke() -> None:
    first = decision_id("o", "ns", "same", ["b", "a"], "a", 0)
    assert first == decision_id("o", "ns", "same", ["a", "b"], "a", 0)
    assert first != decision_id("o", "ns", "same", ["a", "b"], "b", 0)
    assert first != decision_id("o", "ns", "same", ["a", "b"], "a", 1)
    assert first != decision_id("o", "other", "same", ["a", "b"], "a", 0)


def test_a_row_is_residue_when_its_text_names_only_the_other_name() -> None:
    pair = ("payments-ledger", "billing-svc")
    assert names_in_text("The Payments Ledger moved", pair) == {"payments-ledger"}
    # stored under billing-svc while the text names only payments-ledger
    assert is_residue("payments_ledger owns refunds", ["billing-svc"], pair)
    assert not is_residue("billing-svc owns refunds", ["billing-svc"], pair)
    assert not is_residue("billing-svc and payments-ledger", ["billing-svc"], pair)
    # a word boundary: a longer word is no mention
    assert not is_residue("payments-ledgers are many", ["billing-svc"], pair)


def test_a_join_reads_in_words_and_bands() -> None:
    assert [confidence_band(c) for c in (0.99, 0.97, 0.95, 0.9, 0.5)] == [
        "high",
        "high",
        "medium",
        "medium",
        "low",
    ]
    assert strategy_label("variant") == "spelling variant"
    assert strategy_label("fuzzy") == "similar spelling"
    assert strategy_label("llm_pick") == "llm pick"


_ID = "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"decision": "same", "other": "payments", "dry_run": False}, "reason_missing"),
        ({"decision": "same", "other": "payments", "keep": "billing"}, "field_invalid"),
        ({"decision": "different", "other": "payments", "keep": "entity"}, "field_not_allowed"),
        ({"decision": "same", "other": "payments", "decision_id": _ID}, "field_not_allowed"),
        ({"decision": "same"}, "field_missing"),
        ({"decision": "same", "other": "Billing"}, "field_invalid"),
        ({"decision": "not_entity", "other": "payments"}, "field_not_allowed"),
        ({"decision": "revoke", "entity": "", "decision_id": None}, "field_missing"),
        ({"decision": "revoke", "decision_id": _ID}, "field_not_allowed"),
        ({"decision": "not_entity", "entity": "the"}, "name_invalid"),
    ],
)
def test_a_decision_the_fields_cannot_make_is_refused_before_any_read(
    fields: dict, reason: str
) -> None:
    sent = {"org": "acme", "namespace": "home", "entity": "billing", **fields}
    with pytest.raises(ValidationError) as refused:
        asyncio.run(handle_entity_decide(EntityDecideInput(**sent)))
    assert refused.value.extra["reason"] == reason
