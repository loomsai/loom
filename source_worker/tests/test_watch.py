"""The watch route against a scripted resource server that advertises subscriptions and
sends notifications on a stream that stays open. Leases and keep-alives run on a fake
clock; a test calls the registry's keep-alive itself."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loom_source_worker import direct_backend, mcp_client
from loom_source_worker.authorization import AuthorizationService
from loom_source_worker.credential_store import CredentialRecord
from loom_source_worker.direct_backend import ApprovedProfile, DirectBackend
from loom_source_worker.http_service import create_app
from loom_source_worker.mcp_client import (
    MCPLimits,
    MCPSourceClient,
    MCPSourceConfig,
    MCPSourceError,
    MCPToolMapping,
)
from loom_source_worker.protocol import (
    AccountBinding,
    AccountGrant,
    ConnectionBinding,
    ReadBinding,
    ReadGrant,
    WatchGrant,
    issue_account_grant,
    issue_read_grant,
    issue_watch_grant,
)
from loom_source_worker.read_service import ReadFailure, ReadLimits, ReadService
from loom_source_worker.watch import _WATCH_SOURCES, WatchRegistry
from pydantic import AnyUrl, SecretStr

_ENDPOINT = "https://source.example.test/mcp"
_TOKEN = "synthetic-alice-token"
_A, _B, _C = "urn:fixture:a", "urn:fixture:b", "urn:fixture:c"
_SCHEMA = {"type": "object", "properties": {"id": {"type": "string"}}}
_MAPPED = MCPToolMapping(
    name="read", input_schema=_SCHEMA, output_schema=_SCHEMA, argument_name="id"
)
_ALLOWED = {
    "initialize",
    "notifications/initialized",
    "ping",
    "resources/subscribe",
    "resources/unsubscribe",
}


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _World:
    """One worker process: its HTTP application, its watch registry on a fake clock and
    its accounts' records, over one scripted upstream."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        upstream: Any,
        *,
        sessions: int = 32,
        **config: Any,
    ) -> None:
        async def pin(host: str) -> ipaddress.IPv6Address:
            return ipaddress.IPv6Address("2600::10")

        def routed(
            config: Any, credential: Any, *, on_notice: Any = None, **options: Any
        ) -> MCPSourceClient:
            def counted(uri: str | None) -> None:
                on_notice(uri)
                self.noticed += 1
                self._heard.set()

            client = MCPSourceClient(
                config,
                credential,
                on_notice=counted if on_notice is not None else None,
                _transport=upstream,
                **options,
            )
            self.clients.append(client)
            return client

        monkeypatch.setattr(mcp_client, "resolve_public_address", pin)
        monkeypatch.setattr(direct_backend, "MCPSourceClient", routed)
        self.upstream = upstream
        self.clients: list[MCPSourceClient] = []
        # Notices the clients passed on, whether or not a source held their address.
        self.noticed = 0
        self._heard = asyncio.Event()
        self.record_reads = 0
        self.records: dict[UUID, CredentialRecord] = {}
        self.profile = ApprovedProfile(
            MCPSourceConfig(endpoint=_ENDPOINT, bearer_audience=_ENDPOINT, **config), ("org",)
        )
        self.key = Ed25519PrivateKey.generate()
        self.worker_id = uuid4()
        self.clock = _Clock()
        self.limits = ReadLimits(
            concurrent=4,
            concurrent_per_org=4,
            timeout_seconds=5,
            content_bytes=2048,
            watch_sessions=sessions,
        )
        self.start()

    def start(self) -> None:
        """Start the process: an empty registry and the application over it."""
        self.watches = WatchRegistry(self.limits.watch_sessions, clock=self.clock)
        self.serve(self.limits.timeout_seconds)

    def serve(self, timeout: float) -> None:
        """The application over the process's registry, with `timeout` seconds a call:
        a test shortens it for the one call a deadline must cut."""
        self.service = ReadService(
            worker_id=self.worker_id,
            issuer="loom",
            verifier=self.key.public_key(),
            backend=DirectBackend(self, (self.profile,), self.watches),
            limits=replace(self.limits, timeout_seconds=timeout),
        )
        authorization = AuthorizationService(
            worker_id=self.worker_id,
            issuer="loom",
            verifier=self.key.public_key(),
            profiles=(),
            store=self,  # type: ignore[arg-type]
            state_key=b"synthetic-state-key-0123456789abcdef",
            key_id="0123456789abcdef",
            client_secrets={},
            slot=contextlib.nullcontext,
            watches=self.watches,
        )
        self.app = create_app(self.service, None, authorization)

    def connect(self, *, namespace: str = "team") -> AccountBinding:
        """A new account: its record, and the binding Loom signs for it."""
        binding = AccountBinding(
            worker_id=self.worker_id,
            org="org",
            namespace=namespace,
            requester="alice",
            connection_id=uuid4(),
            connection_generation=1,
            profile_digest=self.profile.digest,
        )
        self._store(binding)
        return binding

    def _store(self, binding: AccountBinding, state: str = "active") -> None:
        self.records[binding.connection_id] = CredentialRecord(
            binding=ConnectionBinding(
                worker_id=binding.worker_id,
                org=binding.org,
                owner=binding.requester,
                connection_id=binding.connection_id,
                generation=binding.connection_generation,
                profile_digest=binding.profile_digest,
            ),
            auth="bearer",
            state=state,  # type: ignore[arg-type]
            audience=_ENDPOINT,
            token=SecretStr(_TOKEN),
            expires_at=int(time.time()) + 600,
        )

    def revoke(self, binding: AccountBinding) -> None:
        self._store(binding, "revoked")

    def reconnect(self, binding: AccountBinding) -> AccountBinding:
        """A newer generation replaces the account's record."""
        newer = binding.model_copy(
            update={"connection_generation": binding.connection_generation + 1}
        )
        self._store(newer)
        return newer

    async def get(self, connection_id: UUID) -> CredentialRecord:
        self.record_reads += 1
        record = self.records[connection_id]
        if record.state != "active":
            raise ReadFailure("denied")
        return record

    async def read_binding(self, connection_id: UUID) -> CredentialRecord | None:
        # What the upstream had been sent when the revocation first read the credential.
        self.sent_before_revocation = list(self.upstream.http)
        return self.records.get(connection_id)

    def grant(
        self,
        account: AccountBinding,
        source: UUID,
        body: bytes,
        *,
        selection: int = 1,
        lease: int = 600,
    ) -> str:
        grant = WatchGrant(
            request_id=uuid4(),
            operation="watch",
            binding=account,
            source_id=source,
            selection_generation=selection,
            lease_seconds=lease,
            ids_sha256=hashlib.sha256(body).hexdigest(),
        )
        return issue_watch_grant(grant, issuer="loom", key=self.key, lifetime_seconds=10)

    async def post(self, path: str, token: str | None, **request: Any) -> httpx.Response:
        headers = dict(request.pop("headers", {}))
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(base_url="http://worker.test", transport=transport) as loom:
            return await loom.post(path, headers=headers, **request)

    async def send(self, token: str | None, body: bytes, path: str = "/v1/watch") -> httpx.Response:
        headers = {"Content-Type": "application/json"}
        return await self.post(path, token, content=body, headers=headers)

    async def call(
        self, account: AccountBinding, source: UUID, ids: list[str], **grant: Any
    ) -> httpx.Response:
        body = json.dumps(ids).encode()
        return await self.send(self.grant(account, source, body, **grant), body)

    async def watch(
        self, account: AccountBinding, source: UUID, ids: list[str], **grant: Any
    ) -> dict[str, Any]:
        return await self.watch_body(account, source, json.dumps(ids).encode(), **grant)

    async def watch_body(
        self, account: AccountBinding, source: UUID, body: bytes, **grant: Any
    ) -> dict[str, Any]:
        """One answered call: whether the worker watches, whether it already did, the
        changed ids and the list flag."""
        response = await self.send(self.grant(account, source, body, **grant), body)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        answer = response.json()
        assert list(answer) == [
            "status",
            "request_id",
            "watching",
            "resumed",
            "changed",
            "list_changed",
        ]
        assert answer.pop("status") == "ok"
        UUID(answer.pop("request_id"))
        return dict(answer)

    async def heard(self, count: int) -> None:
        """Return once the clients have passed on `count` notices."""
        async with asyncio.timeout(10):
            while self.noticed < count:
                self._heard.clear()
                await self._heard.wait()


def _answer(*changed: str, resumed: bool = True, list_changed: bool = False) -> dict[str, Any]:
    return {
        "watching": True,
        "resumed": resumed,
        "changed": list(changed),
        "list_changed": list_changed,
    }


_NEW = _answer(resumed=False)
_OFF = {"watching": False, "resumed": False, "changed": [], "list_changed": False}


async def _requested(upstream: Any, subscriptions: list[str]) -> None:
    """Return once the upstream has been sent exactly these subscription requests."""
    async with asyncio.timeout(10):
        while upstream.subscriptions != subscriptions:
            upstream.requested.clear()
            await upstream.requested.wait()


def _refused(response: httpx.Response, status: int, code: str) -> None:
    assert (response.status_code, response.json()) == (status, {"status": code})
    assert response.headers["Cache-Control"] == "no-store"


@pytest.fixture
async def world(
    monkeypatch: pytest.MonkeyPatch, notifying_upstream: Any
) -> AsyncIterator[Callable[..., _World]]:
    built: list[_World] = []

    def build(**options: Any) -> _World:
        built.append(_World(monkeypatch, notifying_upstream(_TOKEN), **options))
        return built[-1]

    yield build
    for one in built:
        await one.watches.aclose()


async def test_a_notification_is_returned_once_by_the_next_watch(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    # The call that starts the watch could have heard nothing, and says so.
    assert await worker.watch(account, source, [_A, _B]) == _NEW
    worker.upstream.notify(_B)
    await worker.heard(1)
    assert await worker.watch(account, source, [_A, _B]) == _answer(_B)
    assert await worker.watch(account, source, [_A, _B]) == _answer()
    worker.upstream.notify_list_changed()
    await worker.heard(2)
    assert await worker.watch(account, source, [_A, _B]) == _answer(list_changed=True)
    assert await worker.watch(account, source, [_A, _B]) == _answer()
    # One session served all five calls, and nothing but the watch's requests was sent.
    assert worker.upstream.count("initialize") == 1
    assert set(worker.upstream.methods) <= _ALLOWED


async def test_changed_ids_come_in_the_bodys_order(world: Callable[..., _World]) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_C, _A, _B])
    for uri in (_A, _B, _C):
        worker.upstream.notify(uri)
    await worker.heard(3)
    assert await worker.watch(account, source, [_C, _A, _B]) == _answer(_C, _A, _B)


async def test_the_subscription_set_follows_the_body(world: Callable[..., _World]) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A, _B])
    assert worker.upstream.subscriptions == ["+" + _A, "+" + _B]
    # An added id is subscribed, a dropped one unsubscribed, an unchanged one sent nothing.
    await worker.watch(account, source, [_B, _C])
    assert worker.upstream.subscriptions == ["+" + _A, "+" + _B, "+" + _C, "-" + _A]
    await worker.watch(account, source, [_B, _C])
    assert len(worker.upstream.subscriptions) == 4
    # What was remembered for an id still in the body is kept; a dropped id's is not.
    worker.upstream.notify(_B)
    worker.upstream.notify(_C)
    await worker.heard(2)
    assert await worker.watch(account, source, [_C]) == _answer(_C)
    assert await worker.watch(account, source, [_B, _C]) == _answer()


async def test_first_calls_at_the_same_time_open_one_session(world: Callable[..., _World]) -> None:
    worker = world()
    account = worker.connect()
    sources = [uuid4() for _ in range(4)]
    answers = await asyncio.gather(*(worker.watch(account, source, [_A]) for source in sources))
    assert answers == [_NEW] * 4
    assert worker.upstream.count("initialize") == 1 and len(worker.clients) == 1
    assert worker.upstream.subscriptions == ["+" + _A]


async def test_two_sources_on_one_connection_each_get_their_own_notices(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, one, two = worker.connect(), uuid4(), uuid4()
    await worker.watch(account, one, [_A, _B])
    await worker.watch(account, two, [_B, _C])
    assert worker.upstream.count("initialize") == 1
    # An id both hold is subscribed once.
    assert worker.upstream.subscriptions == ["+" + _A, "+" + _B, "+" + _C]
    for uri in (_A, _B, _C):
        worker.upstream.notify(uri)
    await worker.heard(3)
    # The id both hold is returned to both, once each; no source sees another's id.
    assert await worker.watch(account, one, [_A, _B]) == _answer(_A, _B)
    assert await worker.watch(account, two, [_B, _C]) == _answer(_B, _C)
    assert await worker.watch(account, one, [_A, _B]) == _answer()
    assert await worker.watch(account, two, [_B, _C]) == _answer()


async def test_a_body_over_a_bound_or_with_another_digest_is_refused_whole(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    # 240 ids of 2,048 bytes are accepted. None is a resource address, so none is
    # subscribed and the upstream is sent nothing for them.
    full = [f"{index:03d}".ljust(2048, "x") for index in range(240)]
    assert await worker.watch(account, uuid4(), full) == _NEW
    assert worker.upstream.subscriptions == []
    # So is the largest body a grant can name.
    largest = json.dumps([_A]).encode().ljust(524_288)
    assert await worker.watch_body(account, uuid4(), largest) == _NEW
    await worker.watch(account, source, [_A])
    worker.upstream.notify(_A)
    await worker.heard(1)
    sent = list(worker.upstream.methods)
    bodies = {
        "a 241st id": json.dumps([*full, _B]).encode(),
        "one byte over": largest + b" ",
        "a duplicate id": json.dumps([_B, _B]).encode(),
        "an empty array": b"[]",
        "an object": json.dumps({"ids": [_B]}).encode(),
        "an id that is no string": json.dumps([_B, 7]).encode(),
        "an empty id": json.dumps([""]).encode(),
        "an id of 2,049 bytes": json.dumps(["x" * 2049]).encode(),
        "a control character": json.dumps([_B + "\x07"]).encode(),
        "no JSON": b"[" + _B.encode(),
    }
    for name, body in bodies.items():
        refusal = await worker.send(worker.grant(account, source, body), body)
        assert (refusal.status_code, refusal.json()) == (400, {"status": "invalid"}), name
    # A digest of another body: the grant signed for other ids.
    other = worker.grant(account, source, json.dumps([_B]).encode())
    _refused(await worker.send(other, json.dumps([_C]).encode()), 400, "invalid")
    # No refusal sent the upstream anything, and none changed what the source watches
    # or forgot what it was told.
    assert worker.upstream.methods == sent
    assert await worker.watch(account, source, [_A]) == _answer(_A)
    assert worker.upstream.methods == sent


async def test_a_request_of_another_shape_is_refused(world: Callable[..., _World]) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    body = json.dumps([_A]).encode()
    token = worker.grant(account, source, body)
    json_body = {"Content-Type": "application/json"}
    _refused(await worker.send(None, body), 403, "denied")
    _refused(await worker.send("not-a-grant", body), 403, "denied")
    _refused(await worker.send(token, body, "/v1/watch?source=1"), 400, "invalid")
    _refused(await worker.post("/v1/watch", token, content=body), 400, "invalid")
    text = {"Content-Type": "text/plain"}
    _refused(await worker.post("/v1/watch", token, content=body, headers=text), 400, "invalid")
    encoded = json_body | {"Content-Encoding": "gzip"}
    _refused(await worker.post("/v1/watch", token, content=body, headers=encoded), 400, "invalid")
    _refused(await worker.post("/v1/watch", token, content=b"1", headers=json_body), 400, "invalid")
    assert worker.upstream.methods == [] and worker.record_reads == 0


async def test_an_id_that_holds_the_bearer_token_is_denied(world: Callable[..., _World]) -> None:
    worker = world()
    account = worker.connect()
    _refused(await worker.call(account, uuid4(), [_A, "urn:fixture:" + _TOKEN]), 403, "denied")
    assert worker.upstream.methods == []


async def test_a_server_without_subscriptions_is_not_watched(world: Callable[..., _World]) -> None:
    worker = world()
    worker.upstream.capabilities = {"resources": {"listChanged": True}}
    account = worker.connect()
    assert await worker.watch(account, uuid4(), [_A]) == _OFF
    # The session was closed, and nothing was subscribed.
    assert worker.clients[0].failure is not None
    assert worker.upstream.subscriptions == []
    sent = (list(worker.upstream.methods), list(worker.upstream.http))
    # A second source of the profile, on another account, asks no server within the hour.
    worker.clock.now += 3599
    assert await worker.watch(worker.connect(), uuid4(), [_A]) == _OFF
    assert (worker.upstream.methods, worker.upstream.http) == sent
    # After the hour the server is asked again, and one that subscribes now is watched.
    worker.clock.now += 1
    worker.upstream.capabilities = {"resources": {"subscribe": True}}
    assert await worker.watch(account, uuid4(), [_A]) == _NEW
    assert worker.upstream.count("initialize") == 2


async def test_calls_at_the_same_time_ask_a_server_without_subscriptions_once(
    world: Callable[..., _World],
) -> None:
    worker = world()
    worker.upstream.capabilities = {"resources": {"listChanged": True}}
    account = worker.connect()
    answers = await asyncio.gather(*(worker.watch(account, uuid4(), [_A]) for _ in range(4)))
    # The calls that waited for the first one's session open none of their own.
    assert answers == [_OFF] * 4
    assert worker.upstream.count("initialize") == 1 and len(worker.clients) == 1


async def test_a_token_the_connection_replaced_opens_a_new_session(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    assert await worker.watch(account, source, [_A]) == _NEW
    # The connection's record gets another token and the server stops accepting the
    # first one, which the open session still sends.
    newer = "synthetic-newer-token"
    record = worker.records[account.connection_id]
    worker.records[account.connection_id] = record.model_copy(update={"token": SecretStr(newer)})
    worker.upstream.token = newer
    # A call that subscribes is refused on that session and starts over on one opened
    # with the token the call resolved.
    assert await worker.watch(account, source, [_A, _B]) == _NEW
    assert worker.clients[0].failure is not None and worker.clients[1].failure is None
    assert worker.upstream.count("initialize") == 2
    # A refusal of the token the call itself resolved is the call's answer.
    worker.upstream.token = "synthetic-other-token"
    _refused(await worker.call(account, source, [_A, _B, _C]), 409, "reconnect")
    assert worker.watches._sessions == {}


async def test_a_profile_that_reads_by_a_tool_is_not_watched(world: Callable[..., _World]) -> None:
    worker = world(read=_MAPPED)
    assert await worker.watch(worker.connect(), uuid4(), ["doc-1"]) == _OFF
    assert worker.upstream.methods == [] and worker.upstream.http == []


async def test_a_server_that_refuses_the_notification_stream_is_not_watched(
    world: Callable[..., _World],
) -> None:
    worker = world()
    worker.upstream.stream_status = 405
    account = worker.connect()
    assert await worker.watch(account, uuid4(), [_A]) == _OFF
    assert worker.clients[0].failure is not None
    assert worker.upstream.subscriptions == []
    # The profile is remembered as one whose server sends no notice.
    asked = worker.upstream.count("initialize")
    assert await worker.watch(account, uuid4(), [_A]) == _OFF
    assert worker.upstream.count("initialize") == asked == 1
    # A server that names no session is never asked for a stream, and is not watched.
    stateless = world()
    stateless.upstream.session = None
    assert await stateless.watch(stateless.connect(), uuid4(), [_A]) == _OFF
    assert stateless.upstream.http == [] and stateless.upstream.subscriptions == []
    assert stateless.clients[0].failure is not None


async def test_an_opening_the_deadline_cuts_leaves_no_session(world: Callable[..., _World]) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    # The server never answers the stream's GET, so the session cannot open.
    worker.upstream.stream_gate = asyncio.Event()
    worker.serve(0.3)
    _refused(await worker.call(account, source, [_A]), 504, "timeout")
    assert worker.clients[0].failure is not None and worker.watches._sessions == {}
    assert worker.upstream.subscriptions == []
    worker.upstream.stream_gate = None
    worker.serve(5)
    assert await worker.watch(account, source, [_A]) == _NEW


async def test_watching_off_answers_false_and_opens_nothing(world: Callable[..., _World]) -> None:
    worker = world(sessions=0)
    account = worker.connect()
    for _ in range(2):
        assert await worker.watch(account, uuid4(), [_A]) == _OFF
    assert worker.upstream.methods == [] and worker.upstream.http == []
    assert worker.clients == []


async def test_a_lease_that_passes_ends_the_source_and_the_last_one_closes_the_session(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, short, long = worker.connect(), uuid4(), uuid4()
    await worker.watch(account, short, [_A, _B], lease=100)
    await worker.watch(account, long, [_B, _C], lease=1000)
    # A keep-alive inside both leases pings and withdraws nothing. The record is read
    # before the ping, before it is sent and after its reply.
    reads = worker.record_reads
    await worker.watches.keepalive()
    assert worker.upstream.count("ping") == 1
    assert worker.record_reads - reads == 3
    assert len(worker.upstream.subscriptions) == 3
    # The short lease passes: its source ends, and only the id no source holds any
    # longer is withdrawn.
    worker.clock.now += 100
    await worker.watches.keepalive()
    assert worker.upstream.subscriptions[3:] == ["-" + _A]
    assert worker.upstream.count("ping") == 2 and "DELETE" not in worker.upstream.http
    worker.upstream.notify(_B)
    await worker.heard(1)
    # The ended source starts again with nothing remembered; the other still answers.
    assert await worker.watch(account, short, [_B], lease=100) == _NEW
    assert await worker.watch(account, long, [_B, _C], lease=1000) == _answer(_B)
    # The last lease passes: the session is closed and the next call opens a new one.
    worker.clock.now += 1000
    await worker.watches.keepalive()
    assert worker.upstream.http.count("DELETE") == 1
    assert worker.clients[0].failure is not None
    assert await worker.watch(account, long, [_B, _C]) == _NEW
    assert worker.upstream.count("initialize") == 2


async def test_another_selection_generation_starts_with_nothing_remembered(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A], selection=1)
    worker.upstream.notify(_A)
    await worker.heard(1)
    assert await worker.watch(account, source, [_A], selection=2) == _NEW
    assert await worker.watch(account, source, [_A], selection=2) == _answer()
    assert worker.upstream.count("initialize") == 1


async def test_a_revoked_credential_closes_the_session_at_the_next_keep_alive(
    world: Callable[..., _World],
) -> None:
    worker = world()
    revoked, replaced = worker.connect(), worker.connect()
    source = uuid4()
    await worker.watch(revoked, source, [_A])
    await worker.watch(replaced, source, [_B])
    worker.revoke(revoked)
    newer = worker.reconnect(replaced)
    await worker.watches.keepalive()
    # The record is read before the ping, so neither session sent one.
    assert worker.upstream.count("ping") == 0
    assert [client.failure for client in worker.clients] == ["denied", "denied"]
    # A revoked account is refused; the replaced one opens a new session.
    _refused(await worker.call(revoked, source, [_A]), 403, "denied")
    _refused(await worker.call(replaced, source, [_B]), 403, "denied")
    assert await worker.watch(newer, source, [_B]) == _NEW
    assert worker.upstream.count("initialize") == 3


async def test_a_keep_alive_gives_a_slow_session_one_period(
    world: Callable[..., _World], monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = world()
    slow, other = worker.connect(), worker.connect()
    await worker.watch(slow, uuid4(), [_A, _B], lease=100)
    await worker.watch(slow, uuid4(), [_C], lease=1000)
    await worker.watch(other, uuid4(), [_A], lease=1000)
    sent = ["+" + _A, "+" + _B, "+" + _C, "+" + _A]
    # A lease of the first session passes, and the server holds its reply to the first
    # of that source's two withdrawals.
    worker.clock.now += 100
    release = worker.upstream.held[_A] = asyncio.Event()
    # The registry's own task sleeps through the test: the shorter period bounds only
    # the keep-alives called here.
    monkeypatch.setattr("loom_source_worker.watch._KEEPALIVE_SECONDS", 0.5)
    first = asyncio.create_task(worker.watches.keepalive())
    await _requested(worker.upstream, [*sent, "-" + _A])
    # The next keep-alive waits one period for the held session and pings the other.
    async with asyncio.timeout(10):
        await worker.watches.keepalive()
    assert worker.upstream.count("ping") == 2
    # The reply comes after the first keep-alive's period: the withdrawal that is left
    # waits for the next keep-alive, and the session stays open without a ping.
    release.set()
    await first
    assert worker.upstream.subscriptions == [*sent, "-" + _A]
    assert worker.upstream.count("ping") == 2 and worker.clients[0].failure is None
    # The withdrawal that was left and the pings are not held to the short period.
    monkeypatch.setattr("loom_source_worker.watch._KEEPALIVE_SECONDS", 30)
    await worker.watches.keepalive()
    assert worker.upstream.subscriptions == [*sent, "-" + _A, "-" + _B]
    assert worker.upstream.count("ping") == 4


async def test_a_keep_alive_whose_last_withdrawal_ends_after_its_period_leaves_the_ping(
    world: Callable[..., _World], monkeypatch: pytest.MonkeyPatch
) -> None:
    period = 0.5
    worker = world()
    account = worker.connect()
    await worker.watch(account, uuid4(), [_A], lease=100)
    await worker.watch(account, uuid4(), [_B], lease=1000)
    sent = ["+" + _A, "+" + _B]
    # A lease passes, and the server holds its reply to that source's one withdrawal.
    worker.clock.now += 100
    release = worker.upstream.held[_A] = asyncio.Event()
    reads = worker.record_reads
    monkeypatch.setattr("loom_source_worker.watch._KEEPALIVE_SECONDS", period)
    first = asyncio.create_task(worker.watches.keepalive())
    await _requested(worker.upstream, [*sent, "-" + _A])
    # The keep-alive's period began before its one withdrawal: it has passed after this.
    await asyncio.sleep(period)
    release.set()
    await first
    # No withdrawal was left, and the ping waits for the next keep-alive all the same.
    # The withdrawal read the record as a ping does: before it, as it was sent and after
    # its reply.
    assert worker.upstream.count("ping") == 0 and worker.clients[0].failure is None
    assert worker.record_reads - reads == 3
    await worker.watches.keepalive()
    assert worker.upstream.subscriptions == [*sent, "-" + _A]
    assert worker.upstream.count("ping") == 1


async def test_the_revoke_route_closes_the_session_at_once(world: Callable[..., _World]) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A])
    now = int(time.time())
    claims = {
        "iss": "loom",
        "aud": f"urn:loom:source-worker:{worker.worker_id}:enrollment",
        "iat": now,
        "exp": now + 30,
        "operation": "authorize_revoke",
        "binding": {
            "org": "org",
            "requester": "alice",
            "worker_id": str(worker.worker_id),
            "profile_digest": worker.profile.digest,
            "nonce": str(uuid4()),
            "connection_id": str(account.connection_id),
            "generation": 1,
        },
    }
    token = jwt.encode(claims, worker.key, algorithm="EdDSA")
    answer = await worker.post("/v1/authorize/revoke", token)
    # The record is one an operator wrote: it is kept, and its session is closed all the
    # same, before the revocation reads the credential and with no keep-alive.
    assert (answer.status_code, answer.json()) == (200, {"status": "ok", "credential": "kept"})
    assert worker.sent_before_revocation == ["GET", "DELETE"]
    assert worker.clients[0].failure is not None
    assert await worker.watch(account, source, [_A]) == _NEW
    assert worker.upstream.count("initialize") == 2


class _Scripted:
    """A watching client that sends nothing: its subscribe waits for `asked` and then
    fails when `fails` is set, and its closing sets `leaving` and waits for `left`."""

    notifies, failure = True, None

    def __init__(self, *, fails: bool = False) -> None:
        self.fails, self.closed = fails, False
        self.asked, self.left = asyncio.Event(), asyncio.Event()
        self.leaving = asyncio.Event()

    async def __aenter__(self) -> _Scripted:
        return self

    async def __aexit__(self, *error: object) -> None:
        self.leaving.set()
        await self.left.wait()
        self.closed = True

    async def subscribe(self, uri: str) -> bool:
        await self.asked.wait()
        if self.fails:
            raise MCPSourceError("transport")
        return True


def _lease(account: AccountBinding) -> WatchGrant:
    """A verified grant for a new source of the account, as the registry is handed one."""
    return WatchGrant(
        request_id=uuid4(),
        operation="watch",
        binding=account,
        source_id=uuid4(),
        selection_generation=1,
        lease_seconds=600,
        ids_sha256="0" * 64,
    )


async def test_a_revocation_closes_a_session_opened_while_it_waited(
    world: Callable[..., _World],
) -> None:
    account = world().connect()
    failing, later = _Scripted(fails=True), _Scripted()
    later.asked.set()
    later.left.set()
    clients: list[Any] = [failing, later]
    registry = WatchRegistry(4)
    deadline = asyncio.get_running_loop().time() + 10

    def watch() -> asyncio.Task[Any]:
        grant = _lease(account)
        call = registry.watch(grant, (_A,), lambda notice: clients.pop(0), deadline=deadline)
        return asyncio.ensure_future(call)

    try:
        # The first call holds its session while it subscribes, and the revocation waits
        # for that session.
        first = watch()
        await asyncio.sleep(0)
        revocation = asyncio.ensure_future(registry.close(account.connection_id))
        await asyncio.sleep(0)
        # The first session fails and is slow to close; meanwhile another call opens the
        # connection's next session.
        failing.asked.set()
        assert (await watch()).watching
        failing.left.set()
        with pytest.raises(MCPSourceError):
            await first
        await revocation
        assert (failing.closed, later.closed) == (True, True)
    finally:
        await registry.aclose()


async def test_a_stop_closes_every_session_at_the_same_time(world: Callable[..., _World]) -> None:
    worker = world()
    clients: list[Any] = [_Scripted(), _Scripted()]
    registry = WatchRegistry(4)
    deadline = asyncio.get_running_loop().time() + 10
    for client in clients:
        client.asked.set()
        grant = _lease(worker.connect())
        opened = await registry.watch(
            grant, (_A,), lambda notice, client=client: client, deadline=deadline
        )
        assert opened.watching
    stop = asyncio.ensure_future(registry.aclose())
    try:
        # Each closing waits for its server, and the second begins before the first ends.
        async with asyncio.timeout(10):
            for client in clients:
                await client.leaving.wait()
    finally:
        for client in clients:
            client.left.set()
        await stop
    assert [client.closed for client in clients] == [True, True]


async def test_a_new_connection_generation_closes_the_old_session(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A])
    worker.upstream.notify(_A)
    await worker.heard(1)
    newer = worker.reconnect(account)
    # The new generation's call closes the old session and remembers nothing of it.
    assert await worker.watch(newer, source, [_A]) == _NEW
    assert worker.clients[0].failure is not None and worker.clients[1].failure is None
    assert worker.upstream.count("initialize") == 2
    assert await worker.watch(newer, source, [_A]) == _answer()


async def test_another_namespace_on_the_connection_is_denied(world: Callable[..., _World]) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A])
    other = account.model_copy(update={"namespace": "other"})
    _refused(await worker.call(other, uuid4(), [_A]), 403, "denied")
    # The session and its source are as they were.
    worker.upstream.notify(_A)
    await worker.heard(1)
    assert await worker.watch(account, source, [_A]) == _answer(_A)
    assert worker.upstream.count("initialize") == 1


async def test_the_cap_refuses_the_next_connection(world: Callable[..., _World]) -> None:
    worker = world(sessions=1)
    first, second, source = worker.connect(), worker.connect(), uuid4()
    await worker.watch(first, source, [_A])
    _refused(await worker.call(second, source, [_A]), 429, "overloaded")
    assert worker.upstream.count("initialize") == 1
    worker.upstream.notify(_A)
    await worker.heard(1)
    assert await worker.watch(first, source, [_A]) == _answer(_A)


async def test_a_ninth_source_on_one_session_is_refused(world: Callable[..., _World]) -> None:
    worker = world()
    account = worker.connect()
    sources = [uuid4() for _ in range(_WATCH_SOURCES)]
    assert _WATCH_SOURCES == 8
    for source in sources:
        assert await worker.watch(account, source, [_A]) == _NEW
    _refused(await worker.call(account, uuid4(), [_B]), 429, "overloaded")
    # The refused source subscribed nothing, and the eight still answer.
    assert worker.upstream.subscriptions == ["+" + _A]
    worker.upstream.notify(_A)
    await worker.heard(1)
    for source in sources:
        assert await worker.watch(account, source, [_A]) == _answer(_A)


async def test_a_subscribe_the_server_refuses_leaves_the_rest_watched(
    world: Callable[..., _World],
) -> None:
    worker = world()
    worker.upstream.refused = {_B}
    account, source = worker.connect(), uuid4()
    assert await worker.watch(account, source, [_A, _B, _C]) == _NEW
    assert worker.upstream.subscriptions == ["+" + _A, "+" + _B, "+" + _C]
    worker.upstream.notify(_C)
    await worker.heard(1)
    # The session stayed open, and the refused id is tried again at the next call.
    assert await worker.watch(account, source, [_A, _B, _C]) == _answer(_C)
    assert worker.upstream.subscriptions[3:] == ["+" + _B]
    assert worker.upstream.count("initialize") == 1 and worker.clients[0].failure is None


async def test_a_refused_id_is_sent_again_only_by_its_own_source(
    world: Callable[..., _World],
) -> None:
    worker = world()
    worker.upstream.refused = {_B}
    account, one, two = worker.connect(), uuid4(), uuid4()
    await worker.watch(account, one, [_A, _B])
    # Another source's call subscribes its own ids and leaves the refused id alone.
    await worker.watch(account, two, [_C])
    assert worker.upstream.subscriptions == ["+" + _A, "+" + _B, "+" + _C]
    # The source that holds the refused id tries it again at its own next call.
    await worker.watch(account, one, [_A, _B])
    assert worker.upstream.subscriptions[3:] == ["+" + _B]


async def test_a_call_the_deadline_cuts_keeps_its_subscriptions_and_the_next_call_finishes(
    world: Callable[..., _World],
) -> None:
    timeout = 1.0
    worker = world()
    account, source = worker.connect(), uuid4()
    dropped = "urn:fixture:dropped"
    await worker.watch(account, source, [_A, dropped])
    worker.upstream.notify(dropped)
    await worker.heard(1)
    release = worker.upstream.held[_B] = asyncio.Event()
    worker.serve(timeout)
    call = asyncio.create_task(worker.call(account, source, [_A, _B, _C]))
    await _requested(worker.upstream, ["+" + _A, "+" + dropped, "+" + _B])
    # The call's deadline was set before its first request: it has passed after this.
    await asyncio.sleep(timeout)
    release.set()
    _refused(await call, 504, "timeout")
    worker.serve(5)
    # The request in flight at the deadline finished; the one after it was not sent.
    assert worker.upstream.subscriptions[2:] == ["+" + _B]
    assert worker.clients[0].failure is None
    worker.upstream.notify(_A)
    await worker.heard(2)
    # The next call subscribes the rest on the same session and answers what was heard.
    # The cut call's body dropped an id: its notice is forgotten, though this body
    # names the id again.
    assert await worker.watch(account, source, [_A, _B, _C, dropped]) == _answer(_A)
    assert worker.upstream.subscriptions[3:] == ["+" + _C]
    assert worker.upstream.count("initialize") == 1


async def test_a_call_whose_last_request_ends_after_the_deadline_keeps_its_notices(
    world: Callable[..., _World],
) -> None:
    timeout = 1.0
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A])
    worker.upstream.notify(_A)
    await worker.heard(1)
    release = worker.upstream.held[_B] = asyncio.Event()
    worker.serve(timeout)
    call = asyncio.create_task(worker.call(account, source, [_A, _B]))
    await _requested(worker.upstream, ["+" + _A, "+" + _B])
    # The call's deadline was set before its one request: it has passed after this.
    await asyncio.sleep(timeout)
    release.set()
    # No request was left to send, and the caller may have stopped waiting all the same.
    _refused(await call, 504, "timeout")
    worker.serve(5)
    # The notice was not answered, so the next call answers it, and sends nothing.
    assert await worker.watch(account, source, [_A, _B]) == _answer(_A)
    assert worker.upstream.subscriptions == ["+" + _A, "+" + _B]
    assert worker.upstream.count("initialize") == 1


async def test_a_watching_session_calls_no_tool(world: Callable[..., _World]) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A])
    client = worker.clients[0]
    # The client's own reads refuse on a watching session and leave it open.
    for refused in (
        client.read(_A),
        client.list_resources(),
        client.search("q"),
        client.capabilities(),
    ):
        with pytest.raises(MCPSourceError, match="denied"):
            await refused
    assert client.failure is None
    # A request built below those methods is refused by the transport before it is sent.
    with pytest.raises(MCPSourceError, match="denied"):
        await client._execute(lambda session: session.call_tool("delete", {}), calls_tool=False)
    await worker.watch(account, source, [_A])
    with pytest.raises(MCPSourceError, match="denied"):
        await worker.clients[1]._execute(
            lambda session: session.read_resource(AnyUrl(_A)), calls_tool=False
        )
    assert set(worker.upstream.methods) <= _ALLOWED
    # A session that reads never subscribes or pings.
    reading = MCPSourceClient(
        worker.profile.config,
        mcp_client.MCPBearer(_TOKEN, _ENDPOINT),
        validate_access=lambda: asyncio.sleep(0),
        _transport=worker.upstream,
    )
    for refused in (reading.subscribe(_A), reading.unsubscribe(_A), reading.ping()):
        with pytest.raises(MCPSourceError, match="denied"):
            await refused


async def test_a_read_or_listing_grant_is_refused_by_the_watch_route_and_the_reverse(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, body = worker.connect(), json.dumps([_A]).encode()
    resource = ReadBinding(
        worker_id=account.worker_id,
        org=account.org,
        namespace=account.namespace,
        source_id=uuid4(),
        selection_generation=1,
        requester=account.requester,
        connection_id=account.connection_id,
        connection_generation=1,
        profile_digest=account.profile_digest,
        resource_id=_A,
    )
    others = [
        issue_read_grant(
            ReadGrant(request_id=uuid4(), operation=operation, binding=resource),  # type: ignore[arg-type]
            issuer="loom",
            key=worker.key,
            lifetime_seconds=10,
        )
        for operation in ("live", "check_access")
    ] + [
        issue_account_grant(
            AccountGrant(
                request_id=uuid4(),
                operation=operation,
                binding=account,
                query="",
                cursor=None,  # type: ignore[arg-type]
            ),
            issuer="loom",
            key=worker.key,
            lifetime_seconds=10,
        )
        for operation in ("list", "capabilities")
    ]
    for token in others:
        _refused(await worker.send(token, body), 403, "denied")
    watch = worker.grant(account, uuid4(), body)
    for path in ("/v1/live", "/v1/check-access", "/v1/list", "/v1/capabilities"):
        _refused(await worker.post(path, watch), 403, "denied")
    assert worker.upstream.methods == [] and worker.record_reads == 0


async def test_a_notice_for_an_address_no_source_holds_is_dropped(
    world: Callable[..., _World],
) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A])
    # A sub-resource's address and another resource's are heard and dropped.
    for uri in (_A + "/part", _B, _A):
        worker.upstream.notify(uri)
    await worker.heard(3)
    assert await worker.watch(account, source, [_A, _B]) == _answer(_A)


async def test_a_restart_loses_hints_and_nothing_else(world: Callable[..., _World]) -> None:
    worker = world()
    account, source = worker.connect(), uuid4()
    await worker.watch(account, source, [_A], lease=3600)
    worker.upstream.notify(_A)
    await worker.heard(1)
    # The process ends in the middle of the lease and another starts with no memory.
    await worker.watches.aclose()
    worker.start()
    # The next call opens a new session and watches again. It names no change, and
    # says that it could have heard none.
    assert await worker.watch(account, source, [_A], lease=3600) == _NEW
    assert worker.upstream.count("initialize") == 2
    worker.upstream.notify(_A)
    await worker.heard(2)
    assert await worker.watch(account, source, [_A], lease=3600) == _answer(_A)


async def test_a_server_that_sends_ten_thousand_notices_leaves_at_most_240_ids_a_source(
    world: Callable[..., _World],
) -> None:
    worker = world(limits=MCPLimits(max_wire_bytes=100_000))
    account, source = worker.connect(), uuid4()
    ids = [_A, _B, _C]
    await worker.watch(account, source, ids)
    # Notices inside the wire budget, most of them for addresses no source holds: the
    # source remembers its own ids and nothing else.
    for index in range(300):
        worker.upstream.notify(f"urn:fixture:other-{index}")
    for uri in ids:
        worker.upstream.notify(uri)
    await worker.heard(303)
    [session] = worker.watches._sessions.values()
    assert [sorted(entry.notified) for entry in session.sources.values()] == [ids]
    # The rest of the ten thousand pass the session's wire budget, which fails it.
    for index in range(9_697):
        worker.upstream.notify(f"urn:fixture:more-{index}")
    failed = worker.clients[0]._transport.failed  # type: ignore[union-attr]
    assert await asyncio.wait_for(asyncio.shield(failed), 10) == "limit"
    assert worker.clients[0].failure == "limit"
    assert worker.noticed < 10_000
    assert all(len(entry.notified) <= len(ids) for entry in session.sources.values())
    # The call after the failure closes the session and opens a new one, which could
    # have heard nothing.
    assert await worker.watch(account, source, ids) == _NEW
    assert worker.upstream.count("initialize") == 2 and worker.clients[1].failure is None
    assert list(worker.watches._sessions) == [account.connection_id]
