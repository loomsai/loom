"""What an act on a document becomes once a person protected it, or protected an address
prefix of its namespace: an agent's act is locked, a person's and an exempt writer's
publish, and the refusal names the protector, the covering prefix and the act.

A defect these fail on: an agent writing past a protected document or a prefix, a person
or the sync writer refused, a shorter prefix named over the longer one covering the
address, a create under a prefix allowed, a replaced document judged as new text, a
prefix list past its bounds stored, or a kept prefix losing who set it."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import document_review as dr
from server.knowledge.domain import review_rules
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

AGENT, PERSON = "process:ci-bot", "human:dana"
AT = datetime(2026, 1, 2, 3, 4, 5)
RULES = dr.ReviewRules(
    protected_prefixes=(
        dr.ProtectedPrefix("policies/", "human:ada", AT),
        dr.ProtectedPrefix("policies/hr/", "human:bo", AT),
    )
)
ACTS = ["knowledge.upsert", "knowledge.bulk_add", "knowledge.ingest", "knowledge.delete"]


@pytest.mark.parametrize("name", [*ACTS, "knowledge.move", "knowledge.update_metadata"])
def test_an_agents_act_on_a_protected_document_is_locked(name: str) -> None:
    verdict = dr.decide(
        name, actor=AGENT, owner_kind="loom", uri="a.md", protected_by=PERSON, protected_at=AT
    )
    assert verdict == dr.Verdict("locked", PERSON, AT, None)  # no prefix covers it


@pytest.mark.parametrize("name", ACTS)
def test_a_person_and_the_sync_writer_pass_a_protected_document(name: str) -> None:
    for actor in (PERSON, SYNC_WORKER_ACTOR):
        verdict = dr.decide(name, actor=actor, owner_kind="source", protected_by=PERSON)
        assert verdict.decision == "publish"


def test_an_exempt_route_passes_a_protected_document() -> None:
    verdict = dr.decide("internal:source-sync", actor=AGENT, owner_kind="loom", protected_by=PERSON)
    assert verdict.decision == "publish"


def test_a_prefix_locks_existing_and_new_addresses_under_it_by_its_longest_cover() -> None:
    verdict = dr.decide(
        "knowledge.upsert", actor=AGENT, owner_kind="loom", uri="policies/hr/leave.md", rules=RULES
    )
    assert verdict == dr.Verdict("locked", "human:bo", AT, "policies/hr/")
    assert dr.decide(
        "knowledge.upsert", actor=AGENT, owner_kind="loom", uri="Policies/x.md", rules=RULES
    ) == dr.Verdict("publish")


def test_a_protected_document_names_its_protector_and_the_prefix_covering_it() -> None:
    verdict = dr.decide(
        "knowledge.delete",
        actor=AGENT,
        owner_kind="loom",
        uri="policies/a.md",
        protected_by=PERSON,
        rules=RULES,
    )
    assert verdict == dr.Verdict("locked", PERSON, None, "policies/")


def test_the_empty_prefix_covers_every_address() -> None:
    rules = dr.ReviewRules(protected_prefixes=(dr.ProtectedPrefix("", "human:ada", AT),))
    assert dr.covering_prefix("anything", rules.protected_prefixes) == rules.protected_prefixes[0]
    assert dr.covering_prefix("x", RULES.protected_prefixes) is None
    verdict = dr.decide("knowledge.upsert", actor=AGENT, owner_kind="loom", uri="x", rules=rules)
    assert verdict == dr.Verdict("locked", "human:ada", AT, "")


def test_new_text_on_a_repository_document_stays_mirrored_under_protection() -> None:
    verdict = dr.decide(
        "knowledge.upsert", actor=AGENT, owner_kind="repository", protected_by=PERSON
    )
    assert verdict.decision == "mirrored"


def test_a_replaced_document_is_judged_by_its_protection_alone() -> None:
    """Naming a document in `replaces` stores none of its text, so who owns its text does
    not matter: a protected document, or one a prefix covers, is locked to an agent, and
    a person passes."""
    assert dr.protection(actor=AGENT, uri="policies/a.md", rules=RULES) == dr.Verdict(
        "locked", "human:ada", AT, "policies/"
    )
    assert dr.protection(actor=AGENT, uri="a.md", protected_by=PERSON, protected_at=AT) == (
        dr.Verdict("locked", PERSON, AT, None)
    )
    assert dr.protection(actor=AGENT, uri="a.md", rules=RULES).decision == "publish"
    assert dr.protection(actor=PERSON, uri="a.md", protected_by=PERSON).decision == "publish"


def test_rules_are_read_only_where_they_decide() -> None:
    assert dr.needs_rules("knowledge.upsert", actor=AGENT, owner_kind="loom")
    assert dr.needs_rules("knowledge.delete", actor=AGENT, owner_kind="repository")
    assert not dr.needs_rules("knowledge.upsert", actor=AGENT, owner_kind="repository")
    assert not dr.needs_rules("knowledge.upsert", actor=PERSON, owner_kind="loom")
    assert not dr.needs_rules("internal:reindex", actor=AGENT, owner_kind="loom")
    assert not dr.needs_rules("knowledge.upsert", actor=SYNC_WORKER_ACTOR, owner_kind="loom")
    assert dr.rules_decide("knowledge.bulk_delete", actor=AGENT)
    assert not dr.rules_decide("internal:source-retire", actor=AGENT)
    assert not dr.rules_decide("knowledge.bulk_delete", actor=PERSON)


@pytest.mark.parametrize(
    ("name", "confirm", "act"),
    [
        ("knowledge.upsert", False, "upsert"),
        ("knowledge.update_metadata", True, "confirm"),
        ("knowledge.update_metadata", False, "update_metadata"),
        ("learnings.review", False, "create"),
        ("knowledge.bulk_delete", False, "bulk_delete"),
    ],
)
def test_a_refusal_names_the_act(name: str, confirm: bool, act: str) -> None:
    assert dr.refused_action(name, confirm=confirm) == act


def test_every_scope_setter_is_a_registered_op() -> None:
    from server.operations.registry import ALL_OPERATIONS

    names = {op.name for op in ALL_OPERATIONS}
    assert {op for op, _ in dr.SCOPE_SETTERS} <= names
    assert len({act for _, act in dr.SCOPE_SETTERS}) == len(dr.SCOPE_SETTERS)


def test_prefixes_are_kept_once_in_order_within_their_bounds() -> None:
    assert dr.normalized_prefixes(["b/", "a/", "b/"]) == ("b/", "a/")
    with pytest.raises(ValidationError) as many:
        dr.normalized_prefixes([f"p{i}/" for i in range(dr.PREFIXES_MAX + 1)])
    assert many.value.extra["reason"] == "prefixes" and "index" not in many.value.extra
    with pytest.raises(ValidationError) as long:
        dr.normalized_prefixes(["ok/", "x" * (dr.PREFIX_CHARS_MAX + 1)])
    assert long.value.extra["index"] == 1
    with pytest.raises(ValidationError) as control:
        dr.normalized_prefixes(["a\nb"])
    assert control.value.extra["index"] == 0


def test_a_kept_prefix_keeps_its_setter_and_an_added_one_is_stamped() -> None:
    stored = [review_rules.StoredPrefix(prefix="a/", set_by="human:ada", set_at=AT)]
    now = datetime(2026, 2, 1)
    change = review_rules.prefixes_change(stored, ("a/", "b/"), actor=PERSON, at=now)
    assert change.stored == (
        {"prefix": "a/", "set_by": "human:ada", "set_at": AT},
        {"prefix": "b/", "set_by": PERSON, "set_at": now},
    )
    assert (change.added, change.removed, change.changed) == (("b/",), (), True)
    cleared = review_rules.prefixes_change(stored, (), actor=PERSON, at=now)
    assert (cleared.stored, cleared.removed) == ((), ("a/",))
    assert not review_rules.prefixes_change(stored, ("a/",), actor=PERSON, at=now).changed
    assert review_rules.review_rules_of(stored) == dr.ReviewRules(
        protected_prefixes=(dr.ProtectedPrefix("a/", "human:ada", AT),)
    )
