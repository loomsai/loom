"""Read connections from a worker-owned KV v2 secret mount, and write the ones a person
authorizes: a binding record created once, revoked when the person disconnects, and a
token record beside it."""

from __future__ import annotations

import asyncio
import json
import math
import re
import ssl
import time
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, ValidationError

from ._syntax import MAX_TOKEN_CHARS, https_origin, visible_ascii
from .protocol import ConnectionBinding
from .read_service import ReadFailure

_RESPONSE_BYTES = 32_768
# The scope string of a token record, which bounds a profile's reviewed scopes joined.
MAX_SCOPE_CHARS = 2048


def _realm(value: str) -> str:
    if not visible_ascii(value, 255):
        raise ValueError("invalid resource realm")
    return value


# The upstream tenant or workspace an account reads, as the operator names it.
_Realm = Annotated[str, AfterValidator(_realm)]


class CredentialRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    binding: ConnectionBinding
    state: Literal["active", "revoked"]
    # An `oauth` record holds no token: its token record is beside it, under `/token`.
    auth: Literal["anonymous", "bearer", "oauth"]
    audience: Annotated[str, Field(min_length=1, max_length=2048)] | None = None
    token: SecretStr | None = None
    expires_at: Annotated[int, Field(ge=1, le=2**63 - 1)] | None = None
    # Two records share a realm only when one resource ID names one upstream object for both.
    resource_realm: _Realm | None = None


def _token(value: SecretStr) -> SecretStr:
    if not visible_ascii(value.get_secret_value(), MAX_TOKEN_CHARS):
        raise ValueError("invalid token")
    return value


_Token = Annotated[SecretStr, AfterValidator(_token)]


class TokenRecord(BaseModel):
    """The token of an `oauth` connection."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    access_token: _Token
    expires_at: Annotated[int, Field(ge=1, le=2**63 - 1)]
    refresh_token: _Token | None = None
    scope: Annotated[str, Field(max_length=MAX_SCOPE_CHARS)] = ""


def _oauth_binding(record: CredentialRecord) -> bool:
    """Whether an `oauth` record names its audience and holds no token of its own."""
    return record.audience is not None and record.token is None and record.expires_at is None


class _Metadata(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    version: Annotated[int, Field(ge=1, le=2**63 - 1)]
    destroyed: bool
    deletion_time: str


class _Data[Record: BaseModel](BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    data: Record
    metadata: _Metadata


class _Reply[Record: BaseModel](BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    data: _Data[Record]


class _Removed(BaseModel):
    """What the mount answers, with a 404, for a path whose current version is deleted
    or destroyed: no record, and the version's metadata."""

    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    data: None
    metadata: _Metadata


class _RemovedReply(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    data: _Removed


def _deleted(deletion_time: str) -> bool:
    """Whether a KV v2 version's deletion time has passed. Automatic version deletion
    gives every live version a future time. A time without a zone, or one that cannot be
    read, is a malformed backend reply and answers unavailable."""
    if not deletion_time:
        return False
    try:
        when = datetime.fromisoformat(deletion_time)
    except ValueError:
        raise ReadFailure("unavailable") from None
    if when.tzinfo is None:
        raise ReadFailure("unavailable")
    return when.timestamp() <= time.time()


def _stored(value: object) -> str:
    """A secret or an id of a record as the mount stores it."""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError("unsupported record value")


class VaultCredentialStore:
    def __init__(
        self,
        *,
        origin: str,
        mount: str,
        worker_id: UUID,
        token: Callable[[], SecretStr],
        timeout_seconds: float,
        tls: ssl.SSLContext | None = None,
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not https_origin(origin) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", mount):
            raise ValueError("invalid credential backend origin or mount")
        target = httpx.URL(origin)
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 10:
            raise ValueError("invalid credential backend deadline")
        if tls is not None and (tls.verify_mode != ssl.CERT_REQUIRED or not tls.check_hostname):
            raise ValueError("credential backend TLS verification is required")
        # Every request, read or write, is under the worker's own id.
        self._url = target.copy_with(path=f"/v1/{mount}/data/{worker_id}/")
        self._metadata_url = target.copy_with(path=f"/v1/{mount}/metadata/{worker_id}/")
        self._worker_id = worker_id
        self._timeout_seconds = timeout_seconds
        self._token = token
        self._client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            verify=tls or True,
            transport=_transport,
            timeout=httpx.Timeout(timeout_seconds),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _record_url(self, connection_id: UUID, *, token: bool = False) -> httpx.URL:
        suffix = "/token" if token else ""
        return self._url.copy_with(path=f"{self._url.path}{connection_id}{suffix}")

    async def _request(
        self, method: str, url: httpx.URL, body: bytes | None = None
    ) -> tuple[int, bytearray]:
        """One request with the worker's own token: its status, and the body of a read
        that answered 200 or 404. No redirect is followed."""
        try:
            token = self._token().get_secret_value()
        except OSError:
            raise ReadFailure("unavailable") from None
        if not visible_ascii(token, MAX_TOKEN_CHARS):
            raise ReadFailure("unavailable")
        headers = {
            "X-Vault-Token": token,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        output = bytearray()
        try:
            # httpx times each phase; this bounds the whole request, trickled replies included.
            async with (
                asyncio.timeout(self._timeout_seconds),
                self._client.stream(method, url, headers=headers, content=body) as response,
            ):
                status = response.status_code
                # Only a read's 200, and its 404 for a removed version, have a body the
                # worker uses.
                if method != "GET" or status not in {200, 404}:
                    return status, output
                readable = response.headers.get("content-encoding", "identity") == "identity"
                if readable:
                    async for chunk in response.aiter_raw():
                        if len(output) + len(chunk) > _RESPONSE_BYTES:
                            readable = False
                            break
                        output.extend(chunk)
                if not readable:
                    # A 404 whose body cannot be read still says the path holds no record.
                    if status == 404:
                        return status, bytearray()
                    raise ReadFailure("unavailable")
        except (httpx.TimeoutException, TimeoutError):
            raise ReadFailure("timeout") from None
        except httpx.HTTPError:
            raise ReadFailure("unavailable") from None
        return status, output

    async def _read[Record: BaseModel](
        self, url: httpx.URL, reply: type[_Reply[Record]]
    ) -> tuple[Record | None, _Metadata] | None:
        """The record at a path and its version's metadata, with no record for a version
        the mount no longer serves; None for a missing path."""
        status, payload = await self._request("GET", url)
        if status == 404:
            try:
                return None, _RemovedReply.model_validate_json(payload).data.metadata
            except ValidationError:
                # A 404 that names no version: the path holds none.
                return None
        # A 401 or 403 refuses the worker's own Vault token or policy: a
        # worker-wide fault, never a decision about this connection.
        if status != 200:
            raise ReadFailure("unavailable")
        try:
            envelope = reply.model_validate_json(payload).data
        except ValidationError:
            raise ReadFailure("unavailable") from None
        return envelope.data, envelope.metadata

    async def _write(self, url: httpx.URL, record: BaseModel, *, version: int) -> bool:
        """Write a record's next version under a check-and-set on `version`, 0 for a path
        that holds none. False when the mount refused the check-and-set, and so wrote
        nothing."""
        body = json.dumps(
            {"options": {"cas": version}, "data": record.model_dump(exclude_none=True)},
            default=_stored,
            allow_nan=False,
        ).encode()
        status, _ = await self._request("POST", url, body)
        if status in {200, 204}:
            return True
        if status == 400:
            return False
        raise ReadFailure("unavailable")

    async def get(self, connection_id: UUID) -> CredentialRecord:
        found = await self._read(self._record_url(connection_id), _Reply[CredentialRecord])
        record, metadata = found or (None, None)
        if record is None or metadata is None:
            raise ReadFailure("reconnect")
        if (
            record.binding.worker_id != self._worker_id
            or record.binding.connection_id != connection_id
            or record.binding.generation != metadata.version
        ):
            raise ReadFailure("denied")
        if record.state != "active":
            raise ReadFailure("denied")
        # Vault answers 404 (reconnect) once a version is deleted; a clock ahead of Vault's
        # sees the same deletion first and answers the same.
        if metadata.destroyed or _deleted(metadata.deletion_time):
            raise ReadFailure("reconnect")
        if record.auth == "oauth":
            if not _oauth_binding(record):
                raise ReadFailure("denied")
        elif record.auth == "anonymous":
            attributes = (record.token, record.audience, record.expires_at)
            if any(value is not None for value in attributes):
                raise ReadFailure("denied")
        elif (
            record.token is None
            or not visible_ascii(record.token.get_secret_value(), MAX_TOKEN_CHARS)
            or record.audience is None
            or record.expires_at is None
            or record.expires_at <= time.time()
        ):
            raise ReadFailure("reconnect")
        return record

    async def create_binding(self, record: CredentialRecord) -> bool:
        """Create the binding record of a connection a person authorized. False when the
        path already holds a record, of any binding, which is left as it was. After an
        attempt that timed out or got no answer, that record may be the caller's own."""
        binding = record.binding
        if (
            record.auth != "oauth"
            or record.state != "active"
            or binding.generation != 1
            or binding.worker_id != self._worker_id
            or not _oauth_binding(record)
        ):
            raise ValueError("not a first oauth binding of this worker")
        return await self._write(self._record_url(binding.connection_id), record, version=0)

    async def get_token(self, connection_id: UUID) -> tuple[TokenRecord | None, int] | None:
        """A connection's token record and its version. None for a path that holds no
        version. No record, with the version's number, for a deleted or destroyed version:
        a caller replaces it with `put_token(version=<that number>)`, a check-and-set, so
        of two callers recovering it at once one is refused. It never recovers with
        `delete_token`, whose delete carries no check and removes a record another caller
        wrote since."""
        found = await self._read(self._record_url(connection_id, token=True), _Reply[TokenRecord])
        if found is None:
            return None
        record, metadata = found
        if record is None or metadata.destroyed or _deleted(metadata.deletion_time):
            return None, metadata.version
        return record, metadata.version

    async def put_token(self, connection_id: UUID, token: TokenRecord, *, version: int) -> bool:
        """Write a token record over the version the caller read: 0 for a path that holds
        none, and the number `get_token` named for a live, deleted or destroyed version.
        False when another write or a `delete_token` came first: the stored record, if
        any, is not this call's. After an attempt that timed out or got no answer it may
        be that attempt's."""
        if type(version) is not int or version < 0:
            raise ValueError("invalid token record version")
        url = self._record_url(connection_id, token=True)
        return await self._write(url, token, version=version)

    async def delete_token(self, connection_id: UUID) -> None:
        """Remove every version of a connection's token record."""
        path = f"{self._metadata_url.path}{connection_id}/token"
        status, _ = await self._request("DELETE", self._metadata_url.copy_with(path=path))
        if status not in {204, 404}:
            raise ReadFailure("unavailable")

    async def _binding(self, connection_id: UUID) -> tuple[CredentialRecord, int] | None:
        """The record at a connection's path and its version, whatever its state, binding
        or generation; None for a path that holds no record the mount still serves."""
        found = await self._read(self._record_url(connection_id), _Reply[CredentialRecord])
        if found is None:
            return None
        record, metadata = found
        if record is None or metadata.destroyed or _deleted(metadata.deletion_time):
            return None
        return record, metadata.version

    async def read_binding(self, connection_id: UUID) -> CredentialRecord | None:
        """The record at a connection's path, whatever its state, binding or generation;
        None for a path that holds none. It serves no credential: `get` is the read that
        checks a record before a read uses it."""
        found = await self._binding(connection_id)
        return None if found is None else found[0]

    async def mark_revoked(self, connection_id: UUID) -> bool:
        """Revoke the binding record of a connection a person authorized. False for a
        missing record and for one that is not `oauth`, which is left as it was."""
        for _attempt in range(2):
            found = await self._binding(connection_id)
            if found is None or found[0].auth != "oauth":
                return False
            record, version = found
            if record.state == "revoked":
                return True
            revoked = record.model_copy(update={"state": "revoked"})
            # Replaces only the version read: after a write that came between, read again.
            if await self._write(self._record_url(connection_id), revoked, version=version):
                return True
        raise ReadFailure("unavailable")
