"""The enrollment challenge binds the account to the approval's own collection."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.knowledge.app import mcp_worker_enrollment_flow as flow_module
from server.knowledge.app.mcp_worker_enrollment import EnrollmentRefused
from server.knowledge.app.mcp_worker_enrollment_flow import (
    EnrollmentAuthority,
    EnrollmentRoute,
    _challenge,
    link_worker_account,
)
from server.knowledge.app.mcp_worker_read import WorkerReadRefused
from server.knowledge.domain.mcp_worker_source import ReaderConnection
from server.knowledge.store import pg_mcp_worker_enrollment as enrollment
from server.knowledge.store.pg_mcp_worker_enrollment import WriteOrigin


def _authority(collection: str = "team") -> EnrollmentAuthority:
    route = EnrollmentRoute(
        approval_org="org",
        approval_namespace=collection,
        worker_id=UUID(int=2),
        profile_digest="a" * 64,
        approval_generation=3,
        issuer="loom",
        grant_key=Mock(),
        worker_key=Mock(),
        channel=Mock(),
    )
    return EnrollmentAuthority(
        org="org",
        owner="alice",
        origin=WriteOrigin("agent", "-", "alice", "asserted"),
        route=route,
        current_generation=AsyncMock(return_value=3),
    )


def test_the_account_is_enrolled_in_the_approval_collection() -> None:
    challenge, _ = _challenge(_authority(), UUID(int=4), 1)
    assert challenge.account.namespace == "team"


def test_an_approval_without_a_collection_is_refused() -> None:
    with pytest.raises(EnrollmentRefused):
        _challenge(_authority(""), UUID(int=4), 1)


class _Flow:
    """A fake worker and enrollment store around one real `link_worker_account` run."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, generations=(3,)) -> None:
        self.grant_key, self.worker_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        self.statement_generation: int | None = None
        self.issued: list[enrollment.Challenge] = []
        self.consumed: list[tuple[enrollment.Challenge, str | None]] = []
        # What the conflicting-account case's consume answers, and each committed write.
        self.accepts = True
        self.committed: list[str] = []
        # Like `_ISSUE`, an unspent committed challenge refuses the connection's next issue.
        self.live: set[UUID] = set()
        # Whether a live challenge is the owner's own account's (`challenge_live`).
        self.live_is_own = True
        self.spent: list[UUID] = []
        self.spend_fails = False
        self.spend_hangs = False
        # The issue's commit lands, then the caller is cancelled before it returns.
        self.cancel_at_issue_commit = False
        # The approval generation each authority check reads, the last one repeating.
        self.generations = list(generations)
        route = EnrollmentRoute(
            approval_org="org",
            approval_namespace="team",
            worker_id=UUID(int=2),
            profile_digest="a" * 64,
            approval_generation=3,
            issuer="loom",
            grant_key=self.grant_key,
            worker_key=self.worker_key.public_key(),
            channel=Mock(request_enrollment=self._worker),
        )
        self.authority = EnrollmentAuthority(
            org="org",
            owner="alice",
            origin=WriteOrigin("agent", "-", "alice", "asserted"),
            route=route,
            current_generation=self._generation,
        )

        @asynccontextmanager
        async def owner_transaction(account):
            conn = Mock(writes=[])
            yield conn
            # Reached only when the block raised nothing.
            for write, nonce in conn.writes:
                if write == "spend" and nonce not in self.live:
                    continue  # like `_SPEND`, a nonce never issued or already spent matches nothing
                self.committed.append(write)
                if write == "issue":
                    self.live.add(nonce)
                else:
                    self.live.discard(nonce)
                if write == "spend":
                    self.spent.append(nonce)
            if self.cancel_at_issue_commit and ("issue", self.issued[-1].nonce) in conn.writes:
                raise asyncio.CancelledError()

        async def issue(conn, challenge, origin):
            if self.live:
                return False
            self.issued.append(challenge)
            conn.writes.append(("issue", challenge.nonce))
            return True

        async def consume(conn, challenge, *, resource_space):
            self.consumed.append((challenge, resource_space))
            conn.writes.append(("consume", challenge.nonce))
            return self.accepts

        async def spend(conn, challenge):
            if self.spend_fails:
                raise RuntimeError("synthetic spend failure")
            if self.spend_hangs:
                await asyncio.Future[None]()
            conn.writes.append(("spend", challenge.nonce))
            return True

        monkeypatch.setattr(enrollment, "owner_transaction", owner_transaction)
        monkeypatch.setattr(enrollment, "issue_challenge", issue)
        monkeypatch.setattr(enrollment, "consume_challenge", consume)
        monkeypatch.setattr(enrollment, "spend_challenge", spend)

        async def live(conn, account):
            return bool(self.live) and self.live_is_own

        monkeypatch.setattr(enrollment, "challenge_live", live)

    async def _generation(self, conn) -> int:
        return self.generations.pop(0) if len(self.generations) > 1 else self.generations[0]

    async def _worker(self, worker_id: UUID, grant: str) -> bytearray:
        claims = jwt.decode(
            grant,
            self.grant_key.public_key(),
            algorithms=["EdDSA"],
            audience=f"urn:loom:source-worker:{worker_id}:enrollment",
            issuer="loom",
        )
        binding = {**claims["binding"], "resource_space": "c" * 64}
        if self.statement_generation is not None:
            binding["generation"] = self.statement_generation
        statement = jwt.encode(
            {
                "iss": f"urn:loom:source-worker:{worker_id}",
                "aud": claims["aud"],
                "iat": claims["iat"],
                "exp": claims["exp"],
                "binding": binding,
            },
            self.worker_key,
            algorithm="EdDSA",
        )
        return bytearray(json.dumps({"statement": statement}).encode())

    async def link(self, seconds: float = 5):
        deadline = asyncio.get_running_loop().time() + seconds
        return await link_worker_account(
            self.authority, connection_id=UUID(int=4), generation=7, deadline=deadline
        )


@pytest.mark.asyncio
async def test_a_verified_statement_links_the_owners_account_once(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    linked = await flow.link()
    assert linked.binding == ReaderConnection("alice", UUID(int=2), UUID(int=4), 7, "a" * 64)
    assert linked.resource_space == "c" * 64
    assert flow.consumed == [(flow.issued[0], "c" * 64)]
    assert flow.committed == ["issue", "consume"] and flow.spent == []
    assert flow.issued[0].account.namespace == "team" and flow.issued[0].generation == 7


@pytest.mark.asyncio
async def test_an_approval_that_changes_before_consumption_links_nothing(monkeypatch) -> None:
    # Issue and both checks around the worker read see generation 3; consumption sees 4.
    flow = _Flow(monkeypatch, generations=(3, 3, 3, 4))
    with pytest.raises(EnrollmentRefused):
        await flow.link()
    assert len(flow.issued) == 1 and flow.consumed == []


@pytest.mark.asyncio
async def test_a_statement_for_another_generation_links_nothing(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    flow.statement_generation = 8
    with pytest.raises(EnrollmentRefused):
        await flow.link()
    assert len(flow.issued) == 1 and flow.consumed == []


@pytest.mark.asyncio
async def test_a_conflicting_account_refuses_and_commits_no_consumption(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    flow.accepts = False
    with pytest.raises(EnrollmentRefused):
        await flow.link()
    assert len(flow.consumed) == 1
    # The refused consumption rolled back; only the failed link's spend followed the issue.
    assert flow.committed == ["issue", "spend"]


@pytest.mark.asyncio
async def test_a_worker_that_never_answers_is_refused_at_the_deadline(monkeypatch) -> None:
    flow = _Flow(monkeypatch)

    async def silent(worker_id: UUID, grant: str) -> bytearray:
        await asyncio.Future[None]()
        raise AssertionError("the deadline did not cancel the request")

    flow.authority.route.channel.request_enrollment = silent
    async with asyncio.timeout(5):  # bounds the test if the deadline were not enforced
        with pytest.raises(EnrollmentRefused):
            await flow.link(seconds=0.05)
    assert len(flow.issued) == 1 and flow.consumed == []
    assert flow.spent == [flow.issued[0].nonce]
    flow.authority.route.channel.request_enrollment = flow._worker
    await flow.link()  # the spent challenge no longer refuses an immediate retry
    assert len(flow.issued) == 2 and flow.committed[-1] == "consume"


@pytest.mark.asyncio
async def test_a_failed_link_spends_its_challenge_so_the_owner_can_retry(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    answer = flow._worker

    async def failing(worker_id: UUID, grant: str) -> bytearray:
        raise WorkerReadRefused("unavailable")

    flow.authority.route.channel.request_enrollment = failing
    with pytest.raises(EnrollmentRefused):
        await flow.link()
    assert flow.spent == [flow.issued[0].nonce] and not flow.live
    flow.authority.route.channel.request_enrollment = answer
    await flow.link()
    assert len(flow.issued) == 2 and flow.committed[-1] == "consume"


@pytest.mark.asyncio
async def test_a_failed_spend_keeps_the_original_refusal(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    flow.statement_generation = 8
    flow.spend_fails = True
    with pytest.raises(EnrollmentRefused):
        await flow.link()
    assert flow.spent == [] and flow.live == {flow.issued[0].nonce}


@pytest.mark.asyncio
async def test_a_cancelled_link_spends_its_challenge_and_stays_cancelled(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    asked = asyncio.Event()

    async def waiting(worker_id: UUID, grant: str) -> bytearray:
        asked.set()
        await asyncio.Future[None]()
        raise AssertionError("the cancellation did not reach the request")

    flow.authority.route.channel.request_enrollment = waiting
    task = asyncio.create_task(flow.link())
    async with asyncio.timeout(5):
        await asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert flow.spent == [flow.issued[0].nonce] and not flow.live


@pytest.mark.asyncio
async def test_a_cancellation_at_the_issue_commit_still_spends(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    flow.cancel_at_issue_commit = True
    with pytest.raises(asyncio.CancelledError):
        await flow.link()
    assert flow.committed == ["issue", "spend"] and not flow.live


@pytest.mark.asyncio
@pytest.mark.parametrize(("own", "reason"), [(True, "overloaded"), (False, "denied")])
async def test_a_refused_issue_makes_no_spend(monkeypatch, own, reason) -> None:
    flow = _Flow(monkeypatch)
    spends = AsyncMock()
    monkeypatch.setattr(enrollment, "spend_challenge", spends)
    flow.live.add(UUID(int=99))  # another link's live challenge on this connection
    flow.live_is_own = own
    with pytest.raises(EnrollmentRefused) as refused:
        await flow.link()
    # Only the owner's own enrollment in flight is retryable; anyone else's use of the
    # connection ID reads as any refusal.
    assert refused.value.reason == reason
    assert flow.issued == []
    spends.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("overloaded", "overloaded"),
        ("timeout", "timeout"),
        ("unavailable", "unavailable"),
        ("denied", "denied"),
        ("reconnect", "denied"),
        ("unsupported", "denied"),
    ],
)
async def test_a_worker_failure_keeps_its_retryable_reason(monkeypatch, failure, reason) -> None:
    flow = _Flow(monkeypatch)

    async def failing(worker_id: UUID, grant: str) -> bytearray:
        raise WorkerReadRefused(failure)

    flow.authority.route.channel.request_enrollment = failing
    with pytest.raises(EnrollmentRefused) as refused:
        await flow.link()
    assert refused.value.reason == reason
    assert flow.spent == [flow.issued[0].nonce]


@pytest.mark.asyncio
async def test_a_passed_deadline_answers_timeout(monkeypatch) -> None:
    flow = _Flow(monkeypatch)

    async def silent(worker_id: UUID, grant: str) -> bytearray:
        await asyncio.Future[None]()
        raise AssertionError("the deadline did not cancel the request")

    flow.authority.route.channel.request_enrollment = silent
    async with asyncio.timeout(5):
        with pytest.raises(EnrollmentRefused) as refused:
            await flow.link(seconds=0.05)
    assert refused.value.reason == "timeout"


@pytest.mark.asyncio
async def test_a_changed_approval_is_denied_not_retryable(monkeypatch) -> None:
    flow = _Flow(monkeypatch, generations=(3, 3, 3, 4))
    with pytest.raises(EnrollmentRefused) as refused:
        await flow.link()
    assert refused.value.reason == "denied"


@pytest.mark.asyncio
async def test_a_hanging_spend_is_bounded_and_keeps_the_refusal(monkeypatch) -> None:
    monkeypatch.setattr(flow_module, "_SPEND_SECONDS", 0.05)
    flow = _Flow(monkeypatch)
    flow.statement_generation = 8
    flow.spend_hangs = True
    async with asyncio.timeout(5):  # bounds the test if the spend were not bounded
        with pytest.raises(EnrollmentRefused):
            await flow.link()
    assert flow.spent == []


@pytest.mark.asyncio
async def test_a_hanging_spend_after_the_deadline_keeps_the_refusal(monkeypatch) -> None:
    monkeypatch.setattr(flow_module, "_SPEND_SECONDS", 0.05)
    flow = _Flow(monkeypatch)
    flow.spend_hangs = True

    async def silent(worker_id: UUID, grant: str) -> bytearray:
        await asyncio.Future[None]()
        raise AssertionError("the deadline did not cancel the request")

    flow.authority.route.channel.request_enrollment = silent
    async with asyncio.timeout(5):  # bounds the test if the spend were not bounded
        with pytest.raises(EnrollmentRefused):
            await flow.link(seconds=0.05)


@pytest.mark.asyncio
async def test_a_hanging_spend_after_a_cancellation_stays_cancelled(monkeypatch) -> None:
    monkeypatch.setattr(flow_module, "_SPEND_SECONDS", 0.05)
    flow = _Flow(monkeypatch)
    flow.spend_hangs = True
    asked = asyncio.Event()

    async def waiting(worker_id: UUID, grant: str) -> bytearray:
        asked.set()
        await asyncio.Future[None]()
        raise AssertionError("the cancellation did not reach the request")

    flow.authority.route.channel.request_enrollment = waiting
    task = asyncio.create_task(flow.link())
    async with asyncio.timeout(5):
        await asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(5):  # a hanging spend surfaces as TimeoutError
            await task
