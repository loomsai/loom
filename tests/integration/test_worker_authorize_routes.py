"""A person connects their own account on a worker profile through the two browser routes.

The routes run in this process against real Postgres (approvals, accounts, challenges,
the erasure ledger) and real ClickHouse (the pending entry, the audit log, token
verification). The worker is scripted at the channel's transport: it verifies each grant
with the grant key's public half and signs the enrollment statement with its own key.
The sign-in directory (session protection, role grants, provisioning) is the test's own
`members` set, so a role is removed by removing a member.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import replace
from http.cookies import SimpleCookie
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from starlette.requests import Request

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn
from tests.integration.test_pg_authority import process_ch as process_ch

if TYPE_CHECKING:
    from asyncpg import Connection

_KEY_ID = "0123456789abcdef"
_FAMILY = {"iss", "aud", "iat", "exp", "operation", "binding"}
_START, _FINISH, _ENROLL = "/v1/authorize/start", "/v1/authorize/finish", "/v1/enroll"
_REVOKE = "/v1/authorize/revoke"
_UNAVAILABLE = (200, {"status": "unavailable"})


def _deletes(header: str, cookie: str) -> bool:
    """Whether a finish's `Set-Cookie` header deletes the cookie (`name=value`) a start set."""
    morsels = list(SimpleCookie(header).values())
    return [(m.key, m["max-age"], m["path"]) for m in morsels] == [
        (cookie.partition("=")[0], "0", "/v1/worker-connect/finish")
    ]


def _json(body: dict[str, Any], status: int = 200) -> httpx.Response:
    # A stream, as a worker's answer arrives: the channel reads it in bounded chunks.
    stream = httpx.ByteStream(json.dumps(body).encode())
    return httpx.Response(status, headers={"Content-Type": "application/json"}, stream=stream)


class _Worker:
    """The source worker: it answers the address, stores a token for a redeemed code,
    attests only a connection it stored, and deletes a stored token when asked to revoke
    its connection."""

    def __init__(self, worker_id: UUID, grant_key: Ed25519PrivateKey) -> None:
        self.worker_id = worker_id
        self.grant_verifier = grant_key.public_key()
        self.key = Ed25519PrivateKey.generate()
        self.stored: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.redeemed: list[str] = []
        # The connection of every revocation, in the order they arrived.
        self.revoked: list[str] = []
        self.codes: list[str] = []
        # How many more calls of a path answer 429.
        self.overloaded: dict[str, int] = {}
        # A path's next calls answer a status: how many more, and which.
        self.refusing: dict[str, tuple[int, int]] = {}
        self.denies_enrollment = False
        # Awaited when a call is answered 429, before the caller can ask again.
        self.when_overloaded: Callable[[], Awaitable[None]] | None = None
        self.drops_after_redeeming = False
        # Awaited once a call of a path was served (a finish has stored its token),
        # before its answer or its drop.
        self.served: dict[str, Callable[[], Awaitable[None]]] = {}
        # The word a revocation answers; `kept` leaves the record as it is.
        self.revocation = "deleted"
        # How long a request is in service, so that requests made at once overlap.
        self.service_seconds = 0.0
        self.inflight = self.peak = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            await asyncio.sleep(self.service_seconds)
            try:
                answer = self._answer(request)
            finally:
                if request.url.path in self.served:
                    await self.served[request.url.path]()
            if answer.status_code == 429 and self.when_overloaded:
                await self.when_overloaded()
            return answer
        finally:
            self.inflight -= 1

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(path)
        if self.overloaded.get(path):
            self.overloaded[path] -= 1
            return _json({"status": "overloaded"}, 429)
        left, status = self.refusing.get(path, (0, 0))
        if left:
            self.refusing[path] = (left - 1, status)
            return _json({"status": "denied" if status == 403 else "unavailable"}, status)
        claims = jwt.decode(
            request.headers["authorization"].removeprefix("Bearer "),
            self.grant_verifier,
            algorithms=["EdDSA"],
            issuer="loom",
            audience=f"urn:loom:source-worker:{self.worker_id}:enrollment",
        )
        binding = claims["binding"]
        connection = binding["connection_id"]
        if path == _ENROLL:
            assert request.content == b"{}" and claims["operation"] == "enroll"
            stored = None if self.denies_enrollment else self.stored.get(connection)
            if stored is None or any(
                stored[name] != binding[name]
                for name in ("org", "requester", "worker_id", "profile_digest")
            ):
                return _json({"status": "denied"}, 403)
            statement = {name: claims[name] for name in ("aud", "iat", "exp", "binding")}
            statement["iss"] = f"urn:loom:source-worker:{self.worker_id}"
            return _json({"statement": jwt.encode(statement, self.key, algorithm="EdDSA")})
        assert request.content == b"" and binding["generation"] == 1
        if path == _REVOKE:
            assert set(claims) == _FAMILY and claims["operation"] == "authorize_revoke"
            self.revoked.append(connection)
            if self.revocation == "deleted":
                self.stored.pop(connection, None)
            return _json({"status": "ok", "credential": self.revocation})
        if path == _START:
            assert set(claims) == _FAMILY | {"state"}
            assert claims["operation"] == "authorize_start"
            query = urlencode({"client_id": "reviewed", "state": claims["state"]})
            return _json(
                {"authorization_url": f"https://login.example/authorize?{query}", "key_id": _KEY_ID}
            )
        assert path == _FINISH and set(claims) == _FAMILY | {"code", "key_id"}
        assert claims["operation"] == "authorize_finish" and claims["key_id"] == _KEY_ID
        self.codes.append(claims["code"])
        if connection not in self.stored:
            self.stored[connection] = binding
            self.redeemed.append(connection)
        if self.drops_after_redeeming:
            raise httpx.ReadError("the worker dropped the connection")
        return _json({"status": "ok", "generation": 1})

    def count(self, path: str) -> int:
        return self.calls.count(path)


class _World:
    """One organization's collection, its worker route and its members."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from server.knowledge.app import connected_accounts, mcp_worker_authorize
        from server.knowledge.app import mcp_worker_setup_accounts as setup_accounts
        from server.knowledge.app import mcp_worker_setup_enroll as setup_enroll
        from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused
        from server.settings import settings

        self.org = unique_org("worker-authorize")
        self.namespace = "team"
        self.worker_id = uuid4()
        self.digest = "a" * 64
        self.grant_key = Ed25519PrivateKey.generate()
        self.worker = _Worker(self.worker_id, self.grant_key)
        self.members: set[str] = set()
        self.channels: list[Any] = []
        self.generation = 0  # of the collection's approval of the profile
        self.monkeypatch = monkeypatch
        self.refused = WorkerSetupRefused
        self.provision(person_authorization=True)
        for module in (mcp_worker_authorize, setup_enroll, setup_accounts):
            monkeypatch.setattr(module, "require_worker_member", self._member)
        monkeypatch.setattr(connected_accounts, "own_subject", self._own_subject)
        monkeypatch.setattr(settings, "public_base_url", "https://loom.example")

    async def _member(self, auth: Any, org: str, namespace: str) -> str:
        if auth.org != org or namespace != self.namespace or auth.subject not in self.members:
            raise self.refused()
        return str(auth.subject)

    async def _own_subject(self, auth: Any) -> tuple[str, str]:
        from server.core.errors import AuthInsufficientError

        if auth is None or auth.is_service_account:
            raise AuthInsufficientError("a personal signed-in identity is required")
        return auth.org, auth.subject

    def provision(self, *, person_authorization: bool, copies: bool = False) -> None:
        """Load a routes file, as a replica does at boot: its own channel to the worker.
        `copies` provisions the snapshot mode beside the live one."""
        from server.knowledge.app import mcp_worker_runtime as runtime
        from server.knowledge.app.mcp_worker_read import WorkerReadChannel
        from server.knowledge.app.mcp_worker_routes import (
            WorkerProfile,
            WorkerRoutes,
            _EnrollmentIdentity,
        )

        channel = WorkerReadChannel(
            worker_id=self.worker_id,
            origin="https://source-worker.example.test",
            issuer="loom",
            signing_key=self.grant_key,
            grant_seconds=5,
            max_response_bytes=8192,
            tls=ssl.create_default_context(),
            _transport=httpx.MockTransport(self.worker),
        )
        self.channels.append(channel)
        profiles = {
            (self.worker_id, self.org, self.digest): WorkerProfile(
                self.org,
                self.digest,
                frozenset({"live", "snapshot"} if copies else {"live"}),
                False,
                person_authorization,
            ),
            # Provisioned and approved, with accounts an operator provisions.
            (self.worker_id, self.org, "c" * 64): WorkerProfile(
                self.org, "c" * 64, frozenset({"live"})
            ),
        }
        identity = _EnrollmentIdentity("loom", self.grant_key, self.worker.key.public_key())
        routes = WorkerRoutes(
            MappingProxyType({self.worker_id: channel}),
            MappingProxyType(profiles),
            MappingProxyType({self.worker_id: identity}),
        )
        self.monkeypatch.setattr(runtime, "_routes", routes)

    def person(self, name: str, *, member: bool = True, jti: str | None = None) -> str:
        """A signed-in person's token; a member of the collection unless told otherwise."""
        from server.auth.jwt import mint_token

        if member:
            self.members.add(name)
        return mint_token(
            subject=name,
            org=self.org,
            namespaces=[self.namespace],
            roles=["viewer"],
            is_service_account=False,
            session_id=f"session-{name}",
            first_party=True,
            ttl_seconds=600,
            jti=jti or uuid4().hex,
        )

    async def approve(self, digest: str | None = None, *, expected: int = 0, modes: int = 0) -> int:
        from server.knowledge.store import pg_mcp_worker_approvals as approvals
        from server.knowledge.store import pg_mcp_worker_enrollment as accounts

        key = approvals.ApprovalKey(self.org, self.namespace, self.worker_id, digest or self.digest)
        origin = accounts.WriteOrigin("worker-authorize", "-", "worker-authorize", "asserted")
        async with approvals.scope_transaction(key) as conn:
            saved = await approvals.replace_on(
                conn,
                key,
                expected_generation=expected,
                modes=modes or approvals.LIVE,
                team_access=False,
                origin=origin,
            )
        assert saved is not None and saved.active
        return int(saved.generation)

    def _request(
        self, path: str, token: str | None, body: bytes, *, cookie: str = "", on_behalf: bool
    ) -> Request:
        headers = [(b"host", b"untrusted.example"), (b"content-type", b"application/json")]
        if token is not None:
            headers.append((b"authorization", f"Bearer {token}".encode()))
        if cookie:
            headers.append((b"cookie", cookie.encode()))
        if on_behalf:
            headers.append((b"x-loom-on-behalf-of", b"another-person"))

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": body, "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "server": ("untrusted.example", 80),
            "path": path,
            "query_string": b"",
            "headers": headers,
        }
        return Request(scope, receive)

    async def start(
        self, token: str | None, *, on_behalf: bool = False, **changes: Any
    ) -> tuple[int, dict[str, Any], str]:
        """A start's status, body and `Set-Cookie` header. Each call is a task, as each
        request is, so the caller it binds stays its own."""
        from server.knowledge.app import connection_routes as routes

        fields = {
            "org": self.org,
            "namespace": self.namespace,
            "worker_id": str(self.worker_id),
            "profile_digest": self.digest,
        } | changes
        request = self._request(
            "/v1/worker-connect/start", token, json.dumps(fields).encode(), on_behalf=on_behalf
        )
        response = await asyncio.create_task(routes.worker_start(request))
        return (
            response.status_code,
            json.loads(response.body),
            response.headers.get("set-cookie", ""),
        )

    async def started(self, token: str) -> tuple[str, str]:
        """The state and the cookie (`name=value`) of a start that answered `ok`."""
        status, body, header = await self.start(token)
        assert (status, body["status"]) == (200, "ok"), body
        state = parse_qs(urlsplit(body["authorization_url"]).query)["state"][0]
        (morsel,) = SimpleCookie(header).values()
        return state, f"{morsel.key}={morsel.value}"

    async def finish(
        self,
        token: str | None,
        state: str,
        cookie: str,
        *,
        code: str | None = "the-code",
        raw: bytes | None = None,
        on_behalf: bool = False,
    ) -> tuple[int, dict[str, Any], str]:
        from server.core import request_work
        from server.knowledge.app import connection_routes as routes

        fields = {"state": state} | ({"code": code} if code else {"error": "access_denied"})
        body = raw if raw is not None else json.dumps(fields).encode()
        request = self._request(
            "/v1/worker-connect/finish", token, body, cookie=cookie, on_behalf=on_behalf
        )
        # Under the HTTP owner the application sets, which the task shares: the route
        # marks the whole request private.
        with request_work.http_owner(request.scope):
            response = await asyncio.create_task(routes.worker_finish(request))
        assert request_work.http_mirror_marked(request.scope)
        return (
            response.status_code,
            json.loads(response.body),
            response.headers.get("set-cookie", ""),
        )

    def finishing(self, token: str, state: str, cookie: str) -> asyncio.Task[Any]:
        """A finish as the request's own task, for a test that cancels the request."""
        from server.core import request_work
        from server.knowledge.app import connection_routes as routes

        body = json.dumps({"state": state, "code": "the-code"}).encode()
        request = self._request(
            "/v1/worker-connect/finish", token, body, cookie=cookie, on_behalf=False
        )
        with request_work.http_owner(request.scope):
            return asyncio.create_task(routes.worker_finish(request))

    async def audited(self) -> list[tuple[str, dict[str, Any]]]:
        """The event type and the subject of each audit row of the organization."""
        from server.core.ch import get_client

        rows = await get_client().query_all(
            "SELECT event_type, subject FROM loom.audit_log WHERE org = {org:String}",
            {"org": self.org},
        )
        return [(row["event_type"], json.loads(row["subject"])) for row in rows]

    def orphaned(self, connection: str) -> list[tuple[str, dict[str, Any]]]:
        """The one audit row that names a connection whose token may be left."""
        subject = {"worker_id": str(self.worker_id), "connection_id": connection}
        return [("worker_account.orphaned", subject)]

    async def erasure_starts(self, conn: Connection) -> None:
        """An unfinished erasure of the collection, as the ledger records one."""
        await conn.execute(
            "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, requested_at) "
            "VALUES ($1, $2, 'namespace', $3, now())",
            self.org,
            uuid4(),
            self.namespace,
        )

    async def entry(self, state: str) -> dict[str, Any] | None:
        """The live pending entry of `state`, read by a store object of its own."""
        from server.auth.oauth_store import ClickHouseStore, token_id

        return await ClickHouseStore().pending("connect-worker:" + token_id(state))

    async def accounts(self, conn: Connection) -> dict[str, tuple[str, int, bool]]:
        """Every account of the organization: its owner, generation and whether linked."""
        rows = await conn.fetch(
            "SELECT connection_id, subject, generation, active FROM loom.mcp_worker_accounts "
            "WHERE org = $1 AND namespace = $2 AND worker_id = $3 AND profile_digest = $4",
            self.org,
            self.namespace,
            self.worker_id,
            self.digest,
        )
        return {
            str(row["connection_id"]): (row["subject"], row["generation"], row["active"])
            for row in rows
        }

    async def link_seconds(self, conn: Connection) -> dict[str, int | None]:
        """Each account row of the organization with the seconds its link has left on
        the Postgres clock: None for a row no link is in flight on."""
        rows = await conn.fetch(
            "SELECT connection_id, (link_until - extract(epoch FROM statement_timestamp()))::int"
            " AS left FROM loom.mcp_worker_accounts WHERE org = $1",
            self.org,
        )
        return {str(row["connection_id"]): row["left"] for row in rows}

    @property
    def connected(self) -> tuple[int, dict[str, Any]]:
        return 200, {"status": "connected", "namespace": self.namespace}

    @property
    def unavailable(self) -> tuple[int, dict[str, Any]]:
        return 200, {"status": "unavailable", "namespace": self.namespace}


@pytest.fixture
async def world(
    pg_conn: Connection, process_ch: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_World]:
    from server.auth import revocation
    from server.core import pg

    await revocation.load_at_boot()  # a token is refused until the list has loaded
    created = _World(monkeypatch)
    try:
        created.generation = await created.approve()
        yield created
    finally:
        for channel in created.channels:
            await channel.close()
        try:
            async with asyncio.timeout(10), pg_conn.transaction():
                for table in (
                    "mcp_worker_enrollment_challenges",
                    "mcp_worker_accounts",
                    "mcp_worker_approvals",
                    "erasure_ledger",
                ):
                    await pg_conn.execute(f"DELETE FROM loom.{table} WHERE org = $1", created.org)
        finally:
            async with asyncio.timeout(10):
                await pg.close_pool()


@pytest.mark.asyncio
async def test_start_sets_the_cookie_and_stores_no_secret(world: _World) -> None:
    from server.auth.oauth_store import token_id

    status, body, header = await world.start(world.person("alice"))
    assert status == 200 and set(body) == {"status", "authorization_url"}, body
    address = urlsplit(body["authorization_url"])
    state = parse_qs(address.query)["state"][0]
    assert (address.scheme, address.netloc) == ("https", "login.example")
    (morsel,) = SimpleCookie(header).values()
    assert morsel.key == "loom_worker_connection_" + token_id(state)[:16]
    assert morsel["httponly"] and morsel["samesite"] == "lax" and morsel["max-age"] == "600"
    # `Secure` follows the deployment's public address, not the request's scheme.
    assert morsel["path"] == "/v1/worker-connect/finish" and morsel["secure"]
    entry = await world.entry(state)
    assert entry is not None
    (connection,) = {entry.pop("connection_id")}
    assert UUID(connection).int and UUID(entry.pop("nonce")).int
    assert entry == {
        "kind": "worker_account",
        "org": world.org,
        "subject": "alice",
        "namespace": world.namespace,
        "worker_id": str(world.worker_id),
        "profile_digest": world.digest,
        "key_id": _KEY_ID,
        "approval_generation": world.generation,
        "binding": token_id(morsel.value),
    }
    # Ids, a key id, a generation and a digest: never the cookie's value or the state.
    stored = json.dumps(entry)
    assert morsel.value not in stored and state not in stored
    assert world.worker.calls == [_START]


@pytest.mark.asyncio
async def test_finish_links_the_account_at_generation_one(
    world: _World, pg_conn: Connection
) -> None:
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    entry = await world.entry(state)
    assert entry is not None
    status, body, header = await world.finish(alice, state, cookie)
    assert (status, body) == world.connected
    assert await world.accounts(pg_conn) == {entry["connection_id"]: ("alice", 1, True)}
    # Written with the caller's agent, session, actor and source class, as an enrollment.
    origin = await pg_conn.fetchrow(
        "SELECT agent, user_id, session_id, actor, source_class FROM loom.mcp_worker_accounts "
        "WHERE org = $1",
        world.org,
    )
    assert tuple(origin) == ("-", "-", "session-alice", "human:alice", "asserted")
    assert world.worker.codes == ["the-code"]
    assert world.worker.calls == [_START, _FINISH, _ENROLL]
    assert _deletes(header, cookie)  # the attempt ended


@pytest.mark.asyncio
async def test_the_account_row_is_written_before_the_worker_is_sent_the_code(
    world: _World, pg_conn: Connection
) -> None:
    """When the worker has stored the token, the account's row names the connection:
    the caller's, at generation 1, inactive, with the deadline of its link. The link
    activates that row and clears the deadline."""
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    entry = await world.entry(state)
    assert entry is not None
    connection = entry["connection_id"]
    rows: list[dict[str, tuple[str, int, bool]]] = []
    left: list[dict[str, int | None]] = []

    async def stored() -> None:
        rows.append(await world.accounts(pg_conn))
        left.append(await world.link_seconds(pg_conn))

    world.worker.served = {_FINISH: stored}
    assert (await world.finish(alice, state, cookie))[:2] == world.connected
    assert rows == [{connection: ("alice", 1, False)}]
    (seconds,) = (found[connection] for found in left)
    assert seconds is not None and 0 < seconds <= 120
    origin = await pg_conn.fetchrow(
        "SELECT agent, user_id, session_id, actor, source_class, resource_space"
        " FROM loom.mcp_worker_accounts WHERE org = $1",
        world.org,
    )
    assert tuple(origin) == ("-", "-", "session-alice", "human:alice", "asserted", None)
    assert await world.accounts(pg_conn) == {connection: ("alice", 1, True)}
    assert await world.link_seconds(pg_conn) == {connection: None}


@pytest.mark.asyncio
async def test_a_finish_without_the_cookie_or_by_another_person_links_nothing(
    world: _World, pg_conn: Connection
) -> None:
    alice, bob = world.person("alice"), world.person("bob")
    state, cookie = await world.started(alice)
    # A refused finish answers no `Set-Cookie`: the browser keeps the owner's cookie.
    expired = (200, {"status": "expired"}, "")
    assert await world.finish(alice, state, "") == expired
    name = cookie.partition("=")[0]
    assert await world.finish(alice, state, f"{name}=another-value") == expired
    # Another member with the owner's cookie learns nothing, not even the namespace.
    assert await world.finish(bob, state, cookie) == expired
    assert world.worker.calls == [_START] and await world.accounts(pg_conn) == {}
    # No refused request spent the entry: the owner's own finish connects.
    assert (await world.finish(alice, state, cookie))[:2] == world.connected


@pytest.mark.asyncio
async def test_a_state_is_spent_once(world: _World, pg_conn: Connection) -> None:
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    assert (await world.finish(alice, state, cookie))[:2] == world.connected
    assert await world.finish(alice, state, cookie) == (200, {"status": "expired"}, "")
    assert world.worker.count(_FINISH) == 1 and len(await world.accounts(pg_conn)) == 1


@pytest.mark.asyncio
async def test_one_state_delivered_twice_at_once_links_once(
    world: _World, pg_conn: Connection
) -> None:
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    answers = await asyncio.gather(
        world.finish(alice, state, cookie), world.finish(alice, state, cookie)
    )
    # Only the request that spent the entry deletes the cookie.
    assert sorted(
        (body["status"], _deletes(header, cookie)) for _status, body, header in answers
    ) == [("connected", True), ("expired", False)]
    assert world.worker.count(_FINISH) == 1 and world.worker.count(_ENROLL) == 1
    assert len(await world.accounts(pg_conn)) == 1


@pytest.mark.asyncio
async def test_a_declined_consent_links_nothing_and_calls_no_worker(
    world: _World, pg_conn: Connection
) -> None:
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    status, body, header = await world.finish(alice, state, cookie, code=None)
    assert (status, body) == (200, {"status": "declined", "namespace": world.namespace})
    assert world.worker.calls == [_START] and await world.accounts(pg_conn) == {}
    assert await world.entry(state) is None  # spent
    assert _deletes(header, cookie)


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["role", "erasure", "generation", "provision"])
async def test_standing_lost_between_start_and_finish_links_nothing_and_calls_no_worker(
    world: _World, pg_conn: Connection, lost: str
) -> None:
    from server.knowledge.store import pg_mcp_worker_approvals as approvals

    alice = world.person("alice")
    state, cookie = await world.started(alice)
    entry = await world.entry(state)
    assert entry is not None
    if lost == "role":
        world.members.discard("alice")
    elif lost == "erasure":
        await world.erasure_starts(pg_conn)
    elif lost == "generation":
        # Still approved for a live read, under a later generation than the entry's.
        changed = await world.approve(
            expected=entry["approval_generation"], modes=approvals.LIVE | approvals.SNAPSHOT
        )
        assert changed > entry["approval_generation"]
    else:
        world.provision(person_authorization=False)
    status, body, header = await world.finish(alice, state, cookie)
    assert (status, body) == world.unavailable
    assert world.worker.calls == [_START] and await world.accounts(pg_conn) == {}
    assert await world.entry(state) is None  # spent before the standing was read
    assert _deletes(header, cookie)


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["role", "erasure", "store"])
async def test_standing_lost_while_an_overloaded_worker_is_asked_again_hands_over_no_code(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    from server.core.pg import PgPoolBusyError
    from server.knowledge.app import mcp_worker_credentials as credentials
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    owner_transaction = accounts.owner_transaction

    def busy(_account: object) -> None:
        raise PgPoolBusyError("no pooled connection")

    async def loses_standing() -> None:
        if lost == "role":
            world.members.discard("alice")
        elif lost == "erasure":
            await world.erasure_starts(pg_conn)
        else:  # the ledger cannot be read, which refuses as an erasure does
            monkeypatch.setattr(accounts, "owner_transaction", busy)

    alice = world.person("alice")
    state, cookie = await world.started(alice)
    entry = await world.entry(state)
    assert entry is not None
    world.worker.overloaded = {_FINISH: 1}
    # Standing is lost while the finish waits to ask the worker again.
    world.worker.when_overloaded = loses_standing
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    assert world.worker.calls == [_START, _FINISH] and world.worker.codes == []
    if lost != "store":
        assert await world.accounts(pg_conn) == {}
        return
    # The store that refused the read refused the removal of the row the first ask
    # wrote: it stays inactive, with its deadline, and the pass removes it.
    assert await world.accounts(pg_conn) == {entry["connection_id"]: ("alice", 1, False)}
    monkeypatch.setattr(accounts, "owner_transaction", owner_transaction)
    await _past_the_deadline(world, pg_conn)
    assert await credentials.undo_expired_links() == 1
    assert world.worker.revoked == [entry["connection_id"]]
    assert await world.accounts(pg_conn) == {} and await world.audited() == []


@pytest.mark.asyncio
async def test_a_store_failure_in_a_start_answers_unavailable_and_leaves_a_line(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.knowledge.app import connected_accounts, mcp_worker_authorize

    async def fails(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("store-failure-text")

    monkeypatch.setattr(connected_accounts.pending_store, "save_pending", fails)
    with caplog.at_level(logging.WARNING):
        assert await world.start(world.person("alice")) == (*_UNAVAILABLE, "")
    lines = [r.getMessage() for r in caplog.records if r.name == mcp_worker_authorize.__name__]
    # The line names the failure's type and none of its text.
    assert lines == ["source worker authorization not started: RuntimeError"]
    assert "store-failure-text" not in caplog.text


@pytest.mark.asyncio
async def test_a_revoked_token_cannot_finish(world: _World, pg_conn: Connection) -> None:
    from server.auth import revocation

    jti = uuid4().hex
    alice = world.person("alice", jti=jti)
    state, cookie = await world.started(alice)
    await revocation.revoke(jti, reason="worker authorize test")
    with pytest.raises(HTTPException) as refused:
        await world.finish(alice, state, cookie)
    assert refused.value.status_code == 401
    assert world.worker.calls == [_START] and await world.accounts(pg_conn) == {}
    assert await world.entry(state) is not None


@pytest.mark.asyncio
async def test_an_outside_caller_and_an_unprovisioned_profile_answer_alike(world: _World) -> None:
    outsider = await world.start(world.person("mallory", member=False))
    member = world.person("alice")
    unprovisioned = await world.start(member, profile_digest="b" * 64)
    # Provisioned and approved, but the operator did not allow a person's authorization.
    await world.approve("c" * 64)
    operator_only = await world.start(member, profile_digest="c" * 64)
    assert outsider == unprovisioned == operator_only == (*_UNAVAILABLE, "")
    assert world.worker.calls == []
    with pytest.raises(HTTPException) as refused:
        await world.start(None)
    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_the_code_is_in_no_event_row_and_no_log_line(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    from server.core.ch import get_client

    marker = f"planted-{uuid4().hex}"
    alice = world.person("alice")
    with caplog.at_level(logging.DEBUG):
        state, cookie = await world.started(alice)
        assert (await world.finish(alice, state, cookie, code=marker))[:2] == world.connected
        # A finish the worker fails leaves no line either.
        again, again_cookie = await world.started(alice)
        world.worker.drops_after_redeeming = True
        refused = await world.finish(alice, again, again_cookie, code=marker)
        assert refused[:2] == world.unavailable
    assert world.worker.codes == [marker, marker]
    assert marker not in caplog.text and state not in caplog.text

    async def audited() -> bool:
        rows = await get_client().query_all(
            "SELECT count() AS n FROM loom.audit_log WHERE org = {org:String}", {"org": world.org}
        )
        return bool(rows[0]["n"])

    await eventually(audited, description="the connected audit row")
    for table in ("loom.agent_events", "loom.audit_log"):
        rows = await get_client().query_all(
            f"SELECT count() AS n FROM {table} "
            "WHERE org = {org:String} AND position(toJSONString(tuple(*)), {marker:String}) > 0",
            {"org": world.org, "marker": marker},
        )
        assert rows[0]["n"] == 0, table


@pytest.mark.asyncio
async def test_a_malformed_finish_body_is_refused_without_echo(
    world: _World, pg_conn: Connection
) -> None:
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    marker = "echo-marker"
    bodies: list[dict[str, Any] | bytes] = [
        b"not json " + marker.encode(),
        {"state": state},
        {"state": state, "code": marker, "error": marker},
        {"state": state, "code": marker, "extra": marker},
        {"state": state, "code": marker + "\n"},
        {"state": state, "code": marker + "é"},
        {"state": state, "code": marker * 200},
        {"state": state + marker * 30, "code": marker},
        {"state": "", "code": marker},
        {"state": state, "error": marker * 30},
        {"state": state, "code": marker, "padding": "x" * 5000},
    ]
    for body in bodies:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        status, answer, header = await world.finish(alice, state, cookie, raw=raw)
        assert (status, answer, header) == (400, {"status": "invalid"}, ""), body
    assert world.worker.calls == [_START] and await world.entry(state) is not None
    assert (await world.finish(alice, state, cookie))[:2] == world.connected


@pytest.mark.asyncio
async def test_an_on_behalf_header_is_refused(world: _World, pg_conn: Connection) -> None:
    alice = world.person("alice")
    assert await world.start(alice, on_behalf=True) == (*_UNAVAILABLE, "")
    assert world.worker.calls == []
    state, cookie = await world.started(alice)
    refused = await world.finish(alice, state, cookie, on_behalf=True)
    assert refused == (200, {"status": "expired"}, "")  # and the cookie is not deleted
    assert world.worker.calls == [_START] and await world.accounts(pg_conn) == {}
    # The entry is left for the owner's own request.
    assert (await world.finish(alice, state, cookie))[:2] == world.connected


@pytest.mark.asyncio
async def test_accounts_say_which_profiles_a_person_authorizes_and_where(world: _World) -> None:
    from server.auth.bearer import verify_bearer_header
    from server.auth.context import set_current_auth
    from server.knowledge.api.models_worker_setup import WorkerAccountsInput
    from server.knowledge.app.mcp_worker_setup_accounts import handle_worker_accounts

    await world.approve("c" * 64)
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    assert (await world.finish(alice, state, cookie))[:2] == world.connected

    async def listed() -> Any:
        set_current_auth(await verify_bearer_header(f"Bearer {alice}"))
        return await handle_worker_accounts(
            WorkerAccountsInput(org=world.org, namespace=world.namespace)
        )

    answer = await asyncio.create_task(listed())
    assert answer.status == "ok"
    person, operator = answer.profiles
    assert (person.profile_digest, person.authorization) == (world.digest, "person")
    assert person.connect_url == "https://loom.example/library?namespace=team&sources=open"
    assert person.account_linked and person.connection_generation == "1"
    assert (operator.profile_digest, operator.authorization) == ("c" * 64, "operator")
    assert operator.connect_url is None and not operator.account_linked


@pytest.mark.asyncio
async def test_a_start_on_one_replica_finishes_on_another(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.oauth_store import ClickHouseStore
    from server.knowledge.app import connected_accounts, mcp_worker_authorize

    alice = world.person("alice")
    state, cookie = await world.started(alice)
    # The other replica: its own store object and its own routes and channel.
    monkeypatch.setattr(connected_accounts, "pending_store", ClickHouseStore())
    world.provision(person_authorization=True)
    # The module keeps nothing between the two requests.
    kept = [
        name
        for name, value in vars(mcp_worker_authorize).items()
        if isinstance(value, (dict, list, set)) and not name.startswith("__")
    ]
    assert kept == []
    assert (await world.finish(alice, state, cookie))[:2] == world.connected
    assert len(await world.accounts(pg_conn)) == 1


@pytest.mark.asyncio
async def test_an_overloaded_worker_is_asked_again_until_it_answers(
    world: _World, pg_conn: Connection
) -> None:
    alice = world.person("alice")
    world.worker.overloaded = {_START: 2}
    state, cookie = await world.started(alice)
    assert world.worker.calls == [_START] * 3
    # Twice on the finish, then once on the enrollment that links the account.
    world.worker.overloaded = {_FINISH: 2, _ENROLL: 1}
    assert (await world.finish(alice, state, cookie))[:2] == world.connected
    assert world.worker.calls[3:] == [_FINISH] * 3 + [_ENROLL] * 2
    assert len(await world.accounts(pg_conn)) == 1


@pytest.mark.asyncio
async def test_a_worker_that_stays_overloaded_answers_unavailable_at_the_deadline(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import mcp_worker_authorize

    monkeypatch.setattr(mcp_worker_authorize, "_START_SECONDS", 2.0)
    monkeypatch.setattr(mcp_worker_authorize, "_FINISH_SECONDS", 2.0)
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    world.worker.overloaded = dict.fromkeys((_START, _FINISH, _ENROLL), 10**6)
    began = time.monotonic()
    assert await world.start(alice) == (*_UNAVAILABLE, "")
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    # Each was asked again, and neither past its bound: a wait is at most 0.3 s.
    assert world.worker.count(_START) > 2 and world.worker.count(_FINISH) > 1
    assert time.monotonic() - began < 15
    assert await world.accounts(pg_conn) == {} and await world.entry(state) is None


@pytest.mark.asyncio
async def test_a_connected_account_writes_one_audit_row_with_ids_only(
    world: _World, pg_conn: Connection
) -> None:
    from server.core.ch import get_client

    alice = world.person("alice")
    state, cookie = await world.started(alice)
    # A declined consent and a refused finish write none.
    assert (await world.finish(alice, state, cookie, code=None))[1]["status"] == "declined"
    state, cookie = await world.started(alice)
    assert (await world.finish(alice, state, cookie))[:2] == world.connected
    (connection,) = await world.accounts(pg_conn)

    async def rows() -> list[dict[str, Any]]:
        return await get_client().query_all(
            "SELECT event_type, namespace, actor, subject FROM loom.audit_log "
            "WHERE org = {org:String}",
            {"org": world.org},
        )

    (row,) = await eventually(rows, description="the connected audit row")
    assert (row["event_type"], row["namespace"]) == ("worker_account.connected", world.namespace)
    assert row["actor"] == "human:alice"
    assert json.loads(row["subject"]) == {
        "worker_id": str(world.worker_id),
        "profile_digest": world.digest,
        "connection_id": connection,
    }


@pytest.mark.asyncio
async def test_thirty_people_authorize_at_once(world: _World, pg_conn: Connection) -> None:
    """Thirty starts, then thirty finishes, against the channel's two enrollment slots:
    a refused slot is asked for again, so every person ends connected to their own
    connection, and no entry is taken twice."""
    people = {f"person-{n}": world.person(f"person-{n}") for n in range(30)}
    world.worker.service_seconds = 0.01
    async with asyncio.timeout(120):
        starts = await asyncio.gather(*(world.started(token) for token in people.values()))
        entries = [await world.entry(state) for state, _cookie in starts]
        finishes = await asyncio.gather(
            *(
                world.finish(token, state, cookie, code=f"code-of-{name}")
                for (name, token), (state, cookie) in zip(people.items(), starts, strict=True)
            )
        )
    assert [answer[:2] for answer in finishes] == [world.connected] * 30
    # Both slots were in use at once, and never a third request.
    assert world.worker.peak == 2
    expected = {
        entry["connection_id"]: (name, 1, True)
        for name, entry in zip(people, entries, strict=True)
        if entry is not None
    }
    assert len(expected) == 30 and await world.accounts(pg_conn) == expected
    # Each code reached the worker for its own person's connection, once.
    assert sorted(world.worker.redeemed) == sorted(expected)
    assert sorted(world.worker.codes) == sorted(f"code-of-{name}" for name in people)
    assert {world.worker.stored[c]["requester"]: c for c in expected} == {
        name: connection for connection, (name, _g, _a) in expected.items()
    }
    assert [await world.entry(state) for state, _cookie in starts] == [None] * 30


@pytest.mark.asyncio
async def test_the_worker_stops_answering_after_it_redeemed_the_code(
    world: _World, pg_conn: Connection
) -> None:
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    world.worker.drops_after_redeeming = True
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    # The worker stored a token; Loom linked nothing and spent the entry.
    assert len(world.worker.redeemed) == 1 and await world.accounts(pg_conn) == {}
    assert await world.entry(state) is None
    world.worker.drops_after_redeeming = False
    state, cookie = await world.started(alice)
    assert (await world.finish(alice, state, cookie))[:2] == world.connected
    assert len(await world.accounts(pg_conn)) == 1


@pytest.mark.asyncio
async def test_a_finish_the_worker_did_not_answer_leaves_no_token(
    world: _World, pg_conn: Connection
) -> None:
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    # The worker stores the token and drops the connection.
    world.worker.drops_after_redeeming = True
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    assert len(world.worker.redeemed) == 1
    # Loom had the worker delete the token before it answered.
    assert world.worker.calls == [_START, _FINISH, _REVOKE] and world.worker.stored == {}
    assert await world.accounts(pg_conn) == {}


@pytest.mark.asyncio
async def test_a_finish_whose_link_failed_leaves_no_token(
    world: _World, pg_conn: Connection
) -> None:
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    entry = await world.entry(state)
    assert entry is not None
    # The worker redeems the code and stores the token, then refuses the enrollment
    # that would link the account.
    world.worker.denies_enrollment = True
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    assert world.worker.redeemed == [entry["connection_id"]]
    assert world.worker.calls == [_START, _FINISH, _ENROLL, _REVOKE]
    assert world.worker.stored == {} and await world.accounts(pg_conn) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["denied", "overloaded"])
async def test_a_finish_the_worker_refused_asks_for_no_cleanup(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """A worker that answers `denied` or `overloaded` left no token, so no revocation
    follows either."""
    from server.knowledge.app import mcp_worker_authorize

    monkeypatch.setattr(mcp_worker_authorize, "_FINISH_SECONDS", 1.0)
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    if refusal == "denied":
        world.worker.refusing = {_FINISH: (1, 403)}
    else:
        world.worker.overloaded = {_FINISH: 10**6}
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    assert world.worker.count(_REVOKE) == 0 and await world.accounts(pg_conn) == {}


@pytest.mark.asyncio
async def test_three_unconfirmed_cleanups_record_the_connection_and_no_secret(
    world: _World, pg_conn: Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """The token stays in the worker's mount with no account row to name it: one audit
    row names the worker and the connection, for the operator to delete the record."""
    from server.core.ch import get_client

    marker = f"planted-{uuid4().hex}"
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    world.worker.drops_after_redeeming = True
    world.worker.refusing = {_REVOKE: (10**6, 503)}
    began = time.monotonic()
    with caplog.at_level(logging.DEBUG):
        answer = await world.finish(alice, state, cookie, code=marker)
    assert answer[:2] == world.unavailable
    # Three asks 200 ms apart, none confirmed: the answer is the same word.
    assert world.worker.calls == [_START, _FINISH, _REVOKE, _REVOKE, _REVOKE]
    assert 0.4 <= time.monotonic() - began < 15
    (connection,) = world.worker.stored
    assert await world.accounts(pg_conn) == {}
    assert marker not in caplog.text and state not in caplog.text

    async def rows() -> list[dict[str, Any]]:
        return await get_client().query_all(
            "SELECT event_type, namespace, actor, subject FROM loom.audit_log "
            "WHERE org = {org:String}",
            {"org": world.org},
        )

    (row,) = await eventually(rows, description="the orphaned audit row")
    assert (row["event_type"], row["namespace"]) == ("worker_account.orphaned", world.namespace)
    assert row["actor"] == "human:alice"
    assert json.loads(row["subject"]) == {
        "worker_id": str(world.worker_id),
        "connection_id": connection,
    }
    assert marker not in row["subject"] and state not in row["subject"]


async def _held(world: _World, path: str) -> tuple[asyncio.Task[Any], str]:
    """A finish whose call of `path` the worker has served and not yet answered: the
    request's task, and the connection."""
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    entry = await world.entry(state)
    assert entry is not None
    served = asyncio.Event()

    async def hold() -> None:
        served.set()
        await asyncio.Event().wait()  # until the request is cancelled

    world.worker.served = {path: hold}
    task = world.finishing(alice, state, cookie)
    async with asyncio.timeout(30):
        await served.wait()
    return task, str(entry["connection_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [_FINISH, _ENROLL])
async def test_a_finish_cancelled_after_the_worker_stored_the_token_leaves_no_token(
    world: _World, pg_conn: Connection, path: str
) -> None:
    """The request is cancelled while the worker holds the answer to the finish, or to
    the enrollment that links the account: the entry is spent and no account row names
    the token, so the worker deletes it before the cancellation goes on."""
    task, connection = await _held(world, path)
    assert world.worker.redeemed == [connection] and connection in world.worker.stored
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert world.worker.revoked == [connection] and world.worker.stored == {}
    assert await world.accounts(pg_conn) == {}
    assert await world.audited() == []


@pytest.mark.asyncio
async def test_a_cancelled_finish_whose_cleanup_is_unconfirmed_records_the_connection(
    world: _World, pg_conn: Connection
) -> None:
    task, connection = await _held(world, _FINISH)
    world.worker.refusing = {_REVOKE: (10**6, 503)}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The three asks and the audit row ran to their end before the cancellation went on.
    assert world.worker.count(_REVOKE) == 3 and connection in world.worker.stored
    assert await world.accounts(pg_conn) == {}
    assert await world.audited() == world.orphaned(connection)


@pytest.mark.asyncio
async def test_a_cancelled_finish_whose_worker_is_silent_records_the_connection_in_its_bound(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopping server waits a few seconds for what a cancelled request left running:
    the cleanup of a cancelled finish stops asking in less, and the audit row follows."""
    from server.knowledge.app import mcp_worker_authorize

    monkeypatch.setattr(mcp_worker_authorize, "_CLEANUP_SECONDS", 0.5)
    task, connection = await _held(world, _FINISH)

    async def silent() -> None:
        await asyncio.Event().wait()

    world.worker.served = {_REVOKE: silent}
    began = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(15):
            await task
    # One ask, ended at the bound and not at the finish's 30 seconds. The worker gave
    # no answer, so the connection is recorded whatever the worker did.
    assert 0.5 <= time.monotonic() - began < 15
    assert world.worker.count(_REVOKE) == 1
    assert await world.audited() == world.orphaned(connection)


@pytest.mark.asyncio
async def test_a_failed_finish_cancelled_during_its_cleanup_records_the_connection_in_its_bound(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finish failed with no cancellation and its cleanup is asking a silent worker
    when the request is cancelled, as a stopping server cancels it: that cleanup stops
    asking inside the same bound, and the audit row follows."""
    from server.knowledge.app import mcp_worker_authorize

    monkeypatch.setattr(mcp_worker_authorize, "_CLEANUP_SECONDS", 0.5)
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    # The worker stores the token and drops the connection: the finish fails.
    world.worker.drops_after_redeeming = True
    asked = asyncio.Event()

    async def silent() -> None:
        asked.set()
        await asyncio.Event().wait()

    world.worker.served = {_REVOKE: silent}
    task = world.finishing(alice, state, cookie)
    async with asyncio.timeout(30):
        await asked.wait()
    (connection,) = world.worker.redeemed
    task.cancel()
    # The channel gives a silent worker 5 seconds an ask, and the finish 30 in all.
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(4):
            await task
    assert world.worker.count(_REVOKE) == 1
    assert await world.accounts(pg_conn) == {}
    assert await world.audited() == world.orphaned(connection)


@pytest.mark.asyncio
async def test_a_finish_cancelled_again_during_its_cleanup_still_records_the_connection(
    world: _World, pg_conn: Connection
) -> None:
    task, connection = await _held(world, _FINISH)
    # The worker keeps the record, so the audit row is owed: it is written after the
    # worker's answer, which a cleanup the second cancellation ended would never reach.
    world.worker.revocation = "kept"
    asked, answer = asyncio.Event(), asyncio.Event()

    async def slow() -> None:
        asked.set()
        await answer.wait()

    world.worker.served = {_REVOKE: slow}
    task.cancel()
    async with asyncio.timeout(30):
        await asked.wait()
    task.cancel()  # a second cancellation, while the worker is answering
    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert world.worker.revoked == [connection] and connection in world.worker.stored
    assert await world.accounts(pg_conn) == {}
    assert await world.audited() == world.orphaned(connection)


@pytest.mark.asyncio
async def test_a_stopping_servers_drain_waits_for_the_cleanup_of_a_finish_cancelled_in_its_link(
    world: _World, pg_conn: Connection
) -> None:
    """A finish cancelled while the worker holds the enrollment's answer spends its
    challenge before its cleanup starts. The drain a stopping server runs meanwhile
    waits for the cleanup all the same."""
    from server.core import shielded

    task, connection = await _held(world, _ENROLL)
    task.cancel()
    await asyncio.sleep(0)  # the cancellation is unwinding; no cleanup has started
    assert world.worker.revoked == []
    assert await shielded.drain() == []
    assert world.worker.revoked == [connection] and world.worker.stored == {}
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["answer lost", "cancelled"])
async def test_a_link_that_committed_unheard_ends_disconnected(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    """The link's transaction commits and the finish does not hear it: the commit's
    answer is lost, or the request is cancelled as the commit returns. The account row
    is active by then, so the cleanup revokes it before the worker deletes the token:
    the account ends disconnected, not connected with no token."""
    from contextlib import asynccontextmanager

    from server.core import pg
    from server.knowledge.store import pg_mcp_worker_enrollment as enrollment

    owner_transaction, consume = enrollment.owner_transaction, enrollment.consume_challenge
    consumed: list[bool] = []

    async def consuming(conn: Connection, challenge: Any, **kwargs: Any) -> bool:
        consumed.append(await consume(conn, challenge, **kwargs))
        return consumed[-1]

    @asynccontextmanager
    async def unheard(account: Any) -> AsyncIterator[Connection]:
        async with owner_transaction(account) as conn:
            yield conn
        # The transaction that linked the account has committed. Once: the cleanup's
        # own transaction is heard.
        if consumed == [True]:
            consumed.append(False)
            if ended == "cancelled":
                request = asyncio.current_task()
                assert request is not None
                request.cancel()
                await asyncio.sleep(0)
            raise pg.PostgresUnavailableError("the commit's answer was lost", outcome_unknown=True)

    monkeypatch.setattr(enrollment, "consume_challenge", consuming)
    monkeypatch.setattr(enrollment, "owner_transaction", unheard)
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    if ended == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await world.finish(alice, state, cookie)
    else:
        assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    assert consumed == [True, False]
    (connection,) = world.worker.redeemed
    assert world.worker.revoked == [connection] and world.worker.stored == {}
    rows = await pg_conn.fetch(
        "SELECT connection_id, subject, generation, active, actor FROM loom.mcp_worker_accounts"
        " WHERE org = $1",
        world.org,
    )
    assert [tuple(row) for row in rows] == [(UUID(connection), "alice", 1, False, "human:alice")]
    # The worker deleted the token and no account is connected: nothing is left to record.
    assert await world.audited() == []


@pytest.mark.asyncio
async def test_a_finish_that_fails_after_its_retry_window_still_has_the_worker_delete_the_token(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call in flight is not cut at the end of the finish's window for retries, so it
    can fail after it. The cleanup's bound starts at the failure: the worker is asked."""
    from server.knowledge.app import mcp_worker_authorize

    # The window is over by the time the worker's answer is lost.
    monkeypatch.setattr(mcp_worker_authorize, "_FINISH_SECONDS", 0.0)
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    world.worker.drops_after_redeeming = True
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    assert world.worker.calls == [_START, _FINISH, _REVOKE] and world.worker.stored == {}
    assert await world.accounts(pg_conn) == {} and await world.audited() == []


@pytest.mark.asyncio
async def test_a_cleanup_that_cannot_revoke_the_row_still_has_the_worker_delete_the_token(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres refuses the cleanup's revocation of Loom's row: the worker is asked all
    the same, so the token does not stay."""
    from server.core import pg
    from server.knowledge.store import pg_mcp_worker_enrollment as enrollment

    revocations: list[int] = []

    async def refused(_conn: Connection, _account: Any, *, generation: int, **_: Any) -> bool:
        revocations.append(generation)
        raise pg.PostgresUnavailableError("Postgres refused the revocation")

    monkeypatch.setattr(enrollment, "revoke_account", refused)
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    world.worker.drops_after_redeeming = True
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    (connection,) = world.worker.redeemed
    assert revocations == [1]
    assert world.worker.revoked == [connection] and world.worker.stored == {}
    assert await world.accounts(pg_conn) == {} and await world.audited() == []


@pytest.mark.asyncio
async def test_a_cleanup_whose_row_revocation_is_never_answered_asks_the_worker_on_time(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres takes the cleanup's transaction and then answers nothing, neither the
    revocation of Loom's row nor the rollback once the revocation is given up. The
    cleanup stops waiting at its bound and asks the worker with the time that is left,
    so the token does not stay."""
    from server.core import shielded
    from server.knowledge.app import mcp_worker_authorize
    from server.knowledge.store import pg_mcp_worker_enrollment as enrollment

    asked, answers = asyncio.Event(), asyncio.Event()

    async def silent(_conn: Connection, _account: Any, **_: Any) -> bool:
        asked.set()
        try:
            await asyncio.Event().wait()
        finally:
            await answers.wait()  # the rollback of the cancelled statement waits too
        return False

    monkeypatch.setattr(enrollment, "revoke_account", silent)
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    world.worker.drops_after_redeeming = True
    task = world.finishing(alice, state, cookie)
    async with asyncio.timeout(30):
        await asked.wait()
    began = time.monotonic()
    # The cleanup's own bound, from its first statement: a finish still waiting for
    # Postgres then is not cancelled here, and ends once Postgres answers below.
    done, _ = await asyncio.wait({task}, timeout=mcp_worker_authorize._CLEANUP_SECONDS)
    elapsed = time.monotonic() - began
    answers.set()
    response = await task
    assert await shielded.drain() == []  # the revocation the cleanup gave up has unwound
    assert done == {task} and elapsed < mcp_worker_authorize._CLEANUP_SECONDS
    assert (response.status_code, json.loads(response.body)) == world.unavailable
    (connection,) = world.worker.redeemed
    assert world.worker.revoked == [connection] and world.worker.stored == {}
    assert await world.accounts(pg_conn) == {} and await world.audited() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "asks"),
    [
        ("no routes", 0),
        ("worker removed", 0),
        ("profile removed", 0),
        ("operator's profile", 0),
        ("kept", 1),
        ("deleted", 1),
    ],
)
async def test_only_a_deleted_answer_ends_a_cleanup_without_a_record(
    world: _World, pg_conn: Connection, answer: str, asks: int
) -> None:
    """Every answer a revocation can give for the connection of a finish Loom did not
    link. `unreached` (the routes name no such worker or profile) and `kept` without a
    call (a profile no person authorizes) send the worker nothing, and `kept` from the
    worker left a record: none says the token is gone, so each is recorded."""
    from server.knowledge.app import mcp_worker_runtime as runtime

    alice = world.person("alice")
    state, cookie = await world.started(alice)
    routes = runtime.current_routes()
    assert routes is not None
    # The routes this process holds once the worker has stored the token.
    later = {
        "no routes": None,
        "worker removed": replace(routes, _channels=MappingProxyType({})),
        "profile removed": replace(routes, _profiles=MappingProxyType({})),
    }

    async def stored() -> None:
        if answer in later:
            world.monkeypatch.setattr(runtime, "_routes", later[answer])
        elif answer == "operator's profile":
            world.provision(person_authorization=False)
        else:
            world.worker.revocation = answer

    world.worker.served = {_FINISH: stored}
    world.worker.drops_after_redeeming = True
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    (connection,) = world.worker.redeemed
    assert world.worker.count(_REVOKE) == asks
    assert await world.accounts(pg_conn) == {}
    assert (connection in world.worker.stored) == (answer != "deleted")
    assert await world.audited() == ([] if answer == "deleted" else world.orphaned(connection))


@pytest.mark.asyncio
async def test_a_person_erased_inside_the_ten_minutes_links_nothing(
    world: _World, pg_conn: Connection
) -> None:
    """An owner erasure follows the revocation of the person's sign-in: their finish is
    refused at the bearer check, so no code reaches the worker and nothing is linked."""
    from server.auth import revocation
    from server.knowledge.app import connected_accounts

    # A revocation by subject reaches every organization: a name no other test uses.
    name = f"erased-{uuid4().hex}"
    person = world.person(name)
    state, cookie = await world.started(person)
    await revocation.revoke(name, reason="worker authorize test")
    await connected_accounts.stop_subjects(
        [name], org=world.org, revoke=False, erase_owner=True, respect_cutoff=True
    )
    with pytest.raises(HTTPException) as refused:
        await world.finish(person, state, cookie)
    assert refused.value.status_code == 401
    assert world.worker.calls == [_START] and world.worker.stored == {}
    assert await world.accounts(pg_conn) == {}


async def _link_not_completed(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
    """A link that did not complete and ran no cleanup: the connection. The worker
    holds the token and the account's row is the link's, inactive with its deadline
    ahead."""
    from server.knowledge.app import mcp_worker_authorize

    async def no_cleanup(write: Coroutine[Any, Any, None], *, name: str) -> None:
        write.close()

    task, connection = await _held(world, _FINISH)
    monkeypatch.setattr(mcp_worker_authorize, "finish_cleanup", no_cleanup)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    world.worker.served = {}
    assert connection in world.worker.stored and world.worker.revoked == []
    return connection


async def _past_the_deadline(world: _World, conn: Connection) -> None:
    """Move the deadline of the organization's link into the past."""
    moved = await conn.execute(
        "UPDATE loom.mcp_worker_accounts SET link_until = 0"
        " WHERE org = $1 AND link_until IS NOT NULL",
        world.org,
    )
    assert moved == "UPDATE 1"


@pytest.mark.asyncio
async def test_a_link_that_did_not_complete_is_undone_by_the_pass(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row written before the code was sent names the connection of a link that did
    not complete: once the link's deadline has passed, the pass has the worker delete
    the token and removes the row."""
    from server.knowledge.app import mcp_worker_credentials as credentials
    from server.knowledge.workers import worker_account_links

    connection = await _link_not_completed(world, monkeypatch)
    assert await world.accounts(pg_conn) == {connection: ("alice", 1, False)}
    (left,) = (await world.link_seconds(pg_conn)).values()
    assert left is not None and left > 0
    # A link inside its deadline may still be running: the pass leaves it.
    assert await credentials.undo_expired_links() == 0
    assert world.worker.count(_REVOKE) == 0 and connection in world.worker.stored
    assert await world.accounts(pg_conn) == {connection: ("alice", 1, False)}
    await _past_the_deadline(world, pg_conn)
    await worker_account_links.run_pass()
    assert world.worker.revoked == [connection] and world.worker.stored == {}
    assert await world.accounts(pg_conn) == {} and await world.audited() == []
    # Nothing is left for the next pass.
    assert await credentials.undo_expired_links() == 0
    assert world.worker.count(_REVOKE) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["refused", "kept"])
async def test_an_undo_the_worker_does_not_confirm_records_the_connection(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """The worker did not answer `deleted`, so the token may stay in its mount: the pass
    names the connection in one audit row under the person's actor, then removes the
    row."""
    from server.core.ch import get_client
    from server.knowledge.app import mcp_worker_credentials as credentials

    connection = await _link_not_completed(world, monkeypatch)
    await _past_the_deadline(world, pg_conn)
    if answer == "refused":
        world.worker.refusing = {_REVOKE: (10**6, 503)}
    else:
        world.worker.revocation = "kept"
    assert await credentials.undo_expired_links() == 1
    assert world.worker.count(_REVOKE) == (3 if answer == "refused" else 1)
    assert connection in world.worker.stored and await world.accounts(pg_conn) == {}

    async def rows() -> list[dict[str, Any]]:
        return await get_client().query_all(
            "SELECT event_type, namespace, actor, subject FROM loom.audit_log "
            "WHERE org = {org:String}",
            {"org": world.org},
        )

    (row,) = await eventually(rows, description="the orphaned audit row")
    assert (row["event_type"], row["namespace"]) == ("worker_account.orphaned", world.namespace)
    assert row["actor"] == "human:alice"
    assert json.loads(row["subject"]) == {
        "worker_id": str(world.worker_id),
        "connection_id": connection,
    }
    # The row is gone, so no later pass records the connection again.
    assert await credentials.undo_expired_links() == 0
    assert await world.audited() == world.orphaned(connection)


@pytest.mark.asyncio
async def test_an_undo_whose_audit_row_is_not_written_keeps_the_row(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row is the only record of the connection until the audit row is written: a
    pass whose audit row is not written keeps it, and the next pass records the
    connection and removes it."""
    from server.knowledge.app import mcp_worker_credentials as credentials
    from server.observability import audit

    connection = await _link_not_completed(world, monkeypatch)
    await _past_the_deadline(world, pg_conn)
    world.worker.revocation = "kept"
    emit = audit.emit

    async def unwritten(*_args: Any, **_kwargs: Any) -> str:
        return ""  # what `audit.emit` answers when its insert failed

    monkeypatch.setattr(audit, "emit", unwritten)
    assert await credentials.undo_expired_links() == 1
    assert await world.accounts(pg_conn) == {connection: ("alice", 1, False)}
    assert await world.audited() == []
    monkeypatch.setattr(audit, "emit", emit)
    assert await credentials.undo_expired_links() == 1
    assert world.worker.revoked == [connection, connection]
    assert await world.accounts(pg_conn) == {}
    assert await world.audited() == world.orphaned(connection)


@pytest.mark.asyncio
async def test_a_pass_asks_nobody_while_configured_routes_are_not_loaded(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process whose routes file is configured and not loaded cannot tell which worker
    holds a token: with a link past its deadline the pass fails as an erasure's does and
    keeps the row; with none it has nothing to ask about and succeeds."""
    from server.core.errors import OverloadedError
    from server.knowledge.app import mcp_worker_credentials as credentials
    from server.knowledge.app import mcp_worker_runtime as runtime
    from server.settings import settings

    connection = await _link_not_completed(world, monkeypatch)
    monkeypatch.setattr(runtime, "_routes", None)
    monkeypatch.setattr(settings, "knowledge_source_worker_routes_file", "/etc/loom/routes.json")
    assert await credentials.undo_expired_links() == 0
    await _past_the_deadline(world, pg_conn)
    with pytest.raises(OverloadedError, match="worker-credential cleanup is incomplete; retry"):
        await credentials.undo_expired_links()
    assert world.worker.count(_REVOKE) == 0 and connection in world.worker.stored
    assert await world.accounts(pg_conn) == {connection: ("alice", 1, False)}
    assert await world.audited() == []


@pytest.mark.asyncio
async def test_a_pass_in_a_deployment_with_no_routes_file_records_the_connection(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no routes file there is no worker to ask: the connection is recorded for the
    operator and the row removed."""
    from server.knowledge.app import mcp_worker_credentials as credentials
    from server.knowledge.app import mcp_worker_runtime as runtime
    from server.settings import settings

    connection = await _link_not_completed(world, monkeypatch)
    await _past_the_deadline(world, pg_conn)
    monkeypatch.setattr(runtime, "_routes", None)
    monkeypatch.setattr(settings, "knowledge_source_worker_routes_file", "")
    assert await credentials.undo_expired_links() == 1
    assert world.worker.count(_REVOKE) == 0 and connection in world.worker.stored
    assert await world.accounts(pg_conn) == {}
    assert await world.audited() == world.orphaned(connection)


@pytest.mark.asyncio
async def test_a_link_past_its_deadline_is_refused(world: _World, pg_conn: Connection) -> None:
    """The link activates the row only inside its deadline. Past it the pass may be
    undoing the connection, so the link is refused and the finish cleans up as for any
    refused link."""
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    entry = await world.entry(state)
    assert entry is not None

    async def late() -> None:
        # The worker's statement is on its way back when the deadline passes.
        await _past_the_deadline(world, pg_conn)

    world.worker.served = {_ENROLL: late}
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    assert world.worker.calls == [_START, _FINISH, _ENROLL, _REVOKE]
    assert world.worker.revoked == [entry["connection_id"]] and world.worker.stored == {}
    assert await world.accounts(pg_conn) == {} and await world.audited() == []


@pytest.mark.asyncio
async def test_a_finish_whose_connection_holds_another_row_sends_no_code(
    world: _World, pg_conn: Connection
) -> None:
    """The link's row is written over no row the connection already holds: the finish
    sends the worker no code, answers `unavailable` and leaves that row as it is."""
    alice = world.person("alice")
    state, cookie = await world.started(alice)
    entry = await world.entry(state)
    assert entry is not None
    connection = entry["connection_id"]
    # A disconnected account on the connection: no link in flight.
    await pg_conn.execute(
        "INSERT INTO loom.mcp_worker_accounts (org, namespace, agent, subject, session_id,"
        " actor, source_class, worker_id, profile_digest, connection_id, generation, active)"
        " VALUES ($1, $2, '-', 'alice', 'session-alice', 'human:alice', 'asserted',"
        " $3, $4, $5, 1, false)",
        world.org,
        world.namespace,
        world.worker_id,
        world.digest,
        UUID(connection),
    )
    assert (await world.finish(alice, state, cookie))[:2] == world.unavailable
    assert world.worker.calls == [_START] and world.worker.codes == []
    assert await world.accounts(pg_conn) == {connection: ("alice", 1, False)}
    assert await world.link_seconds(pg_conn) == {connection: None}
    assert await world.audited() == []


@pytest.mark.asyncio
async def test_a_link_in_flight_is_not_listed(world: _World, pg_conn: Connection) -> None:
    """While its link is in flight the row is not an account to its owner: the member
    page shows the profile with no account."""
    from server.auth.bearer import verify_bearer_header
    from server.auth.context import set_current_auth
    from server.knowledge.api.models_worker_setup import WorkerAccountsInput
    from server.knowledge.app.mcp_worker_setup_accounts import handle_worker_accounts

    task, connection = await _held(world, _FINISH)
    assert await world.accounts(pg_conn) == {connection: ("alice", 1, False)}
    alice = world.person("alice")

    async def listed() -> Any:
        set_current_auth(await verify_bearer_header(f"Bearer {alice}"))
        return await handle_worker_accounts(
            WorkerAccountsInput(org=world.org, namespace=world.namespace)
        )

    answer = await asyncio.create_task(listed())
    assert answer.status == "ok"
    (person,) = answer.profiles
    assert (person.profile_digest, person.authorization) == (world.digest, "person")
    assert not person.account_linked and person.connection_id is None
    assert person.connection_generation == "0"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert world.worker.stored == {} and await world.accounts(pg_conn) == {}
