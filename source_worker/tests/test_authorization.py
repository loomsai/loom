"""A person's own authorization through the real ASGI app, credential store and backend,
against the scripted mount and a scripted token endpoint that records every request.

Grants are built claim for claim as Loom issues them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loom_source_worker import authorization, credential_store, direct_backend
from loom_source_worker._mcp_transport import AddressResolutionError, resolve_public_address
from loom_source_worker.authorization import AuthorizationService
from loom_source_worker.credential_store import VaultCredentialStore
from loom_source_worker.direct_backend import ApprovedProfile, Authorization, DirectBackend
from loom_source_worker.enrollment import (
    ENROLLMENT_CONCURRENT,
    EnrollmentService,
    verify_authorization_grant,
)
from loom_source_worker.http_service import create_app
from loom_source_worker.mcp_client import MCPBearer, MCPEvidence, MCPSourceConfig
from loom_source_worker.protocol import (
    ReadBinding,
    ReadGrant,
    ReadGrantRefused,
    issue_read_grant,
)
from loom_source_worker.read_service import ReadFailure, ReadLimits, ReadService
from pydantic import SecretStr
from scripted_mount import MOUNT, MOUNT_TOKEN, ScriptedMount
from starlette.applications import Starlette

_ISSUER = "source-grants"
_BASE = "http://worker.test"
_AUDIENCE = "https://mcp.example/rpc"
_AUTHORIZE = "https://login.example/oauth2/authorize"
_TOKEN_ENDPOINT = "https://login.example:8443/oauth2/token"
_REDIRECT = "https://loom.example/source-accounts/callback"
_ADDRESS = "93.184.216.34"
_STATE_KEY = b"synthetic-state-key-0123456789abcdef0123456789ab"
_KEY_ID = hashlib.sha256(_STATE_KEY).hexdigest()[:16]
_OTHER_KEY = b"another-state-key-0123456789abcdef0123456789abcd"
# A client id and secret with characters the form encoding changes.
_CLIENT_ID = "loom:source+worker"
_CLIENT_SECRET = "synthetic:client/secret"
_CODE = "synthetic code/+=&?#"
_ACCESS = "synthetic-access-token"
_REFRESH = "synthetic-refresh-token"
# Every visible ASCII character.
_STATE = "".join(chr(code) for code in range(0x21, 0x7F))
_SCOPES = ("documents.read", "offline_access")
_REPLY: dict[str, Any] = {
    "token_type": "Bearer",
    "access_token": _ACCESS,
    "expires_in": 3600,
    "refresh_token": _REFRESH,
    "scope": "documents.read offline_access",
}
# What the server answers for the profile that reviews no scope.
_UNSCOPED = {name: value for name, value in _REPLY.items() if name != "scope"}
_ABSENT = object()


class _Body(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data


@dataclass
class _TokenEndpoint:
    """The authorization server's token endpoint."""

    requests: list[httpx.Request] = field(default_factory=list)
    status: int = 200
    reply: Any = field(default_factory=lambda: dict(_REPLY))
    headers: dict[str, str] = field(default_factory=dict)
    error: Exception | None = None
    # Holds every request until it is set.
    gate: asyncio.Event | None = None
    on_request: Callable[[], object] | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.on_request is not None:
            self.on_request()
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        body = self.reply if isinstance(self.reply, bytes) else json.dumps(self.reply).encode()
        headers = {"Content-Type": "application/json", **self.headers}
        if 300 <= self.status < 400:
            headers["Location"] = "https://other.example/oauth2/token"
        return httpx.Response(self.status, headers=headers, stream=_Body(body))

    def form(self, index: int = -1) -> dict[str, str]:
        pairs = parse_qsl(
            self.requests[index].content.decode("ascii"),
            keep_blank_values=True,
            strict_parsing=True,
        )
        assert len(dict(pairs)) == len(pairs)
        return dict(pairs)


def _profile(endpoint: str, block: Authorization | None) -> ApprovedProfile:
    config = MCPSourceConfig(endpoint, bearer_audience=endpoint)
    return ApprovedProfile(config, ("tenant",), authorization=block)


@dataclass
class _Replica:
    app: Starlette
    store: VaultCredentialStore
    backend: DirectBackend
    service: AuthorizationService | None


class _Worker:
    def __init__(self) -> None:
        self.worker_id = uuid4()
        self.grant_key = Ed25519PrivateKey.generate()
        self.enrollment_key = Ed25519PrivateKey.generate()
        self.mount = ScriptedMount()
        self.endpoint = _TokenEndpoint()
        self.address: str | None = _ADDRESS
        self.resolved: list[str] = []
        # A confidential client with scopes and a realm, a public one with neither, and
        # a profile with no block.
        self.profile = _profile(
            _AUDIENCE,
            Authorization(
                authorization_endpoint=_AUTHORIZE,
                token_endpoint=_TOKEN_ENDPOINT,
                client_id=_CLIENT_ID,
                redirect_uri=_REDIRECT,
                scopes=_SCOPES,
                client_secret_file="client-docs",
                resource_realm="workspace-7",
            ),
        )
        self.public = _profile(
            "https://mcp-public.example/rpc",
            Authorization(
                authorization_endpoint=_AUTHORIZE,
                token_endpoint=_TOKEN_ENDPOINT,
                client_id=_CLIENT_ID,
                redirect_uri="http://localhost:7777/callback",
            ),
        )
        self.plain = _profile("https://mcp-plain.example/rpc", None)

    async def resolve(self, host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        self.resolved.append(host)
        return None if self.address is None else ipaddress.ip_address(self.address)

    def replica(
        self,
        *,
        state_key: bytes = _STATE_KEY,
        authorization: bool = True,
        resolve: Any = None,
        profiles: tuple[ApprovedProfile, ...] | None = None,
        scripted_endpoint: bool = True,
    ) -> _Replica:
        """One worker process over the shared mount and token endpoint; without
        `scripted_endpoint` its service builds the transport a deployed worker uses."""
        profiles = profiles or (self.profile, self.public, self.plain)
        verifier = self.grant_key.public_key()
        store = VaultCredentialStore(
            origin="https://vault.example:8200",
            mount=MOUNT,
            worker_id=self.worker_id,
            token=lambda: SecretStr(MOUNT_TOKEN),
            timeout_seconds=5,
            _transport=self.mount.transport,
        )
        backend = DirectBackend(store, profiles)
        reads = ReadService(
            worker_id=self.worker_id,
            issuer=_ISSUER,
            verifier=verifier,
            backend=backend,
            limits=ReadLimits(
                concurrent=1, concurrent_per_org=1, timeout_seconds=5, content_bytes=1000
            ),
        )
        enrollment = EnrollmentService(
            worker_id=self.worker_id,
            issuer=_ISSUER,
            verifier=verifier,
            signer=self.enrollment_key,
            backend=backend,
        )
        service = (
            AuthorizationService(
                worker_id=self.worker_id,
                issuer=_ISSUER,
                verifier=verifier,
                profiles=profiles,
                store=store,
                state_key=state_key,
                key_id=hashlib.sha256(state_key).hexdigest()[:16],
                client_secrets={"client-docs": SecretStr(_CLIENT_SECRET)},
                slot=enrollment.slot,
                _transport=httpx.MockTransport(self.endpoint.handle) if scripted_endpoint else None,
                _resolve=resolve or self.resolve,
            )
            if authorization
            else None
        )
        if service is not None:
            backend.refresh_with(service.refresh)
        return _Replica(create_app(reads, enrollment, service), store, backend, service)

    def binding(self, profile: ApprovedProfile | None = None, **changes: Any) -> dict[str, Any]:
        """The binding Loom signs for one authorization: a new connection and a nonce."""
        values: dict[str, Any] = {
            "org": "tenant",
            "requester": "alice",
            "worker_id": str(self.worker_id),
            "profile_digest": (profile or self.profile).digest,
            "nonce": str(uuid4()),
            "connection_id": str(uuid4()),
            "generation": 1,
        }
        values.update(changes)
        return values

    def grant(
        self,
        operation: str,
        binding: dict[str, Any],
        /,
        *,
        key: Ed25519PrivateKey | None = None,
        **claims: Any,
    ) -> str:
        """Loom's grant, with `claims` replacing its own; `_ABSENT` leaves one out."""
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": _ISSUER,
            "aud": f"urn:loom:source-worker:{self.worker_id}:enrollment",
            "iat": now,
            "exp": now + 30,
            "operation": operation,
            "binding": binding,
        }
        payload.update(claims)
        payload = {name: value for name, value in payload.items() if value is not _ABSENT}
        return jwt.encode(payload, key or self.grant_key, algorithm="EdDSA")

    def start(self, binding: dict[str, Any], /, **claims: Any) -> str:
        return self.grant("authorize_start", binding, **{"state": _STATE, **claims})

    def finish(self, binding: dict[str, Any], /, **claims: Any) -> str:
        claims = {"code": _CODE, "key_id": _KEY_ID, **claims}
        return self.grant("authorize_finish", binding, **claims)

    def path(self, binding: dict[str, Any], *, token: bool = False) -> str:
        return f"{self.worker_id}/{binding['connection_id']}" + ("/token" if token else "")

    def stored(self, binding: dict[str, Any], *, token: bool = False) -> dict[str, Any] | None:
        data = self.mount.stored(self.path(binding, token=token))
        return None if data is None else json.loads(data)

    def read_binding(self, binding: dict[str, Any]) -> ReadBinding:
        return ReadBinding(
            worker_id=self.worker_id,
            org=binding["org"],
            namespace="docs",
            source_id=uuid4(),
            selection_generation=1,
            requester=binding["requester"],
            connection_id=UUID(binding["connection_id"]),
            connection_generation=1,
            profile_digest=binding["profile_digest"],
            resource_id="urn:fixture:doc",
        )


@pytest.fixture
def worker() -> _Worker:
    return _Worker()


async def _post(app: Starlette, path: str, token: str, **kwargs: Any) -> httpx.Response:
    """Loom's request: one bearer grant, no body and no query string."""
    headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_BASE) as client:
        return await client.post(path, headers=headers, **kwargs)


async def _start(app: Starlette, token: str) -> httpx.Response:
    return await _post(app, "/v1/authorize/start", token)


async def _finish(app: Starlette, token: str) -> httpx.Response:
    return await _post(app, "/v1/authorize/finish", token)


def _refused(response: httpx.Response, status: int, code: str) -> None:
    assert (response.status_code, response.json()) == (status, {"status": code})
    assert response.headers["cache-control"] == "no-store"


def _finished(response: httpx.Response) -> None:
    assert (response.status_code, response.json()) == (200, {"status": "ok", "generation": 1})
    assert response.headers["cache-control"] == "no-store"


def _verifier(binding: dict[str, Any], key: bytes = _STATE_KEY) -> str:
    """The code verifier as the worker defines it, written out apart from its code."""
    message = b"loom-source-worker-pkce-v1\0" + UUID(binding["nonce"]).bytes
    mac = hmac.new(key, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _address(response: httpx.Response) -> list[tuple[str, str]]:
    """The query parameters of a start's address, in order."""
    assert response.status_code == 200
    address = response.json()["authorization_url"]
    assert address.startswith(_AUTHORIZE + "?") and address.count("?") == 1
    return parse_qsl(urlsplit(address).query, keep_blank_values=True, strict_parsing=True)


def _unchained(error: BaseException) -> bool:
    """Whether a traceback of the refusal shows no earlier error, which may hold a secret."""
    return error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)


def _untouched(worker: _Worker) -> None:
    assert worker.endpoint.requests == [] and worker.mount.requests == []
    assert worker.resolved == []


def _active_without_token(worker: _Worker, binding: dict[str, Any]) -> None:
    record = worker.stored(binding)
    assert record is not None and record["state"] == "active"
    assert worker.mount.version(worker.path(binding, token=True)) == 0


def _revoked_without_token(worker: _Worker, binding: dict[str, Any]) -> None:
    record = worker.stored(binding)
    assert record is not None and (record["state"], record["auth"]) == ("revoked", "oauth")
    assert worker.mount.version(worker.path(binding, token=True)) == 0


async def test_start_builds_the_reviewed_address_with_a_challenge_and_no_secret(
    worker: _Worker,
) -> None:
    binding = worker.binding()
    response = await _start(worker.replica().app, worker.start(binding))
    assert response.headers["cache-control"] == "no-store"
    assert response.json().keys() == {"authorization_url", "key_id"}
    assert response.json()["key_id"] == _KEY_ID
    verifier = _verifier(binding)
    assert len(verifier) == 43
    assert _address(response) == [
        ("response_type", "code"),
        ("client_id", _CLIENT_ID),
        ("redirect_uri", _REDIRECT),
        ("scope", "documents.read offline_access"),
        ("state", _STATE),
        ("code_challenge", _challenge(verifier)),
        ("code_challenge_method", "S256"),
        ("resource", _AUDIENCE),
    ]
    for secret in (verifier, _CLIENT_SECRET, quote(_CLIENT_SECRET, safe=""), _STATE_KEY.decode()):
        assert secret not in response.text
    # A start reads no mount and calls no endpoint.
    _untouched(worker)

    # A profile with no scopes sends no scope parameter.
    public = worker.binding(worker.public)
    names = [name for name, _ in _address(await _start(worker.replica().app, worker.start(public)))]
    assert names == [
        "response_type",
        "client_id",
        "redirect_uri",
        "state",
        "code_challenge",
        "code_challenge_method",
        "resource",
    ]


async def test_a_start_address_over_the_bound_is_unavailable(worker: _Worker) -> None:
    # Reviewed values near their bounds, so the state decides which side the address is on.
    block = Authorization(
        authorization_endpoint=f"{_AUTHORIZE}/{'a' * 2000}",
        token_endpoint=_TOKEN_ENDPOINT,
        client_id=_CLIENT_ID,
        redirect_uri=f"{_REDIRECT}/{'r' * 1900}",
        scopes=tuple(str(n) * 255 for n in range(7)),
    )
    long = _profile(f"https://mcp-long.example/{'m' * 1900}", block)
    app = worker.replica(profiles=(long,)).app
    binding = worker.binding(long)
    shortest = await _start(app, worker.start(binding, state="s"))
    room = 8192 - len(shortest.json()["authorization_url"])
    assert 0 < room < 511
    at_the_bound = await _start(app, worker.start(binding, state="s" * (1 + room)))
    assert at_the_bound.status_code == 200
    assert len(at_the_bound.json()["authorization_url"]) == 8192
    over = worker.start(binding, state="s" * (2 + room))
    _refused(await _start(app, over), 503, "unavailable")
    _untouched(worker)


async def test_the_state_and_the_redirect_address_are_sent_byte_for_byte(worker: _Worker) -> None:
    app = worker.replica().app
    binding = worker.binding(worker.public)
    response = await _start(app, worker.start(binding))
    sent = dict(_address(response))
    assert sent["state"] == _STATE
    assert sent["redirect_uri"] == "http://localhost:7777/callback"
    # Percent-encoded: no character of the state can end or add a parameter.
    query = urlsplit(response.json()["authorization_url"]).query
    assert f"state={quote(_STATE, safe='')}&" in query and "+" not in query
    # The token request names the same reviewed redirect address.
    worker.endpoint.reply = dict(_UNSCOPED)
    _finished(await _finish(app, worker.finish(binding)))
    assert worker.endpoint.form()["redirect_uri"] == "http://localhost:7777/callback"


async def test_the_verifier_is_equal_on_two_replicas_and_differs_per_nonce(
    worker: _Worker,
) -> None:
    first, second = worker.replica(), worker.replica()
    binding = worker.binding()
    challenges = [
        dict(_address(await _start(replica.app, worker.start(binding))))["code_challenge"]
        for replica in (first, second)
    ]
    assert challenges[0] == challenges[1] == _challenge(_verifier(binding))
    other = worker.binding(connection_id=binding["connection_id"])
    changed = dict(_address(await _start(first.app, worker.start(other))))["code_challenge"]
    assert changed != challenges[0]
    # The replica that did not start the authorization finishes it with that verifier.
    _finished(await _finish(second.app, worker.finish(binding)))
    assert _challenge(worker.endpoint.form()["code_verifier"]) == challenges[0]


async def test_a_replica_with_another_key_answers_denied_and_calls_no_endpoint(
    worker: _Worker,
) -> None:
    binding = worker.binding()
    started = await _start(worker.replica().app, worker.start(binding))
    other = worker.replica(state_key=_OTHER_KEY)
    # Loom sends the finish with the key id the start answered.
    key_id = started.json()["key_id"]
    _refused(await _finish(other.app, worker.finish(binding, key_id=key_id)), 403, "denied")
    _untouched(worker)
    _finished(await _finish(worker.replica().app, worker.finish(binding, key_id=key_id)))


async def test_finish_creates_the_binding_then_redeems_then_writes_the_token(
    worker: _Worker,
) -> None:
    binding = worker.binding()
    writes_before_the_code: list[list[str]] = []
    worker.endpoint.on_request = lambda: writes_before_the_code.append(
        [f"{request.method} {request.url.path}" for request in worker.mount.requests]
    )
    before = int(time.time())
    _finished(await _finish(worker.replica().app, worker.finish(binding)))
    data = f"/v1/{MOUNT}/data/"
    assert writes_before_the_code == [[f"POST {data}{worker.path(binding)}"]]
    assert [f"{request.method} {request.url.path}" for request in worker.mount.requests] == [
        f"POST {data}{worker.path(binding)}",
        f"POST {data}{worker.path(binding, token=True)}",
        # The binding again: a revocation may have landed between the two writes.
        f"GET {data}{worker.path(binding)}",
    ]
    assert worker.stored(binding) == {
        "binding": {
            "worker_id": str(worker.worker_id),
            "org": "tenant",
            "owner": "alice",
            "connection_id": binding["connection_id"],
            "generation": 1,
            "profile_digest": worker.profile.digest,
        },
        "state": "active",
        "auth": "oauth",
        "audience": _AUDIENCE,
        "resource_realm": "workspace-7",
    }
    token = worker.stored(binding, token=True)
    assert token is not None
    assert before + 3600 <= token.pop("expires_at") <= int(time.time()) + 3600
    assert token == {
        "access_token": _ACCESS,
        "refresh_token": _REFRESH,
        "scope": "documents.read offline_access",
    }
    # The one token request, as the reviewed profile fixes it.
    (request,) = worker.endpoint.requests
    assert request.method == "POST" and not request.url.query
    assert worker.endpoint.form() == {
        "grant_type": "authorization_code",
        "code": _CODE,
        "redirect_uri": _REDIRECT,
        "code_verifier": _verifier(binding),
        "resource": _AUDIENCE,
    }


async def test_finish_twice_answers_ok_and_redeems_once(worker: _Worker) -> None:
    binding = worker.binding()
    grant = worker.finish(binding)
    _finished(await _finish(worker.replica().app, grant))
    snapshot = worker.mount.snapshot()
    _finished(await _finish(worker.replica().app, grant))
    assert len(worker.endpoint.requests) == 1
    assert worker.mount.snapshot() == snapshot


@pytest.mark.parametrize("held", ["another_owner", "operator", "revoked"])
async def test_a_finish_over_another_bindings_record_is_denied_and_changes_nothing(
    worker: _Worker, held: str
) -> None:
    binding = worker.binding()
    record: dict[str, Any] = {
        "binding": {
            "worker_id": str(worker.worker_id),
            "org": "tenant",
            "owner": "mallory" if held == "another_owner" else "alice",
            "connection_id": binding["connection_id"],
            "generation": 1,
            "profile_digest": worker.profile.digest,
        },
        "state": "revoked" if held == "revoked" else "active",
        "auth": "oauth",
        "audience": _AUDIENCE,
    }
    if held == "operator":
        operators = {"auth": "bearer", "token": "operator-token", "expires_at": 2**40}
        record.update(operators)
    worker.mount.seed(worker.path(binding), record)
    worker.mount.seed(
        worker.path(binding, token=True), {"access_token": "held-token", "expires_at": 2**40}
    )
    snapshot = worker.mount.snapshot()
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 403, "denied")
    assert worker.endpoint.requests == []
    assert worker.mount.snapshot() == snapshot


@pytest.mark.parametrize("unreadable", ["removed", "expired_operator"])
async def test_a_finish_over_a_record_that_cannot_be_read_is_unavailable(
    worker: _Worker, unreadable: str
) -> None:
    binding = worker.binding()
    if unreadable == "removed":
        worker.mount.seed(worker.path(binding), {"state": "active"})
        worker.mount.delete_version(worker.path(binding))
    else:
        # An operator's record past its expiry reads as no credential, as a removed one.
        record = {
            "binding": {
                "worker_id": str(worker.worker_id),
                "org": "tenant",
                "owner": "alice",
                "connection_id": binding["connection_id"],
                "generation": 1,
                "profile_digest": worker.profile.digest,
            },
            "state": "active",
            "auth": "bearer",
            "audience": _AUDIENCE,
            "token": "operator-token",
            "expires_at": 1,
        }
        worker.mount.seed(worker.path(binding), record)
    snapshot = worker.mount.snapshot()
    # The mount refuses the create and serves no record the finish can answer for.
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 503, "unavailable")
    assert worker.endpoint.requests == []
    assert worker.mount.snapshot() == snapshot


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_a_refused_code_leaves_a_revoked_binding_and_no_token(
    worker: _Worker, status: int
) -> None:
    binding = worker.binding()
    worker.endpoint.status = status
    worker.endpoint.reply = {"error": "invalid_grant", "access_token": _ACCESS}
    app = worker.replica().app
    _refused(await _finish(app, worker.finish(binding)), 403, "denied")
    _revoked_without_token(worker, binding)
    # A repeat finds the revoked record and redeems nothing.
    _refused(await _finish(app, worker.finish(binding)), 403, "denied")
    assert len(worker.endpoint.requests) == 1


async def test_a_scope_outside_the_reviewed_scopes_is_refused(worker: _Worker) -> None:
    app = worker.replica().app
    for scope in ("documents.read admin", "documents.read  offline_access", "DOCUMENTS.READ"):
        binding = worker.binding()
        worker.endpoint.reply = {**_REPLY, "scope": scope}
        _refused(await _finish(app, worker.finish(binding)), 403, "denied")
        _revoked_without_token(worker, binding)
    # A profile that reviews no scope accepts a reply that names none, and no other.
    public = worker.binding(worker.public)
    worker.endpoint.reply = {**_REPLY, "scope": "documents.read"}
    _refused(await _finish(app, worker.finish(public)), 403, "denied")
    # Fewer scopes than reviewed, or none named, is no widening.
    for scope, stored in (("documents.read", "documents.read"), (_ABSENT, ""), ("", "")):
        binding = worker.binding()
        worker.endpoint.reply = {k: v for k, v in {**_REPLY, "scope": scope}.items()}
        if scope is _ABSENT:
            del worker.endpoint.reply["scope"]
        _finished(await _finish(app, worker.finish(binding)))
        token = worker.stored(binding, token=True)
        assert token is not None and token.get("scope", "") == stored


@pytest.mark.parametrize(
    "change",
    [
        {"expires_in": 0},
        {"expires_in": -5},
        {"expires_in": _ABSENT},
        {"expires_in": None},
        {"expires_in": "3600"},
        {"expires_in": 1.5},
        {"expires_in": True},
        {"expires_in": 2**63},
        {"token_type": "mac"},
        {"token_type": "bearer "},
        {"token_type": _ABSENT},
        {"token_type": 1},
        {"access_token": _ABSENT},
        {"access_token": ""},
        {"access_token": "two words"},
        {"access_token": "a" * 8193},
        {"access_token": 7},
        {"refresh_token": ""},
        {"refresh_token": "line\nbreak"},
        {"scope": 5},
    ],
)
async def test_a_token_reply_without_a_positive_life_or_a_bearer_type_is_refused(
    worker: _Worker, change: dict[str, Any]
) -> None:
    binding = worker.binding()
    reply = {**_REPLY, **change}
    worker.endpoint.reply = {name: value for name, value in reply.items() if value is not _ABSENT}
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 403, "denied")
    _revoked_without_token(worker, binding)
    assert len(worker.endpoint.requests) == 1


@pytest.mark.parametrize("reply", [b"", b"not json", b"[]", b'"text"', b"null"])
async def test_a_token_reply_that_is_not_a_json_object_is_refused(
    worker: _Worker, reply: bytes
) -> None:
    binding = worker.binding()
    worker.endpoint.reply = reply
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 403, "denied")
    _revoked_without_token(worker, binding)


@pytest.mark.parametrize("token_type", ["bearer", "Bearer", "BEARER"])
async def test_a_bearer_type_in_any_letter_case_is_stored(worker: _Worker, token_type: str) -> None:
    binding = worker.binding()
    # A reply may carry fields the worker does not use, and no refresh token.
    worker.endpoint.reply = {
        "token_type": token_type,
        "access_token": _ACCESS,
        "expires_in": 1,
        "id_token": "unused",
    }
    _finished(await _finish(worker.replica().app, worker.finish(binding)))
    token = worker.stored(binding, token=True)
    assert token is not None
    assert token.keys() == {"access_token", "expires_at", "scope"}


async def test_a_token_reply_over_the_size_limit_is_refused(worker: _Worker) -> None:
    app = worker.replica().app
    reply = json.dumps(_REPLY).encode()
    binding = worker.binding()
    worker.endpoint.reply = reply + b" " * (32_769 - len(reply))
    _refused(await _finish(app, worker.finish(binding)), 403, "denied")
    _revoked_without_token(worker, binding)
    # A compressed reply is not read either.
    binding = worker.binding()
    worker.endpoint.reply, worker.endpoint.headers = reply, {"Content-Encoding": "gzip"}
    _refused(await _finish(app, worker.finish(binding)), 403, "denied")
    _revoked_without_token(worker, binding)
    # The limit itself is read.
    binding = worker.binding()
    worker.endpoint.reply, worker.endpoint.headers = reply + b" " * (32_768 - len(reply)), {}
    _finished(await _finish(app, worker.finish(binding)))


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_a_redirect_from_the_token_endpoint_is_not_followed(
    worker: _Worker, status: int
) -> None:
    binding = worker.binding()
    worker.endpoint.status = status
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 503, "unavailable")
    assert len(worker.endpoint.requests) == 1
    _active_without_token(worker, binding)


@pytest.mark.parametrize("status", [201, 204, 404, 429, 500, 503])
async def test_any_other_status_from_the_token_endpoint_is_unavailable(
    worker: _Worker, status: int
) -> None:
    binding = worker.binding()
    worker.endpoint.status = status
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 503, "unavailable")
    assert len(worker.endpoint.requests) == 1
    _active_without_token(worker, binding)


async def test_the_token_endpoint_is_reached_only_at_a_public_address(worker: _Worker) -> None:
    binding = worker.binding()
    _finished(await _finish(worker.replica().app, worker.finish(binding)))
    # Resolved once, sent to that address under the endpoint's name.
    assert worker.resolved == ["login.example"]
    (request,) = worker.endpoint.requests
    assert str(request.url) == f"https://{_ADDRESS}:8443/oauth2/token"
    assert request.headers["host"] == "login.example:8443"
    assert request.extensions["sni_hostname"] == "login.example"

    # A name with no public address is not asked.
    worker.address = None
    binding = worker.binding()
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 503, "unavailable")
    _active_without_token(worker, binding)

    # The worker's own resolver refuses an address inside a private network.
    for host in ("10.0.0.5", "127.0.0.1", "169.254.169.254", "[::1]", "[fd00::1]"):
        block = Authorization(
            authorization_endpoint=_AUTHORIZE,
            token_endpoint=f"https://{host}/oauth2/token",
            client_id=_CLIENT_ID,
            redirect_uri=_REDIRECT,
        )
        private = _profile(f"https://mcp-{len(host)}.example/rpc", block)
        replica = worker.replica(resolve=resolve_public_address, profiles=(private,))
        binding = worker.binding(private)
        _refused(await _finish(replica.app, worker.finish(binding)), 503, "unavailable")
        _active_without_token(worker, binding)
    assert len(worker.endpoint.requests) == 1

    # A resolver that fails or runs out of time names its outcome.
    for code, status in (("unavailable", 503), ("timeout", 504)):

        async def failing(host: str, code: str = code) -> None:
            raise AddressResolutionError(code)  # type: ignore[arg-type]

        replica = worker.replica(resolve=failing)
        _refused(await _finish(replica.app, worker.finish(worker.binding())), status, code)
    assert len(worker.endpoint.requests) == 1


async def test_the_token_endpoint_connection_is_not_kept(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[dict[str, Any]] = []
    transport = httpx.AsyncHTTPTransport

    def build(**options: Any) -> httpx.AsyncHTTPTransport:
        built.append(options)
        return transport(**options)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", build)
    service = worker.replica(scripted_endpoint=False).service
    assert service is not None
    await service.aclose()
    # A kept connection is found again by its address and port alone, and its
    # certificate was checked for the name of the endpoint that opened it.
    (options,) = built
    assert options["limits"].max_keepalive_connections == 0
    assert (options["retries"], options["trust_env"]) == (0, False)


async def test_a_confidential_client_authenticates_with_basic_and_a_public_one_sends_its_id(
    worker: _Worker,
) -> None:
    app = worker.replica().app
    _finished(await _finish(app, worker.finish(worker.binding())))
    confidential = worker.endpoint.requests[-1]
    pair = base64.b64encode(b"loom%3Asource%2Bworker:synthetic%3Aclient%2Fsecret").decode()
    assert confidential.headers["authorization"] == f"Basic {pair}"
    assert "client_id" not in worker.endpoint.form()
    assert set(confidential.headers) == {
        "host",
        "content-type",
        "content-length",
        "accept",
        "accept-encoding",
        "authorization",
    }
    assert confidential.headers["content-type"] == "application/x-www-form-urlencoded"
    assert confidential.headers["accept"] == "application/json"
    assert confidential.headers["accept-encoding"] == "identity"

    worker.endpoint.reply = dict(_UNSCOPED)
    _finished(await _finish(app, worker.finish(worker.binding(worker.public))))
    public = worker.endpoint.requests[-1]
    assert "authorization" not in public.headers
    assert worker.endpoint.form()["client_id"] == _CLIENT_ID
    assert worker.endpoint.form()["resource"] == "https://mcp-public.example/rpc"
    assert _CLIENT_SECRET.encode() not in public.content


async def test_the_mount_down_after_the_code_was_redeemed_stores_nothing_and_answers_unavailable(
    worker: _Worker,
) -> None:
    binding = worker.binding()
    worker.endpoint.on_request = worker.mount.fail_next
    app = worker.replica().app
    _refused(await _finish(app, worker.finish(binding)), 503, "unavailable")
    assert len(worker.endpoint.requests) == 1
    _active_without_token(worker, binding)
    # The code is spent: a repeat redeems nothing and has no token to answer for.
    worker.endpoint.on_request = None
    _refused(await _finish(app, worker.finish(binding)), 503, "unavailable")
    assert len(worker.endpoint.requests) == 1


async def test_a_slow_token_endpoint_is_a_timeout_and_ends_at_the_grants_expiry(
    worker: _Worker,
) -> None:
    binding = worker.binding()
    worker.endpoint.error = httpx.ReadTimeout("slow")
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 504, "timeout")
    _active_without_token(worker, binding)

    # An endpoint that never answers is left when the grant expires.
    worker.endpoint.error, worker.endpoint.gate = None, asyncio.Event()
    binding = worker.binding()
    now = int(time.time())
    grant = worker.finish(binding, iat=now - 28, exp=now + 2)
    _refused(await _finish(worker.replica().app, grant), 504, "timeout")
    assert time.time() < now + 4
    _active_without_token(worker, binding)


async def test_a_finish_writes_its_token_over_a_removed_version(worker: _Worker) -> None:
    for remove in (worker.mount.delete_version, worker.mount.destroy_version):
        binding = worker.binding()
        path = worker.path(binding, token=True)
        worker.mount.seed(path, {"access_token": "removed-token", "expires_at": 2**40})
        remove(path)
        _finished(await _finish(worker.replica().app, worker.finish(binding)))
        token = worker.stored(binding, token=True)
        assert token is not None and token["access_token"] == _ACCESS
        assert worker.mount.version(path) == 2
    # A check-and-set over the removed version's number, never a delete.
    assert all(request.method != "DELETE" for request in worker.mount.requests)


async def test_a_finish_over_a_token_it_did_not_write_revokes_the_binding(worker: _Worker) -> None:
    binding = worker.binding()
    path = worker.path(binding, token=True)
    worker.mount.seed(path, {"access_token": "held-token", "expires_at": 2**40})
    held = worker.mount.stored(path)
    _refused(await _finish(worker.replica().app, worker.finish(binding)), 403, "denied")
    record = worker.stored(binding)
    assert record is not None and record["state"] == "revoked"
    assert worker.mount.stored(path) == held and worker.mount.version(path) == 1


class _Session:
    """Stands in for one MCP session; records the bearer each read was given."""

    bearers: list[MCPBearer | None] = []

    def __init__(self, config: Any, bearer: MCPBearer | None, **kwargs: Any) -> None:
        _Session.bearers.append(bearer)

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def read(self, resource_id: str) -> MCPEvidence:
        return MCPEvidence(resource_id, "https://docs.example/page", "Title", "text")


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> type[_Session]:
    monkeypatch.setattr(_Session, "bearers", [])
    monkeypatch.setattr(direct_backend, "MCPSourceClient", _Session)
    return _Session


def _advance(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    """Move the clock a read, a refresh and the store see."""
    now = time.time() + seconds
    for module in (authorization, direct_backend, credential_store):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now))


async def _allowed() -> None:
    return None


async def _read(replica: _Replica, worker: _Worker, binding: dict[str, Any]) -> Any:
    reader = await replica.backend.resolve(worker.read_binding(binding))
    return await reader.read_exact(
        "urn:fixture:doc", authorize=_allowed, deadline=time.monotonic() + 5
    )


async def test_a_read_reads_the_token_eleven_minutes_later(
    worker: _Worker, session: type[_Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    replica = worker.replica()
    binding = worker.binding()
    _finished(await _finish(replica.app, worker.finish(binding)))
    # Past the life of an authorization in flight: the token record has no deletion time.
    _advance(monkeypatch, 11 * 60)
    worker.mount.requests.clear()
    document = await _read(replica, worker, binding)
    assert document.text == "text"
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]
    data = f"/v1/{MOUNT}/data/"
    assert [request.url.path for request in worker.mount.requests] == [
        f"{data}{worker.path(binding)}",
        f"{data}{worker.path(binding, token=True)}",
    ]
    # The recheck before each upstream request reads the binding record only.
    worker.mount.requests.clear()
    current = await replica.backend.current(worker.read_binding(binding))
    assert current.owner == "alice"
    assert [request.url.path for request in worker.mount.requests] == [
        f"{data}{worker.path(binding)}"
    ]


async def test_a_read_refuses_a_resource_id_that_holds_the_stored_token(
    worker: _Worker, session: type[_Session]
) -> None:
    replica = worker.replica()
    binding = worker.binding()
    _finished(await _finish(replica.app, worker.finish(binding)))
    reader = await replica.backend.resolve(worker.read_binding(binding))
    with pytest.raises(ReadFailure, match="^denied$"):
        await reader.read_exact(
            f"urn:fixture:{_ACCESS}", authorize=_allowed, deadline=time.monotonic() + 5
        )
    assert session.bearers == []


@pytest.mark.parametrize("gone", ["never_written", "expired", "deleted", "destroyed", "removed"])
async def test_a_missing_or_expired_token_reads_reconnect(
    worker: _Worker, session: type[_Session], monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    replica = worker.replica()
    binding = worker.binding()
    path = worker.path(binding, token=True)
    if gone == "never_written":
        worker.endpoint.status = 500
        _refused(await _finish(replica.app, worker.finish(binding)), 503, "unavailable")
    else:
        # No refresh token: the record is used until its expiry.
        worker.endpoint.reply = {**_REPLY, "expires_in": 60, "refresh_token": None}
        _finished(await _finish(replica.app, worker.finish(binding)))
        document = await _read(replica, worker, binding)
        assert document.text == "text"
    if gone == "expired":
        _advance(monkeypatch, 60)
    elif gone == "deleted":
        worker.mount.delete_version(path)
    elif gone == "destroyed":
        worker.mount.destroy_version(path)
    elif gone == "removed":
        del worker.mount.paths[path]
    session.bearers.clear()
    with pytest.raises(ReadFailure, match="^reconnect$"):
        await _read(replica, worker, binding)
    with pytest.raises(ReadFailure, match="^reconnect$"):
        await replica.backend.enrollment(
            "tenant", binding["profile_digest"], UUID(binding["connection_id"])
        )
    assert session.bearers == []


async def test_a_token_for_another_audience_reads_denied(
    worker: _Worker, session: type[_Session]
) -> None:
    replica = worker.replica()
    binding = worker.binding()
    _finished(await _finish(replica.app, worker.finish(binding)))
    record = worker.stored(binding)
    assert record is not None

    # The same connection under a record for another audience, and under a profile
    # whose block is gone: neither loads the token.
    elsewhere = worker.binding()
    worker.mount.seed(
        worker.path(elsewhere),
        {
            **record,
            "binding": {**record["binding"], "connection_id": elsewhere["connection_id"]},
            "audience": "https://other.example/rpc",
        },
    )
    unblocked = worker.binding(worker.plain)
    worker.mount.seed(
        worker.path(unblocked),
        {
            "binding": {
                **record["binding"],
                "connection_id": unblocked["connection_id"],
                "profile_digest": worker.plain.digest,
            },
            "state": "active",
            "auth": "oauth",
            "audience": "https://mcp-plain.example/rpc",
        },
    )
    for refused in (elsewhere, unblocked):
        worker.mount.seed(
            worker.path(refused, token=True), {"access_token": _ACCESS, "expires_at": 2**40}
        )
        worker.mount.requests.clear()
        with pytest.raises(ReadFailure, match="^denied$"):
            await _read(replica, worker, refused)
        with pytest.raises(ReadFailure, match="^denied$"):
            await replica.backend.enrollment(
                "tenant", refused["profile_digest"], UUID(refused["connection_id"])
            )
        assert all(not request.url.path.endswith("/token") for request in worker.mount.requests)
    assert session.bearers == []


async def test_an_enrollment_attests_an_oauth_binding_with_a_stored_token(worker: _Worker) -> None:
    app = worker.replica().app
    for profile, realm in ((worker.profile, "workspace-7"), (worker.public, None)):
        binding = worker.binding(profile)
        worker.endpoint.reply = dict(_REPLY if profile.authorization.scopes else _UNSCOPED)  # type: ignore[union-attr]
        _finished(await _finish(app, worker.finish(binding)))
        # Loom's enrollment of the connection the worker wrote: the same binding.
        challenge = {**binding, "nonce": str(uuid4())}
        response = await _post(
            app,
            "/v1/enroll",
            worker.grant("enroll", challenge),
            headers={"Content-Type": "application/json"},
            content=b"{}",
        )
        assert response.status_code == 200
        claims = jwt.decode(
            response.json()["statement"],
            worker.enrollment_key.public_key(),
            algorithms=["EdDSA"],
            issuer=f"urn:loom:source-worker:{worker.worker_id}",
            audience=f"urn:loom:source-worker:{worker.worker_id}:enrollment",
        )
        attested = claims["binding"]
        expected = dict(challenge)
        if realm is not None:
            fields = f"loom-source-worker-realm-v1\0tenant\0{profile.digest}\0{realm}"
            expected["resource_space"] = hashlib.sha256(fields.encode()).hexdigest()
        assert attested == expected
        for secret in (_ACCESS, _REFRESH, "workspace-7"):
            assert secret not in response.text and secret not in json.dumps(claims)


async def test_a_read_grant_cannot_start_an_authorization(worker: _Worker) -> None:
    app = worker.replica().app
    binding = worker.binding()
    grant = issue_read_grant(
        ReadGrant(request_id=uuid4(), operation="live", binding=worker.read_binding(binding)),
        issuer=_ISSUER,
        key=worker.grant_key,
        lifetime_seconds=30,
    )
    _refused(await _start(app, grant), 403, "denied")
    _refused(await _finish(app, grant), 403, "denied")
    _untouched(worker)


async def test_an_enroll_grant_and_an_authorize_grant_do_not_cross_routes(worker: _Worker) -> None:
    app = worker.replica().app
    binding = worker.binding()
    enroll = worker.grant("enroll", binding)
    start, finish = worker.start(binding), worker.finish(binding)
    for refused in (
        await _start(app, enroll),
        await _finish(app, enroll),
        await _start(app, finish),
        await _finish(app, start),
        # An operation renamed over the other grant's claims is still the other grant.
        await _start(app, worker.finish(binding, operation="authorize_start")),
        await _finish(app, worker.start(binding, operation="authorize_finish")),
        await _post(app, "/v1/live", start),
        await _post(app, "/v1/check-access", finish),
    ):
        _refused(refused, 403, "denied")
    json_body = {"headers": {"Content-Type": "application/json"}, "content": b"{}"}
    for grant in (start, finish):
        _refused(await _post(app, "/v1/enroll", grant, **json_body), 403, "denied")
    _untouched(worker)


_BAD_CLAIMS: list[tuple[str, dict[str, Any]]] = [
    *(
        (operation, {name: _ABSENT})
        for operation in ("start", "finish")
        for name in ("iss", "aud", "iat", "exp", "operation", "binding")
    ),
    ("start", {"state": _ABSENT}),
    ("finish", {"code": _ABSENT}),
    ("finish", {"key_id": _ABSENT}),
    ("start", {"extra": 1}),
    ("finish", {"extra": 1}),
    ("start", {"code": _CODE}),
    ("start", {"key_id": _KEY_ID}),
    ("finish", {"state": _STATE}),
    ("start", {"state": ""}),
    ("start", {"state": "s" * 513}),
    ("start", {"state": "two words"}),
    ("start", {"state": "café"}),
    ("start", {"state": 5}),
    ("finish", {"code": ""}),
    ("finish", {"code": "c" * 2049}),
    ("finish", {"code": "line\nbreak"}),
    ("finish", {"code": "delete\x7f"}),
    ("finish", {"code": ["list"]}),
    ("finish", {"key_id": _KEY_ID.upper()}),
    ("finish", {"key_id": _KEY_ID[:15]}),
    ("finish", {"key_id": _KEY_ID + "\n"}),
    ("finish", {"key_id": _KEY_ID + "0"}),
    ("start", {"iss": "another-issuer"}),
    ("finish", {"iss": "another-issuer"}),
    ("start", {"operation": "authorize"}),
]


@pytest.mark.parametrize(("operation", "claims"), _BAD_CLAIMS)
async def test_a_grant_with_a_missing_or_extra_claim_is_denied(
    worker: _Worker, operation: str, claims: dict[str, Any]
) -> None:
    app = worker.replica().app
    binding = worker.binding()
    if operation == "start":
        _refused(await _start(app, worker.start(binding, **claims)), 403, "denied")
    else:
        _refused(await _finish(app, worker.finish(binding, **claims)), 403, "denied")
    _untouched(worker)


async def test_a_grant_for_another_worker_audience_key_or_time_is_denied(worker: _Worker) -> None:
    app = worker.replica().app
    now = int(time.time())
    zero = "00000000-0000-0000-0000-000000000000"
    bindings = [
        worker.binding(generation=2),
        worker.binding(worker_id=str(uuid4())),
        worker.binding(requester="-"),
        worker.binding(nonce=zero),
        worker.binding(connection_id=zero),
        worker.binding(profile_digest="A" * 64),
        {**worker.binding(), "extra": 1},
        {name: value for name, value in worker.binding().items() if name != "nonce"},
    ]
    claims: list[dict[str, Any]] = [
        {"aud": f"urn:loom:source-worker:{worker.worker_id}"},
        {"aud": f"urn:loom:source-worker:{uuid4()}:enrollment"},
        {"exp": now + 31},
        {"iat": now - 60, "exp": now - 30},
        {"iat": now + 10, "exp": now + 40},
        {"key": Ed25519PrivateKey.generate()},
    ]
    for start, finish in (
        *((worker.start(binding), worker.finish(binding)) for binding in bindings),
        *(
            (worker.start(worker.binding(), **change), worker.finish(worker.binding(), **change))
            for change in claims
        ),
        ("", "not-a-token"),
        ("a" * 8193, worker.finish(worker.binding(), code="c" * 2048) + "a" * 8192),
    ):
        _refused(await _start(app, start), 403, "denied")
        _refused(await _finish(app, finish), 403, "denied")
    _untouched(worker)


async def test_a_profile_without_a_block_or_an_organization_outside_it_is_denied(
    worker: _Worker,
) -> None:
    app = worker.replica().app
    for binding in (
        worker.binding(worker.plain),
        worker.binding(org="another-tenant"),
        worker.binding(profile_digest="0" * 64),
    ):
        _refused(await _start(app, worker.start(binding)), 403, "denied")
        _refused(await _finish(app, worker.finish(binding)), 403, "denied")
    _untouched(worker)


async def test_the_routes_are_not_served_without_a_block(worker: _Worker) -> None:
    binding = worker.binding()
    app = worker.replica(authorization=False).app
    for response in (
        await _start(app, worker.start(binding)),
        await _finish(app, worker.finish(binding)),
    ):
        assert response.status_code == 404
    _untouched(worker)
    # The routes take a POST alone.
    served = worker.replica().app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=served), base_url=_BASE
    ) as client:
        for path in ("/v1/authorize/start", "/v1/authorize/finish"):
            response = await client.get(
                path, headers={"Authorization": f"Bearer {worker.start(binding)}"}
            )
            assert response.status_code == 405
    _untouched(worker)


async def test_a_request_with_a_body_or_a_query_is_invalid(worker: _Worker) -> None:
    app = worker.replica().app
    binding = worker.binding()
    for path, grant in (
        ("/v1/authorize/start", worker.start(binding)),
        ("/v1/authorize/finish", worker.finish(binding)),
    ):
        for invalid in (
            await _post(app, f"{path}?state=1", grant),
            await _post(app, path, grant, content=b"{}"),
            await _post(app, path, grant, content=b"code=1"),
            await _post(app, path, grant, headers={"Transfer-Encoding": "chunked"}),
        ):
            _refused(invalid, 400, "invalid")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=_BASE
        ) as client:
            for headers in (
                [],
                [("Authorization", grant)],
                [("Authorization", f"Basic {grant}")],
                [("Authorization", f"Bearer {grant}"), ("Authorization", f"Bearer {grant}")],
            ):
                _refused(await client.post(path, headers=headers), 403, "denied")
    _untouched(worker)


async def _settled(tasks: list[asyncio.Task[httpx.Response]], running: int) -> None:
    """Wait until all but `running` of the tasks have answered."""
    for _ in range(500):
        if sum(not task.done() for task in tasks) <= running:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("requests did not settle")


async def test_the_routes_hold_the_enrollment_slots(worker: _Worker) -> None:
    app = worker.replica().app
    worker.endpoint.gate = asyncio.Event()
    bindings = [worker.binding() for _ in range(ENROLLMENT_CONCURRENT)]
    held = [asyncio.create_task(_finish(app, worker.finish(binding))) for binding in bindings]
    for _ in range(500):
        if len(worker.endpoint.requests) == ENROLLMENT_CONCURRENT:
            break
        await asyncio.sleep(0.01)
    assert len(worker.endpoint.requests) == ENROLLMENT_CONCURRENT
    # Every slot is held: a start, a finish and an enrollment wait for none.
    extra = worker.binding()
    _refused(await _start(app, worker.start(extra)), 429, "overloaded")
    _refused(await _finish(app, worker.finish(extra)), 429, "overloaded")
    enroll = await _post(
        app,
        "/v1/enroll",
        worker.grant("enroll", extra),
        headers={"Content-Type": "application/json"},
        content=b"{}",
    )
    _refused(enroll, 429, "overloaded")
    # A grant that fails to verify is refused before it asks for a slot.
    _refused(await _start(app, worker.finish(extra)), 403, "denied")
    worker.endpoint.gate.set()
    for response in await asyncio.gather(*held):
        _finished(response)
    assert (await _start(app, worker.start(extra))).status_code == 200


async def test_a_crash_between_the_two_writes(
    worker: _Worker, session: type[_Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    replica = worker.replica()
    binding = worker.binding()

    async def crash(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError(f"crashed with {_ACCESS}")

    monkeypatch.setattr(replica.store, "put_token", crash)
    response = await _finish(replica.app, worker.finish(binding))
    # An unexpected error answers no text.
    _refused(response, 503, "unavailable")
    assert len(worker.endpoint.requests) == 1
    _active_without_token(worker, binding)
    # The binding holds no credential: a read asks the person to authorize again.
    with pytest.raises(ReadFailure, match="^reconnect$"):
        await _read(worker.replica(), worker, binding)
    assert session.bearers == []


async def test_twenty_concurrent_finishes_of_one_code_redeem_once(worker: _Worker) -> None:
    app = worker.replica().app
    binding = worker.binding()
    grant = worker.finish(binding)
    worker.endpoint.gate = asyncio.Event()
    tasks = [asyncio.create_task(_finish(app, grant)) for _ in range(20)]
    # The one finish that created the binding waits at the token endpoint.
    await _settled(tasks, running=1)
    assert len(worker.endpoint.requests) == 1
    worker.endpoint.gate.set()
    responses = await asyncio.gather(*tasks)
    answers = [(response.status_code, response.json()["status"]) for response in responses]
    assert answers.count((200, "ok")) == 1
    assert set(answers) <= {(200, "ok"), (503, "unavailable"), (429, "overloaded")}
    # Finishes sent after it, at once, find the stored token.
    later = await asyncio.gather(*(_finish(app, grant) for _ in range(ENROLLMENT_CONCURRENT)))
    for response in later:
        _finished(response)
    assert len(worker.endpoint.requests) == 1
    assert worker.mount.version(worker.path(binding)) == 1
    assert worker.mount.version(worker.path(binding, token=True)) == 1


async def test_no_secret_reaches_a_log_or_a_reply(
    worker: _Worker, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    replica = worker.replica()
    app, service = replica.app, replica.service
    assert service is not None
    texts: list[str] = []

    async def answered(response: httpx.Response) -> None:
        texts.append(f"{response.status_code} {dict(response.headers)} {response.text}")

    bindings = [worker.binding() for _ in range(8)]
    verifiers = [_verifier(binding) for binding in bindings]
    with caplog.at_level(logging.DEBUG):
        await answered(await _start(app, worker.start(bindings[0])))
        await answered(await _finish(app, worker.finish(bindings[0])))
        await answered(await _finish(app, worker.finish(bindings[0])))
        # Each refusal of the endpoint, the reply, the mount and the grant.
        echo = {"error": f"{_CODE} {_CLIENT_SECRET} {verifiers[1]}", "access_token": _ACCESS}
        for binding, status, reply in (
            (bindings[1], 400, echo),
            (bindings[2], 200, {**_REPLY, "expires_in": 0}),
            (bindings[3], 200, {**_REPLY, "scope": f"admin {_ACCESS}"}),
            (bindings[4], 302, echo),
            (bindings[5], 500, echo),
        ):
            worker.endpoint.status, worker.endpoint.reply = status, reply
            await answered(await _finish(app, worker.finish(binding)))
        worker.endpoint.status, worker.endpoint.reply = 200, dict(_REPLY)
        worker.endpoint.error = RuntimeError(f"{_CODE} {verifiers[6]} {_CLIENT_SECRET}")
        await answered(await _finish(app, worker.finish(bindings[6])))
        worker.endpoint.error = httpx.ConnectError(f"{_CODE} {verifiers[7]} {_CLIENT_SECRET}")
        await answered(await _finish(app, worker.finish(bindings[7])))
        worker.endpoint.error = None
        worker.endpoint.on_request = worker.mount.fail_next
        await answered(await _finish(app, worker.finish(worker.binding())))
        worker.endpoint.on_request = None
        await answered(await _finish(app, worker.finish(worker.binding(), key_id="0" * 16)))
        await answered(await _finish(app, worker.finish(worker.binding(worker.plain))))
        await answered(await _start(app, worker.finish(worker.binding())))
        await answered(await _post(app, "/v1/authorize/finish?code=1", worker.finish(bindings[0])))

        # The same paths below the route: every raised message and every repr.
        key = worker.grant_key.public_key()
        verify = {"issuer": _ISSUER, "worker_id": worker.worker_id, "key": key}
        grant = verify_authorization_grant(
            worker.finish(worker.binding()), "authorize_finish", **verify
        )
        texts.append(f"{grant!r} {grant} {service!r} {service}")
        for token, operation in (
            (worker.finish(worker.binding(), code=_CODE + "\n"), "authorize_finish"),
            (worker.finish(worker.binding()), "authorize_start"),
        ):
            with pytest.raises(ReadGrantRefused) as refused:
                verify_authorization_grant(token, operation, **verify)  # type: ignore[arg-type]
            assert _unchained(refused.value)
            texts.append(f"{refused.value} {refused.value!r}")
        worker.endpoint.reply = {**_REPLY, "token_type": "mac", "expires_in": "soon"}
        for failing in (
            verify_authorization_grant(
                worker.finish(worker.binding()), "authorize_finish", **verify
            ),
            verify_authorization_grant(
                worker.finish(worker.binding(worker.plain)), "authorize_finish", **verify
            ),
        ):
            with pytest.raises(ReadFailure) as failed:
                await service.finish(failing)
            assert _unchained(failed.value)
            texts.append(f"{failed.value} {failed.value!r}")

    assert len(worker.endpoint.requests) >= 8
    planted = [
        _CODE,
        quote(_CODE, safe=""),
        _ACCESS,
        _REFRESH,
        _CLIENT_SECRET,
        quote(_CLIENT_SECRET, safe=""),
        base64.b64encode(b"loom%3Asource%2Bworker:synthetic%3Aclient%2Fsecret").decode(),
        _STATE_KEY.decode(),
        _STATE_KEY.hex(),
        *verifiers,
    ]
    for text in (caplog.text, *texts):
        for secret in planted:
            assert secret not in text
