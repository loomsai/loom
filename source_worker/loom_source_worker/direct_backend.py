"""A worker backend for operator-approved direct MCP accounts."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from ._syntax import MAX_METADATA_BYTES, https_origin, visible_ascii
from .credential_store import MAX_SCOPE_CHARS, CredentialRecord, TokenRecord, _realm
from .mcp_client import (
    ErrorCode,
    MCPBearer,
    MCPSourceClient,
    MCPSourceConfig,
    MCPSourceError,
    _endpoint_url,
)
from .protocol import (
    AccountBinding,
    CapabilityReport,
    ConnectionBinding,
    ReadBinding,
    WatchGrant,
)
from .read_service import (
    BoundReader,
    CurrentAccess,
    Document,
    FailureCode,
    Listing,
    ReadFailure,
    Watched,
)
from .watch import Notice, WatchRegistry

# The MCP client codes a caller can act on; every other code reads as unsupported.
_FAILURES: dict[ErrorCode, FailureCode] = {
    "denied": "denied",
    "reconnect": "reconnect",
    "session_ended": "unavailable",
    "unavailable": "unavailable",
    "timeout": "timeout",
}
# A credential check's refusal, carried through the client unchanged.
_CHECK_CODES: dict[FailureCode, ErrorCode] = {
    "denied": "denied",
    "reconnect": "reconnect",
    "timeout": "timeout",
    "unavailable": "unavailable",
}


_SCOPE = re.compile(r"[\x21\x23-\x5B\x5D-\x7E]{1,255}")
_CLIENT_SECRET_FILE = re.compile(r"client-[a-z0-9][a-z0-9-]{0,54}")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})


def _endpoint(value: str) -> bool:
    """Whether value is an `https` URL spelled as a profile's MCP endpoint must be."""
    try:
        _endpoint_url(value)
    except MCPSourceError:
        return False
    return True


def _loopback(value: str) -> bool:
    """Whether value is an `http` URL under the endpoint spelling whose host is written
    exactly as one of the loopback names: the redirect address of a local install."""
    try:
        _endpoint_url(value, scheme="http")
    except MCPSourceError:
        return False
    authority = urlsplit(value).netloc
    host, colon, port = authority.rpartition(":")
    ported = bool(colon) and port.isascii() and port.isdecimal()
    return (host if ported else authority) in _LOOPBACK_HOSTS


@dataclass(frozen=True, repr=False)
class Authorization:
    """What a person's own authorization of an account uses, as the operator reviewed it.
    The worker calls only the token endpoint; the person's browser opens the other."""

    authorization_endpoint: str
    token_endpoint: str
    client_id: str
    redirect_uri: str
    # An empty list sends no scope.
    scopes: tuple[str, ...] = ()
    # A file name in the worker's credentials directory, never a path; none for a
    # public client.
    client_secret_file: str | None = None
    # The realm of every account authorized through the profile.
    resource_realm: str | None = None

    def __post_init__(self) -> None:
        scopes, secret_file = self.scopes, self.client_secret_file
        if (
            not _endpoint(self.authorization_endpoint)
            or not _endpoint(self.token_endpoint)
            or not visible_ascii(self.client_id, 255)
            or not (_endpoint(self.redirect_uri) or _loopback(self.redirect_uri))
            or len(scopes) > 32
            # A token reply may name them all, and the token record stores that string.
            or len(" ".join(scopes)) > MAX_SCOPE_CHARS
            or len(set(scopes)) != len(scopes)
            or not all(_SCOPE.fullmatch(scope) for scope in scopes)
            or (secret_file is not None and not _CLIENT_SECRET_FILE.fullmatch(secret_file))
        ):
            raise ValueError("invalid authorization block")
        if self.resource_realm is not None:
            _realm(self.resource_realm)


@dataclass(frozen=True, repr=False)
class ApprovedProfile:
    config: MCPSourceConfig
    organizations: tuple[str, ...]
    link_origins: tuple[str, ...] = ()
    authorization: Authorization | None = None

    def __post_init__(self) -> None:
        organizations, origins = self.organizations, self.link_origins
        # The audience of an authorized account is the profile's: the block has no copy.
        if self.authorization is not None and self.config.bearer_audience is None:
            raise ValueError("an authorization block needs a bearer audience")
        if (
            not 1 <= len(organizations) <= 256
            or len(set(organizations)) != len(organizations)
            or not all(visible_ascii(org, 255) for org in organizations)
        ):
            raise ValueError("invalid approved organizations")
        if (
            len(origins) > 32
            or len(set(origins)) != len(origins)
            or not all(https_origin(origin) for origin in origins)
        ):
            raise ValueError("invalid approved link origin")

    @property
    def digest(self) -> str:
        fields = asdict(self)
        # An absent block is not hashed: a profile without one has the digest its
        # records and approvals are bound to, whatever build computes it.
        if self.authorization is None:
            del fields["authorization"]
        if self.config.search is None:
            del fields["config"]["search"]
        payload = json.dumps(
            fields, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        return hashlib.sha256(payload).hexdigest()


def _link_origin(value: str) -> str | None:
    if not visible_ascii(value, MAX_METADATA_BYTES):
        return None
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return None
    if url.scheme != "https" or not url.host or url.userinfo:
        return None
    return str(url.copy_with(path="/", query=None, fragment=None)).removesuffix("/")


class CredentialStore(Protocol):
    async def get(self, connection_id: UUID) -> CredentialRecord: ...

    async def get_token(self, connection_id: UUID) -> tuple[TokenRecord | None, int] | None: ...


class TokenRefresh(Protocol):
    """Answers the token record a load goes on with, given the one it read and its
    version: the same record, or a newer one stored in its place."""

    async def __call__(
        self,
        connection_id: UUID,
        block: Authorization,
        audience: str,
        token: TokenRecord,
        version: int,
    ) -> TokenRecord: ...


def _authorized(record: CredentialRecord, profile: ApprovedProfile) -> tuple[Authorization, str]:
    """The block and the audience of an account a person authorized, which reads only
    through a profile that carries an authorization block and has the record's own
    audience."""
    block, audience = profile.authorization, record.audience
    if block is None or audience is None or audience != profile.config.bearer_audience:
        raise ReadFailure("denied")
    return block, audience


def _bearer(
    record: CredentialRecord, profile: ApprovedProfile, token: TokenRecord | None = None
) -> MCPBearer | None:
    """The record's credential for this profile, refused unless the two agree. `token`
    is the token record beside an `oauth` record."""
    if record.auth == "anonymous":
        if profile.config.bearer_audience is not None:
            raise ReadFailure("denied")
        return None
    if record.auth == "oauth":
        _, authorized = _authorized(record, profile)
        # The person authorizes again once the token record is gone or past its expiry.
        if token is None or token.expires_at <= time.time():
            raise ReadFailure("reconnect")
        return MCPBearer(token.access_token.get_secret_value(), authorized)
    audience = record.audience
    # A bearer record needs a token and the profile's own, present audience.
    if record.token is None or audience is None or audience != profile.config.bearer_audience:
        raise ReadFailure("denied")
    return MCPBearer(record.token.get_secret_value(), audience)


@dataclass(frozen=True, repr=False)
class _MCPReader:
    record: CredentialRecord
    profile: ApprovedProfile
    # The token record of an `oauth` record, loaded when the read was resolved.
    token: TokenRecord | None = None
    # The worker's watching sessions; without one the account is not watched.
    watches: WatchRegistry | None = None

    @property
    def binding(self) -> ConnectionBinding:
        return self.record.binding

    def _client(
        self,
        bearer: MCPBearer | None,
        authorize: CurrentAccess,
        deadline: float,
        on_notice: Notice | None = None,
    ) -> MCPSourceClient:
        async def require_current() -> None:
            try:
                await authorize()
            except ReadFailure as failure:
                # Keep the check's own code: a backend outage is not a revocation.
                raise MCPSourceError(_CHECK_CODES.get(failure.code, "denied")) from None

        if on_notice is None:
            return MCPSourceClient(
                self.profile.config, bearer, validate_access=require_current, deadline=deadline
            )
        return MCPSourceClient(
            self.profile.config,
            bearer,
            validate_access=require_current,
            deadline=deadline,
            watching=True,
            on_notice=on_notice,
        )

    async def watch(
        self, grant: WatchGrant, ids: tuple[str, ...], *, authorize: CurrentAccess, deadline: float
    ) -> Watched:
        """Watch `ids` on the connection's session, opened with the credential a read
        resolves and checked by `authorize` before every upstream request."""
        bearer = _bearer(self.record, self.profile, self.token)
        if bearer is not None and any(bearer.token in identity for identity in ids):
            raise ReadFailure("denied")
        # A subscription names a resource address, and a mapped read's ids are not
        # addresses.
        if self.watches is None or self.profile.config.read is not None:
            return Watched(watching=False)

        def open_client(on_notice: Notice) -> MCPSourceClient:
            return self._client(bearer, authorize, deadline, on_notice)

        try:
            return await self.watches.watch(grant, ids, open_client, deadline=deadline)
        except MCPSourceError as error:
            raise ReadFailure(_FAILURES.get(error.code, "unsupported")) from None

    async def list_page(
        self,
        operation: Literal["list", "search"],
        query: str,
        cursor: str | None,
        *,
        authorize: CurrentAccess,
        deadline: float,
    ) -> Listing:
        config = self.profile.config
        bearer = _bearer(self.record, self.profile, self.token)
        if bearer is not None and any(bearer.token in sent for sent in (query, cursor or "")):
            raise ReadFailure("denied")
        # A search needs the mapping. A listed id is the id a read takes, and a mapped
        # read takes no resource URI.
        if operation == "search":
            supported = config.search is not None
        else:
            supported = config.read is None
        if not supported:
            raise ReadFailure("unsupported")
        try:
            async with self._client(bearer, authorize, deadline) as client:
                if operation == "search":
                    page = await client.search(query, cursor)
                else:
                    page = await client.list_resources(cursor)
        except MCPSourceError as error:
            # `forbidden` is the upstream's verdict on one resource, and a listing names
            # none: its 403 is a plain refusal.
            code = "denied" if error.code == "forbidden" else error.code
            raise ReadFailure(_FAILURES.get(code, "unsupported")) from None
        returned = (*(value for item in page.items for value in item), page.next_cursor or "")
        if bearer is not None and any(bearer.token in value for value in returned):
            raise ReadFailure("unsupported")
        return Listing(page.items, page.next_cursor, page.complete)

    async def capabilities(self, *, authorize: CurrentAccess, deadline: float) -> CapabilityReport:
        """What the account's server offers, with the credential a read resolves and
        under the profile's limits."""
        bearer = _bearer(self.record, self.profile, self.token)
        try:
            async with self._client(bearer, authorize, deadline) as client:
                return await client.capabilities()
        except MCPSourceError as error:
            raise ReadFailure(_FAILURES.get(error.code, "unsupported")) from None

    async def read_exact(
        self, resource_id: str, *, authorize: CurrentAccess, deadline: float
    ) -> Document:
        bearer = _bearer(self.record, self.profile, self.token)
        if bearer is not None and bearer.token in resource_id:
            raise ReadFailure("denied")
        try:
            async with self._client(bearer, authorize, deadline) as client:
                item = await client.read(resource_id)
        except MCPSourceError as error:
            if error.code == "forbidden":
                raise ReadFailure("denied", upstream_access=True) from None
            raise ReadFailure(_FAILURES.get(error.code, "unsupported")) from None
        returned = (item.text, item.title, item.uri, item.mime_type, item.revision or "")
        if bearer is not None and any(bearer.token in value for value in returned):
            raise ReadFailure("unsupported")
        link = item.uri if _link_origin(item.uri) in self.profile.link_origins else None
        return Document(
            resource_id=item.resource_id,
            title=item.title,
            text=item.text,
            revision=item.revision,
            source_link=link,
            mime_type=item.mime_type,
        )


class DirectBackend:
    def __init__(
        self,
        store: CredentialStore,
        profiles: tuple[ApprovedProfile, ...],
        watches: WatchRegistry | None = None,
    ) -> None:
        # Startup refuses an empty, oversized or duplicated profile list.
        self._store = store
        self._watches = watches
        self._profiles = {profile.digest: profile for profile in copy.deepcopy(profiles)}
        self._refresh: TokenRefresh | None = None

    def refresh_with(self, refresh: TokenRefresh) -> None:
        """Pass every token record a read, an access check or an enrollment loads
        through `refresh`. It is set after construction: the service that refreshes is
        built on the enrollment service, which is built on this backend."""
        self._refresh = refresh

    async def _resolve(
        self, org: str, profile_digest: str, connection_id: UUID
    ) -> tuple[CredentialRecord, ApprovedProfile]:
        profile = self._profiles.get(profile_digest)
        if profile is None or org not in profile.organizations:
            raise ReadFailure("denied")
        record = await self._store.get(connection_id)
        # A record answers only under the organization and profile it is bound to: for
        # any other, no token is loaded and none is refreshed with another profile's
        # block.
        if record.binding.org != org or record.binding.profile_digest != profile_digest:
            raise ReadFailure("denied")
        return record, profile

    async def _token(
        self, record: CredentialRecord, profile: ApprovedProfile
    ) -> TokenRecord | None:
        """The token record beside an `oauth` record, read only for a profile that suits
        the record and refreshed when it is about to expire; None for any other record
        and for a token record that is gone."""
        if record.auth != "oauth":
            return None
        block, audience = _authorized(record, profile)
        connection_id = record.binding.connection_id
        token, version = await self._store.get_token(connection_id) or (None, 0)
        if token is None or self._refresh is None:
            return token
        return await self._refresh(connection_id, block, audience, token, version)

    async def resolve(self, binding: ReadBinding | AccountBinding) -> BoundReader:
        record, profile = await self._resolve(
            binding.org, binding.profile_digest, binding.connection_id
        )
        return _MCPReader(record, profile, await self._token(record, profile), self._watches)

    async def current(self, binding: ReadBinding | AccountBinding) -> ConnectionBinding:
        """The binding record alone: the recheck before each upstream request reads no
        token record and refreshes none."""
        record, _ = await self._resolve(binding.org, binding.profile_digest, binding.connection_id)
        return record.binding

    async def enrollment(
        self, org: str, profile_digest: str, connection_id: UUID
    ) -> tuple[ConnectionBinding, str | None]:
        """The current record's binding and resource realm, once its credential suits the
        profile a read uses."""
        record, profile = await self._resolve(org, profile_digest, connection_id)
        _bearer(record, profile, await self._token(record, profile))
        return record.binding, record.resource_realm
