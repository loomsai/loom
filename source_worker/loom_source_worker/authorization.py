"""Run a person's authorization-code grant for a reviewed profile: build the address
the person's browser opens, redeem the code it brings back and store the token in the
worker's own secret mount. Loom relays both steps with signed grants and never holds
the token, the code verifier or the client secret. A stored token that is about to
expire is refreshed when a read loads it, and a revocation Loom relays deletes it."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, asynccontextmanager
from typing import Annotated, Protocol
from urllib.parse import quote, quote_plus, urlencode
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from ._mcp_transport import AddressResolutionError, resolve_public_address
from .credential_store import CredentialRecord, TokenRecord, _Token
from .direct_backend import ApprovedProfile, Authorization
from .enrollment import (
    AuthorizationGrant,
    AuthorizationOperation,
    EnrollmentBinding,
    verify_authorization_grant,
)
from .mcp_client import _endpoint_url
from .protocol import MAX_GRANT_SECONDS, ConnectionBinding, ReadGrantRefused
from .read_service import FailureCode, ReadFailure
from .watch import WatchRegistry

_PKCE_DOMAIN = b"loom-source-worker-pkce-v1\0"
# Browsers and proxies cut a longer address.
_MAX_ADDRESS_CHARS = 8192
_REPLY_BYTES = 32_768
# A token this close to its expiry, or past it, is refreshed before a read uses it.
_REFRESH_MARGIN_SECONDS = 60
# The whole refresh request, the endpoint's name resolution included.
_REFRESH_SECONDS = 10
_Resolver = Callable[[str], Awaitable[ipaddress.IPv4Address | ipaddress.IPv6Address | None]]


class _TokenReply(BaseModel):
    """The fields of a token endpoint's reply that the worker checks and stores."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, strict=True)

    token_type: str
    access_token: _Token
    # The stored expiry is what a read checks, so a reply without a life is refused.
    expires_in: Annotated[int, Field(ge=1)]
    refresh_token: _Token | None = None
    scope: str | None = None


class _Refusal(BaseModel):
    """The one member of a token endpoint's error reply that the worker reads."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, strict=True)

    error: str


def _token_record(
    body: bytes, block: Authorization, stored: TokenRecord | None = None
) -> TokenRecord | None:
    """The token record of a token endpoint's 200 reply, None for a reply that fails
    the check. A refresh's reply that names no refresh token or no scope keeps the
    `stored` record's."""
    try:
        reply = _TokenReply.model_validate_json(body)
        scopes = reply.scope.split(" ") if reply.scope else []
        if reply.token_type.lower() != "bearer" or not set(scopes) <= set(block.scopes):
            return None
        kept = stored.refresh_token if stored is not None else None
        return TokenRecord(
            access_token=reply.access_token,
            expires_at=int(time.time()) + reply.expires_in,
            refresh_token=reply.refresh_token if reply.refresh_token is not None else kept,
            scope=reply.scope or (stored.scope if stored is not None else ""),
        )
    except ValidationError:
        return None


class AuthorizationStore(Protocol):
    async def get(self, connection_id: UUID) -> CredentialRecord: ...

    async def create_binding(self, record: CredentialRecord) -> bool: ...

    async def get_token(self, connection_id: UUID) -> tuple[TokenRecord | None, int] | None: ...

    async def put_token(self, connection_id: UUID, token: TokenRecord, *, version: int) -> bool: ...

    async def mark_revoked(self, connection_id: UUID) -> bool: ...

    async def read_binding(self, connection_id: UUID) -> CredentialRecord | None: ...

    async def delete_token(self, connection_id: UUID) -> None: ...


def _same_account(stored: ConnectionBinding, granted: ConnectionBinding) -> bool:
    """Whether a record's binding names the worker, organization, owner, connection and
    profile a grant names. The generation is not compared: Loom sends its stored one."""
    return stored.model_copy(update={"generation": granted.generation}) == granted


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class AuthorizationService:
    """Start and finish a person's authorization of an account of a reviewed profile,
    refresh the token it stored, and revoke it.

    The worker keeps nothing between the two calls: the code verifier is derived from
    the grant's nonce under the state key, so any replica that holds the key and the
    mount finishes what another started. Every address, the client, the scopes and the
    audience are the profile's; none is taken from a request or an authorization server.
    """

    def __init__(
        self,
        *,
        worker_id: UUID,
        issuer: str,
        verifier: Ed25519PublicKey,
        profiles: tuple[ApprovedProfile, ...],
        store: AuthorizationStore,
        state_key: bytes,
        key_id: str,
        client_secrets: Mapping[str, SecretStr],
        slot: Callable[[], AbstractContextManager[None]],
        watches: WatchRegistry | None = None,
        _transport: httpx.AsyncBaseTransport | None = None,
        _resolve: _Resolver = resolve_public_address,
    ) -> None:
        self._worker_id = worker_id
        self._issuer = issuer
        self._grant_verifier = verifier
        self._profiles = {
            profile.digest: profile for profile in profiles if profile.authorization is not None
        }
        self._store = store
        self._state_key = state_key
        self._key_id = key_id
        self._client_secrets = client_secrets
        self._slot = slot
        self._watches = watches
        self._resolve = _resolve
        # The refresh in flight for each connection. Only this process reads it: a
        # restart loses it and the next load of the token starts another.
        self._refreshes: dict[UUID, asyncio.Task[TokenRecord | FailureCode]] = {}
        # The transport itself: it follows no redirect and reads no proxy setting. It
        # keeps no connection: a kept one is found again by its address alone, and its
        # certificate was checked for the name of the endpoint that opened it.
        self._transport = (
            _transport
            if _transport is not None
            else httpx.AsyncHTTPTransport(
                retries=0, trust_env=False, limits=httpx.Limits(max_keepalive_connections=0)
            )
        )

    async def aclose(self) -> None:
        await self._transport.aclose()

    @asynccontextmanager
    async def admitted(
        self, token: str, operation: AuthorizationOperation
    ) -> AsyncIterator[AuthorizationGrant]:
        """Verify the grant, then hold one enrollment slot until the caller is done."""
        try:
            grant = verify_authorization_grant(
                token,
                operation,
                issuer=self._issuer,
                worker_id=self._worker_id,
                key=self._grant_verifier,
            )
        except ReadGrantRefused:
            raise ReadFailure("denied") from None
        with self._slot():
            yield grant

    def _reviewed(self, binding: EnrollmentBinding) -> tuple[Authorization, str]:
        """The authorization block and the audience of the grant's profile, which must
        carry a block and admit the grant's organization."""
        profile = self._profiles.get(binding.profile_digest)
        if profile is None or binding.org not in profile.organizations:
            raise ReadFailure("denied")
        block, audience = profile.authorization, profile.config.bearer_audience
        if block is None or audience is None:
            raise ReadFailure("denied")
        return block, audience

    def _code_verifier(self, nonce: UUID) -> str:
        """The PKCE code verifier of one authorization: equal on every replica that holds
        the state key, different for every nonce, and written nowhere."""
        return _base64url(hmac.digest(self._state_key, _PKCE_DOMAIN + nonce.bytes, "sha256"))

    def start(self, grant: AuthorizationGrant) -> dict[str, str]:
        """The address the person's browser opens, and the id of the key that derived
        its challenge. Reads no mount and calls no endpoint."""
        block, audience = self._reviewed(grant.binding)
        verifier = self._code_verifier(grant.binding.nonce)
        parameters = [
            ("response_type", "code"),
            ("client_id", block.client_id),
            ("redirect_uri", block.redirect_uri),
        ]
        if block.scopes:
            parameters.append(("scope", " ".join(block.scopes)))
        parameters += [
            ("state", grant.state),
            ("code_challenge", _base64url(hashlib.sha256(verifier.encode("ascii")).digest())),
            ("code_challenge_method", "S256"),
            ("resource", audience),
        ]
        query = urlencode(parameters, safe="", quote_via=quote)
        address = f"{block.authorization_endpoint}?{query}"
        if len(address) > _MAX_ADDRESS_CHARS:
            raise ReadFailure("unavailable")
        return {"authorization_url": address, "key_id": self._key_id}

    async def finish(self, grant: AuthorizationGrant) -> dict[str, object]:
        """Create the connection's binding record, redeem the code and store the token.
        Only the call that created the record redeems the code; any other answers for
        the record it finds."""
        block, audience = self._reviewed(grant.binding)
        # A verifier from another key would spend the code for nothing.
        if not hmac.compare_digest(grant.key_id, self._key_id):
            raise ReadFailure("denied")
        record = CredentialRecord(
            binding=grant.binding.connection(),
            state="active",
            auth="oauth",
            audience=audience,
            resource_realm=block.resource_realm,
        )
        try:
            async with asyncio.timeout(grant.expires_at - time.time()):
                # The binding first, create-only: a token never exists without it.
                if await self._store.create_binding(record):
                    await self._authorize(grant, block, audience)
                else:
                    await self._existing(record)
        except TimeoutError:
            raise ReadFailure("timeout") from None
        return {"status": "ok", "generation": 1}

    async def _existing(self, expected: CredentialRecord) -> None:
        """Pass for a connection whose record another finish created and whose token is
        stored; refuse a record of another binding or kind."""
        connection_id = expected.binding.connection_id
        try:
            record = await self._store.get(connection_id)
        except ReadFailure as failure:
            # No record after all: the mount refused the create for another reason.
            code = "unavailable" if failure.code == "reconnect" else failure.code
            raise ReadFailure(code) from None
        if record.binding != expected.binding or record.auth != "oauth":
            raise ReadFailure("denied")
        found = await self._store.get_token(connection_id)
        if found is None or found[0] is None:
            raise ReadFailure("unavailable")

    async def _authorize(
        self, grant: AuthorizationGrant, block: Authorization, audience: str
    ) -> None:
        """Redeem the code and store its token, as the one call that created the
        binding record; revoke the record when nothing can be stored for it."""
        connection_id = grant.binding.connection_id
        token = await self._redeem(grant, block, audience)
        if token is None or not await self._store_token(connection_id, token):
            # The code is spent and nothing is stored for it.
            await self._store.mark_revoked(connection_id)
            raise ReadFailure("denied")
        # A revocation between the two writes found no token to delete: the binding is
        # read again, and a token under a record that is no longer active is removed.
        record = await self._store.read_binding(connection_id)
        if record is None or record.state != "active":
            await self._store.delete_token(connection_id)
            raise ReadFailure("denied")

    async def revoke(self, grant: AuthorizationGrant) -> dict[str, str]:
        """End the grant's connection on this worker: mark its binding record revoked,
        then delete every version of its token record. `kept` for a record an operator
        wrote and for one of another binding, which are left as they are. It needs no
        state key and no client secret, and calls no endpoint. The connection's watching
        session is closed first, whatever kind the record is."""
        try:
            async with asyncio.timeout(grant.expires_at - time.time()):
                if self._watches is not None:
                    await self._watches.close(grant.binding.connection_id)
                return {"status": "ok", "credential": await self._revoked(grant.binding)}
        except TimeoutError:
            raise ReadFailure("timeout") from None

    async def _revoked(self, binding: EnrollmentBinding) -> str:
        granted = binding.connection()
        connection_id = granted.connection_id
        for _attempt in range(2):
            record = await self._store.read_binding(connection_id)
            if record is not None:
                if record.auth != "oauth" or not _same_account(record.binding, granted):
                    return "kept"
                # The binding first: a read loads it before the token and refuses a
                # revoked one, and a refresh in flight writes with a check-and-set on a
                # version the delete removes.
                await self._store.mark_revoked(connection_id)
                break
            # No record: a finish may still be on its way. The record it would create is
            # written here and revoked, so that finish redeems nothing.
            try:
                block, audience = self._reviewed(binding)
            except ReadFailure:
                break
            created = CredentialRecord(
                binding=granted.model_copy(update={"generation": 1}),
                state="active",
                auth="oauth",
                audience=audience,
                resource_realm=block.resource_realm,
            )
            if await self._store.create_binding(created):
                await self._store.mark_revoked(connection_id)
                break
            # The path holds a record after all: read it.
        await self._store.delete_token(connection_id)
        return "deleted"

    async def _store_token(self, connection_id: UUID, token: TokenRecord) -> bool:
        """Write the connection's first token record. A path that keeps a deleted or
        destroyed version is written over that version by its number, with no delete,
        so of two writers one is refused. False when the path holds a record this call
        did not write."""
        if await self._store.put_token(connection_id, token, version=0):
            return True
        found = await self._store.get_token(connection_id)
        if found is None or found[0] is not None:
            return False
        return await self._store.put_token(connection_id, token, version=found[1])

    async def _redeem(
        self, grant: AuthorizationGrant, block: Authorization, audience: str
    ) -> TokenRecord | None:
        """Redeem the code at the reviewed token endpoint. None when the endpoint refuses
        the code or its reply fails the check: the code is spent either way."""
        form = [
            ("grant_type", "authorization_code"),
            ("code", grant.code),
            ("redirect_uri", block.redirect_uri),
            ("code_verifier", self._code_verifier(grant.binding.nonce)),
            ("resource", audience),
        ]
        status, body = await self._post(block, form)
        if status in {400, 401, 403}:
            return None
        if status != 200:
            raise ReadFailure("unavailable")
        return _token_record(body, block)

    async def refresh(
        self,
        connection_id: UUID,
        block: Authorization,
        audience: str,
        token: TokenRecord,
        version: int,
    ) -> TokenRecord:
        """The token record a load that read `token` at `version` goes on with. A record
        outside the margin, or without a refresh token, is that record. Else one refresh
        a connection runs in this process, as a task of its own: a load that ends does
        not cancel it, so a token the endpoint rotated is stored, and a load that finds
        one running waits for its outcome. The binding record is not read or written."""
        grant = token.refresh_token
        if grant is None or token.expires_at - time.time() > _REFRESH_MARGIN_SECONDS:
            return token
        running = self._refreshes.get(connection_id)
        if running is None:
            running = asyncio.create_task(
                self._refreshed(connection_id, block, audience, token, grant, version)
            )
            self._refreshes[connection_id] = running
            running.add_done_callback(lambda _done: self._refreshes.pop(connection_id, None))
        outcome = await asyncio.shield(running)
        if isinstance(outcome, TokenRecord):
            return outcome
        raise ReadFailure(outcome)

    async def _refreshed(
        self,
        connection_id: UUID,
        block: Authorization,
        audience: str,
        token: TokenRecord,
        grant: SecretStr,
        version: int,
    ) -> TokenRecord | FailureCode:
        """Run one refresh to the record its loads read with, or the code they answer.
        Every write is a check-and-set over the version read, so it never replaces a
        record another replica stored and never restores one a disconnect removed."""
        try:
            async with asyncio.timeout(_REFRESH_SECONDS):
                record = await self._renewed(block, audience, token, grant)
        except Exception:  # noqa: BLE001 — any failure of the request is an outage, and its text may hold a token
            record = None
        if record is None:
            # The endpoint is unavailable: nothing is written.
            return token if token.expires_at > time.time() else "unavailable"
        try:
            if not await self._store.put_token(connection_id, record, version=version):
                # Another write came first: what is stored now is what a read uses.
                found = await self._store.get_token(connection_id)
                record = None if found is None else found[0]
        except ReadFailure as failure:
            return failure.code
        if record is None or record.expires_at <= time.time():
            return "reconnect"
        return record

    async def _renewed(
        self, block: Authorization, audience: str, token: TokenRecord, grant: SecretStr
    ) -> TokenRecord | None:
        """Present the refresh token at the reviewed token endpoint. The record to store:
        the reply's token, or, when the endpoint refuses the grant with `invalid_grant`,
        `token` expired and without its refresh token, which no later load presents
        again. None for any other reply: the endpoint is unavailable."""
        form = [
            ("grant_type", "refresh_token"),
            ("refresh_token", grant.get_secret_value()),
            ("resource", audience),
        ]
        status, body = await self._post(block, form, refusal=True)
        if status == 200:
            return _token_record(body, block, token)
        if status != 400:
            return None
        try:
            if _Refusal.model_validate_json(body).error != "invalid_grant":
                return None
        except ValidationError:
            return None
        expired = min(token.expires_at, int(time.time()))
        return token.model_copy(update={"expires_at": expired, "refresh_token": None})

    async def _post(
        self, block: Authorization, form: list[tuple[str, str]], *, refusal: bool = False
    ) -> tuple[int, bytes]:
        """One POST of a form to the block's token endpoint, with the client's
        authentication, under the address rule of the MCP client: the name is resolved
        once, the request goes to that public address on a connection opened for it
        under the endpoint's name, and a redirect is an answer, never followed. The
        status, and the body of a 200, and with `refusal` of a 400, of at most
        `_REPLY_BYTES` uncompressed bytes; no body for any other reply."""
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        if block.client_secret_file is None:
            form = [*form, ("client_id", block.client_id)]
        else:
            # HTTP Basic over the form-encoded id and secret, which every authorization
            # server accepts.
            secret = self._client_secrets[block.client_secret_file].get_secret_value()
            pair = f"{quote_plus(block.client_id)}:{quote_plus(secret)}".encode("ascii")
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
        body = urlencode(form).encode()
        url = _endpoint_url(block.token_endpoint)
        name = url.raw_host.decode("ascii")
        try:
            address = await self._resolve(name)
            if address is None:
                raise ReadFailure("unavailable")
            request = httpx.Request(
                "POST",
                url.copy_with(host=str(address)),
                headers={**headers, "Host": url.netloc.decode("ascii")},
                content=body,
                extensions={
                    # The caller's deadline ends the call, a grant's expiry or the
                    # refresh's bound; no phase outlives a grant.
                    "timeout": dict.fromkeys(
                        ("connect", "read", "write", "pool"), float(MAX_GRANT_SECONDS)
                    ),
                    "sni_hostname": name,
                },
            )
            response = await self._transport.handle_async_request(request)
            try:
                status = response.status_code
                encoding = response.headers.get("content-encoding", "identity")
                if (
                    status not in ({200, 400} if refusal else {200})
                    or encoding.strip().lower() != "identity"
                    or not isinstance(response.stream, httpx.AsyncByteStream)
                ):
                    return status, b""
                received = bytearray()
                async for chunk in response.stream:
                    if len(received) + len(chunk) > _REPLY_BYTES:
                        return status, b""
                    received.extend(chunk)
                return status, bytes(received)
            finally:
                await response.aclose()
        except AddressResolutionError as error:
            raise ReadFailure("timeout" if error.code == "timeout" else "unavailable") from None
        except (httpx.TimeoutException, TimeoutError):
            raise ReadFailure("timeout") from None
        except (httpx.HTTPError, OSError):
            raise ReadFailure("unavailable") from None
