"""A review is decided by a person who administers the namespace, acts under their own
name and wrote none of what they review (`server.identity.app.reviewers`)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from server.auth.jwt import AuthInfo
from server.identity.app import reviewers
from server.memory.app import proposals
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.proposal_caller import decide_as_caller, own_namespace
from tests.unit.single_user import NOT_LOCAL, NOT_THE_USER, from_peer, serve

ALICE = principal("admin", subject="Alice", service_account=False)
ROBOT = principal("admin", subject="sa:robot")

# (the reason, the caller, the actor the call names). The last three fail more than
# one test of the rule: the reason is the first test failed.
REFUSALS: list[tuple[str, AuthInfo | None, str]] = [
    ("signed_out", None, "human:Alice"),
    ("signed_out", principal("admin", subject="", service_account=False), "human:"),
    ("service_account", ROBOT, "process:sa:robot"),
    ("actor", ALICE, "human:bob"),
    ("role", principal("writer", subject="Alice", service_account=False), "human:Alice"),
    ("signed_out", None, "process:sa:robot"),
    ("service_account", principal("writer", subject="sa:robot"), "human:Alice"),
    ("actor", principal("writer", subject="Alice", service_account=False), "human:bob"),
]
REFUSAL_IDS = [
    "no principal",
    "no subject",
    "service account",
    "another actor",
    "not an administrator",
    "no principal, a process actor",
    "service account, another actor, not an administrator",
    "another actor, not an administrator",
]


@pytest.fixture()
def alias_reads(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """The gate answers from the token's role claim and the alias directory ties the
    subject to one email. Returns, per alias read, whether it was sequential."""
    from server.auth import aliases, authz
    from server.core.ch import sequential_reads_active

    async def admits(self: authz.CachedGate, namespace: str, role: Role) -> bool:
        assert (self.org, namespace, role) == (ORG, NAMESPACE, Role.ADMIN)
        return Role.ADMIN in self.auth.roles

    reads: list[bool] = []

    async def read_aliases(org: str, subject: str, ch: Any) -> list[str]:
        assert org == ORG
        reads.append(sequential_reads_active())
        return [subject, "Alice@Example.com"]

    monkeypatch.setattr(authz.CachedGate, "admits", admits)
    monkeypatch.setattr(aliases, "read_aliases", read_aliases)
    return reads


@pytest.mark.parametrize(("reason", "auth", "actor"), REFUSALS, ids=REFUSAL_IDS)
async def test_each_refusal_has_its_reason(
    alias_reads: list[bool], reason: str, auth: AuthInfo | None, actor: str
) -> None:
    """A refused caller gets no reviewer set and no alias read, and the reason is the
    first test failed: signed out, service account, actor, role."""
    with acting_as(auth), pytest.raises(reviewers.NotAReviewer) as refused:
        await reviewers.reviewer_subjects(ORG, NAMESPACE, actor)
    assert refused.value.reason == reason
    assert alias_reads == []


async def test_another_actor_is_refused(alias_reads: list[bool]) -> None:
    """An administrator reviews only as the actor their token gives: another name, kind
    or case is refused."""
    with acting_as(ALICE):
        reviewer = await reviewers.reviewer_subjects(ORG, NAMESPACE, "human:Alice")
        assert reviewer == reviewers.Reviewer(frozenset({"alice", "alice@example.com"}))
        assert alias_reads == [True]
        for other in ("human:bob", "process:Alice", "human:alice", "Alice", ""):
            with pytest.raises(reviewers.NotAReviewer) as refused:
                await reviewers.reviewer_subjects(ORG, NAMESPACE, other)
            assert refused.value.reason == "actor"
    assert alias_reads == [True]


def test_no_author_is_not_independent() -> None:
    """Content with no author, or with an author who is the reviewer under an alias in
    another case, has no independent reviewer."""
    subjects = {"alice", "alice@example.com"}
    assert reviewers.independent(subjects, {"bob"})
    assert not reviewers.independent(subjects, set())
    assert not reviewers.independent(subjects, {"ALICE@Example.com"})
    assert not reviewers.independent(subjects, {"bob", "Alice"})


def test_a_person_is_signed_in_and_not_a_service_account() -> None:
    with acting_as(ALICE):
        assert reviewers.person() is ALICE
    for auth in (None, ROBOT, principal("admin", subject="", service_account=False)):
        with acting_as(auth):
            assert reviewers.person() is None


@pytest.mark.parametrize(("reason", "auth", "actor"), REFUSALS, ids=REFUSAL_IDS)
async def test_proposal_refusal_is_unchanged(
    alias_reads: list[bool],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    auth: AuthInfo | None,
    actor: str,
) -> None:
    """`memory.proposal_decide` answers every reason with one 403 in a namespace that is
    not the caller's own, and the refused call runs no statement."""
    ch = RecordingCH()
    own_namespace(monkeypatch, False)
    with acting_as(auth), pytest.raises(HTTPException) as refused:
        await decide_as_caller(ORG, NAMESPACE, ["candidate"], "accept", actor=actor, ch=ch)
    assert refused.value.status_code == 403
    assert refused.value.detail == {
        "code": "AUTH_INSUFFICIENT",
        "message": "A human administrator must review the proposal.",
    }
    assert ch.statements() == []


async def test_the_local_single_user_reviews_without_independence(
    alias_reads: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the one user of a local single-user server, deciding over HTTP from
    this machine, is refused, is held to independence, or reviews under another name;
    or when an alias or grant read decides for it."""
    serve(monkeypatch)
    with from_peer():
        reviewer = await reviewers.reviewer_subjects(ORG, NAMESPACE, "human:you")
        assert reviewer == reviewers.Reviewer(frozenset({"you"}), single_user=True)
        assert reviewer.independent_of(["you"]) and reviewer.independent_of([])
        for other in ("human:alice", "process:you", ""):
            with pytest.raises(reviewers.NotAReviewer) as refused:
                await reviewers.reviewer_subjects(ORG, NAMESPACE, other)
            assert refused.value.reason == "actor"
    assert alias_reads == []
    # A person's reviewer is never waived.
    assert not reviewers.Reviewer(frozenset({"alice"})).independent_of(["Alice"])


@pytest.mark.parametrize("posture", NOT_LOCAL)
async def test_no_single_user_review_on_another_server(
    alias_reads: list[bool], monkeypatch: pytest.MonkeyPatch, posture: str
) -> None:
    """Fails when sign-in on, a bind beyond loopback or a public address lets a call
    without a token review."""
    serve(monkeypatch, **NOT_LOCAL[posture])
    with from_peer(), pytest.raises(reviewers.NotAReviewer) as refused:
        await reviewers.reviewer_subjects(ORG, NAMESPACE, "human:you")
    assert refused.value.reason == "signed_out"


@pytest.mark.parametrize("peer", NOT_THE_USER)
async def test_no_single_user_review_from_another_peer(
    alias_reads: list[bool], monkeypatch: pytest.MonkeyPatch, peer: str
) -> None:
    """Fails when a call from another host or over MCP reviews as the single user."""
    serve(monkeypatch)
    with from_peer(NOT_THE_USER[peer]), pytest.raises(reviewers.NotAReviewer) as refused:
        await reviewers.reviewer_subjects(ORG, NAMESPACE, "human:you")
    assert refused.value.reason == "signed_out"


@pytest.mark.parametrize("waived", [True, False])
async def test_the_reviewer_alone_decides_the_waiver(
    monkeypatch: pytest.MonkeyPatch, waived: bool
) -> None:
    """Fails when a proposal accept or a correction accept decides the single user's
    waiver anywhere but `Reviewer.independent_of`: with the waiver off, the single user is
    held to every test of independence, an unknown proposer, a proposer or an opener it
    is, and a report that cannot be read, as a person is."""
    from server.core.hashing import sha256_value
    from server.knowledge.app import corrections, report_refs
    from server.knowledge.domain import correction_plan as plan_rules
    from server.memory.domain import proposal_triage as triage

    you = reviewers.Reviewer(frozenset({"you"}), single_user=True)
    if not waived:
        monkeypatch.setattr(
            reviewers.Reviewer,
            "independent_of",
            lambda self, authors: reviewers.independent(set(self.subjects), authors),
        )

    def proposal(actor: str) -> Any:
        return type("Row", (), {"actor": actor, "value_truncated": False, "value": "v"})()

    sent = sha256_value("v")
    decider = proposals.Decider(reviewer=you, admin=True)
    refusals = [proposals._refusal(proposal(a), "accept", decider, sent) for a in ("", "human:you")]
    assert [code for code, _ in refusals] == (
        ["", ""] if waived else [triage.PROPOSER_UNKNOWN, triage.NOT_INDEPENDENT]
    )

    async def unreadable(*_: Any, **__: Any) -> dict[str, dict[str, Any]]:
        return {}

    monkeypatch.setattr(report_refs, "readable_reports", unreadable)
    item = {"item": "i1", "supports": ["report:r1"], "references": []}
    monkeypatch.setattr(plan_rules, "stored_items", lambda plan: [item])
    monkeypatch.setattr(plan_rules, "references", lambda item, namespace: [])
    rows = [
        {"org": ORG, "namespace": NAMESPACE, "opened_by": by, "plan": ""}
        for by in ("human:you", "process:loom")
    ]
    assert [await corrections.not_independent(row, you, None) for row in rows] == (
        ["", ""] if waived else ["actor", "filer"]
    )
