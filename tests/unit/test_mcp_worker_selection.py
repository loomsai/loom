import asyncio
import json
import ssl
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import create_autospec, patch
from uuid import UUID

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.knowledge.app.mcp_worker_read import WorkerReadChannel, WorkerReadRefused
from server.knowledge.app.mcp_worker_selection import SelectionAuthority, verify_worker_selection
from server.knowledge.domain import mcp_worker_setup as setup
from server.knowledge.domain.mcp_identity import ResourceIdentity, selection_sha256
from server.knowledge.domain.mcp_worker_source import ReaderConnection
from tests.unit.clock_fake import ManualClock, idle_time


def _reserving(channel):
    """Make a mocked channel's proof reservation yield its `check_access` mock."""

    @asynccontextmanager
    async def proof():
        yield channel.check_access

    channel.selection_proof = proof
    return channel


class TestSelectionVerification(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        connection = ReaderConnection("alice", UUID(int=1), UUID(int=2), 3, "b" * 64)
        self.authority = SelectionAuthority(
            "org", "team", UUID(int=4), UUID(int=5), 6, 7, connection
        )
        self.standing: SelectionAuthority | None = self.authority
        self.resources = tuple(
            ResourceIdentity(id=f"urn:document:{number}", type="resource") for number in range(5)
        )
        self.channel = _reserving(create_autospec(WorkerReadChannel, instance=True))
        self.started: list[str] = []
        self.inflight = 0
        self.peak = 0

    async def _current(self):
        return self.standing

    async def _check_only(self, scope, *, require_current):
        self.assertEqual(scope, await require_current())
        self.assertEqual(scope.connection_id, self.authority.connection.connection_id)
        self.assertEqual(scope.source_owner, self.authority.connection)
        self.started.append(scope.resource_id)
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            await asyncio.sleep(0)
            self.assertEqual(scope, await require_current())
        finally:
            self.inflight -= 1

    async def _verify(self):
        return await verify_worker_selection(
            self.authority,
            self.resources,
            mode="snapshot",
            channel=self.channel,
            current=self._current,
        )

    async def test_all_resources_are_checked_under_sealed_destination_and_bounded_concurrency(self):
        self.channel.check_access.side_effect = self._check_only
        receipt = await self._verify()
        self.assertEqual(self.started, [item.id for item in self.resources])
        self.assertEqual(self.peak, 2)
        self.assertEqual(self.inflight, 0)
        self.assertEqual(receipt.resources_sha256, selection_sha256(self.resources))
        self.assertEqual(receipt.destination_id, self.authority.destination_id)
        self.assertEqual(receipt.source_id, self.authority.source_id)
        self.assertEqual(receipt.selection_generation, self.authority.selection_generation)

    async def test_the_grant_is_as_old_as_its_oldest_check_counted_from_its_request(self):
        # Each check takes ten wall seconds; the first starts at 1,000.
        now = [1_000]

        async def check(scope, *, require_current):
            await self._check_only(scope, require_current=require_current)
            now[0] += 10

        self.channel.check_access.side_effect = check
        with patch("server.knowledge.app.mcp_worker_selection.time.time", lambda: now[0]):
            receipt = await self._verify()
        self.assertEqual(receipt.confirmed_at, 1_000)
        self.assertEqual(
            receipt.expires_at - receipt.confirmed_at, setup.MAX_SELECTION_GRANT_AGE_SECONDS
        )

    async def test_revocation_cancels_batch_without_a_grant_or_remaining_requests(self):
        async def read(scope, *, require_current):
            if scope.resource_id == self.resources[0].id:
                self.standing = replace(self.authority, approval_generation=8)
            await self._check_only(scope, require_current=require_current)

        self.channel.check_access.side_effect = read
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._verify()
        self.assertEqual(self.channel.check_access.await_count, 2)
        self.assertEqual(self.inflight, 0)


def test_the_largest_selection_is_proved_with_time_left_to_confirm() -> None:
    seconds = setup.proof_seconds(setup.MAX_SETUP_RESOURCES)
    # 120 rounds of two checks and the final authority check, two seconds each. The
    # oldest stamp, in whole seconds, is at most a second before the proof starts, and
    # setup reads whole seconds too, so at least 56 seconds remain to preview and confirm.
    assert seconds == 242
    assert setup.MAX_SELECTION_GRANT_AGE_SECONDS - seconds - 2 == 56


def _prove(count: int, per_check: float, *, first: float | None = None) -> tuple[int, float]:
    """Prove `count` identities against a worker taking `per_check` virtual seconds per
    check (`first` for the first identity); return the identities checked and the
    virtual time the proof took."""
    connection = ReaderConnection("alice", UUID(int=1), UUID(int=2), 3, "b" * 64)
    authority = SelectionAuthority("org", "team", UUID(int=4), UUID(int=5), 6, 7, connection)
    channel = _reserving(create_autospec(WorkerReadChannel, instance=True))
    checked: list[str] = []

    async def check(scope, *, require_current):
        assert await require_current() == scope
        slow = first is not None and scope.resource_id == "urn:d:0"
        await asyncio.sleep(first if slow else per_check)
        assert await require_current() == scope
        checked.append(scope.resource_id)

    async def current():
        return authority

    async def prove() -> float:
        loop = asyncio.get_running_loop()
        started = loop.time()
        await verify_worker_selection(
            authority, items, mode="snapshot", channel=channel, current=current
        )
        return loop.time() - started

    channel.check_access.side_effect = check
    items = tuple(ResourceIdentity(id=f"urn:d:{n}", type="resource") for n in range(count))
    # The loop runs on a manual clock: each wait jumps to the next timer, so a fixed check
    # time costs no wall time and no scheduling jitter.
    with asyncio.Runner() as runner, idle_time(runner.get_loop(), ManualClock(t=1000.0)):
        elapsed = runner.run(prove())
    return len(checked), elapsed


def test_the_largest_selection_is_proved_by_a_worker_within_the_check_bound() -> None:
    largest = setup.MAX_SETUP_RESOURCES
    assert _prove(largest, setup.SELECTION_CHECK_SECONDS / 2)[0] == largest
    with pytest.raises(WorkerReadRefused, match="^denied$"):
        _prove(largest + 1, setup.SELECTION_CHECK_SECONDS / 2)


def test_checks_near_their_bound_still_prove_the_largest_selection() -> None:
    largest = setup.MAX_SETUP_RESOURCES
    checked, elapsed = _prove(largest, 0.9 * setup.SELECTION_CHECK_SECONDS)
    assert checked == largest
    assert elapsed <= setup.proof_seconds(largest)


def test_a_check_past_its_bound_times_out() -> None:
    with pytest.raises(WorkerReadRefused, match="^timeout$"):
        _prove(4, 1.5 * setup.SELECTION_CHECK_SECONDS)
    # One slow identity fails the proof even when the whole proof is well in time.
    with pytest.raises(WorkerReadRefused, match="^timeout$"):
        _prove(10, 0.0, first=1.2 * setup.SELECTION_CHECK_SECONDS)


class TestSelectionOverAChannel(unittest.IsolatedAsyncioTestCase):
    """The proof through a real channel: access checks have slots of their own."""

    def setUp(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        connection = ReaderConnection("alice", UUID(int=1), UUID(int=2), 3, "b" * 64)
        self.authority = SelectionAuthority(
            "org", "team", UUID(int=4), UUID(int=5), 6, 7, connection
        )
        self.release_live = asyncio.Event()
        self.live_started = asyncio.Event()
        self.checks = 0
        self.in_flight = 0
        self.peak = 0

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        claims = jwt.decode(
            request.headers["authorization"].removeprefix("Bearer "),
            options={"verify_signature": False},
        )
        grant = claims["grant"]
        if request.url.path == "/v1/live":
            self.live_started.set()
            await self.release_live.wait()
            return httpx.Response(503)
        self.checks += 1
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0.01)  # two checks overlap
        finally:
            self.in_flight -= 1
        body = {
            "status": "ok",
            "request_id": grant["request_id"],
            "fetched_at": claims["iat"],
            "content_sha256": "a" * 64,
            "document": None,
        }
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=httpx.ByteStream(json.dumps(body).encode()),
        )

    def _channel(self, max_inflight: int) -> WorkerReadChannel:
        channel = WorkerReadChannel(
            worker_id=self.authority.connection.worker_id,
            origin="https://worker.example.test",
            issuer="loom",
            signing_key=self.key,
            grant_seconds=5,
            max_response_bytes=4096,
            max_inflight=max_inflight,
            tls=ssl.create_default_context(),
            _transport=httpx.MockTransport(self._answer),
        )
        self.addAsyncCleanup(channel.close)
        return channel

    async def _prove(self, channel: WorkerReadChannel, count: int):
        async def current():
            return self.authority

        items = tuple(ResourceIdentity(id=f"urn:d:{n}", type="resource") for n in range(count))
        return await verify_worker_selection(
            self.authority, items, mode="snapshot", channel=channel, current=current
        )

    async def test_one_live_slot_still_proves_a_selection_two_at_a_time(self):
        receipt = await self._prove(self._channel(max_inflight=1), 6)
        self.assertEqual(receipt.source_id, self.authority.source_id)
        self.assertEqual((self.checks, self.peak), (6, 2))

    async def test_a_proof_succeeds_while_live_reads_hold_every_live_slot(self):
        channel = self._channel(max_inflight=1)
        scope = self.authority.scope(ResourceIdentity(id="urn:live", type="resource"))

        async def still(scope=scope):
            return scope

        live = asyncio.create_task(channel.run(scope, require_current=still))
        try:
            await self.live_started.wait()
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await channel.run(scope, require_current=still)
            receipt = await self._prove(channel, 4)
            self.assertEqual(receipt.selection_generation, self.authority.selection_generation)
        finally:
            self.release_live.set()
            live.cancel()
            await asyncio.gather(live, return_exceptions=True)

    async def test_a_second_proof_is_refused_before_any_check(self):
        channel = self._channel(max_inflight=1)
        async with channel.selection_proof():
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await self._prove(channel, 4)
            self.assertEqual(self.checks, 0)
        await self._prove(channel, 2)
        self.assertEqual(self.checks, 2)
