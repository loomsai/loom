"""Call an approved worker without resolving an upstream connection in Loom."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from functools import partial
from typing import Annotated, Any, Literal, Protocol, Self
from uuid import UUID, uuid4

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from server.clients._http import new_client
from server.core.diagnostics import private_work
from server.knowledge.domain.mcp_identity import ResourceIdentity
from server.knowledge.domain.mcp_worker_setup import SELECTION_PARALLELISM, listing_cursor
from server.knowledge.domain.mcp_worker_source import ReaderConnection, WorkerFailure

WorkerOperation = Literal["live", "check_access"]
_PATHS: dict[WorkerOperation, str] = {"live": "/v1/live", "check_access": "/v1/check-access"}
# One call on a person's own account: the grant names a listing, a search or a
# capability report.
AccountOperation = Literal["list", "search", "capabilities"]
_LIST_PATH = "/v1/list"
_CAPABILITIES_PATH = "/v1/capabilities"
_CAPABILITIES_BYTES = 4096  # not a setting: eight closed words and a request id
_WATCH_PATH = "/v1/watch"
# What the source worker takes for one source's watch: the ids it names, and the bytes of
# the request body that carries them.
_MAX_WATCH_IDS = 240  # not a setting: the source worker's own bound
_MAX_WATCH_BODY = 524_288  # not a setting: the source worker's own bound
_ENROLLMENT_PATH = "/v1/enroll"
# not a setting: bounds the signed enrollment response and its JSON envelope
_MAX_ENROLLMENT_BODY = 8192 + 64
# A person's authorization, in the enrollment share. A start answers an address of at most
# 8,192 characters and a key id; a finish answers a status and a generation; a revocation
# answers a status and what became of the credential.
AuthorizationOperation = Literal["authorize_start", "authorize_finish", "authorize_revoke"]
_AUTHORIZATION: dict[AuthorizationOperation, tuple[str, int]] = {
    "authorize_start": ("/v1/authorize/start", 8192 + 256),
    "authorize_finish": ("/v1/authorize/finish", 256),
    "authorize_revoke": ("/v1/authorize/revoke", 256),
}
# not a setting: enrollment is a rare setup step; two in flight per worker bound its pool share
_ENROLLMENT_CAPACITY = 2
# Access checks have slots apart from live reads, so neither refuses the other here: one
# selection proof reserves its share for its whole run. The sync share holds every copy,
# check and watch call of the sync turns running at once (`copy_slots`: the copy concurrency
# times the turn concurrency) and never takes a live read's.
_PROOF_SLOTS = SELECTION_PARALLELISM  # not a setting: the checks one proof runs at once
_ACCOUNT_SLOTS = 4  # not a setting: a person's setup reads; they never take a live read's slot
# The request slots each share holds on one channel.
type _Share = Literal["live", "proof", "sync", "enroll", "account"]
# A long query and cursor of characters that JSON escapes can pass this bound.
# not a setting: the source worker's own bound on a signed grant
_MAX_GRANT_BYTES = 24_576
MAX_LISTING_ITEMS = 1000  # not a setting: the most resources the source worker lists a page
# not a setting: the fixed check-access answer (ids, a digest, a time), with margin
_MAX_CHECK_BODY = 1024
# not a setting: worker and Loom clocks count whole seconds and may differ by one.
_CLOCK_SKEW_S = 1
# not a setting: the live text limit, the worker's own `content_bytes` ceiling.
MAX_LIVE_TEXT_BYTES = 4_000_000


def live_grant_seconds(live_timeout_s: float) -> int:
    """A grant lifetime that outlasts a live read of `live_timeout_s`: the grant is
    stamped in whole seconds, which can cost up to one, and the worker's clock may be
    `_CLOCK_SKEW_S` ahead."""
    return math.ceil(live_timeout_s) + 1 + _CLOCK_SKEW_S


# Worker statuses with their own outcome; any other 5xx is unavailable, and any other
# status denied.
_STATUSES: dict[int, WorkerFailure] = {
    409: "reconnect",
    422: "unsupported",
    429: "overloaded",
    504: "timeout",
}


class WorkerReadRefused(Exception):
    def __init__(
        self, reason: WorkerFailure, *, upstream_access: bool = False, unanswered: bool = False
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        # The worker said the upstream refused the account's access to the resource; any
        # other `denied`, the worker's refusal of the grant or Loom's own, says nothing of it.
        self.upstream_access = upstream_access
        # The worker gave the request no answer: the channel's deadline passed or the
        # connection failed. A `timeout` or `unavailable` it answered (its 504 or 5xx)
        # shows the worker serving: what failed is most often one account's server.
        self.unanswered = unanswered


class _UpstreamDenial(BaseModel):
    """The worker's 403 body when the upstream refused the account's access."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    status: Literal["denied"]
    reason: Literal["upstream_access"]


# not a setting: the worker's fixed upstream-denial body, with margin
_MAX_DENIAL_BODY = 256


@dataclass(frozen=True, repr=False)
class WorkerReadScope:
    worker_id: UUID
    org: str
    namespace: str
    source_id: UUID
    selection_generation: int
    requester: str
    connection_id: UUID
    connection_generation: int
    profile_digest: str
    approval_generation: int
    resource_id: str
    source_owner: ReaderConnection
    enrollment_generation: int = 0


@dataclass(frozen=True, repr=False)
class _Issued:
    token: str
    request_id: UUID
    issued_at: int
    expires_at: int


@dataclass(frozen=True, repr=False)
class WorkerAccountScope:
    """A person's own account on an approved profile, for a call that names no source and
    no resource."""

    worker_id: UUID
    org: str
    namespace: str
    requester: str
    connection_id: UUID
    connection_generation: int
    profile_digest: str
    approval_generation: int


def _sign(
    worker_id: UUID,
    grant: dict[str, Any],
    *,
    issuer: str,
    signing_key: Ed25519PrivateKey,
    lifetime_seconds: int,
) -> _Issued:
    """`grant` with its version and a new request ID, signed for `worker_id`."""
    request_id = uuid4()
    issued_at = int(time.time())
    expires_at = issued_at + lifetime_seconds
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": f"urn:loom:source-worker:{worker_id}",
            "iat": issued_at,
            "exp": expires_at,
            "grant": {"version": 1, "request_id": str(request_id), **grant},
        },
        signing_key,
        algorithm="EdDSA",
    )
    return _Issued(token, request_id, issued_at, expires_at)


def _issue(
    scope: WorkerReadScope,
    operation: WorkerOperation,
    *,
    issuer: str,
    signing_key: Ed25519PrivateKey,
    lifetime_seconds: int,
) -> _Issued:
    binding = asdict(scope)
    # Loom rechecks these local authority generations before delivery.
    del binding["approval_generation"], binding["enrollment_generation"], binding["source_owner"]
    for field in ("worker_id", "source_id", "connection_id"):
        binding[field] = str(binding[field])
    return _sign(
        scope.worker_id,
        {"operation": operation, "binding": binding},
        issuer=issuer,
        signing_key=signing_key,
        lifetime_seconds=lifetime_seconds,
    )


def _issue_account(
    account: WorkerAccountScope,
    operation: AccountOperation,
    *,
    query: str,
    cursor: str | None,
    issuer: str,
    signing_key: Ed25519PrivateKey,
    lifetime_seconds: int,
) -> _Issued:
    """A grant for one call on `account`: the query is empty for `list` and for
    `capabilities`, which carries no cursor either. A signed grant past the source
    worker's byte bound is `unsupported` and never sent."""
    issued = _sign(
        account.worker_id,
        {
            "operation": operation,
            "binding": _account_binding(account),
            "query": query,
            "cursor": cursor,
        },
        issuer=issuer,
        signing_key=signing_key,
        lifetime_seconds=lifetime_seconds,
    )
    if len(issued.token) > _MAX_GRANT_BYTES:
        raise WorkerReadRefused("unsupported")
    return issued


def _account_binding(account: WorkerAccountScope) -> dict[str, Any]:
    binding = asdict(account)
    # Loom rechecks the approval generation itself after the reply.
    del binding["approval_generation"]
    for field in ("worker_id", "connection_id"):
        binding[field] = str(binding[field])
    return binding


def _issue_watch(
    account: WorkerAccountScope,
    *,
    source_id: UUID,
    selection_generation: int,
    lease_seconds: int,
    body: bytes,
    issuer: str,
    signing_key: Ed25519PrivateKey,
    lifetime_seconds: int,
) -> _Issued:
    """A grant to watch one registration's selection on `account` for `lease_seconds`.
    The ids travel as the request's `body`, whose digest the grant signs."""
    return _sign(
        account.worker_id,
        {
            "operation": "watch",
            "binding": _account_binding(account),
            "source_id": str(source_id),
            "selection_generation": selection_generation,
            "lease_seconds": lease_seconds,
            "ids_sha256": hashlib.sha256(body).hexdigest(),
        },
        issuer=issuer,
        signing_key=signing_key,
        lifetime_seconds=lifetime_seconds,
    )


class WorkerDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    resource_id: Annotated[str, StringConstraints(min_length=1, max_length=2048)] = Field(
        repr=False
    )
    title: Annotated[str, StringConstraints(max_length=4096)] = Field(repr=False)
    text: str = Field(repr=False)
    revision: Annotated[str, StringConstraints(max_length=2048)] | None = Field(repr=False)
    source_link: Annotated[str, StringConstraints(max_length=2048)] | None = Field(repr=False)
    mime_type: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class WorkerReading(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    status: Literal["ok"]
    request_id: UUID
    fetched_at: int
    content_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = Field(repr=False)
    document: WorkerDocument = Field(repr=False)


class WorkerAccess(BaseModel):
    """A check-access answer: the digest of the bytes the worker read, never the bytes."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    status: Literal["ok"]
    request_id: UUID
    fetched_at: int
    content_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = Field(repr=False)
    document: None


def _selectable(value: str) -> str:
    """An id a selection can name: `ResourceIdentity`'s rule."""
    return ResourceIdentity(type="resource", id=value).id


class WorkerListedResource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    id: Annotated[str, AfterValidator(_selectable)] = Field(repr=False)
    title: Annotated[str, StringConstraints(max_length=4096)] = Field(repr=False)


class WorkerListing(BaseModel):
    """One page of an account's resources, as the source worker answers it: ids and
    titles, and nothing else of the upstream's reply."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    status: Literal["ok"]
    request_id: UUID
    items: Annotated[list[WorkerListedResource], Field(max_length=MAX_LISTING_ITEMS)] = Field(
        repr=False
    )
    next_cursor: Annotated[str, AfterValidator(listing_cursor)] | None = Field(repr=False)
    complete: bool

    @model_validator(mode="after")
    def _complete_ends_the_listing(self) -> Self:
        if self.complete and self.next_cursor is not None:
            raise ValueError("a complete page has no next page")
        return self


type _Offered = Literal["supported", "unsupported"]


class WorkerCapabilityWords(BaseModel):
    """A closed word a key. No server proves that a resource is gone or says who may
    see a document, and no listing promises to be everything: a reply that claims one
    fails here."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    listing: _Offered
    search: _Offered
    revisions: _Offered
    removal_evidence: Literal["unsupported"]
    subscriptions: _Offered
    list_changes: _Offered
    complete_enumeration: Literal["unknown", "unsupported"]
    document_permissions: Literal["unsupported"]

    @model_validator(mode="after")
    def _enumeration_follows_listing(self) -> Self:
        if (self.complete_enumeration == "unknown") != (self.listing == "supported"):
            raise ValueError("a listing's completeness is unknown, and nothing else's is")
        return self


class WorkerCapabilities(BaseModel):
    """What the server behind an account supports, as the source worker answers it."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    status: Literal["ok"]
    request_id: UUID
    capabilities: WorkerCapabilityWords


class WorkerWatch(BaseModel):
    """What the source worker heard for one registration since its last answered call:
    the selected ids the server named, and whether it said its resource list changed.
    A hint to read early: it confirms no access and proves no change or removal. A
    worker that does not watch names nothing; a reply that does is `unsupported`."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    status: Literal["ok"]
    request_id: UUID
    watching: bool
    # Whether the worker process was already watching the registration before the call.
    resumed: bool
    changed: Annotated[
        list[Annotated[str, AfterValidator(_selectable)]], Field(max_length=_MAX_WATCH_IDS)
    ] = Field(repr=False)
    list_changed: bool

    @model_validator(mode="after")
    def _names_nothing_unless_watching(self) -> Self:
        if not self.watching and (self.resumed or self.changed or self.list_changed):
            raise ValueError("a worker that does not watch names nothing")
        return self


class ProofCheck(Protocol):
    """A selection proof's access check, as `WorkerReadChannel.selection_proof` yields it."""

    async def __call__(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerAccess: ...


async def _upstream_denial(response: httpx.Response) -> bool:
    """Whether a 403 carries the worker's upstream-denial body, read whole and bounded; a
    worker that sends none, or anything else, answers a plain denial."""
    if (
        response.headers.get("content-encoding", "identity") != "identity"
        or response.headers.get("content-type", "").partition(";")[0] != "application/json"
    ):
        return False
    data = bytearray()
    async for chunk in response.aiter_raw():
        if len(data) + len(chunk) > _MAX_DENIAL_BODY:
            return False
        data.extend(chunk)
    try:
        _UpstreamDenial.model_validate_json(data)
    except ValidationError:
        return False
    return True


def _answers(reading: WorkerReading | WorkerAccess, issued: _Issued) -> None:
    if reading.request_id != issued.request_id or not (
        issued.issued_at - _CLOCK_SKEW_S <= reading.fetched_at < issued.expires_at
    ):
        raise WorkerReadRefused("denied")


def _account_reply[Reply: (WorkerListing, WorkerCapabilities, WorkerWatch)](
    model: type[Reply], payload: bytearray, issued: _Issued
) -> Reply:
    """An account call's reply that Loom can show whole. A page with a row a selection
    cannot name or a text field, a capability report with a word its key can never hold,
    a watch answer that names a change while not watching, and any unknown or missing
    field are `unsupported`, so nothing is dropped unseen and no part is answered. A
    reply bound to another request is `denied`."""
    try:
        reply = model.model_validate_json(payload)
    except ValidationError:
        raise WorkerReadRefused("unsupported") from None
    if reply.request_id != issued.request_id:
        raise WorkerReadRefused("denied")
    return reply


def _validate_access(payload: bytearray, issued: _Issued) -> WorkerAccess:
    try:
        access = WorkerAccess.model_validate_json(payload)
    except ValidationError:
        raise WorkerReadRefused("denied") from None
    _answers(access, issued)
    return access


def _validate_reading(payload: bytearray, scope: WorkerReadScope, issued: _Issued) -> WorkerReading:
    try:
        reading = WorkerReading.model_validate_json(payload)
        _answers(reading, issued)
        if reading.document.resource_id != scope.resource_id:
            raise WorkerReadRefused("denied")
        content = reading.document.text.encode("utf-8")
        digest = hashlib.sha256(content).hexdigest()
        if digest != reading.content_sha256:
            raise WorkerReadRefused("denied")
        # The worker answers an empty document as unsupported; one that arrives is too.
        if not content or len(content) > MAX_LIVE_TEXT_BYTES:
            raise WorkerReadRefused("unsupported")
        return reading
    except (ValidationError, UnicodeError):
        raise WorkerReadRefused("denied") from None


class WorkerReadChannel:
    def __init__(
        self,
        *,
        worker_id: UUID,
        origin: str,
        tls: ssl.SSLContext,
        issuer: str,
        signing_key: Ed25519PrivateKey,
        grant_seconds: int,
        max_response_bytes: int,
        max_inflight: int = 8,
        copy_slots: int = 1,
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        url = httpx.URL(origin)
        if (
            not origin.isascii()
            or url.scheme != "https"
            or not url.host
            or url.userinfo
            or url.raw_path != b"/"
            or url.fragment
        ):
            raise ValueError("worker must have an approved TLS origin")
        if tls.verify_mode != ssl.CERT_REQUIRED or not tls.check_hostname:
            raise ValueError("worker channel TLS verification is required")
        self._worker_id = worker_id
        self._origin = url
        self._issuer = issuer
        self._key = signing_key
        self._seconds = grant_seconds
        self._maximum = max_response_bytes
        self._slots: dict[_Share, int] = {
            "live": max_inflight,
            "proof": _PROOF_SLOTS,
            "sync": copy_slots,
            "enroll": _ENROLLMENT_CAPACITY,
            "account": _ACCOUNT_SLOTS,
        }
        self._busy: dict[_Share, int] = dict.fromkeys(self._slots, 0)
        self._proving = False
        self._client = new_client(
            trust_env=False,
            follow_redirects=False,
            transport=_transport,
            timeout=grant_seconds,
            verify=tls,
            limits=httpx.Limits(
                max_connections=sum(self._slots.values()),
                max_keepalive_connections=max_inflight,
            ),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _post(
        self, path: str, token: str, *, maximum: int, body: bytes | None = None
    ) -> bytearray:
        """Send `token` to `path`, with `body` as JSON when the route takes one."""
        url = self._origin.copy_with(path=path)
        headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        data = bytearray()
        async with self._client.stream("POST", url, headers=headers, content=body) as response:
            if response.status_code == 403:
                raise WorkerReadRefused("denied", upstream_access=await _upstream_denial(response))
            if response.status_code != 200:
                # A server error is the worker or its proxy failing, not a refusal.
                other: WorkerFailure = "unavailable" if response.status_code >= 500 else "denied"
                raise WorkerReadRefused(_STATUSES.get(response.status_code, other))
            if (
                response.headers.get("content-encoding", "identity") != "identity"
                or response.headers.get("content-type", "").partition(";")[0] != "application/json"
            ):
                raise WorkerReadRefused("denied")
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > maximum:
                    raise WorkerReadRefused("unsupported")
                data.extend(chunk)
        return data

    async def _setup_post(
        self, worker_id: UUID, token: str, path: str, *, maximum: int, body: bytes | None = None
    ) -> bytearray:
        """Send a setup grant in the enrollment share, under the channel's time bound."""
        if worker_id != self._worker_id or not token.isascii() or not 1 <= len(token) <= 8192:
            raise WorkerReadRefused("denied")
        try:
            with self._slot("enroll"), private_work():
                async with asyncio.timeout(self._seconds):
                    return await self._post(path, token, maximum=maximum, body=body)
        except (TimeoutError, httpx.TimeoutException):
            raise WorkerReadRefused("timeout", unanswered=True) from None
        except httpx.HTTPError:
            raise WorkerReadRefused("unavailable", unanswered=True) from None

    async def request_enrollment(self, worker_id: UUID, token: str) -> bytearray:
        """Send an enrollment grant; its own small pool share keeps live reads unblocked."""
        return await self._setup_post(
            worker_id, token, _ENROLLMENT_PATH, maximum=_MAX_ENROLLMENT_BODY, body=b"{}"
        )

    async def request_authorization(
        self, worker_id: UUID, operation: AuthorizationOperation, token: str
    ) -> bytearray:
        """Send a grant that starts, finishes or revokes a person's authorization. The
        grant holds everything the worker needs, so the request has no body; it takes an
        enrollment slot, the same rare setup step."""
        path, maximum = _AUTHORIZATION[operation]
        return await self._setup_post(worker_id, token, path, maximum=maximum)

    @contextmanager
    def _slot(self, share: _Share) -> Iterator[None]:
        """Hold one of `share`'s slots, or refuse `overloaded` when they are all taken."""
        if self._busy[share] >= self._slots[share]:
            raise WorkerReadRefused("overloaded")
        self._busy[share] += 1
        try:
            yield
        finally:
            self._busy[share] -= 1

    async def run(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerReading:
        """Read `scope`'s resource live. The caller resolved `scope` just before this call;
        `require_current` checks it again after the worker's reply."""
        return await self._exchange(
            scope,
            "live",
            "live",
            require_current,
            lambda payload, issued: _validate_reading(payload, scope, issued),
        )

    async def copy(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerReading:
        """Read `scope`'s resource for its stored copy, in the sync share. The caller resolved
        `scope` just before this call; `require_current` checks it again after the reply."""
        return await self._exchange(
            scope,
            "live",
            "sync",
            require_current,
            lambda payload, issued: _validate_reading(payload, scope, issued),
        )

    async def check_access(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerAccess:
        """Confirm the requester's current upstream access to `scope`'s stored copy, without
        its content. `require_current` checks `scope` before the request and after the reply."""
        return await self._exchange(
            scope, "check_access", "sync", require_current, _validate_access, check_first=True
        )

    @asynccontextmanager
    async def selection_proof(self) -> AsyncIterator[ProofCheck]:
        """Reserve the proof share for one selection proof's whole run, or refuse it before
        any check is sent, so a proof never fails partway for capacity. The yielded check
        works as `check_access` does, in that share."""
        if self._proving:
            raise WorkerReadRefused("overloaded")
        self._proving = True
        try:
            yield self._proof_check
        finally:
            self._proving = False

    async def _proof_check(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerAccess:
        return await self._exchange(
            scope, "check_access", "proof", require_current, _validate_access, check_first=True
        )

    async def resources(
        self,
        account: WorkerAccountScope,
        *,
        query: str,
        cursor: str | None,
        require_current: Callable[[], Awaitable[WorkerAccountScope]],
    ) -> WorkerListing:
        """One page of `account`'s resources: the upstream's own listing for an empty
        `query`, else a search through the profile's mapping. The caller resolved
        `account` just before this call; `require_current` checks it again after the
        worker's reply."""
        return await self._account_exchange(
            account,
            "search" if query else "list",
            _LIST_PATH,
            partial(_account_reply, WorkerListing),
            require_current,
            query=query,
            cursor=cursor,
        )

    async def capabilities(
        self,
        account: WorkerAccountScope,
        *,
        require_current: Callable[[], Awaitable[WorkerAccountScope]],
    ) -> WorkerCapabilities:
        """What the server behind `account` supports, which the source worker reads from
        what the server advertises and the profile maps. It takes one of the account
        share's slots, as a listing does. The caller resolved `account` just before this
        call; `require_current` checks it again after the worker's reply."""
        return await self._account_exchange(
            account,
            "capabilities",
            _CAPABILITIES_PATH,
            partial(_account_reply, WorkerCapabilities),
            require_current,
            maximum=_CAPABILITIES_BYTES,
        )

    async def watch(
        self,
        account: WorkerAccountScope,
        *,
        source_id: UUID,
        selection_generation: int,
        ids: tuple[str, ...],
        lease_seconds: int,
        require_current: Callable[[], Awaitable[WorkerAccountScope]],
    ) -> WorkerWatch:
        """Ask which of `ids`, one registration's selection, the server behind `account`
        named as changed since the registration's last answered call, and have the
        source worker watch them for `lease_seconds`. The ids are the request's body,
        one JSON array, whose digest the grant signs. The call takes one of the sync
        share's slots, as a turn's copies and checks do, so a pass never has more
        requests in flight at a worker than its copies may. A selection the source
        worker would refuse for its count or its bytes is `unsupported` and never sent.
        The caller resolved `account` just before this call; `require_current` checks
        it again after the worker's reply."""
        body = json.dumps(list(ids), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if not 1 <= len(ids) <= _MAX_WATCH_IDS or len(body) > _MAX_WATCH_BODY:
            raise WorkerReadRefused("unsupported")

        def issue() -> _Issued:
            return _issue_watch(
                account,
                source_id=source_id,
                selection_generation=selection_generation,
                lease_seconds=lease_seconds,
                body=body,
                issuer=self._issuer,
                signing_key=self._key,
                # The worker ends the call at this grant's expiry on its own clock, which
                # may be `_CLOCK_SKEW_S` behind Loom's. The grant ends that and one second
                # more before the channel's deadline, so the worker's `timeout` for a
                # slow server arrives as an answer.
                lifetime_seconds=self._seconds - 1 - _CLOCK_SKEW_S,
            )

        async def unchanged() -> bool:
            return await require_current() == account

        return await self._granted(
            "sync",
            account.worker_id,
            issue,
            _WATCH_PATH,
            self._maximum,
            partial(_account_reply, WorkerWatch),
            unchanged,
            body=body,
        )

    async def _account_exchange[T](
        self,
        account: WorkerAccountScope,
        operation: AccountOperation,
        path: str,
        validate: Callable[[bytearray, _Issued], T],
        require_current: Callable[[], Awaitable[WorkerAccountScope]],
        *,
        query: str = "",
        cursor: str | None = None,
        maximum: int | None = None,
    ) -> T:
        """A call that reads a person's own account, in the account share: the grant names
        the account and no source, and the request has no body. The reply is read under
        `maximum` bytes, the channel's response ceiling when none is given."""

        def issue() -> _Issued:
            return _issue_account(
                account,
                operation,
                query=query,
                cursor=cursor,
                issuer=self._issuer,
                signing_key=self._key,
                lifetime_seconds=self._seconds,
            )

        async def unchanged() -> bool:
            return await require_current() == account

        return await self._granted(
            "account",
            account.worker_id,
            issue,
            path,
            self._maximum if maximum is None else maximum,
            validate,
            unchanged,
        )

    async def _exchange[T](
        self,
        scope: WorkerReadScope,
        operation: WorkerOperation,
        share: _Share,
        require_current: Callable[[], Awaitable[WorkerReadScope]],
        validate: Callable[[bytearray, _Issued], T],
        *,
        check_first: bool = False,
    ) -> T:
        def issue() -> _Issued:
            return _issue(
                scope,
                operation,
                issuer=self._issuer,
                signing_key=self._key,
                lifetime_seconds=self._seconds,
            )

        async def unchanged() -> bool:
            return await require_current() == scope

        maximum = self._maximum if operation == "live" else _MAX_CHECK_BODY
        return await self._granted(
            share,
            scope.worker_id,
            issue,
            _PATHS[operation],
            maximum,
            validate,
            unchanged,
            check_first=check_first,
        )

    async def _granted[T](
        self,
        share: _Share,
        worker_id: UUID,
        issue: Callable[[], _Issued],
        path: str,
        maximum: int,
        validate: Callable[[bytearray, _Issued], T],
        unchanged: Callable[[], Awaitable[bool]],
        *,
        check_first: bool = False,
        body: bytes | None = None,
    ) -> T:
        """One grant sent in one of `share`'s slots under the channel's deadline, with
        `body` when its route takes one: the reply is validated, then `unchanged` must
        still find the authority the grant was issued for (before the request too, with
        `check_first`), inside the grant's life."""
        try:
            with self._slot(share), private_work():
                async with asyncio.timeout(self._seconds):
                    if worker_id != self._worker_id or (check_first and not await unchanged()):
                        raise WorkerReadRefused("denied")
                    issued = issue()
                    payload = await self._post(path, issued.token, maximum=maximum, body=body)
                    reading = validate(payload, issued)
                    if not await unchanged():
                        raise WorkerReadRefused("denied")
                    if time.time() >= issued.expires_at:
                        raise WorkerReadRefused("timeout")
                    return reading
        except (TimeoutError, httpx.TimeoutException):
            raise WorkerReadRefused("timeout", unanswered=True) from None
        except httpx.HTTPError:
            raise WorkerReadRefused("unavailable", unanswered=True) from None
