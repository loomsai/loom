"""Whether a namespace is the caller's own (`capture_review.own`), whose captures the
`mine` listing holds there (`capture_review.captures_of`) and who else sees them
(`capture_review.visible_to`), when a capture's `proposed` and `expire_offered_before`
are settled, and which texts its writer dropped before (`capture_review.rejected_before`)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.memory.app import capture_review
from server.operations.base import Role
from tests.unit.principals import acting_as, principal
from tests.unit.proposal_caller import own_namespace
from tests.unit.single_user import from_peer, serve


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[bool | Exception]:
    """`namespace_is_own` answers each queued value in turn (raising an exception) and
    removes it. Each test names a namespace of its own, which no cache entry holds yet."""
    from server.identity.app import namespace

    answers: list[bool | Exception] = []

    async def is_own(org: str, ns: str, auth: AuthInfo | None) -> bool:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(namespace, "namespace_is_own", is_own)
    return answers


async def test_own_true_is_cached(reads: list[bool | Exception]) -> None:
    reads.append(True)
    with acting_as(principal("writer")):
        assert await capture_review.own("o", "cached") and await capture_review.own("o", "cached")
    assert reads == []


async def test_own_false_not_cached(reads: list[bool | Exception]) -> None:
    """Fails when a False, or a read that failed, is kept: a passing failure must not
    stick."""
    reads.extend([False, RuntimeError("directory unavailable"), True])
    with acting_as(principal("writer")):
        assert not await capture_review.own("o", "unkept")
        with pytest.raises(RuntimeError):
            await capture_review.own("o", "unkept")
        assert await capture_review.own("o", "unkept")
    assert reads == []


async def test_own_is_kept_per_credential(reads: list[bool | Exception]) -> None:
    """Fails when one credential's True answers for another credential of the same
    subject, as a general token and a personal token share one."""
    reads.extend([True, False])
    with acting_as(principal("writer", subject="ana", token_id="personal")):
        assert await capture_review.own("o", "per-credential")
    with acting_as(principal("writer", subject="ana", token_id="general")):
        assert not await capture_review.own("o", "per-credential")
    assert reads == []


ADMIN = principal("admin", subject="alice", service_account=False)
WRITER = principal("writer", subject="bob", service_account=False)
AGENT = principal("admin", subject="sa:agent")


@pytest.mark.parametrize(
    ("auth", "own", "want"),
    [
        (ADMIN, True, ""),
        (ADMIN, False, "me"),
        (WRITER, True, "me"),
        # A service account is no person, whatever its role.
        (AGENT, True, "me"),
    ],
    ids=["admin, own", "admin, shared", "writer, own", "service account, own"],
)
async def test_captures_of(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, own: bool, want: str
) -> None:
    """Fails when `mine` lists every capture to a caller who may not keep each of them,
    or only its own to a person administering a namespace that is its own."""
    from server.auth import authz

    async def admits(self: authz.CachedGate, namespace: str, role: Role) -> bool:
        return role in self.auth.roles

    monkeypatch.setattr(authz.CachedGate, "admits", admits)
    own_namespace(monkeypatch, own)
    with acting_as(auth):
        assert await capture_review.captures_of("o", "n", "me") == want


async def test_the_single_user_lists_every_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the one user of a local single-user server lists only its own."""
    serve(monkeypatch)
    own_namespace(monkeypatch, True)
    with acting_as(None), from_peer():
        assert await capture_review.captures_of("o", "n", "human:you") == ""


async def test_no_single_user_from_another_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a call without a token from another host lists every capture."""
    serve(monkeypatch)
    own_namespace(monkeypatch, True)
    with acting_as(None), from_peer("10.0.0.7"):
        assert await capture_review.captures_of("o", "n", "process:x") == "process:x"


async def test_mine_without_a_writer_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a `mine` listing with no writer behind the call reads proposals."""
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops

    def no_client() -> Any:
        raise AssertionError("a mine listing with no writer reads nothing")

    monkeypatch.setattr(proposals_ops, "get_client", no_client)
    with acting_as(None):
        out = await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n", mine=True)
        )
    assert (out.total, out.proposals) == (0, [])


@pytest.mark.parametrize(("own", "mine"), [(False, True), (True, True), (True, False)])
async def test_mine_counts_only_the_captures_the_caller_decides(
    monkeypatch: pytest.MonkeyPatch, own: bool, mine: bool
) -> None:
    """Fails when a writer's `mine` count holds another writer's rows or a proposal that is
    not a capture, or when a listing without `mine` is narrowed."""
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals, proposals_ops
    from server.memory.domain.capture_review import CAPTURE_SQL
    from server.memory.domain.proposal_policy import ProposalPolicy

    sent: list[tuple[str, dict[str, Any]]] = []

    class CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append((sql, dict(params or {})))
            # `count_pending` answers `n`; a `mine` count answers `waiting` and `expiring`.
            return [{"n": 3, "waiting": 3, "expiring": 1}]

    async def policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy()

    monkeypatch.setattr(proposals_ops, "get_client", CH)
    monkeypatch.setattr(proposals, "policy_for", policy)
    own_namespace(monkeypatch, own)
    with acting_as(principal("writer", subject="sa:agent")):
        out = await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n", mine=mine, count_only=True)
        )
    ((sql, params),) = sent
    assert (out.total, out.expiring_3d) == (3, 1 if mine else 0)
    assert (CAPTURE_SQL in sql, "actor = {me:String}" in sql) == (mine, mine)
    assert params.get("me") == ("process:sa:agent" if mine else None)


def _capture_request(**fields: Any) -> Any:
    from server.memory.api.models_bulk import MemorySetFromMessagesInput

    body: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "session_id": "s1",
        "messages": [{"role": "user", "content": "Deploys run on Tuesdays."}],
    }
    return MemorySetFromMessagesInput(**{**body, **fields})


@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("own", [True, False], ids=["own", "shared"])
async def test_capture_review_is_settled_when_the_request_arrives(
    monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """Fails when a deferred capture keeps `proposed` in a namespace that is not the
    caller's own, or loses it in one that is, or when the dropped field is not named in
    `ignored_args`."""
    from server.memory.app import extraction_queue
    from server.memory.app.extract import handler

    queued: list[Any] = []

    async def enqueue(input: Any, *, scope: Any, rule_agent: str = "", ch: Any = None) -> str:
        queued.append(input)
        return "q1"

    monkeypatch.setattr(extraction_queue, "enqueue", enqueue)
    own_namespace(monkeypatch, own)
    with acting_as(principal("writer", subject="sa:agent")):
        out = await handler.handle_memory_set_from_messages(
            _capture_request(defer=True, proposed=True)
        )
    (stored,) = queued
    assert stored.proposed is own
    assert out.ignored_args == ([] if own else ["proposed"])


@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("own", [True, False], ids=["own", "shared"])
async def test_an_offer_time_alone_is_settled_when_the_request_arrives(
    monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """Fails when `expire_offered_before` sent without `proposed` (review turned off while
    memories still wait) is kept in a namespace that is not the caller's own, is lost in
    one that is, or is dropped without being named in `ignored_args`."""
    from server.memory.app import extraction_queue
    from server.memory.app.extract import handler

    queued: list[Any] = []

    async def enqueue(input: Any, *, scope: Any, rule_agent: str = "", ch: Any = None) -> str:
        queued.append(input)
        return "q1"

    monkeypatch.setattr(extraction_queue, "enqueue", enqueue)
    own_namespace(monkeypatch, own)
    offer = "2026-01-02T03:04:05Z"
    with acting_as(principal("writer", subject="sa:agent")):
        out = await handler.handle_memory_set_from_messages(
            _capture_request(defer=True, expire_offered_before=offer)
        )
    (stored,) = queued
    assert (stored.expire_offered_before is not None) is own and not stored.proposed
    assert out.ignored_args == ([] if own else ["expire_offered_before"])


async def test_a_capture_without_review_reads_no_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when every capture pays the ownership read, also one that asks for no
    review, or when a replay, which has no token and was settled when it was queued,
    asks again and could drop `proposed`."""
    from server.memory.api.models_bulk import MemorySetFromMessagesOutput
    from server.memory.app.extract import handler

    async def no_read(*_a: Any, **_k: Any) -> bool:
        raise AssertionError("ownership is read on the request path, for a review field only")

    seen: list[Any] = []

    async def extract(input: Any, rule_agent: str, learnings_on: bool) -> Any:
        seen.append(input)
        return MemorySetFromMessagesOutput()

    monkeypatch.setattr(capture_review, "own", no_read)
    monkeypatch.setattr(handler, "_set_from_messages", extract)
    await handler.handle_memory_set_from_messages(_capture_request(), rule_agent="")
    replay = _capture_request(proposed=True)
    out = await handler.handle_memory_set_from_messages(replay, rule_agent="", replayed=True)
    assert [s.proposed for s in seen] == [False, True]
    assert out.ignored_args == []


async def test_rejected_before_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an unread history refuses the capture, or goes unnoted: the text is
    proposed again, which its writer can drop again."""
    from server.observability import degradations

    class Down:
        async def query_all(self, *_a: Any, **_k: Any) -> list[Any]:
            raise RuntimeError("ClickHouse unavailable")

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda op, effect, e: noted.append((op, effect)))
    batch = SimpleNamespace(org="o", namespace="n")
    with acting_as(principal("writer", subject="sa:agent")):
        assert await capture_review.rejected_before(Down(), batch, ["a" * 64]) == set()
    assert noted == [("memory", "rejected_before_unchecked")]


@pytest.mark.parametrize("own", [True, False], ids=["own", "shared"])
async def test_visible_to(monkeypatch: pytest.MonkeyPatch, own: bool) -> None:
    """Fails when a caller to whom the namespace is not its own sees the captures
    another writer's review holds, or when one to whom it is sees only its own."""
    own_namespace(monkeypatch, own)
    with acting_as(principal("admin", subject="alice", service_account=False)):
        assert await capture_review.visible_to("o", "n") == (None if own else "human:alice")


async def test_the_badge_count_is_kept_per_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when one caller's count, which may hold captures it alone sees, answers
    another caller's badge, or when a cached count reads ownership again."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import conflicts_ops

    asked: list[str | None] = []
    reads: list[str] = []

    class Repo:
        async def count_review(self, org: str, ns: str, **kw: Any) -> tuple[int, int, int]:
            asked.append(kw["visible_to"])
            return 0, 2 if kw["visible_to"] is None else 1, 0

    async def is_own(org: str, ns: str) -> bool:
        reads.append(ns)
        return capture_review.credential()[1] == "alice"

    monkeypatch.setattr(capture_review, "own", is_own)
    conflicts_ops.reset_conflicts_count_cache()
    alice = principal("admin", subject="alice", service_account=False, token_id="t-alice")
    bob = principal("admin", subject="bob", service_account=False, token_id="t-bob")
    counts = []
    for caller in (alice, bob, alice, bob):
        with acting_as(caller):
            counts.append(
                await conflicts_ops._review_counts_cached(Repo(), "o", "n", WHOLE_NAMESPACE)
            )
    assert [c[1] for c in counts] == [2, 1, 2, 1]
    assert asked == [None, "human:bob"]
    assert reads == ["n", "n"], "a cached count reads no ownership"
    conflicts_ops.reset_conflicts_count_cache()
