"""Setup activation and sync hints stay bound across source lifecycle changes."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from server.clients import _http, upstream_draw
from server.clients._vendor import RateLimited
from server.core import gcra
from server.core.errors import ErasureRunningError
from server.core.upstream_budget import BudgetKey
from server.knowledge.api.models_source_push import (
    PushConfigureInput,
    PushConfirmInput,
    PushStatusInput,
    PushStatusOutput,
)
from server.knowledge.app import source_push as app
from server.knowledge.domain.source_push import DeliveryRefused, PushRegistration
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.conftest import RequestMarkers
from tests.unit.upstream_budget_fake import FakeBudgets

_REQUIRE_SERVED = app.sources._require_served


MARKER = ("org", "docs", "source")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, request_markers: RequestMarkers) -> SimpleNamespace:
    state = SimpleNamespace(
        markers=request_markers,
        src=KnowledgeSource(
            org="org", namespace="docs", name="source", kind="notion", source_id="source-id"
        ),
        reg=None,
        sync={},
        reads=[],
        writes=[],
        requests=[],
        ready=True,
        leases=0,
    )
    monkeypatch.setattr(app.settings, "public_base_url", "https://loom.example")
    monkeypatch.setattr(app.settings, "knowledge_source_push_enabled", True)
    monkeypatch.setattr(app.settings, "jwt_secret", "source-push-test-root-" * 4)
    monkeypatch.setattr(app.sources, "credential_of", lambda src: "credential")

    @asynccontextmanager
    async def lease(*args: object, **kwargs: object):
        state.leases += 1
        yield

    @asynccontextmanager
    async def renewal_lease(*args: object, **kwargs: object):
        yield True

    @asynccontextmanager
    async def fence(*args: object, **kwargs: object):
        yield lambda uncertain: None

    async def get_source(*args: object, **kwargs: object):
        return state.src

    async def get_reg(org: str, namespace: str, source_id: str, *, ch=None):
        if (
            state.reg
            and state.reg.org == org
            and state.reg.namespace == namespace
            and state.reg.source_id == source_id
        ):
            return state.reg
        return None

    async def put(reg: PushRegistration, *, ch=None):
        state.reg = reg
        state.writes.append(reg)

    async def read_state(src: KnowledgeSource):
        state.reads.append(src)
        return state.sync

    async def update_state(
        src: KnowledgeSource, previous: dict[str, str], changes: dict[str, object]
    ):
        state.requests.append((src, changes))
        detail = json.loads(state.sync.get("detail") or "{}")
        state.sync = {"detail": json.dumps({**detail, **changes})}

    monkeypatch.setattr(app.sources, "sources_lease", lease)
    monkeypatch.setattr(app.leases, "holding", renewal_lease)
    monkeypatch.setattr(app, "fenced", fence)
    monkeypatch.setattr(app.sources, "_source_or_404", get_source)
    monkeypatch.setattr(app.source_store, "get_source", get_source)
    monkeypatch.setattr(app.sources, "_require_served", lambda src: None)
    monkeypatch.setattr(app.sources, "_require_source_namespace", AsyncMock())
    monkeypatch.setattr(app.sources, "_require_no_erasure", AsyncMock())
    monkeypatch.setattr(app.sources, "_read_state", read_state)
    monkeypatch.setattr(app.sources, "_update_state", update_state)
    monkeypatch.setattr(app.source_store, "inactive_namespaces", AsyncMock(return_value=set()))
    monkeypatch.setattr(app.store, "get", get_reg)
    monkeypatch.setattr(app.store, "put", put)
    monkeypatch.setattr(app.machines, "fleet_at", AsyncMock(side_effect=lambda *args: state.ready))
    monkeypatch.setattr(app.notion, "workspace_id", AsyncMock(return_value="workspace"))
    monkeypatch.setattr(app.linear, "organization_id", AsyncMock(return_value="organization"))
    return state


async def setup_notion(env: SimpleNamespace) -> None:
    await app.handle_configure(PushConfigureInput(org="org", namespace="docs", name="source"))


async def capture(env: SimpleNamespace, token: str = "verification-challenge") -> None:
    await app.receive(
        "org",
        "docs",
        "source-id",
        env.reg.generation,
        json.dumps({"verification_token": token}).encode(),
        {},
    )


async def activate(env: SimpleNamespace) -> None:
    await capture(env)
    await app.handle_confirm(
        PushConfirmInput(
            org="org",
            namespace="docs",
            name="source",
            generation=env.reg.generation,
            challenge_fingerprint=app.domain.challenge_fingerprint("verification-challenge"),
        )
    )
    env.reads.clear()  # a setup op's answer reads the state; a delivery's reads follow


@pytest.mark.asyncio
async def test_notion_challenge_does_not_sync_or_activate_and_only_explicitly_reveals(
    env: SimpleNamespace,
) -> None:
    await setup_notion(env)
    await capture(env)
    normal = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert normal.status == "pending" and normal.verification_token == ""
    reveal = await app.handle_status(
        PushStatusInput(org="org", namespace="docs", name="source", reveal_challenge=True)
    )
    assert reveal.verification_token == "verification-challenge"
    assert env.requests == []
    assert "verification-challenge" not in env.reg.secret_enc
    with pytest.raises(DeliveryRefused, match="already captured"):
        await capture(env, "attacker-replacement")
    await activate(env)
    assert env.reg.status == "active"
    assert (
        await app.handle_status(
            PushStatusInput(org="org", namespace="docs", name="source", reveal_challenge=True)
        )
    ).verification_token == ""


@pytest.mark.asyncio
async def test_confirmation_requires_exact_generation_and_fingerprint(env: SimpleNamespace) -> None:
    await setup_notion(env)
    await capture(env)
    for generation, fingerprint in (
        ("old", app.domain.challenge_fingerprint("verification-challenge")),
        (env.reg.generation, "wrong"),
    ):
        with pytest.raises(app.ValidationError):
            await app.handle_confirm(
                PushConfirmInput(
                    org="org",
                    namespace="docs",
                    name="source",
                    generation=generation,
                    challenge_fingerprint=fingerprint,
                )
            )
    assert env.reg.status == "pending" and not env.requests


def _page_edit() -> tuple[bytes, dict[str, str]]:
    """A signed delivery about a page's content, for the setup `activate` confirmed."""
    raw = json.dumps({"workspace_id": "workspace", "type": "page.content_updated"}).encode()
    signature = "sha256=" + hmac.new(b"verification-challenge", raw, hashlib.sha256).hexdigest()
    return raw, {"x-notion-signature": signature}


async def _deliver(env: SimpleNamespace) -> None:
    raw, headers = _page_edit()
    await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)


async def _last_delivery_at(env: SimpleNamespace) -> str:
    reads = len(env.reads)
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    del env.reads[reads:]  # the status read is not a delivery's
    return status.last_delivery_at


@pytest.mark.asyncio
async def test_active_notion_only_records_one_hint_and_preserves_full_request(
    env: SimpleNamespace,
) -> None:
    await setup_notion(env)
    await activate(env)
    raw, headers = _page_edit()
    for _ in range(2):
        await _deliver(env)
    assert len(env.requests) == 1
    # The second delivery found the first one's marker: one marker row, one state read.
    assert env.markers.writes == [(*MARKER, True)] and len(env.reads) == 1
    # To the microsecond: a hint stamped to the second equals another made in it.
    stamp = str(env.requests[0][1]["requested_at"])
    assert datetime.fromisoformat(stamp).isoformat(timespec="microseconds") == stamp
    # A turn's start cleared the marker, and a full request waits.
    env.markers.pending[MARKER] = False
    env.sync = {"detail": json.dumps({"requested_at": "earlier", "full": True, "cursor": "keep"})}
    await _deliver(env)
    assert json.loads(env.sync["detail"]) == {
        "requested_at": "earlier",
        "full": True,
        "cursor": "keep",
    }
    assert len(env.requests) == 1 and env.markers.pending[MARKER]
    with pytest.raises(DeliveryRefused):
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, {})


@pytest.mark.asyncio
async def test_a_delivery_while_a_request_waits_writes_no_state_row(env: SimpleNamespace) -> None:
    # A burst that read or wrote the megabyte state row per delivery would cost the
    # callback its budget and the table a part per delivery.
    await setup_notion(env)
    await activate(env)
    await _deliver(env)
    reads, requests, marked = len(env.reads), len(env.requests), list(env.markers.writes)
    assert (reads, requests, marked) == (1, 1, [(*MARKER, True)])
    leases = env.leases
    for _ in range(50):
        await _deliver(env)
    assert (len(env.reads), len(env.requests)) == (reads, requests)
    assert env.markers.writes == marked
    # Nor is the namespace's sources lease taken: it would queue a burst on one source.
    assert env.leases == leases
    with pytest.raises(DeliveryRefused):  # the proof still comes first
        await app.receive("org", "docs", "source-id", env.reg.generation, _page_edit()[0], {})


@pytest.mark.asyncio
async def test_a_second_delivery_past_the_marker_read_reads_no_state(env: SimpleNamespace) -> None:
    # Two deliveries can both read no marker before the lease. The second then finds the
    # first one's marker under the lease, and must not read the megabyte state for it.
    env.markers.pending[MARKER] = True
    await app.request_sync(env.src)
    assert env.reads == [] and env.requests == []
    assert env.markers.writes == []


@pytest.mark.asyncio
async def test_a_request_that_is_no_delivery_stamps_no_delivery_time(
    env: SimpleNamespace,
) -> None:
    await app.request_sync(env.src, delivered=False)
    [(_, changes)] = env.requests
    assert set(changes) == {"requested_at", "full"}
    assert "push_delivered_at" not in json.loads(env.sync["detail"])


@pytest.mark.asyncio
async def test_a_delivery_that_fails_its_proof_costs_the_setup_read_only(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A request with no proof must not be answered from the state of the source, its
    # namespace or an erasure, nor cost their reads.
    await setup_notion(env)
    await activate(env)
    setups = AsyncMock(side_effect=app.store.get)
    source = AsyncMock(side_effect=app.source_store.get_source)
    namespace = AsyncMock()
    erasure = AsyncMock(side_effect=ErasureRunningError("an erasure will still run"))
    monkeypatch.setattr(app.store, "get", setups)
    monkeypatch.setattr(app.source_store, "get_source", source)
    monkeypatch.setattr(app.sources, "_require_source_namespace", namespace)
    monkeypatch.setattr(app.sources, "_require_no_erasure", erasure)
    raw, headers = _page_edit()
    with pytest.raises(DeliveryRefused):
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, {})
    assert (setups.await_count, source.await_count) == (1, 0)
    assert (namespace.await_count, erasure.await_count) == (0, 0)
    assert env.markers.reads == []
    # The same delivery with its proof is refused by what the unproven one never reached.
    with pytest.raises(ErasureRunningError):
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)
    # A burst's delivery reads the setup its proof was checked on once.
    monkeypatch.setattr(app.sources, "_require_no_erasure", AsyncMock())
    env.markers.pending[MARKER] = True
    setups.reset_mock()
    await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)
    assert setups.await_count == 1


@pytest.mark.asyncio
async def test_a_delivery_that_records_a_request_moves_last_delivery_at(
    env: SimpleNamespace,
) -> None:
    # An admin checking that push works reads this time: it must move with the request.
    await setup_notion(env)
    await activate(env)
    assert await _last_delivery_at(env) == ""
    await _deliver(env)
    first = await _last_delivery_at(env)
    assert datetime.fromisoformat(first).tzinfo is not None
    detail = json.loads(env.sync["detail"])
    # One state write carries the request and the time.
    assert detail["push_delivered_at"] == first and len(env.requests) == 1
    assert set(env.requests[0][1]) == {"requested_at", "full", "push_delivered_at"}


@pytest.mark.asyncio
async def test_a_delivery_that_joins_a_waiting_request_does_not(env: SimpleNamespace) -> None:
    # Moving the time for a joined delivery would cost a state write per delivery.
    await setup_notion(env)
    await activate(env)
    stored = {"requested_at": "earlier", "push_delivered_at": "2026-01-01T00:00:00+00:00"}
    env.sync = {"detail": json.dumps(stored)}
    for pending in (False, True):  # a turn runs on the request, then its marker waits
        env.markers.pending[MARKER] = pending
        await _deliver(env)
        assert json.loads(env.sync["detail"]) == stored and env.requests == []
        assert await _last_delivery_at(env) == "2026-01-01T00:00:00+00:00"
    assert env.markers.writes == [(*MARKER, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["failing", "inactive", "erasure"])
async def test_a_delivery_start_soon_refuses_records_the_request_without_a_marker(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    # A marker for a failing source would give it more provider requests than polling.
    await setup_notion(env)
    await activate(env)
    if refusal == "failing":
        env.sync = {"detail": json.dumps({"status": "rate_limited"})}
    elif refusal == "inactive":
        inactive = AsyncMock(return_value={("org", "docs")})
        monkeypatch.setattr(app.source_store, "inactive_namespaces", inactive)
    else:
        monkeypatch.setattr(app.sources, "erasure_open", AsyncMock(return_value=True))
    for _ in range(3):
        await _deliver(env)
    assert len(env.requests) == 1 and json.loads(env.sync["detail"])["requested_at"]
    assert env.markers.writes == [] and not env.markers.pending.get(MARKER)


def test_push_status_parses_an_answer_without_the_new_field() -> None:
    # A build that does not know the field answers without it: that reads as no delivery,
    # never as a refused answer.
    answer = {"enabled": True, "status": "active", "provider": "notion", "channels": 0}
    assert PushStatusOutput.model_validate(answer).last_delivery_at == ""


async def _active(env: SimpleNamespace, provider: str) -> None:
    """An active setup of `provider` for the env's source."""
    env.src = dataclasses.replace(env.src, kind=provider)
    if provider == "notion":
        await setup_notion(env)
        await activate(env)
    elif provider == "linear":
        pending = await app.handle_configure(
            PushConfigureInput(org="org", namespace="docs", name="source")
        )
        await app.handle_confirm(
            PushConfirmInput(
                org="org",
                namespace="docs",
                name="source",
                generation=pending.generation,
                signing_secret="signing-secret",
            )
        )
    else:
        channel = {
            "id": "channel",
            "token": "channel-token",
            "resource_id": "resource",
            "expiration": time.time() + 3600,
        }
        env.reg = PushRegistration(
            org="org",
            namespace="docs",
            name="source",
            source_id="source-id",
            provider="gdrive",
            generation="generation",
            fingerprint=app._fingerprint(env.src),
            status="active",
            secret_enc=app._sealed({"channels": [channel]}),
        )
    env.reads.clear()  # a setup op's answer reads the state; a delivery's reads follow


def _proven(provider: str, kind: str) -> tuple[bytes, dict[str, str]]:
    """A delivery of `kind` with the proof `_active` set up, as the route passes it."""
    if provider == "linear":
        raw = json.dumps(
            {
                "organizationId": "organization",
                "webhookTimestamp": int(time.time() * 1000),
                "type": kind,
            }
        ).encode()
        proof = hmac.new(b"signing-secret", raw, hashlib.sha256).hexdigest()
        return raw, {"linear-signature": proof}
    if provider == "notion":
        raw = json.dumps({"workspace_id": "workspace", "type": kind}).encode()
        proof = hmac.new(b"verification-challenge", raw, hashlib.sha256).hexdigest()
        return raw, {"x-notion-signature": "sha256=" + proof}
    return b"", {
        "x-goog-channel-id": "channel",
        "x-goog-channel-token": "channel-token",
        "x-goog-resource-id": "resource",
        "x-goog-resource-state": kind,
    }


_IRRELEVANT = [
    (provider, kind)
    for provider, kinds in sorted(app.domain.IRRELEVANT_TYPES.items())
    for kind in sorted(kinds)
] + [("gdrive", "sync")]
_RELEVANT = {"linear": "Document", "notion": "page.content_updated", "gdrive": "change"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "kind"), _IRRELEVANT)
async def test_an_irrelevant_verified_delivery_reads_and_writes_nothing(
    env: SimpleNamespace, provider: str, kind: str
) -> None:
    await _active(env, provider)
    writes = len(env.writes)

    async def deliver(raw: bytes, headers: dict[str, str]) -> None:
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)

    raw, headers = _proven(provider, kind)
    leases = env.leases
    await deliver(raw, headers)
    assert env.reads == [] and env.requests == [] and len(env.writes) == writes
    assert env.leases == leases
    # The proof comes before relevance: the same delivery without it is refused.
    with pytest.raises(DeliveryRefused):
        await deliver(raw, {})
    assert env.reads == [] and env.requests == [] and len(env.writes) == writes
    # The same setup records a request for a type that is not denied.
    await deliver(*_proven(provider, _RELEVANT[provider]))
    assert len(env.reads) == 1 and len(env.requests) == 1 and len(env.writes) == writes


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "kind"), _IRRELEVANT)
async def test_an_irrelevant_verified_delivery_to_a_worker_source_is_refused(
    env: SimpleNamespace, provider: str, kind: str
) -> None:
    await _active(env, provider)
    # A worker owns the source now: the callback refuses a proven delivery before its
    # type decides the answer, so a denied type is not answered 200 for a worker source.
    env.src = dataclasses.replace(env.src, credential_mode="worker")
    writes = len(env.writes)
    raw, headers = _proven(provider, kind)
    with pytest.raises(DeliveryRefused, match="^push setup no longer current$"):
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)
    assert env.reads == [] and env.requests == [] and len(env.writes) == writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["removed", "replaced", "items", "retired", "other-org", "other-namespace"]
)
async def test_late_delivery_cannot_reach_changed_registration(
    env: SimpleNamespace, change: str
) -> None:
    await setup_notion(env)
    generation = env.reg.generation
    if change == "removed":
        env.src = None
    elif change == "replaced":
        env.src = dataclasses.replace(env.src, source_id="replacement")
    elif change == "items":
        env.src = dataclasses.replace(env.src, items=[{"type": "page", "id": "new"}])
    elif change == "retired":
        await app.retire(env.src)
    before = len(env.writes)
    with pytest.raises(DeliveryRefused):
        await app.receive(
            "other-org" if change == "other-org" else "org",
            "other-docs" if change == "other-namespace" else "docs",
            "source-id",
            generation,
            b'{"verification_token":"verification-challenge"}',
            {},
        )
    assert not env.requests and len(env.writes) == before


@pytest.mark.asyncio
async def test_fleet_downgrade_refuses_unsigned_challenge_write(env: SimpleNamespace) -> None:
    await setup_notion(env)
    env.ready = False
    with pytest.raises(app.BadConfigError):
        await capture(env)
    assert "challenge" not in app._secrets(env.reg)


@pytest.mark.asyncio
async def test_setup_requires_explicit_https_origin(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    for url in (
        "",
        "http://loom.example",
        "https://user:secret@loom.example",
        "https://loom.example/path",
        "https://[broken",
    ):
        monkeypatch.setattr(app.settings, "public_base_url", url)
        with pytest.raises(app.BadConfigError):
            await setup_notion(env)
    assert not env.writes


@pytest.mark.asyncio
async def test_removal_during_drive_watch_cannot_reactivate(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.src = dataclasses.replace(env.src, kind="gdrive")
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(app.gdrive_push, "member_drives", AsyncMock(return_value=set()))
    stopped = AsyncMock()
    monkeypatch.setattr(app.gdrive_push, "stop", stopped)

    async def watch(*args: object, **kwargs: object):
        await app.retire(env.src)
        env.src = None
        return {
            "id": kwargs["channel_id"],
            "token": kwargs["channel_token"],
            "resource_id": "resource",
            "expiration": time.time() + 3600,
            "drive_id": "",
        }

    monkeypatch.setattr(app.gdrive_push, "watch", watch)
    with pytest.raises(DeliveryRefused):
        await app.handle_configure(PushConfigureInput(org="org", namespace="docs", name="source"))
    assert env.reg.status == "retired" and env.reg.secret_enc == ""
    stopped.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_renewal_refused_past_its_provider_timeout_is_the_drive_s_rate_limit(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, upstream_budgets: FakeBudgets
) -> None:
    """Fails when a renewal waits for its source's budget past the provider timeout it
    runs under, or sends a request the budget refused."""
    env.src = dataclasses.replace(env.src, kind="gdrive")
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(app.settings, "knowledge_source_push_provider_timeout_s", 3.0)
    key = BudgetKey("org", "source:source-id", "gdrive")
    # Shorter than a sync scope's longest wait, longer than the provider timeout.
    upstream_budgets.rows[key] = dataclasses.replace(
        gcra.EMPTY, paused_until=upstream_budgets.now + 5
    )
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    async with _http._build(transport=httpx.MockTransport(answer)) as http:
        monkeypatch.setattr(app.gdrive_push, "get_client", lambda: http)
        with pytest.raises(RateLimited) as refused:
            await app.handle_configure(
                PushConfigureInput(org="org", namespace="docs", name="source")
            )
    assert upstream_draw.denial(refused.value) is not None and sent == []
    assert list(upstream_budgets.rows) == [key]


@pytest.mark.asyncio
async def test_pending_secret_read_cannot_enter_idempotency_replay_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a keyed push_status reaches the replay store: its answer can carry the
    pending verification token, which `replays=False` keeps out of `loom.idempotency`.
    The read is idempotent, so a resend reads the setup again."""
    from server.core import idempotency
    from server.knowledge.api.ops_source_push import OPERATIONS
    from server.transport import gates

    async def stored(*_: object) -> idempotency.CacheResult:
        raise AssertionError("push_status reached the replay store")

    monkeypatch.setattr(idempotency, "check", stored)
    monkeypatch.setattr(idempotency, "check_owned", stored)
    status = next(op for op in OPERATIONS if op.name.endswith(".push_status"))
    assert status.idempotent and not status.read_only
    target = gates.Target(
        org="org", namespace="docs", named_namespace="docs", register_namespace="docs"
    )
    body = PushStatusInput(org="org", namespace="docs", name="source", reveal_challenge=True)
    replay = await gates.idempotency_check(status, None, target, "k", body, transport="http")
    assert replay == gates.Replay()


def test_setup_audit_accepts_response_and_omits_secrets() -> None:
    body = PushConfirmInput(
        org="org", namespace="docs", name="source", generation="generation", signing_secret="secret"
    )
    assert app.audit_subject(body, {"verification_token": "secret"}) == {
        "org": "org",
        "namespace": "docs",
        "name": "source",
    }


@pytest.mark.asyncio
async def test_reseal_rechecks_row_after_scanning_before_erasure(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    scanned = env.reg
    pages = AsyncMock(side_effect=[[scanned], []])
    monkeypatch.setattr(app.store, "sealed_page", pages)

    @asynccontextmanager
    async def erase_before_claim(*args: object, **kwargs: object):
        env.reg = None
        yield

    monkeypatch.setattr(app.sources, "sources_lease", erase_before_claim)
    before = len(env.writes)
    assert await app.reseal_registry(dry_run=False) == (0, [])
    assert env.reg is None and len(env.writes) == before


@pytest.mark.asyncio
async def test_reseal_uses_current_generation_and_fleet_gate(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    scanned = env.reg
    await setup_notion(env)
    generation = env.reg.generation
    monkeypatch.setattr(app.store, "sealed_page", AsyncMock(side_effect=[[scanned], []]))
    monkeypatch.setattr(app, "resealed", lambda purpose, value: value)
    assert await app.reseal_registry(dry_run=False) == (1, [])
    assert env.reg.generation == generation
    env.ready = False
    monkeypatch.setattr(app.store, "sealed_page", AsyncMock(side_effect=[[env.reg], []]))
    with pytest.raises(app.BadConfigError):
        await app.reseal_registry(dry_run=False)


@pytest.mark.asyncio
async def test_lost_publication_ack_does_not_stop_current_drive_channels(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.src = dataclasses.replace(env.src, kind="gdrive")
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(app.gdrive_push, "member_drives", AsyncMock(return_value=set()))
    stopped = AsyncMock()
    monkeypatch.setattr(app.gdrive_push, "stop", stopped)
    original_put = app.store.put

    async def uncertain_put(reg: PushRegistration, *, ch=None):
        await original_put(reg, ch=ch)
        if reg.status == "active":
            raise ConnectionError("ack lost after commit")

    async def watch(*args: object, **kwargs: object):
        return {
            "id": kwargs["channel_id"],
            "token": kwargs["channel_token"],
            "resource_id": "resource",
            "expiration": time.time() + 3600,
            "drive_id": "",
        }

    monkeypatch.setattr(app.store, "put", uncertain_put)
    monkeypatch.setattr(app.gdrive_push, "watch", watch)
    with pytest.raises(ConnectionError, match="ack lost"):
        await app.handle_configure(PushConfigureInput(org="org", namespace="docs", name="source"))
    assert env.reg.status == "active" and app._secrets(env.reg)["channels"]
    stopped.assert_not_awaited()


@pytest.mark.asyncio
async def test_linear_prepares_stable_address_then_requires_exact_confirmation(
    env: SimpleNamespace,
) -> None:
    env.src = dataclasses.replace(env.src, kind="linear")
    pending = await app.handle_configure(
        PushConfigureInput(org="org", namespace="docs", name="source")
    )
    assert pending.status == "pending"
    assert pending.callback_url == (
        f"https://loom.example/hooks/knowledge/docs/source-id/{pending.generation}?org=org"
    )
    generation = pending.generation
    raw = json.dumps(
        {"organizationId": "organization", "webhookTimestamp": int(time.time() * 1000)}
    ).encode()
    signature = hmac.new(b"signing-secret", raw, hashlib.sha256).hexdigest()
    with pytest.raises(DeliveryRefused):
        await app.receive(
            "org", "docs", "source-id", generation, raw, {"linear-signature": signature}
        )
    with pytest.raises(app.ValidationError):
        await app.handle_confirm(
            PushConfirmInput(
                org="org",
                namespace="docs",
                name="source",
                generation="old",
                signing_secret="signing-secret",
            )
        )
    active = await app.handle_confirm(
        PushConfirmInput(
            org="org",
            namespace="docs",
            name="source",
            generation=generation,
            signing_secret="signing-secret",
        )
    )
    assert active.status == "active" and active.callback_url == pending.callback_url
    await app.receive("org", "docs", "source-id", generation, raw, {"linear-signature": signature})
    assert len(env.requests) == 1


@pytest.mark.asyncio
async def test_deployment_opt_out_refuses_setup(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.settings, "knowledge_source_push_enabled", False)
    with pytest.raises(app.BadConfigError):
        await setup_notion(env)
    assert not env.writes


@pytest.mark.asyncio
async def test_deployment_opt_out_refuses_existing_delivery(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    await activate(env)
    monkeypatch.setattr(app.settings, "knowledge_source_push_enabled", False)
    raw = json.dumps({"workspace_id": "workspace"}).encode()
    signature = "sha256=" + hmac.new(b"verification-challenge", raw, hashlib.sha256).hexdigest()
    with pytest.raises(DeliveryRefused):
        await app.receive(
            "org", "docs", "source-id", env.reg.generation, raw, {"x-notion-signature": signature}
        )
    assert not env.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["", "https://[broken"])
async def test_paused_setup_can_be_inspected_and_disabled_without_public_origin(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    await setup_notion(env)
    monkeypatch.setattr(app.settings, "knowledge_source_push_enabled", False)
    monkeypatch.setattr(app.settings, "public_base_url", origin)
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert not status.enabled and status.callback_url == "" and status.status == "pending"
    disabled = await app.handle_configure(
        PushConfigureInput(org="org", namespace="docs", name="source", enabled=False)
    )
    assert disabled.status == "disabled" and env.reg.secret_enc == ""


@pytest.mark.asyncio
async def test_provider_and_channel_cleanup_read_configured_timeouts(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits = []

    @asynccontextmanager
    async def timeout(seconds: float):
        waits.append(seconds)
        yield

    monkeypatch.setattr(app.asyncio, "timeout", timeout)
    monkeypatch.setattr(app.settings, "knowledge_source_push_provider_timeout_s", 17.0)
    monkeypatch.setattr(app.settings, "knowledge_source_push_stop_timeout_s", 1.25)
    monkeypatch.setattr(app.settings, "knowledge_source_push_cleanup_timeout_s", 3.0)
    await setup_notion(env)
    assert waits == [17.0]
    env.src = dataclasses.replace(env.src, kind="gdrive")
    env.reg = dataclasses.replace(env.reg, provider="gdrive")
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(app.gdrive_push, "member_drives", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        app.gdrive_push,
        "watch",
        AsyncMock(
            return_value={
                "id": "created",
                "token": "channel-token",
                "resource_id": "resource",
                "expiration": time.time() + 3600,
                "drive_id": "",
            }
        ),
    )
    stopped = AsyncMock()
    monkeypatch.setattr(app.gdrive_push, "stop", stopped)
    await app._renew_drive(env.reg, initial=True)
    assert waits == [17.0, 17.0, 3.0]
    await app._stop_channels("token", [{"id": "superseded"}])
    assert waits == [17.0, 17.0, 3.0, 1.25]
    stopped.assert_awaited_once_with("token", {"id": "superseded"})


@pytest.mark.parametrize(
    "overrides,error",
    [
        ({"knowledge_source_push_stop_timeout_s": 6.0}, "STOP_TIMEOUT_S"),
        ({"knowledge_source_push_provider_timeout_s": 60.0}, "renewal work window"),
        ({"knowledge_source_push_max_pass_seconds": 50.0}, "MAX_PASS_SECONDS"),
    ],
)
def test_push_budgets_refuse_cleanup_or_attempt_outside_deadline(
    overrides: dict[str, float], error: str
) -> None:
    from pydantic import ValidationError

    from server.settings.catalog import KnowledgeSettings

    with pytest.raises(ValidationError, match=error):
        KnowledgeSettings(**overrides)


def test_push_budgets_accept_configured_deadlines() -> None:
    from server.settings.catalog import KnowledgeSettings

    configured = KnowledgeSettings(
        knowledge_source_push_provider_timeout_s=36.0,
        knowledge_source_push_stop_timeout_s=3.0,
        knowledge_source_push_cleanup_timeout_s=6.0,
        knowledge_source_push_max_pass_seconds=180.0,
    )
    assert configured.knowledge_source_push_provider_timeout_s == 36.0
    assert configured.knowledge_source_push_stop_timeout_s == 3.0
    assert configured.knowledge_source_push_cleanup_timeout_s == 6.0
    assert configured.knowledge_source_push_max_pass_seconds == 180.0


def test_push_budget_boundary_matches_the_actual_renewal_lease_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import ValidationError

    from server.settings.catalog import KnowledgeSettings

    monkeypatch.setattr(app.leases, "time", SimpleNamespace(monotonic=lambda: 100.0))
    lease = app.leases.Lease("push-budget", ttl_s=120, ch=object(), holder="budget-test")
    lease._renewed = 100.0
    work_window = app.leases.work_left(lease, 120)
    assert work_window == 48.0
    with pytest.raises(ValidationError, match="renewal work window"):
        KnowledgeSettings(
            knowledge_source_push_provider_timeout_s=40.0,
            knowledge_source_push_cleanup_timeout_s=work_window - 40.0,
        )
    configured = KnowledgeSettings(
        knowledge_source_push_provider_timeout_s=40.0,
        knowledge_source_push_cleanup_timeout_s=work_window - 41.0,
    )
    assert configured.knowledge_source_push_cleanup_timeout_s == 7.0


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["docs", "other-docs", "missing"])
async def test_registry_lookup_requires_the_namespace_key(namespace: str) -> None:
    from server.knowledge.store import source_push

    rows = [
        PushRegistration(
            org="org",
            namespace=ns,
            name="source",
            source_id="shared-id",
            provider="notion",
            generation=ns,
            fingerprint="fp",
            secret_enc=ns,
        )
        for ns in ("docs", "other-docs")
    ]

    class Ch:
        async def query_one(self, sql: str, params: dict[str, str]):
            assert "org = {org:String} AND namespace = {ns:String}" in sql
            assert "source_id = {source:String}" in sql
            assert params == {"org": "org", "ns": namespace, "source": "shared-id"}
            return next(
                (dataclasses.asdict(row) for row in rows if row.namespace == params["ns"]), None
            )

    result = await source_push.get("org", namespace, "shared-id", ch=Ch())
    assert result == next((row for row in rows if row.namespace == namespace), None)


@pytest.mark.asyncio
@pytest.mark.parametrize("scan", ["drive_page", "sealed_page"])
async def test_registry_maintenance_cursor_follows_the_namespace_key(scan: str) -> None:
    from server.knowledge.store import source_push

    after = ("org", "docs", "shared-id")

    class Ch:
        async def query_all(self, sql: str, params: dict[str, tuple[str, str, str]]):
            assert "(org, namespace, source_id) > {after:Tuple(String, String, String)}" in sql
            assert "ORDER BY org, namespace, source_id LIMIT" in sql
            assert params == {"after": after}
            return []

    assert await getattr(source_push, scan)(after, ch=Ch()) == []


@pytest.mark.asyncio
async def test_confirm_refuses_a_source_a_worker_took_before_the_lease(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    await capture(env)
    reads: list[KnowledgeSource] = []

    async def changing(org: str, namespace: str, name: str) -> KnowledgeSource:
        # A worker takes the row right after the unleased read; every later read sees it.
        reads.append(env.src)
        env.src = dataclasses.replace(env.src, credential_mode="worker")
        return reads[-1]

    monkeypatch.setattr(app.sources, "_source_or_404", changing)
    with pytest.raises(app.ValidationError) as refused:
        await app.handle_confirm(
            PushConfirmInput(
                org="org", namespace="docs", name="source", generation=env.reg.generation
            )
        )
    assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED" and len(reads) == 2


@pytest.mark.asyncio
async def test_push_setup_refuses_a_worker_source_for_good(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    await capture(env)
    env.src = dataclasses.replace(env.src, credential_mode="worker")
    # The real served check, which also refuses a worker row but as a retryable code.
    monkeypatch.setattr(app.sources, "_require_served", _REQUIRE_SERVED)
    for call in (
        lambda: app.handle_configure(
            PushConfigureInput(org="org", namespace="docs", name="source")
        ),
        lambda: app.handle_status(PushStatusInput(org="org", namespace="docs", name="source")),
        lambda: app.handle_confirm(
            PushConfirmInput(
                org="org", namespace="docs", name="source", generation=env.reg.generation
            )
        ),
    ):
        with pytest.raises(app.ValidationError) as refused:
            await call()
        assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    # Webhook delivery and Drive renewal read the source through `_fresh`, whose refusal
    # names nothing: the public callback answers it with a bare 403.
    with pytest.raises(DeliveryRefused, match="^push setup no longer current$"):
        await app._fresh(env.reg)


@pytest.mark.asyncio
async def test_confirm_refuses_a_source_added_again_before_the_lease(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    await capture(env)
    reads: list[KnowledgeSource] = []

    async def changing(org: str, namespace: str, name: str) -> KnowledgeSource:
        # Removed and added again under the same name right after the unleased read.
        reads.append(env.src)
        env.src = dataclasses.replace(env.src, source_id=str(uuid.uuid4()))
        return reads[-1]

    monkeypatch.setattr(app.sources, "_source_or_404", changing)
    writes = len(env.writes)
    with pytest.raises(app.SourceReplacedError):
        await app.handle_confirm(
            PushConfirmInput(
                org="org", namespace="docs", name="source", generation=env.reg.generation
            )
        )
    # Nothing was confirmed: the pending setup stays as it was.
    assert len(reads) == 2 and len(env.writes) == writes and env.reg.status == "pending"
