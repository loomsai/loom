"""Transient delegated reads in the source worker."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ._syntax import MAX_METADATA_BYTES, has_cc_control
from .protocol import (
    AccountBinding,
    AccountGrant,
    CapabilityReport,
    ConnectionBinding,
    ReadBinding,
    ReadGrant,
    ReadGrantRefused,
    WatchGrant,
    verify_account_grant,
    verify_read_grant,
    verify_watch_grant,
)

FailureCode = Literal["denied", "reconnect", "overloaded", "timeout", "unavailable", "unsupported"]
CurrentAccess = Callable[[], Awaitable[None]]

_MAX_ADMITTED_CONTENT_BYTES = 8 * 1024 * 1024
# Bytes of a watch request's body, and the ids it names.
MAX_WATCH_BODY_BYTES = 524_288
MAX_WATCH_IDS = 240


class ReadFailure(Exception):
    def __init__(self, code: FailureCode, *, upstream_access: bool = False) -> None:
        super().__init__(code)
        self.code = code
        # A `denied` that is the upstream's verdict on the account's access, never this
        # worker's own refusal of a grant, a binding or a reply.
        self.upstream_access = upstream_access


class InvalidBody(Exception):
    """A request's body is not the one its grant names, or is outside a bound."""


@dataclass(frozen=True, repr=False)
class Document:
    resource_id: str
    title: str
    text: str
    revision: str | None = None
    source_link: str | None = None
    mime_type: str = "text/plain"


@dataclass(frozen=True, repr=False)
class Listing:
    """One page of an account's resources: each item's id and title, and nothing else
    of the upstream's reply."""

    items: tuple[tuple[str, str], ...]
    next_cursor: str | None
    complete: bool


@dataclass(frozen=True, repr=False)
class Watched:
    """What one watch call answers for its source: the ids of its body the server said
    changed since the source's last call, and whether the server said its resource list
    changed. `resumed` is true when this process was already watching the source before
    the call; when it is false the call started the watch, so nothing could have been
    heard and an empty `changed` says nothing about the resources."""

    watching: bool
    resumed: bool = False
    changed: tuple[str, ...] = ()
    list_changed: bool = False


class BoundReader(Protocol):
    @property
    def binding(self) -> ConnectionBinding: ...

    async def read_exact(
        self, resource_id: str, *, authorize: CurrentAccess, deadline: float
    ) -> Document: ...

    async def list_page(
        self,
        operation: Literal["list", "search"],
        query: str,
        cursor: str | None,
        *,
        authorize: CurrentAccess,
        deadline: float,
    ) -> Listing: ...

    async def capabilities(
        self, *, authorize: CurrentAccess, deadline: float
    ) -> CapabilityReport: ...

    async def watch(
        self, grant: WatchGrant, ids: tuple[str, ...], *, authorize: CurrentAccess, deadline: float
    ) -> Watched: ...


@dataclass(frozen=True, repr=False)
class WatchResult:
    request_id: UUID
    watched: Watched


class ReadBackend(Protocol):
    async def resolve(self, binding: ReadBinding | AccountBinding) -> BoundReader: ...

    async def current(self, binding: ReadBinding | AccountBinding) -> ConnectionBinding: ...


@dataclass(frozen=True, repr=False)
class ReadResult:
    request_id: UUID
    fetched_at: int
    content_sha256: str
    document: Document | None


@dataclass(frozen=True, repr=False)
class ListingResult:
    request_id: UUID
    listing: Listing


@dataclass(frozen=True, repr=False)
class CapabilitiesResult:
    request_id: UUID
    report: CapabilityReport


@dataclass(frozen=True)
class ReadLimits:
    concurrent: int
    concurrent_per_org: int
    timeout_seconds: float
    content_bytes: int
    # Upstream sessions kept open to hear change notices; 0 turns watching off.
    watch_sessions: int = 32

    def __post_init__(self) -> None:
        if (
            type(self.watch_sessions) is not int
            or not 0 <= self.watch_sessions <= 256
            or type(self.concurrent) is not int
            or type(self.concurrent_per_org) is not int
            or not 1 <= self.concurrent_per_org <= self.concurrent <= 256
            or type(self.content_bytes) is not int
            or not 1 <= self.content_bytes <= 4_000_000
            or self.concurrent * self.content_bytes > _MAX_ADMITTED_CONTENT_BYTES
            or type(self.timeout_seconds) not in (float, int)
            or not math.isfinite(self.timeout_seconds)
            or not 0 < self.timeout_seconds <= 30
        ):
            raise ValueError("invalid worker read limits")


class ReadService:
    def __init__(
        self,
        *,
        worker_id: UUID,
        issuer: str,
        verifier: Ed25519PublicKey,
        backend: ReadBackend,
        limits: ReadLimits,
    ) -> None:
        self._worker_id = worker_id
        self._issuer = issuer
        self._verifier = verifier
        self._backend = backend
        self._limits = limits
        self._total = 0
        self._by_org: dict[str, int] = {}

    @asynccontextmanager
    async def _slot(self, org: str) -> AsyncIterator[None]:
        if (
            self._total >= self._limits.concurrent
            or self._by_org.get(org, 0) >= self._limits.concurrent_per_org
        ):
            raise ReadFailure("overloaded")
        self._total += 1
        self._by_org[org] = self._by_org.get(org, 0) + 1
        try:
            yield
        finally:
            self._total -= 1
            self._by_org[org] -= 1
            if not self._by_org[org]:
                del self._by_org[org]

    @asynccontextmanager
    async def _admitted[Result](
        self,
        grant: ReadGrant | AccountGrant,
        expires_at: int,
        call: Callable[[BoundReader, CurrentAccess, float], Awaitable[Result]],
    ) -> AsyncIterator[tuple[Result, float]]:
        """Yield what `call` answers for a verified grant and its monotonic deadline,
        keeping the slot through delivery."""
        binding = grant.binding

        async def require_current() -> None:
            if time.time() >= expires_at:
                raise ReadFailure("timeout")
            current = await self._backend.current(binding)
            try:
                current.authorize(grant)
            except ReadGrantRefused:
                raise ReadFailure("denied") from None
            if time.time() >= expires_at:
                raise ReadFailure("timeout")

        try:
            deadline = asyncio.get_running_loop().time() + min(
                self._limits.timeout_seconds, expires_at - time.time()
            )
            async with self._slot(binding.org), asyncio.timeout_at(deadline):
                # The record this just fetched is current; the reader rechecks it from here.
                reader = await self._backend.resolve(binding)
                reader.binding.authorize(grant)
                try:
                    result = await call(reader, require_current, deadline)
                except ReadFailure as failure:
                    # The one check after a failed call: a refusal of current authority
                    # outranks the failure the upstream or its reply caused.
                    if failure.code != "timeout":
                        await require_current()
                    raise
                await require_current()
                yield result, deadline
        except TimeoutError:
            raise ReadFailure("timeout") from None
        except ReadGrantRefused:
            raise ReadFailure("denied") from None

    @asynccontextmanager
    async def admitted_read(
        self, token: str, operation: Literal["live", "check_access"]
    ) -> AsyncIterator[tuple[ReadResult, float]]:
        """Yield the result and its monotonic deadline, keeping the slot through delivery."""
        try:
            grant, expires_at = verify_read_grant(
                token, issuer=self._issuer, worker_id=self._worker_id, key=self._verifier
            )
            if grant.operation != operation:
                raise ReadGrantRefused("operation binding refused")
        except ReadGrantRefused:
            raise ReadFailure("denied") from None
        binding = grant.binding

        async def read(
            reader: BoundReader, authorize: CurrentAccess, deadline: float
        ) -> ReadResult:
            document = await reader.read_exact(
                binding.resource_id, authorize=authorize, deadline=deadline
            )
            fetched_at = int(time.time())
            content_sha256 = self._check_document(binding, document)
            return ReadResult(
                grant.request_id,
                fetched_at,
                content_sha256,
                document if operation == "live" else None,
            )

        async with self._admitted(grant, expires_at, read) as admitted:
            yield admitted

    @asynccontextmanager
    async def admitted_listing(self, token: str) -> AsyncIterator[tuple[ListingResult, float]]:
        """Yield one page of the account's resources and its monotonic deadline, keeping
        the slot through delivery. The grant names the operation, the query and the
        cursor; a read grant and a capabilities grant are refused."""
        grant, expires_at = self._account_grant(token)
        operation = grant.operation
        if operation == "capabilities":
            raise ReadFailure("denied")

        async def page(
            reader: BoundReader, authorize: CurrentAccess, deadline: float
        ) -> ListingResult:
            listing = await reader.list_page(
                operation, grant.query, grant.cursor, authorize=authorize, deadline=deadline
            )
            return ListingResult(grant.request_id, listing)

        async with self._admitted(grant, expires_at, page) as admitted:
            yield admitted

    @asynccontextmanager
    async def admitted_capabilities(
        self, token: str
    ) -> AsyncIterator[tuple[CapabilitiesResult, float]]:
        """Yield what the account's server offers and the monotonic deadline, keeping the
        slot through delivery. Only a capabilities grant is served: a read grant, a
        listing grant and a search grant are refused."""
        grant, expires_at = self._account_grant(token)
        if grant.operation != "capabilities":
            raise ReadFailure("denied")

        async def report(
            reader: BoundReader, authorize: CurrentAccess, deadline: float
        ) -> CapabilitiesResult:
            offered = await reader.capabilities(authorize=authorize, deadline=deadline)
            return CapabilitiesResult(grant.request_id, offered)

        async with self._admitted(grant, expires_at, report) as admitted:
            yield admitted

    async def admitted_watch(self, token: str, body: bytes) -> WatchResult:
        """Watch the resources `body` names for the grant's source and answer what the
        server said changed since the source's last call. The call holds one read slot
        and ends at its deadline, not when the caller leaves: the upstream session it
        uses is shared by every source of the connection. A request in flight at the
        deadline is awaited to its own bound."""
        try:
            grant, expires_at = verify_watch_grant(
                token, issuer=self._issuer, worker_id=self._worker_id, key=self._verifier
            )
        except ReadGrantRefused:
            raise ReadFailure("denied") from None
        ids = _watched_ids(body, grant.ids_sha256)
        binding = grant.binding

        async def require_current() -> None:
            # The session outlives the grant, so the grant's expiry is no part of this.
            current = await self._backend.current(binding)
            try:
                current.authorize(grant)
            except ReadGrantRefused:
                raise ReadFailure("denied") from None

        deadline = asyncio.get_running_loop().time() + min(
            self._limits.timeout_seconds, expires_at - time.time()
        )
        try:
            async with self._slot(binding.org):
                async with asyncio.timeout_at(deadline):
                    reader = await self._backend.resolve(binding)
                reader.binding.authorize(grant)
                # No timeout cuts this: a cancelled request would end the shared session.
                watched = await reader.watch(
                    grant, ids, authorize=require_current, deadline=deadline
                )
        except TimeoutError:
            raise ReadFailure("timeout") from None
        except ReadGrantRefused:
            raise ReadFailure("denied") from None
        return WatchResult(grant.request_id, watched)

    def _account_grant(self, token: str) -> tuple[AccountGrant, int]:
        """A verified account grant and its expiry; any other token is `denied`."""
        try:
            return verify_account_grant(
                token, issuer=self._issuer, worker_id=self._worker_id, key=self._verifier
            )
        except ReadGrantRefused:
            raise ReadFailure("denied") from None

    def _check_document(self, binding: ReadBinding, document: Document) -> str:
        if document.resource_id != binding.resource_id:
            raise ReadFailure("denied")
        metadata = (
            (document.title, MAX_METADATA_BYTES),
            (document.revision, MAX_METADATA_BYTES),
            (document.source_link, MAX_METADATA_BYTES),
            (document.mime_type, 128),
        )
        for value, limit in metadata:
            if value is not None and not _fits_utf8(value, limit):
                raise ReadFailure("unsupported")
        try:
            body = document.text.encode("utf-8")
        except UnicodeError:
            raise ReadFailure("unsupported") from None
        if not body or len(body) > self._limits.content_bytes:
            raise ReadFailure("unsupported")
        return hashlib.sha256(body).hexdigest()


def _watched_ids(body: bytes, digest: str) -> tuple[str, ...]:
    """The ids a watch body names: a JSON array of 1 to `MAX_WATCH_IDS` distinct
    strings, each an identity a read could take. The body's bytes must hash to the
    grant's digest, so only a body Loom signed for is parsed."""
    if not 2 <= len(body) <= MAX_WATCH_BODY_BYTES or not hmac.compare_digest(
        hashlib.sha256(body).hexdigest(), digest
    ):
        raise InvalidBody
    try:
        ids = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise InvalidBody from None
    if (
        type(ids) is not list
        or not 1 <= len(ids) <= MAX_WATCH_IDS
        or not all(
            type(identity) is str
            and identity
            and not has_cc_control(identity)
            and _fits_utf8(identity, MAX_METADATA_BYTES)
            for identity in ids
        )
        or len(set(ids)) != len(ids)
    ):
        raise InvalidBody
    return tuple(ids)


def _fits_utf8(value: str, maximum: int) -> bool:
    try:
        return len(value.encode("utf-8")) <= maximum
    except UnicodeError:
        return False
