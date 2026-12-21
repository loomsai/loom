"""Who decides a proposal (`proposals.Decider`), on clickhouse-local against the real
table: an administrator decides any proposal and attests what it keeps; in a namespace
that is the caller's own, a writer also keeps, drops and reopens the session memories it
wrote (captures) and nothing else, and its keep attests nothing; elsewhere a writer
decides nothing. `single_user_person` is the real function: no single user here."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from server.auth.context import current_auth as _bound_auth
from server.auth.jwt import AuthInfo
from server.core.hashing import sha256_value
from server.memory.app import proposals as p
from server.memory.domain import memory_stage, trust
from server.memory.domain import proposal_policy as pp
from server.memory.domain import proposal_triage as triage
from server.operations.base import Role
from tests.unit.principals import acting_as, principal
from tests.unit.proposal_caller import decide_as_caller, own_namespace
from tests.unit.test_proposal_decide import _Bench, _id, needs_clickhouse
from tests.unit.test_proposal_decide import bench as bench  # the fixture

pytestmark = needs_clickhouse

AGENT = principal("writer", subject="sa:agent")  # writes as process:sa:agent
OTHER = "process:sa:other"
ALICE = principal("admin", subject="alice", service_account=False)  # human:alice
TAGS = ["topic:deploys", "source_role:assistant", "decision:proposed"]

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_id, memory_key, value, value_json, "
    "status, requires_review, actor, content_sha256, version, source_class, tags, "
    "rejection_reason, updated_at"
)


def _row(
    n: int,
    key: str,
    text: str,
    *,
    actor: str = "process:sa:agent",
    capture: bool = True,
    status: str = "proposed",
    user: str = "-",
) -> str:
    """One proposal: a capture (extracted from session `s1`) or a namespace-wide one."""
    session, source = ("s1", "extracted") if capture else ("-", "asserted")
    rejected = "dropped" if status == "rejected" else ""
    return (
        f"('o', 'n', 'a', '{user}', '{session}', '{_id(n)}', '{key}', '{text}', '{{}}', "
        f"'{status}', 1, '{actor}', '{sha256_value(text)}', 1, '{source}', {TAGS!r}, "
        f"'{rejected}', '2020-01-01 00:00:00')"
    )


@pytest.fixture
def desk(bench: _Bench, monkeypatch: pytest.MonkeyPatch) -> _Bench:
    """The bench with the bound principal as the caller: ADMIN from its role claim, its
    subject its only alias."""
    from server.auth import aliases, authz, context

    async def admits(self: authz.CachedGate, namespace: str, role: Role) -> bool:
        return role in self.auth.roles

    async def no_aliases(org: str, subject: str, ch: Any) -> list[str]:
        return [subject]

    monkeypatch.setattr(context, "current_auth", _bound_auth)
    monkeypatch.setattr(authz.CachedGate, "admits", admits)
    monkeypatch.setattr(aliases, "read_aliases", no_aliases)
    return bench


async def _seed(desk: _Bench, *rows: str) -> None:
    await desk.ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES " + ", ".join(rows))


async def _decide(
    auth: AuthInfo, decision: str, texts: dict[str, str], desk: _Bench
) -> list[p.DecideResult]:
    """`decision` on each key, by `auth` under its own actor, naming the text it read."""
    hashes = {key: sha256_value(text) for key, text in texts.items()}
    actor = trust.actor_for(auth.subject, is_service_account=auth.is_service_account)
    with acting_as(auth):
        return await decide_as_caller(
            "o", "n", list(texts), decision, actor=actor, approved_sha256=hashes, ch=desk.ch
        )


async def _heads(desk: _Bench) -> dict[str, dict[str, Any]]:
    rows = await desk.ch.query_all(
        "SELECT memory_key, status, verified_by, tags, requires_review, rejection_reason, "
        "updated_at FROM loom.memory FINAL"
    )
    return {r["memory_key"]: r for r in rows}


def _audited(desk: _Bench) -> list[tuple[str, str, bool]]:
    return [
        (s["event"], s["memory_key"], bool(s.get("self_review"))) for a in desk.audits for s in a
    ]


async def test_an_independent_admin_attests(desk: _Bench) -> None:
    """Fails when an administrator's keep of another writer's proposal attests nothing,
    or changes the tags of a proposal that is not a capture."""
    await _seed(desk, _row(1, "k", "a fact", capture=False))
    [out] = await _decide(ALICE, "accept", {"k": "a fact"}, desk)
    head = (await _heads(desk))["k"]
    assert (out.decided, head["status"], head["verified_by"]) == (True, "active", "human:alice")
    assert head["tags"] == TAGS
    assert _audited(desk) == [("memory.proposal_accept", "k", False)]


async def test_an_admin_keeps_its_own_capture_without_attesting(
    desk: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an administrator keeping the capture it wrote, in a namespace that is its
    own, is refused as not independent, or its keep attests."""
    own_namespace(monkeypatch, True)
    await _seed(desk, _row(1, "k", "a fact", actor="human:alice"))
    [out] = await _decide(ALICE, "accept", {"k": "a fact"}, desk)
    head = (await _heads(desk))["k"]
    assert (out.decided, head["status"], head["verified_by"]) == (True, "active", "")
    assert head["tags"] == memory_stage.adopted_tags(TAGS, roles=("user",))
    assert _audited(desk) == [("memory.proposal_accept", "k", True)]


async def test_an_admin_keeps_its_own_capture_on_its_own_call_reading_no_rule(
    desk: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an administrator keeping the capture it wrote, on its own call, reads
    the namespace's review rule, so a rule that cannot be read refuses a keep it does not
    decide."""
    from server.core.errors import OverloadedError
    from server.memory.app import review_routes
    from tests.unit.principals import over_http

    async def unread(*_a: Any) -> bool:
        raise OverloadedError("the namespace's review rule could not be read")

    monkeypatch.setattr(review_routes, "rule_on", unread)
    own_namespace(monkeypatch, True)
    await _seed(desk, _row(1, "k", "a fact", actor="human:alice"))
    with over_http():
        [out] = await _decide(ALICE, "accept", {"k": "a fact"}, desk)
    assert (out.decided, out.status) == (True, "active")
    assert _audited(desk) == [("memory.proposal_accept", "k", True)]


async def test_an_unread_rule_refuses_a_batch_that_holds_an_admins_own_proposal(
    desk: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch holding an administrator's own capture beside a proposal they
    made that is no capture passes on a review rule that could not be read, or writes
    either row; or when the capture decided alone then reads the rule or is not kept."""
    from server.core.errors import OverloadedError
    from server.memory.app import review_routes
    from tests.unit.principals import over_http

    asked: list[str] = []

    async def unread(org: str, namespace: str) -> bool:
        asked.append(namespace)
        raise OverloadedError("the namespace's review rule could not be read")

    monkeypatch.setattr(review_routes, "rule_on", unread)
    own_namespace(monkeypatch, True)
    said, proposed = "a fact I said", "a fact I proposed"
    await _seed(
        desk,
        _row(1, "said", said, actor="human:alice"),
        _row(2, "proposed", proposed, actor="human:alice", capture=False),
    )
    with over_http(), pytest.raises(OverloadedError):
        await _decide(ALICE, "accept", {"said": said, "proposed": proposed}, desk)
    heads = await _heads(desk)
    assert {key: head["status"] for key, head in heads.items()} == {
        "said": "proposed",
        "proposed": "proposed",
    }
    with over_http():
        [kept] = await _decide(ALICE, "accept", {"said": said}, desk)
    assert (kept.decided, kept.status, asked) == (True, "active", ["n"])


async def test_a_writer_keeps_drops_and_reopens_its_captures(
    desk: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a writer cannot decide the captures it wrote in its own namespace, its
    keep attests, or the kept row still reads as undecided."""
    own_namespace(monkeypatch, True)
    await _seed(desk, _row(1, "kept", "keep me"), _row(2, "dropped", "drop me"))
    [kept] = await _decide(AGENT, "accept", {"kept": "keep me"}, desk)
    [dropped] = await _decide(AGENT, "reject", {"dropped": "drop me"}, desk)
    assert kept.decided and dropped.decided
    heads = await _heads(desk)
    assert (heads["kept"]["status"], heads["kept"]["verified_by"]) == ("active", "")
    adopted = memory_stage.adopted_tags(TAGS, roles=("user",))
    assert heads["kept"]["tags"] == adopted and "decision:proposed" not in adopted
    assert heads["dropped"]["status"] == "rejected"
    [reopened] = await _decide(AGENT, "reopen", {"dropped": "drop me"}, desk)
    assert (reopened.decided, reopened.status) == (True, "proposed")
    assert _audited(desk) == [
        ("memory.proposal_accept", "kept", True),
        ("memory.proposal_reject", "dropped", False),
        ("memory.proposal_reopen", "dropped", False),
    ]
    assert desk.mirrored == ["kept", "dropped", "dropped"]


async def test_attesting_keep_of_capture_adopts(
    desk: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an administrator's attesting keep of another writer's capture, in a
    namespace that is its own, leaves `decision:proposed`, or when the same keep of a
    proposal that is not a capture changes its tags."""
    own_namespace(monkeypatch, True)
    await _seed(
        desk, _row(1, "capture", "said in a session"), _row(2, "plain", "a fact", capture=False)
    )
    out = await _decide(ALICE, "accept", {"capture": "said in a session", "plain": "a fact"}, desk)
    assert [r.decided for r in out] == [True, True]
    heads = await _heads(desk)
    assert heads["capture"]["verified_by"] == heads["plain"]["verified_by"] == "human:alice"
    assert heads["capture"]["tags"] == memory_stage.adopted_tags(TAGS, roles=("user",))
    assert heads["plain"]["tags"] == TAGS


@pytest.mark.parametrize("decision", ["accept", "reject"])
async def test_a_writer_decides_no_other_row(
    desk: _Bench, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """Fails when a writer in its own namespace decides another writer's capture or its
    own proposal that is not a capture."""
    own_namespace(monkeypatch, True)
    await _seed(
        desk,
        _row(1, "theirs", "their capture", actor=OTHER),
        _row(2, "plain", "mine", capture=False),
    )
    out = await _decide(AGENT, decision, {"theirs": "their capture", "plain": "mine"}, desk)
    assert [(r.decided, r.status, r.code, r.reason) for r in out] == [
        (False, "proposed", triage.NOT_WRITER, triage.REASONS[triage.NOT_WRITER])
    ] * 2
    assert desk.audits == [] and desk.mirrored == []


@pytest.mark.parametrize("decision", ["accept", "reject", "reopen"])
async def test_a_writer_decides_nothing_in_a_shared_namespace(desk: _Bench, decision: str) -> None:
    """Fails when a writer's decision, even on its own capture, is not one 403 before any
    statement in a namespace that is not its own."""
    await _seed(
        desk, _row(1, "k", "my capture", status="rejected" if decision == "reopen" else "proposed")
    )
    before = await _heads(desk)
    with pytest.raises(HTTPException) as refused:
        await _decide(AGENT, decision, {"k": "my capture"}, desk)
    assert refused.value.status_code == 403
    assert refused.value.detail["code"] == "AUTH_INSUFFICIENT"
    assert await _heads(desk) == before and desk.audits == []


async def test_an_admin_rejects_and_reopens_any_row(desk: _Bench) -> None:
    """Fails when an administrator cannot reject or reopen another writer's proposal."""
    await _seed(desk, _row(1, "k", "their capture", actor=OTHER))
    [rejected] = await _decide(ALICE, "reject", {"k": "their capture"}, desk)
    [reopened] = await _decide(ALICE, "reopen", {"k": "their capture"}, desk)
    assert (rejected.decided, reopened.decided) == (True, True)
    assert (await _heads(desk))["k"]["status"] == "proposed"


async def test_a_reopen_names_its_text_and_waits_again_from_now(desk: _Bench) -> None:
    """Fails when a reopen applies with no hash, reopens a row that is not rejected, or
    leaves the reason or the old `updated_at` (the expiry clock of a capture)."""
    await _seed(
        desk,
        _row(1, "dropped", "a dropped text", status="rejected"),
        _row(2, "waiting", "still waiting"),
    )
    with acting_as(ALICE):
        [unnamed] = await decide_as_caller(
            "o", "n", ["dropped"], "reopen", actor="human:alice", ch=desk.ch
        )
    assert (unnamed.decided, unnamed.status, unnamed.code) == (
        False,
        "rejected",
        triage.HASH_REQUIRED,
    )
    [waiting] = await _decide(ALICE, "reopen", {"waiting": "still waiting"}, desk)
    assert (waiting.decided, waiting.status, waiting.code, waiting.memory_id) == (
        False,
        "proposed",
        triage.NOT_REJECTED,
        _id(2),
    )
    assert waiting.reason == triage.REASONS[triage.NOT_REJECTED]
    [reopened] = await _decide(ALICE, "reopen", {"dropped": "a dropped text"}, desk)
    head = (await _heads(desk))["dropped"]
    assert reopened.decided and head["status"] == "proposed" and head["requires_review"] == 1
    assert head["rejection_reason"] == "" and head["updated_at"].year > 2020


async def test_a_server_pass_rejects_without_a_caller_and_never_accepts(desk: _Bench) -> None:
    """Fails when the owner policy's reject is refused for want of a caller, or when a
    server pass can accept."""
    await _seed(desk, _row(1, "k", "a failing fact"))
    policy = pp.ProposalPolicy(mode="auto", reject_after_fails=1)
    [out] = await p.decide(
        "o",
        "n",
        ["k"],
        "reject",
        actor="process:proposal_policy",
        decider=p.INTERNAL,
        policy=policy,
        ch=desk.ch,
    )
    assert out.decided
    with pytest.raises(ValueError, match="never accepts"):
        await p.decide("o", "n", ["k"], "accept", actor="process:x", decider=p.INTERNAL, ch=desk.ch)


async def test_another_writers_twin_makes_no_pick_ambiguous(
    desk: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two pending rows of one key hold one text, one the writer's capture. Fails when the
    writer's keep answers `ambiguous` or decides the other writer's row."""
    own_namespace(monkeypatch, True)
    await _seed(
        desk,
        _row(1, "twin", "one text", user="u1"),
        _row(2, "twin", "one text", actor=OTHER, user="u2"),
    )
    [out] = await _decide(AGENT, "accept", {"twin": "one text"}, desk)
    assert (out.decided, out.memory_id) == (True, _id(1))
    rows = await desk.ch.query_all(
        "SELECT actor, status FROM loom.memory FINAL WHERE memory_key = 'twin' ORDER BY actor"
    )
    assert [(r["actor"], r["status"]) for r in rows] == [
        ("process:sa:agent", "active"),
        (OTHER, "proposed"),
    ]
