"""Session-content admission uses global durable state before a payload is checked,
validated or kept."""

from __future__ import annotations

import asyncio
from functools import partial
from unittest.mock import AsyncMock, Mock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.auth.session_protection import request_declaration
from server.core.errors import (
    BackendUnavailableError,
    OverloadedError,
    SessionProtectionRequiredError,
    classified,
)
from server.core.slots import acquire_slot
from server.knowledge.store import mirror_latch
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.clock_fake import ManualClock


@pytest.fixture
def kept_clock(monkeypatch):
    """The clock `mirror_latch` reads for its window, from 1000."""
    clock = ManualClock(t=1000)
    monkeypatch.setattr(mirror_latch, "monotonic", clock.monotonic)
    return clock


# What the gate answers for a proof that was not read, on every transport.
UNREADABLE = {
    "code": "BACKEND_UNAVAILABLE",
    "message": "Session protection state could not be confirmed; retry shortly",
    "operation": "session_protection",
    "outcome_unknown": False,
    "retry_after_s": 5,
    "category": "dependency",
    "retryable": True,
}


@pytest.mark.parametrize(
    "operation",
    [op for op in OPERATIONS_BY_NAME.values() if op.session_content],
    ids=lambda op: op.name,
)
@pytest.mark.parametrize("local_on", [False, True])
async def test_every_classified_operation_refuses_undeclared_clients(
    monkeypatch, operation, local_on
):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", local_on)
    monkeypatch.setattr(mirror_latch, "enabled", AsyncMock(return_value=True))
    ensure = AsyncMock()
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    with request_declaration({"headers": []}):
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(operation, None)
    assert ensure.await_count == int(local_on)


@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize(
    ("switch", "latched", "unavailable", "allowed"),
    [
        (False, False, False, True),
        (False, True, False, False),
        (False, False, True, False),
        (True, False, False, False),
        (True, True, False, False),
        (True, False, True, False),
    ],
)
async def test_durable_state_and_local_switch_have_one_constant_refusal(
    monkeypatch, declared, switch, latched, unavailable, allowed
):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", switch)
    enabled = AsyncMock(return_value=latched)
    ensure = AsyncMock()
    if unavailable:
        enabled.side_effect = mirror_latch.LatchUnavailable()
        ensure.side_effect = mirror_latch.LatchUnavailable()
    monkeypatch.setattr(mirror_latch, "enabled", enabled)
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    headers = [(b"x-loom-session-protection", b"v1")] if declared else []
    with request_declaration({"headers": headers}):
        may_admit = (declared and not (switch and unavailable)) or allowed
        if may_admit:
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        else:
            with pytest.raises(SessionProtectionRequiredError) as caught:
                await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
            assert classified(caught.value.to_detail(), caught.value.status_code) == {
                "code": "SESSION_PROTECTION_REQUIRED",
                "message": "This operation requires a client that protects session content",
                "category": "configuration",
                "retryable": False,
            }
    assert ensure.await_count == int(switch)
    assert enabled.await_count == int(not switch and not declared)


@pytest.mark.parametrize("switch", [False, True])
async def test_an_unreadable_proof_is_a_retryable_503(monkeypatch, mirror_latch_world, switch):
    """Fails when a proof that was not read answers as a set latch, the 409 a client does
    not resend; or when it admits; or when a latch read as set stops answering that 409."""
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", switch)
    world = mirror_latch_world
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    for error in (
        TimeoutError("private-backend detail"),
        OverloadedError("every ClickHouse connection of this process is busy; retry shortly"),
    ):
        with monkeypatch.context() as unread, request_declaration({"headers": []}):
            unread.setattr(world, "query_one", AsyncMock(side_effect=error))
            with pytest.raises(BackendUnavailableError) as caught:
                await gates.session_content(op, None)
        refusal = caught.value
        assert refusal.status_code == 503
        assert classified(refusal.to_detail(), refusal.status_code) == UNREADABLE
        assert refusal.headers() == {"Retry-After": "5"}
        assert not any(
            name in refusal.message.lower() for name in ("clickhouse", "keeper", "connection")
        )
        assert refusal.__cause__ is None and refusal.__suppress_context__
        assert not world.enabled and not world.leases

    world.enabled = True
    with request_declaration({"headers": []}):
        with pytest.raises(SessionProtectionRequiredError) as constant:
            await gates.session_content(op, None)
    assert classified(constant.value.to_detail(), constant.value.status_code) == {
        "code": "SESSION_PROTECTION_REQUIRED",
        "message": "This operation requires a client that protects session content",
        "category": "configuration",
        "retryable": False,
    }


def _behind_a_pool(world, monkeypatch, slots):
    """Each statement of `world` takes one of `slots` first, or is refused as the client
    refuses a statement that found none within `ch_pool_wait_ms`."""

    async def pooled(statement, sql, params=None):
        await acquire_slot(slots, "ClickHouse connection")
        try:
            return await statement(sql, params)
        finally:
            slots.release()

    monkeypatch.setattr(world, "query_one", partial(pooled, world.query_one))
    monkeypatch.setattr(world, "execute", partial(pooled, world.execute))


async def test_a_saturated_pool_refuses_retryably_and_admits_after(monkeypatch, mirror_latch_world):
    """Fails when a first write that met a full pool is answered 409 or admitted, or when
    the same write is still refused once the pool has a slot."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_pool_wait_ms", 5)
    world = mirror_latch_world
    held = 4
    slots = asyncio.Semaphore(held)
    _behind_a_pool(world, monkeypatch, slots)
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]

    async def first_writes():
        with request_declaration({"headers": []}):
            calls = [gates.session_content(op, None) for _ in range(20)]
            return await asyncio.gather(*calls, return_exceptions=True)

    for _ in range(held):
        await slots.acquire()
    refused = await first_writes()
    assert [type(answer) for answer in refused] == [BackendUnavailableError] * 20
    assert all(classified(answer.to_detail(), 503) == UNREADABLE for answer in refused)
    # No statement reached the store, so nothing was read, written or left behind.
    assert world.calls == [] and not world.leases

    for _ in range(held):
        slots.release()
    assert await first_writes() == [None] * 20
    # The twenty waited together: one proof answered them all.
    assert world.counts["barrier"] == 1 and not world.leases


async def test_a_store_short_of_shared_memory_refuses_retryably_and_admits_nothing(
    monkeypatch, mirror_latch_world
):
    """Fails when a proof one of whose statements ClickHouse had no shared memory for is
    answered 409 or admitted. Inside the proof's coordination session that refusal is the
    driver's error, not the client's `OverloadedError`."""
    world = mirror_latch_world
    query_one = world.query_one
    short = True

    async def read(sql, params=None):
        if short and sql == mirror_latch._HEAD:
            world.route("head")
            raise DatabaseError(
                "Code: 241. DB::Exception: (total) memory limit exceeded: private detail. "
                "(MEMORY_LIMIT_EXCEEDED)"
            )
        return await query_one(sql, params)

    monkeypatch.setattr(world, "query_one", read)
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    with request_declaration({"headers": []}):
        with pytest.raises(BackendUnavailableError) as caught:
            await gates.session_content(op, None)
        refusal = caught.value
        assert refusal.status_code == 503 and refusal.headers() == {"Retry-After": "5"}
        assert classified(refusal.to_detail(), refusal.status_code) == UNREADABLE
        assert refusal.__cause__ is None and refusal.__suppress_context__
        # The proof stopped at its head, and so did the one more the request was due: no
        # barrier was written and nothing is kept.
        assert world.calls == ["head"] * 2
        assert not world.enabled and not world.leases

        short = False
        assert await gates.session_content(op, None) is None
    assert world.counts["barrier"] == 1 and not world.leases


async def test_a_connection_lost_mid_proof_keeps_the_constant_refusal(
    monkeypatch, mirror_latch_world
):
    """Fails when a connection failure turns retryable: the store may have answered, so the
    proof refuses as a set latch does."""
    world = mirror_latch_world
    execute = world.execute

    async def dropped(sql, params=None):
        if sql.startswith("INSERT INTO loom._migration_lock"):
            world.route("barrier")
            raise OperationalError("Network Error: private peer detail")
        return await execute(sql, params)

    monkeypatch.setattr(world, "execute", dropped)
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    with request_declaration({"headers": []}):
        calls = [gates.session_content(op, None) for _ in range(20)]
        refused = await asyncio.gather(*calls, return_exceptions=True)
    assert [type(answer) for answer in refused] == [SessionProtectionRequiredError] * 20
    # One proof for the twenty, and the one more each was due, which they shared too.
    assert world.counts["barrier"] == 2 and not world.leases


async def test_an_ordinary_op_never_reads_or_repairs_privacy_state(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    enabled, ensure = AsyncMock(), AsyncMock()
    monkeypatch.setattr(mirror_latch, "enabled", enabled)
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    await gates.session_content(OPERATIONS_BY_NAME["memory.get"], None)
    enabled.assert_not_awaited()
    ensure.assert_not_awaited()


async def test_admission_reads_the_latch_once_a_window(monkeypatch, kept_clock, mirror_latch_world):
    """Fails when each session-content request runs a proof of its own, or when a proof
    answers a request that arrived `KEPT_SECONDS` after the latest request it was started
    for. The window counts from that request's arrival, not from the proof's end."""
    world = mirror_latch_world

    def entering(part):
        # Each proof takes one second from its slot to its statements.
        if part == "channel":
            kept_clock.advance(1)

    monkeypatch.setattr(world, "entering", entering)
    with request_declaration({"headers": []}):
        for _ in range(3):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.calls == ["head", "barrier", "ordered", "release", "tail"]
        # The proof took one second; its window counts from its request's arrival at 1000.
        assert kept_clock.monotonic() == 1001
        # Another process sets the latch: this one admits until 1005, and then reads it.
        world.enabled = True
        kept_clock.advance(3.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        kept_clock.advance(0.5)
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["head"] == 2
        # The set latch answers from that proof.
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert world.counts["head"] == 2 and not world.leases


async def test_a_refused_proof_is_never_kept(kept_clock, mirror_latch_world):
    """Fails when a proof that refused answers a later request, or when a request with a
    kept state skips the refusal of a caller that may run no proof."""
    world = mirror_latch_world
    world.fault = "wrong_engine"
    with request_declaration({"headers": []}):
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        # The proof that distrusted the engines, and the one more the request was due.
        assert world.calls == ["head", "head"] and not world.kept_answers
        world.fault = ""
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["barrier"] == 1
        # An analyst identity or an open coordination session is refused as before.
        world.coordination_refused = lambda: True
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert world.counts["head"] == 3 and not world.leases


async def test_a_stalled_proof_delays_only_the_requests_it_was_started_for(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a request that arrives while a proof stalls waits for that proof, or
    when the stalled proof's answer, decided last, replaces the answer of a proof whose
    requests arrived later."""
    world = mirror_latch_world
    query_one, holding, released = world.query_one, asyncio.Event(), asyncio.Event()

    async def held_head(sql, params=None):
        # The first proof stops at its head read.
        if sql == mirror_latch._HEAD and not holding.is_set():
            holding.set()
            await released.wait()
        return await query_one(sql, params)

    monkeypatch.setattr(world, "query_one", held_head)
    with request_declaration({"headers": []}):
        first = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await holding.wait()
        kept_clock.advance(0.5)
        # Nothing is decided yet: this request runs a proof of its own.
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["head"] == 1 and not first.done()
        kept_clock.advance(0.5)
        # The answer that proof decided is kept.
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["head"] == 1
        released.set()
        await first
    assert world.kept_answers == {"enabled": (1000.5, "absent")}
    assert world.counts["head"] == 2 and not world.leases


async def test_an_earlier_proof_never_replaces_the_state_a_later_one_read(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a slow proof that read the latch absent, finishing after a later proof
    read it set, leaves this process admitting on the older absence: the answer kept is
    the one whose requests arrived last."""
    world = mirror_latch_world
    execute, holding, released = world.execute, asyncio.Event(), asyncio.Event()

    async def held_release(sql, params=None):
        # The first proof stops before its release, after its ordered read found the
        # latch absent.
        if sql.startswith("ALTER TABLE loom._migration_lock DELETE") and not holding.is_set():
            holding.set()
            await released.wait()
        await execute(sql, params)

    monkeypatch.setattr(world, "execute", held_release)
    first = asyncio.create_task(mirror_latch.enabled())
    await holding.wait()
    world.enabled = True
    # The first proof has not decided: this request starts a proof of its own.
    kept_clock.advance(0.5)
    assert await mirror_latch.enabled()
    released.set()
    assert not await first
    assert await mirror_latch.enabled()
    assert world.counts["head"] == 2 and not world.leases


async def test_a_set_read_by_an_earlier_proof_replaces_a_later_absence(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a slow proof that read the latch set, finishing after a later proof
    read it absent, leaves this process admitting on the absence it has seen overturned:
    the set is kept from the slow proof's own, earlier arrival."""
    world = mirror_latch_world
    query_one, holding, released = world.query_one, asyncio.Event(), asyncio.Event()

    async def held_head(sql, params=None):
        # The first proof stops before its head read.
        if sql == mirror_latch._HEAD and not holding.is_set():
            holding.set()
            await released.wait()
        return await query_one(sql, params)

    monkeypatch.setattr(world, "query_one", held_head)
    first = asyncio.create_task(mirror_latch.enabled())
    await holding.wait()
    # The first proof has begun: this request starts a proof of its own, which reads the
    # latch absent before another process sets it.
    kept_clock.advance(0.5)
    assert not await mirror_latch.enabled()
    world.enabled = True
    released.set()
    assert await first
    assert world.kept_answers == {"enabled": (1000, "set")}
    assert await mirror_latch.enabled()
    assert world.counts["head"] == 2 and not world.leases


async def test_a_later_absence_never_replaces_a_set_an_earlier_proof_read(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a later proof that read the latch absent, deciding after an earlier
    proof read it set, replaces that set inside its window: the process would admit on
    an absence it has seen overturned."""
    world = mirror_latch_world
    query_one, execute = world.query_one, world.execute
    head_held, head_released = asyncio.Event(), asyncio.Event()
    release_held, release_released = asyncio.Event(), asyncio.Event()

    async def held_head(sql, params=None):
        # The first proof stops before its head read.
        if sql == mirror_latch._HEAD and not head_held.is_set():
            head_held.set()
            await head_released.wait()
        return await query_one(sql, params)

    async def held_release(sql, params=None):
        # The second proof stops before its release, after its ordered read found the
        # latch absent.
        if sql.startswith("ALTER TABLE loom._migration_lock DELETE") and not release_held.is_set():
            release_held.set()
            await release_released.wait()
        await execute(sql, params)

    monkeypatch.setattr(world, "query_one", held_head)
    monkeypatch.setattr(world, "execute", held_release)
    first = asyncio.create_task(mirror_latch.enabled())
    await head_held.wait()
    kept_clock.advance(0.5)
    second = asyncio.create_task(mirror_latch.enabled())
    await release_held.wait()
    # Another process sets the latch; the first proof's head reads it.
    world.enabled = True
    head_released.set()
    assert await first
    release_released.set()
    assert not await second
    assert world.kept_answers == {"enabled": (1000, "set")}
    assert await mirror_latch.enabled()
    assert world.counts["head"] == 2 and not world.leases


async def test_an_absence_replaces_a_set_whose_window_has_closed(kept_clock, mirror_latch_world):
    """Fails when a kept `set` is never replaced by an absence: after the mirror-erase
    command deletes the latch, every request would run a proof of its own."""
    world = mirror_latch_world
    world.enabled = True
    with request_declaration({"headers": []}):
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.kept_answers == {"enabled": (1000, "set")}
        # The mirror-erase command deletes the latch, and every backend has seen it.
        world.enabled = False
        world.visible = dict.fromkeys(world.visible, False)
        kept_clock.advance(mirror_latch.KEPT_SECONDS)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.kept_answers == {"enabled": (1005, "absent")}
        kept_clock.advance(0.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert world.counts["head"] == 2 and not world.leases


async def test_a_switch_on_process_writes_the_latch_once_a_window_and_on_every_beat(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a declared request on a process with the switch on writes the latch
    when this process confirmed it less than `KEPT_SECONDS` ago, or when the instance
    heartbeat skips its write because a request confirmed it, or when the beat's `set`
    is not kept as a request's is."""
    world = mirror_latch_world
    from server import boot
    from server.settings import settings
    from server.workers import leader

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(leader, "read_holder", AsyncMock())
    with request_declaration({"headers": [(b"x-loom-session-protection", b"v1")]}):
        for _ in range(3):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["set"] == 1
        # The beat writes whatever is kept, and its `set` from 1003 is kept from there.
        kept_clock.advance(3)
        world.enabled = False
        await boot.refresh_instance_state(world)
        assert world.enabled and world.counts["set"] == 2
        kept_clock.advance(4.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["set"] == 2
        kept_clock.advance(0.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["set"] == 3
        kept_clock.advance(4.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert world.counts["set"] == 3 and not world.leases


@pytest.mark.parametrize("switch", [False, True])
async def test_requests_that_arrive_together_after_an_expiry_share_one_proof(
    monkeypatch, kept_clock, mirror_latch_world, switch
):
    """Fails when requests that arrive together while the refreshing proof runs start a
    proof each: with nothing decided in the window they share one proof."""
    world = mirror_latch_world
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", switch)
    query_one, reading, release = world.query_one, asyncio.Event(), asyncio.Event()

    async def held_head(sql, params=None):
        # The proofs after the expiry wait until the later requests arrived.
        if kept_clock.monotonic() >= 1000 + mirror_latch.KEPT_SECONDS:
            reading.set()
            await release.wait()
        return await query_one(sql, params)

    monkeypatch.setattr(world, "query_one", held_head)
    headers = [(b"x-loom-session-protection", b"v1")] if switch else []
    with request_declaration({"headers": headers}):
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        kept_clock.advance(mirror_latch.KEPT_SECONDS)
        refresh = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await reading.wait()
        kept_clock.advance(4.5)
        later = [
            asyncio.create_task(
                gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
            )
            for _ in range(6)
        ]
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(refresh, *later)
    # The first proof, the refresh, and the one proof the later requests share.
    assert world.counts["set" if switch else "head"] == 3 and not world.leases


async def test_cancellation_during_durable_repair_is_not_an_admission(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    ensure = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    with request_declaration({"headers": [(b"x-loom-session-protection", b"v1")]}):
        with pytest.raises(asyncio.CancelledError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)


# What a body carries that an undeclared request must leave nowhere.
_PRIVATE_BODY = {"malformed": "private-canary"}


@pytest.mark.parametrize("declared", [False, True])
async def test_http_protection_runs_after_the_early_charge_before_body_checks_or_validation(
    monkeypatch, declared
):
    """Fails when protection runs before the token is verified and the early rate charge
    is drawn from the parsed body (the charge precedes every gate that reads a store), or
    when the body of an undeclared request reaches its checks or its answer."""
    from fastapi import HTTPException, Request, Response

    from server.transport import http

    class ReachedChecks(Exception):
        pass

    phases = []

    async def authenticate(request):
        phases.append("authenticated")
        return None

    async def parsed(*args):
        phases.append("parsed")
        return _PRIVATE_BODY

    charge, protection = http._charge, gates.session_content

    def charged(*args):
        phases.append("charged")
        return charge(*args)

    async def protected(op, auth):
        phases.append("protection")
        await protection(op, auth)

    def checks(*args):
        phases.append("checks")
        raise ReachedChecks()

    monkeypatch.setattr(http, "_extract_auth", authenticate)
    monkeypatch.setattr(http, "_parse_body", parsed)
    monkeypatch.setattr(http, "_charge", charged)
    monkeypatch.setattr(gates, "session_content", protected)
    monkeypatch.setattr(http, "_checked_body", checks)
    monkeypatch.setattr(mirror_latch, "enabled", AsyncMock(return_value=True))
    scope = {"type": "http", "headers": []}
    endpoint = http._make_endpoint(OPERATIONS_BY_NAME["conversation.create"])
    headers = [(b"x-loom-session-protection", b"v1")] if declared else []
    with request_declaration({"headers": headers}):
        with pytest.raises(ReachedChecks if declared else HTTPException) as refused:
            await endpoint(Request(scope), Response())
    if not declared:
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "SESSION_PROTECTION_REQUIRED"
        assert "private" not in str(refused.value.detail)
    admitted = ["authenticated", "parsed", "charged", "protection"]
    assert phases == ([*admitted, "checks"] if declared else admitted)


async def test_http_authentication_refusal_precedes_the_deployment_read(monkeypatch):
    from fastapi import HTTPException, Request, Response

    from server.transport import http

    async def authenticate(request):
        raise HTTPException(401, "credential refused")

    monkeypatch.setattr(http, "_extract_auth", authenticate)
    enabled = AsyncMock(return_value=True)
    monkeypatch.setattr(mirror_latch, "enabled", enabled)
    endpoint = http._make_endpoint(OPERATIONS_BY_NAME["conversation.create"])
    with pytest.raises(HTTPException) as caught:
        await endpoint(Request({"type": "http", "headers": []}), Response())
    assert caught.value.status_code == 401
    enabled.assert_not_awaited()


@pytest.mark.parametrize("declared", [False, True])
async def test_mcp_protection_precedes_identity_validation_replay_and_implicit_runs(
    monkeypatch, declared
):
    from server.transport import mcp_call

    class ReachedIdentity(Exception):
        pass

    op = OPERATIONS_BY_NAME["conversation.create"]
    monkeypatch.setattr(mcp_call, "_resolve_connection_tool", AsyncMock(return_value=op))
    identity = AsyncMock(side_effect=ReachedIdentity())
    monkeypatch.setattr(mcp_call, "_another_cells_org", identity)
    monkeypatch.setattr(mirror_latch, "enabled", AsyncMock(return_value=True))
    headers = [(b"x-loom-session-protection", b"v1")] if declared else []
    params = {"name": op.mcp_tool_name, "arguments": {"malformed": "private-canary"}}
    with request_declaration({"headers": headers}):
        if declared:
            with pytest.raises(ReachedIdentity):
                await mcp_call._call_tool(7, params)
        else:
            result = await mcp_call._call_tool(7, params)
            assert result["id"] == 7 and result["result"]["isError"]
            assert result["result"]["structuredContent"] == {
                "code": "SESSION_PROTECTION_REQUIRED",
                "message": "This operation requires a client that protects session content",
                "status": 409,
            }
            assert "private-canary" not in str(result)
    assert identity.await_count == int(declared)


@pytest.mark.parametrize("declared", [False, True])
async def test_a_document_search_by_name_over_mcp_needs_session_protection(monkeypatch, declared):
    """Fails when the document search, callable by name on every MCP listing, runs for a
    connection that does not declare session protection, or reads its arguments first."""
    from server.transport import mcp_call

    class ReachedIdentity(Exception):
        pass

    identity = AsyncMock(side_effect=ReachedIdentity())
    monkeypatch.setattr(mcp_call, "_another_cells_org", identity)
    monkeypatch.setattr(mirror_latch, "enabled", AsyncMock(return_value=True))
    headers = [(b"x-loom-session-protection", b"v1")] if declared else []
    params = {"name": "loom_knowledge_search", "arguments": {"malformed": "private-canary"}}
    with request_declaration({"headers": headers}):
        if declared:
            with pytest.raises(ReachedIdentity):
                await mcp_call._call_tool(7, params)
        else:
            result = await mcp_call._call_tool(7, params)
            assert result["id"] == 7 and result["result"]["isError"]
            assert result["result"]["structuredContent"] == {
                "code": "SESSION_PROTECTION_REQUIRED",
                "message": "This operation requires a client that protects session content",
                "status": 409,
            }
            assert "private-canary" not in str(result)
    assert identity.await_count == int(declared)


async def test_mcp_answers_an_unreadable_proof_as_a_retryable_json_rpc_error(
    monkeypatch, mirror_latch_world
):
    """Fails when MCP answers a proof that was not read as the `isError` result of a set
    latch, marks it not retryable on an op that is not idempotent, or reads the arguments."""
    from server.transport import mcp_call
    from server.transport.mcp_config import TOOL_EXEC_FAILED
    from server.transport.mcp_refusals import classify_tool_errors

    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    assert not op.idempotent
    monkeypatch.setattr(mcp_call, "_resolve_connection_tool", AsyncMock(return_value=op))
    identity = AsyncMock(side_effect=AssertionError("identity must not be read"))
    monkeypatch.setattr(mcp_call, "_another_cells_org", identity)
    monkeypatch.setattr(
        mirror_latch_world,
        "query_one",
        AsyncMock(side_effect=TimeoutError("private-backend detail")),
    )
    params = {"name": op.mcp_tool_name, "arguments": {"malformed": "private-canary"}}
    with request_declaration({"headers": []}):
        # The transport classifies every tools/call answer (`server.transport.mcp`).
        answer = classify_tool_errors(await mcp_call._call_tool(7, params))
    assert answer["id"] == 7 and "result" not in answer
    assert answer["error"]["code"] == TOOL_EXEC_FAILED
    assert answer["error"]["data"] == {**UNREADABLE, "status": 503, "op": op.name}
    assert answer["error"]["message"] == (
        "memory.set_from_messages did not run. BACKEND_UNAVAILABLE: Session protection "
        "state could not be confirmed; retry shortly (retry after 5 s)"
    )
    assert "private" not in str(answer)
    identity.assert_not_awaited()


async def test_unit_store_seam_runs_real_absence_proofs_and_observes_later_enablement(
    kept_clock, mirror_latch_world
):
    world = mirror_latch_world
    with request_declaration({"headers": []}):
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        kept_clock.advance(mirror_latch.KEPT_SECONDS)
        await gates.session_content(OPERATIONS_BY_NAME["run.begin"], None)
        assert world.counts["barrier"] == 2 and not world.leases
        world.enabled = True  # The existing backend view still reports absence.
        kept_clock.advance(mirror_latch.KEPT_SECONDS)
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["barrier"] == 3 and not world.leases


def _private_http_body(monkeypatch):
    """An endpoint whose parsed body is `_PRIVATE_BODY`: the mock that stands for the
    body's checks, and the mock that stands for the ledger."""
    from server.transport import http

    monkeypatch.setattr(http, "_extract_auth", AsyncMock(return_value=None))
    monkeypatch.setattr(http, "_parse_body", AsyncMock(return_value=_PRIVATE_BODY))
    checks = Mock(side_effect=AssertionError("private body must not be checked"))
    monkeypatch.setattr(http, "_checked_body", checks)
    ledger = Mock()
    monkeypatch.setattr(http, "_emit_event", ledger)
    return checks, ledger


async def test_unit_store_unreadability_refuses_before_the_http_body_is_checked(
    monkeypatch, mirror_latch_world
):
    """Fails when the endpoint checks or ledgers the parsed body of a request whose
    proof distrusted the store, or answers with any of it."""
    from fastapi import HTTPException, Request, Response

    from server.transport import http

    world = mirror_latch_world
    world.fault = "wrong_engine"
    checks, ledger = _private_http_body(monkeypatch)
    endpoint = http._make_endpoint(OPERATIONS_BY_NAME["conversation.create"])
    with request_declaration({"headers": []}):
        with pytest.raises(HTTPException) as refused:
            await endpoint(Request({"type": "http", "headers": []}), Response())
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "SESSION_PROTECTION_REQUIRED"
    checks.assert_not_called()
    assert "private" not in str(refused.value.detail) + str(ledger.call_args_list)
    # The proof that distrusted the engines, and the one more the request was due.
    assert world.calls == ["head", "head"]


async def test_an_unreadable_proof_answers_503_before_the_http_body_is_checked(
    monkeypatch, mirror_latch_world
):
    """Fails when the endpoint checks or ledgers the parsed body of a request whose
    proof was not read, or answers it with the 409 of a set latch."""
    from fastapi import HTTPException, Request, Response

    from server.transport import http

    world = mirror_latch_world
    monkeypatch.setattr(
        world, "query_one", AsyncMock(side_effect=TimeoutError("private-backend detail"))
    )
    checks, ledger = _private_http_body(monkeypatch)
    endpoint = http._make_endpoint(OPERATIONS_BY_NAME["memory.set_from_messages"])
    with request_declaration({"headers": []}):
        with pytest.raises(HTTPException) as refused:
            await endpoint(Request({"type": "http", "headers": []}), Response())
    assert refused.value.status_code == 503
    assert classified(refused.value.detail, 503) == UNREADABLE
    assert refused.value.headers["Retry-After"] == "5"
    checks.assert_not_called()
    assert "private" not in str(refused.value.detail) + str(ledger.call_args_list)


async def test_declared_switch_on_client_reasserts_the_real_latch_before_admission(
    monkeypatch, mirror_latch_world
):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    with request_declaration({"headers": [(b"x-loom-session-protection", b"v1")]}):
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert mirror_latch_world.enabled and mirror_latch_world.counts["set"] == 1


async def test_first_on_startup_and_existing_beat_reassert_durable_state(
    monkeypatch, mirror_latch_world
):
    from server import boot
    from server.settings import settings
    from server.workers import leader

    world = mirror_latch_world
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)

    async def after_repair(ch):
        assert ch is world and world.enabled and world.counts["set"] == 2

    read_holder = AsyncMock(side_effect=after_repair)
    monkeypatch.setattr(leader, "read_holder", read_holder)
    await boot.require_session_protection(world)
    assert world.enabled and world.counts["set"] == 1
    # A lost row while the process is on must not look like a never-enabled boot.
    world.enabled = False
    await boot.refresh_instance_state(world)
    assert world.enabled and world.counts["set"] == 2
    read_holder.assert_awaited_once_with(world)


async def test_first_on_startup_failure_cannot_advance_to_the_instance_read(
    monkeypatch, mirror_latch_world
):
    from server import boot
    from server.settings import settings
    from server.workers import leader

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    mirror_latch_world.fault = "wrong_engine"
    read_holder = AsyncMock()
    monkeypatch.setattr(leader, "read_holder", read_holder)
    with pytest.raises(mirror_latch.LatchUnavailable):
        await boot.require_session_protection(mirror_latch_world)
    with pytest.raises(mirror_latch.LatchUnavailable):
        await boot.refresh_instance_state(mirror_latch_world)
    read_holder.assert_not_awaited()
