"""The enrollment route through the real ASGI app, credential store and backend.

The grant below is built field for field as Loom issues it, and `_loom_accepts`
repeats Loom's statement check: the same claims, key, audience, binding and window.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loom_source_worker import http_service
from loom_source_worker.credential_store import VaultCredentialStore
from loom_source_worker.direct_backend import ApprovedProfile, DirectBackend
from loom_source_worker.enrollment import (
    ENROLLMENT_CONCURRENT,
    EnrollmentService,
    resource_space,
)
from loom_source_worker.http_service import create_app
from loom_source_worker.mcp_client import MCPSourceConfig
from loom_source_worker.protocol import (
    ConnectionBinding,
    ReadBinding,
    ReadGrant,
    issue_read_grant,
)
from loom_source_worker.read_service import ReadLimits, ReadService
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.types import Message

_ISSUER = "source-grants"
_ENDPOINT = "https://mcp.example.test/rpc"
_UPSTREAM_TOKEN = "synthetic-upstream-token"
_VAULT_TOKEN = "synthetic-vault-token"
_BASE = "http://worker.test"
# Loom's response bound: the 8192-character statement and its JSON envelope.
_MAX_RESPONSE = 8192 + 64
_STATEMENT_CLAIMS = {"iss", "aud", "iat", "exp", "binding"}
_BINDING_FIELDS = {
    "org",
    "requester",
    "worker_id",
    "profile_digest",
    "nonce",
    "connection_id",
    "generation",
}


class _Body(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data


@dataclass
class _Challenge:
    """What Loom holds for one enrollment attempt."""

    org: str
    requester: str
    worker_id: UUID
    profile_digest: str
    connection_id: UUID
    generation: int
    nonce: UUID = field(default_factory=uuid4)
    issued_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def expires_at(self) -> int:
        return self.issued_at + 30

    @property
    def audience(self) -> str:
        return f"urn:loom:source-worker:{self.worker_id}:enrollment"


class _Worker:
    def __init__(self) -> None:
        self.worker_id = uuid4()
        self.grant_key = Ed25519PrivateKey.generate()
        self.enrollment_key = Ed25519PrivateKey.generate()
        self.profile = ApprovedProfile(
            MCPSourceConfig(_ENDPOINT, bearer_audience=_ENDPOINT), ("tenant",)
        )
        self.connection_id = uuid4()
        self.version = 2
        self.record: dict[str, Any] = self._record(generation=2)
        self.deletion_time = ""
        self.vault_status = 200
        self.vault_gate: asyncio.Event | None = None
        self.vault_error: Exception | None = None
        self.lookups = 0
        self.waiting = asyncio.Event()

    def _record(self, *, generation: int, owner: str = "alice") -> dict[str, Any]:
        return {
            "binding": {
                "worker_id": str(self.worker_id),
                "org": "tenant",
                "owner": owner,
                "connection_id": str(self.connection_id),
                "generation": generation,
                "profile_digest": self.profile.digest,
            },
            "state": "active",
            "auth": "bearer",
            "audience": _ENDPOINT,
            "token": _UPSTREAM_TOKEN,
            "expires_at": int(time.time()) + 600,
        }

    async def _vault(self, request: httpx.Request) -> httpx.Response:
        self.lookups += 1
        if self.lookups >= ENROLLMENT_CONCURRENT:
            self.waiting.set()
        if self.vault_gate is not None:
            await self.vault_gate.wait()
        if self.vault_error is not None:
            raise self.vault_error
        expected = f"/v1/worker-connections/data/{self.worker_id}/{self.connection_id}"
        if self.vault_status != 200 or request.url.path != expected:
            # Streamed, as a server sends it: the store reads the body of a 404.
            status = self.vault_status if self.vault_status != 200 else 404
            return httpx.Response(status, stream=_Body(b'{"errors":[]}'))
        metadata = {
            "version": self.version,
            "destroyed": False,
            "deletion_time": self.deletion_time,
        }
        body = json.dumps({"data": {"data": self.record, "metadata": metadata}}).encode()
        return httpx.Response(200, stream=_Body(body))

    def app(self, *, enrollment: bool = True) -> Starlette:
        store = VaultCredentialStore(
            origin="https://vault.example.test",
            mount="worker-connections",
            worker_id=self.worker_id,
            token=lambda: SecretStr(_VAULT_TOKEN),
            timeout_seconds=5,
            _transport=httpx.MockTransport(self._vault),
        )
        backend = DirectBackend(store, (self.profile,))
        reads = ReadService(
            worker_id=self.worker_id,
            issuer=_ISSUER,
            verifier=self.grant_key.public_key(),
            backend=backend,
            limits=ReadLimits(
                concurrent=1, concurrent_per_org=1, timeout_seconds=5, content_bytes=1000
            ),
        )
        service = EnrollmentService(
            worker_id=self.worker_id,
            issuer=_ISSUER,
            verifier=self.grant_key.public_key(),
            signer=self.enrollment_key,
            backend=backend,
        )
        return create_app(reads, service if enrollment else None)

    def challenge(self, **changes: Any) -> _Challenge:
        values: dict[str, Any] = {
            "org": "tenant",
            "requester": "alice",
            "worker_id": self.worker_id,
            "profile_digest": self.profile.digest,
            "connection_id": self.connection_id,
            "generation": 2,
        }
        values.update(changes)
        return _Challenge(**values)

    def grant(
        self, challenge: _Challenge, *, key: Ed25519PrivateKey | None = None, **claims: Any
    ) -> str:
        """Loom's `issue_enrollment_grant`, with `claims` overriding its output."""
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": _ISSUER,
            "aud": challenge.audience,
            "iat": now,
            "exp": min(challenge.expires_at, now + 30),
            "operation": "enroll",
            "binding": {
                "org": challenge.org,
                "requester": challenge.requester,
                "worker_id": str(challenge.worker_id),
                "profile_digest": challenge.profile_digest,
                "nonce": str(challenge.nonce),
                "connection_id": str(challenge.connection_id),
                "generation": challenge.generation,
            },
        }
        payload.update(claims)
        return jwt.encode(payload, key or self.grant_key, algorithm="EdDSA")


async def _post(app: Starlette, token: str, **kwargs: Any) -> httpx.Response:
    """Loom's `request_enrollment` request; keyword arguments replace its parts."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
    }
    headers.update(kwargs.pop("headers", {}))
    request = {"url": "/v1/enroll", "headers": headers, "content": b"{}", **kwargs}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_BASE) as client:
        return await client.post(**request)


def _loom_accepts(
    worker: _Worker,
    response: httpx.Response,
    challenge: _Challenge,
    *,
    resource_space: str | None = None,
) -> dict[str, Any]:
    """Loom's `enroll_worker_connection` and `verify_enrollment` checks, written out;
    `resource_space` is the realm digest the statement must attest, if any."""
    assert response.status_code == 200
    assert response.headers["content-type"].partition(";")[0] == "application/json"
    assert response.headers.get("content-encoding", "identity") == "identity"
    assert response.headers["cache-control"] == "no-store"
    assert len(response.content) <= _MAX_RESPONSE
    body = json.loads(response.content)
    assert set(body) == {"statement"}
    statement = body["statement"]
    assert type(statement) is str and statement.isascii() and 1 <= len(statement) <= 8192
    claims = jwt.decode(
        statement,
        worker.enrollment_key.public_key(),
        algorithms=["EdDSA"],
        issuer=f"urn:loom:source-worker:{challenge.worker_id}",
        audience=challenge.audience,
        options={"require": sorted(_STATEMENT_CLAIMS), "strict_aud": True},
    )
    assert set(claims) == _STATEMENT_CLAIMS
    binding = claims["binding"]
    # Loom's binding model forbids other fields; resource_space is its only optional one.
    if resource_space is None:
        assert set(binding) == _BINDING_FIELDS
    else:
        assert set(binding) == _BINDING_FIELDS | {"resource_space"}
        assert re.fullmatch(r"[0-9a-f]{64}", binding["resource_space"])
        assert binding["resource_space"] == resource_space
    issued, expires, now = claims["iat"], claims["exp"], int(time.time())
    assert type(issued) is type(expires) is int
    assert challenge.issued_at <= issued <= now < expires <= challenge.expires_at
    assert type(binding["generation"]) is int
    for name in ("org", "requester", "profile_digest"):
        assert type(binding[name]) is str
    assert UUID(binding["connection_id"]) == challenge.connection_id
    assert binding["generation"] == challenge.generation
    assert (
        binding["org"],
        binding["requester"],
        UUID(binding["worker_id"]),
        binding["profile_digest"],
        UUID(binding["nonce"]),
    ) == (
        challenge.org,
        challenge.requester,
        challenge.worker_id,
        challenge.profile_digest,
        challenge.nonce,
    )
    # Only the worker's enrollment key signs it, never the grant key Loom holds.
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(
            statement,
            worker.grant_key.public_key(),
            algorithms=["EdDSA"],
            audience=challenge.audience,
        )
    for secret in (_UPSTREAM_TOKEN, _VAULT_TOKEN, _ENDPOINT, "mcp.example.test", "vault.example"):
        assert secret.encode() not in response.content
        assert secret not in json.dumps(claims)
    return claims


def _refused(response: httpx.Response, status: int, code: str) -> None:
    assert (response.status_code, response.json()) == (status, {"status": code})
    assert response.headers["cache-control"] == "no-store"


@pytest.fixture
def worker() -> _Worker:
    return _Worker()


@pytest.mark.asyncio
async def test_a_current_connection_gets_a_statement_loom_accepts(worker: _Worker) -> None:
    challenge = worker.challenge()
    response = await _post(worker.app(), worker.grant(challenge))
    claims = _loom_accepts(worker, response, challenge)
    assert worker.lookups == 1
    # The statement keeps Loom's own times, so worker clock drift cannot leave the window.
    grant = jwt.decode(worker.grant(challenge), options={"verify_signature": False})
    assert (claims["iat"], claims["exp"]) == (grant["iat"], grant["exp"])


def _realm_digest(org: str, profile_digest: str, realm: str) -> str:
    """The resource space as the worker defines it, written out apart from its code."""
    fields = f"loom-source-worker-realm-v1\0{org}\0{profile_digest}\0{realm}"
    return hashlib.sha256(fields.encode()).hexdigest()


def test_the_realm_digest_is_pinned() -> None:
    connection = ConnectionBinding(
        worker_id=uuid4(),
        org="tenant",
        owner="alice",
        connection_id=uuid4(),
        generation=1,
        profile_digest="a" * 64,
    )
    expected = "170a4a4db7608a1461f174202388b2536ea31148634e55a8118f44165d44005d"
    assert resource_space(connection, "workspace-1") == expected
    assert _realm_digest("tenant", "a" * 64, "workspace-1") == expected
    # The owner, connection and generation do not move it; the org, profile and realm do.
    other = connection.model_copy(
        update={"owner": "bob", "connection_id": uuid4(), "generation": 9}
    )
    assert resource_space(other, "workspace-1") == expected
    for changed, realm in (
        (connection.model_copy(update={"org": "tenant2"}), "workspace-1"),
        (connection.model_copy(update={"profile_digest": "b" * 64}), "workspace-1"),
        (connection, "workspace-2"),
    ):
        assert resource_space(changed, realm) != expected


@pytest.mark.asyncio
async def test_a_record_s_realm_is_attested_only_as_its_digest(worker: _Worker) -> None:
    realm = "tenant:workspace-1"
    worker.record["resource_realm"] = realm
    expected = _realm_digest("tenant", worker.profile.digest, realm)
    for _ in range(2):
        challenge = worker.challenge()
        response = await _post(worker.app(), worker.grant(challenge))
        claims = _loom_accepts(worker, response, challenge, resource_space=expected)
        assert realm.encode() not in response.content
        assert realm not in json.dumps(claims)
    # Another owner's record with the same realm, org and profile attests the same digest.
    worker.connection_id = uuid4()
    worker.record = worker._record(generation=2, owner="bob")
    worker.record["resource_realm"] = realm
    challenge = worker.challenge(requester="bob")
    response = await _post(worker.app(), worker.grant(challenge))
    _loom_accepts(worker, response, challenge, resource_space=expected)


@pytest.mark.asyncio
async def test_a_rewritten_record_with_another_realm_attests_another_digest(
    worker: _Worker,
) -> None:
    # Loom refuses this enrollment for the same connection ID, since it keeps the
    # first digest; the operator moves a changed realm to a new connection ID.
    worker.record["resource_realm"] = "workspace-1"
    challenge = worker.challenge()
    response = await _post(worker.app(), worker.grant(challenge))
    first = _realm_digest("tenant", worker.profile.digest, "workspace-1")
    _loom_accepts(worker, response, challenge, resource_space=first)
    worker.version = 3
    worker.record = worker._record(generation=3)
    worker.record["resource_realm"] = "workspace-2"
    challenge = worker.challenge(generation=3)
    response = await _post(worker.app(), worker.grant(challenge))
    second = _realm_digest("tenant", worker.profile.digest, "workspace-2")
    assert second != first
    _loom_accepts(worker, response, challenge, resource_space=second)


@pytest.mark.asyncio
async def test_a_record_with_an_invalid_realm_gets_no_statement(worker: _Worker) -> None:
    worker.record["resource_realm"] = "two words"
    response = await _post(worker.app(), worker.grant(worker.challenge()))
    _refused(response, 503, "unavailable")


@pytest.mark.asyncio
async def test_a_route_without_an_enrollment_key_is_not_served(worker: _Worker) -> None:
    response = await _post(worker.app(enrollment=False), worker.grant(worker.challenge()))
    assert response.status_code == 404
    assert worker.lookups == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "other-issuer"},
        {"aud": "urn:loom:source-worker:00000000-0000-4000-8000-000000000001:enrollment"},
        {"operation": "live"},
        {"operation": "check_access"},
        {"iat": int(time.time()) - 40, "exp": int(time.time()) - 10},
        {"exp": int(time.time())},
        {"iat": int(time.time()), "exp": int(time.time()) + 31},
        {"iat": int(time.time()) + 3600, "exp": int(time.time()) + 3610},
        {"resource_space": "b" * 64},
    ],
    ids=[
        "issuer",
        "other-worker-audience",
        "live-operation",
        "check-access-operation",
        "expired",
        "at-expiry",
        "lifetime",
        "issued-ahead",
        "extra-claim",
    ],
)
async def test_a_grant_outside_its_scope_is_denied_before_lookup(
    worker: _Worker, claims: dict[str, Any]
) -> None:
    response = await _post(worker.app(), worker.grant(worker.challenge(), **claims))
    _refused(response, 403, "denied")
    assert worker.lookups == 0


@pytest.mark.asyncio
async def test_a_grant_for_this_workers_read_audience_is_denied_before_lookup(
    worker: _Worker,
) -> None:
    read_audience = f"urn:loom:source-worker:{worker.worker_id}"
    response = await _post(worker.app(), worker.grant(worker.challenge(), aud=read_audience))
    _refused(response, 403, "denied")
    assert worker.lookups == 0


@pytest.mark.asyncio
async def test_a_grant_from_another_signer_or_for_another_worker_is_denied(worker: _Worker) -> None:
    app = worker.app()
    other = Ed25519PrivateKey.generate()
    _refused(await _post(app, worker.grant(worker.challenge(), key=other)), 403, "denied")
    _refused(
        await _post(app, worker.grant(worker.challenge(), key=worker.enrollment_key)), 403, "denied"
    )
    # Bound to another worker, with that worker's audience.
    _refused(await _post(app, worker.grant(worker.challenge(worker_id=uuid4()))), 403, "denied")
    # Another worker's binding under this worker's audience.
    challenge = worker.challenge()
    stray = worker.challenge(worker_id=uuid4())
    token = worker.grant(stray, aud=challenge.audience)
    _refused(await _post(app, token), 403, "denied")
    assert worker.lookups == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("requester", "-"),
        ("nonce", "00000000-0000-0000-0000-000000000000"),
        ("generation", True),
        ("generation", 0),
        ("profile_digest", "not-a-digest"),
        ("resource_space", "b" * 64),
        ("token", "synthetic"),
    ],
)
async def test_a_malformed_binding_is_denied(worker: _Worker, field: str, value: Any) -> None:
    grant = jwt.decode(worker.grant(worker.challenge()), options={"verify_signature": False})
    grant["binding"][field] = value
    response = await _post(worker.app(), worker.grant(worker.challenge(), binding=grant["binding"]))
    _refused(response, 403, "denied")
    assert worker.lookups == 0


@pytest.mark.asyncio
async def test_read_and_enrollment_grants_do_not_cross_routes(worker: _Worker) -> None:
    app = worker.app()
    read = ReadGrant(
        request_id=uuid4(),
        operation="live",
        binding=ReadBinding(
            worker_id=worker.worker_id,
            org="tenant",
            namespace="collection",
            source_id=uuid4(),
            selection_generation=1,
            requester="alice",
            connection_id=worker.connection_id,
            connection_generation=2,
            profile_digest=worker.profile.digest,
            resource_id="urn:fixture:doc",
        ),
    )
    token = issue_read_grant(read, issuer=_ISSUER, key=worker.grant_key, lifetime_seconds=10)
    _refused(await _post(app, token), 403, "denied")
    enrollment = worker.grant(worker.challenge())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_BASE) as client:
        for path in ("/v1/live", "/v1/check-access"):
            response = await client.post(path, headers={"Authorization": f"Bearer {enrollment}"})
            _refused(response, 403, "denied")
    assert worker.lookups == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "status", "code"),
    [
        ("revoked", 403, "denied"),
        ("rotated", 403, "denied"),
        ("version_ahead", 403, "denied"),
        ("other_owner", 403, "denied"),
        ("anonymous", 403, "denied"),
        ("other_audience", 403, "denied"),
        ("deleted", 409, "reconnect"),
        ("missing", 409, "reconnect"),
        ("token_expired", 409, "reconnect"),
        ("vault_refused", 503, "unavailable"),
    ],
)
async def test_the_current_credential_record_decides(
    worker: _Worker, change: str, status: int, code: str
) -> None:
    if change == "revoked":
        worker.record["state"] = "revoked"
    elif change == "rotated":
        # The operator wrote version 3; the grant still names generation 2.
        worker.version = 3
        worker.record = worker._record(generation=3)
    elif change == "version_ahead":
        worker.version = 3
    elif change == "other_owner":
        worker.record = worker._record(generation=2, owner="bob")
    elif change == "anonymous":
        worker.record.update(auth="anonymous", token=None, audience=None, expires_at=None)
    elif change == "other_audience":
        worker.record["audience"] = "https://mcp.example.test/other"
    elif change == "deleted":
        worker.deletion_time = "2000-01-01T00:00:00Z"
    elif change == "missing":
        worker.vault_status = 404
    elif change == "token_expired":
        worker.record["expires_at"] = int(time.time()) - 1
    elif change == "vault_refused":
        worker.vault_status = 403
    response = await _post(worker.app(), worker.grant(worker.challenge()))
    _refused(response, status, code)
    assert _UPSTREAM_TOKEN.encode() not in response.content
    assert worker.lookups == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"profile_digest": "c" * 64},
        {"org": "other-tenant"},
        {"requester": "bob"},
        {"generation": 1},
        {"generation": 3},
    ],
    ids=["profile", "org", "owner", "older-generation", "newer-generation"],
)
async def test_a_grant_that_does_not_match_the_record_is_denied(
    worker: _Worker, changes: dict[str, Any]
) -> None:
    response = await _post(worker.app(), worker.grant(worker.challenge(**changes)))
    _refused(response, 403, "denied")


@pytest.mark.asyncio
async def test_a_grant_for_an_unprovisioned_connection_needs_reconnect(worker: _Worker) -> None:
    response = await _post(worker.app(), worker.grant(worker.challenge(connection_id=uuid4())))
    _refused(response, 409, "reconnect")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_changes",
    [
        {"url": "/v1/enroll?x=1"},
        {"content": b""},
        {"content": b"{ }"},
        {"content": b"[]"},
        {"content": b'{"a":1}'},
        {"headers": {"Content-Type": "text/plain"}},
        {"headers": {"Content-Type": "application/json; charset=utf-8"}},
        {"headers": {"Content-Encoding": "gzip"}},
        {"headers": {"Transfer-Encoding": "chunked"}},
    ],
    ids=[
        "query",
        "no-body",
        "spaced-body",
        "array-body",
        "other-object",
        "content-type",
        "content-type-parameter",
        "content-encoding",
        "chunked",
    ],
)
async def test_a_request_other_than_loom_s_is_invalid(
    worker: _Worker, request_changes: dict[str, Any]
) -> None:
    response = await _post(worker.app(), worker.grant(worker.challenge()), **request_changes)
    _refused(response, 400, "invalid")
    assert worker.lookups == 0


@pytest.mark.asyncio
async def test_a_missing_content_type_or_bearer_is_refused(worker: _Worker) -> None:
    app = worker.app()
    token = worker.grant(worker.challenge())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_BASE) as client:
        response = await client.post(
            "/v1/enroll", headers={"Authorization": f"Bearer {token}"}, content=b"{}"
        )
        _refused(response, 400, "invalid")
        response = await client.post(
            "/v1/enroll", headers={"Content-Type": "application/json"}, content=b"{}"
        )
        _refused(response, 403, "denied")
        response = await client.post(
            "/v1/enroll",
            headers=[
                ("Authorization", f"Bearer {token}"),
                ("Authorization", f"Bearer {token}"),
                ("Content-Type", "application/json"),
            ],
            content=b"{}",
        )
        _refused(response, 403, "denied")
        response = await client.get("/v1/enroll", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 405
    assert worker.lookups == 0


@pytest.mark.asyncio
async def test_enrollment_has_its_own_small_capacity(worker: _Worker) -> None:
    app = worker.app()
    worker.vault_gate = asyncio.Event()
    challenges = [worker.challenge() for _ in range(ENROLLMENT_CONCURRENT)]
    held = [asyncio.create_task(_post(app, worker.grant(c))) for c in challenges]
    await asyncio.wait_for(worker.waiting.wait(), 5)
    _refused(await _post(app, worker.grant(worker.challenge())), 429, "overloaded")
    # A declared body other than Loom's is refused before it can wait for a slot.
    _refused(await _post(app, worker.grant(worker.challenge()), content=b"{ }"), 400, "invalid")
    worker.vault_gate.set()
    for task, challenge in zip(held, challenges, strict=True):
        _loom_accepts(worker, await task, challenge)
    challenge = worker.challenge()
    _loom_accepts(worker, await _post(app, worker.grant(challenge)), challenge)


@pytest.mark.asyncio
async def test_a_lookup_past_the_grant_expiry_times_out(worker: _Worker) -> None:
    worker.vault_gate = asyncio.Event()
    now = int(time.time())
    challenge = worker.challenge(issued_at=now - 29)
    token = worker.grant(challenge, iat=now - 29, exp=now + 1)
    started = time.monotonic()
    _refused(await _post(worker.app(), token), 504, "timeout")
    # The grant's expiry ends the lookup, not the longer credential backend deadline.
    assert time.monotonic() - started < 2.5


@pytest.mark.asyncio
async def test_an_unexpected_backend_error_answers_without_its_text(worker: _Worker) -> None:
    worker.vault_error = RuntimeError(f"backend failed with {_UPSTREAM_TOKEN}")
    response = await _post(worker.app(), worker.grant(worker.challenge()))
    _refused(response, 503, "unavailable")


@pytest.mark.asyncio
async def test_the_largest_binding_fits_loom_s_statement_limit(worker: _Worker) -> None:
    owner = "o" * 255
    worker.record = worker._record(generation=2, owner=owner)
    worker.record["binding"]["org"] = "t" * 255
    worker.profile = ApprovedProfile(
        MCPSourceConfig(_ENDPOINT, bearer_audience=_ENDPOINT), ("t" * 255,)
    )
    worker.record["binding"]["profile_digest"] = worker.profile.digest
    worker.record["resource_realm"] = "~" * 255
    challenge = worker.challenge(
        org="t" * 255, requester=owner, profile_digest=worker.profile.digest
    )
    response = await _post(worker.app(), worker.grant(challenge))
    digest = _realm_digest("t" * 255, worker.profile.digest, "~" * 255)
    _loom_accepts(worker, response, challenge, resource_space=digest)


async def _raw(app: Starlette, token: str, messages: list[Message]) -> list[Message]:
    """Drive the ASGI app with `messages` as the client's side, then disconnects."""
    inbox: asyncio.Queue[Message] = asyncio.Queue()
    for message in messages:
        inbox.put_nowait(message)
    sent: list[Message] = []

    async def receive() -> Message:
        return await inbox.get()

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/enroll",
        "raw_path": b"/v1/enroll",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"worker.test"),
            (b"authorization", f"Bearer {token}".encode()),
            (b"content-type", b"application/json"),
            (b"content-length", b"2"),
        ],
        "client": None,
        "server": None,
    }
    task = asyncio.create_task(app(scope, receive, send))
    await asyncio.sleep(0.2)
    inbox.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(task, 5)
    return sent


@pytest.mark.asyncio
async def test_a_client_that_leaves_gets_nothing_and_frees_its_slot(worker: _Worker) -> None:
    app = worker.app()
    worker.vault_gate = asyncio.Event()
    for _ in range(ENROLLMENT_CONCURRENT + 1):
        token = worker.grant(worker.challenge())
        sent = await _raw(app, token, [{"type": "http.request", "body": b"{}", "more_body": False}])
        assert sent == []
    worker.vault_gate.set()
    challenge = worker.challenge()
    _loom_accepts(worker, await _post(app, worker.grant(challenge)), challenge)


@pytest.mark.asyncio
async def test_a_stalled_body_is_invalid_and_frees_its_slot(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(http_service, "_ENROLL_BODY_SECONDS", 0.05)
    app = worker.app()
    for _ in range(ENROLLMENT_CONCURRENT + 1):
        sent = await _raw(app, worker.grant(worker.challenge()), [])
        assert sent[0]["status"] == 400
        assert json.loads(sent[1]["body"]) == {"status": "invalid"}
    assert worker.lookups == 0


@pytest.mark.asyncio
async def test_a_refused_grant_takes_no_slot_even_with_a_stalled_body(worker: _Worker) -> None:
    app = worker.app()
    forged = worker.grant(worker.challenge(), key=Ed25519PrivateKey.generate())
    stalled = [asyncio.create_task(_raw(app, forged, [])) for _ in range(ENROLLMENT_CONCURRENT)]
    await asyncio.sleep(0.05)
    challenge = worker.challenge()
    _loom_accepts(worker, await _post(app, worker.grant(challenge)), challenge)
    for task in stalled:
        sent = await task
        assert sent[0]["status"] == 403
        assert json.loads(sent[1]["body"]) == {"status": "denied"}
