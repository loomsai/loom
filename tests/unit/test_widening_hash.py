"""The `preview_sha256` of a confirmed widening (`server/identity/domain/widening.py`): a
stable value over the change and who then reads, whatever order or spelling the grants
come in, and blind to every count."""

from __future__ import annotations

import hashlib

from server.identity.domain.widening import decision_hash

CHANGE = {
    "op": "knowledge.source.worker_assign",
    "org": "acme",
    "namespace": "docs",
    "name": "notes",
    "source_id": "11111111-2222-4333-8444-555555555555",
    "version": 3,
    "access": "namespace",
}
GRANTS = [("Alice@example.com", "reader"), ("sa:host-control", "admin")]
# The canonical form: sorted keys, no spaces, grants lower-cased and sorted.
CANONICAL = (
    '{"audience_grants":[],"change":{"access":"namespace","name":"notes",'
    '"namespace":"docs","op":"knowledge.source.worker_assign","org":"acme",'
    '"source_id":"11111111-2222-4333-8444-555555555555","version":3},'
    '"grants":[["alice@example.com","reader"],["sa:host-control","admin"]],'
    '"labels":{},"removals":[]}'
)
GOLDEN = "286b0fcfda37044507e985f079103ebf4b0c697d9c56e283f166cb1e20137703"


def test_the_hash_is_the_sha256_of_its_canonical_form() -> None:
    """Fails when the hash a dry run answered stops matching the one a confirm computes
    after an upgrade: any change to the canonical form refuses every pending confirm."""
    assert hashlib.sha256(CANONICAL.encode()).hexdigest() == GOLDEN
    assert decision_hash(CHANGE, grants=GRANTS) == GOLDEN


def test_grant_order_spelling_and_repeats_do_not_count() -> None:
    """Fails when two reads of the same grants, in another order, with a subject's case
    changed or a grant read twice, give different hashes."""
    again = [("sa:host-control", "admin"), ("alice@example.com", "reader"), GRANTS[0]]
    assert decision_hash(CHANGE, grants=again) == GOLDEN


def test_who_reads_and_what_changes_count() -> None:
    """Fails when another grant, another role, another access or another row version
    gives the same hash. That the counts a preview answers leave it alone is
    `test_assigned_switch_plan.py::test_the_hash_holds_while_only_the_counts_move`."""
    assert decision_hash(CHANGE, grants=[*GRANTS, ("bob@example.com", "reader")]) != GOLDEN
    assert decision_hash(CHANGE, grants=[GRANTS[0], ("sa:host-control", "writer")]) != GOLDEN
    assert decision_hash({**CHANGE, "access": "mirrored"}, grants=GRANTS) != GOLDEN
    assert decision_hash({**CHANGE, "version": 4}, grants=GRANTS) != GOLDEN
    # The terms of later kinds of widening are their own, and empty for this one.
    assert decision_hash(CHANGE, grants=GRANTS, audience_grants=["team"]) != GOLDEN
    assert decision_hash(CHANGE, grants=GRANTS, labels={}, removals=()) == GOLDEN
