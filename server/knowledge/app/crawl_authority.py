"""Crawl checkouts retain the exact registration and provider identity."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from server.auth import scim, source_registration
from server.clients import gdrive
from server.clients import google_workspace as google
from server.clients._checked_access import CheckedAccess
from server.clients._vendor import CredentialRefused
from server.core.ch import own_write_reads
from server.core.secrets_at_rest import unseal
from server.knowledge.app import crawl_delegation, crawl_expansion
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.source_crawl import Expansion, Options, Person
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import sources as store
from server.settings import settings

_now = time.monotonic
_CURRENT: ContextVar[Checkout | None] = ContextVar("crawl_checkout", default=None)


def configured_bounds() -> crawl_expansion.Limits:
    return crawl_expansion.Limits(
        settings.knowledge_crawl_directory_max_response_bytes,
        settings.knowledge_crawl_directory_max_pages,
        settings.knowledge_crawl_max_groups,
    )


@dataclass(frozen=True)
class Checkout:
    authority: Authority
    people: tuple[Person, ...]

    async def validate(self) -> None:
        # Local reads only: the Directory is asked at each person's Drive grant.
        await self.authority.validate()
        await self.authority._standing(*self.people)

    @asynccontextmanager
    async def publication_guard(self, *, fresh: bool = False) -> AsyncIterator[None]:
        # Provider observations happen before local leases; no network runs under them.
        await self.validate()
        async with self.authority.publication_guard(fresh=fresh):
            yield


def current(source: KnowledgeSource) -> Checkout:
    checkout = _CURRENT.get()
    if (
        checkout is None
        or checkout.authority.source.name != source.name
        or scope(checkout.authority.source) != scope(source)
    ):
        raise CredentialRefused("crawl checkout unavailable")
    return checkout


def scope(source: KnowledgeSource) -> source_registration.Scope:
    payload = json.dumps(
        {
            "kind": source.kind,
            "access": source.access,
            "items": source.items,
            "config": source.config,
            "options": source.crawl_options,
            "customer_id": source.crawl_customer_id,
            "credential_hash": source.crawl_credential_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return source_registration.Scope(
        source.org,
        source.namespace,
        source.source_id,
        source.crawl_generation,
        hashlib.sha256(payload.encode()).hexdigest(),
    )


def _shape(source: KnowledgeSource) -> None:
    if (
        source.credential_mode != "crawl"
        or source.kind != "gdrive"
        or source.access != MIRRORED_ACCESS
        or not source.active
        or source.pending_delete
        or source.owner_subject
        or source.connection_id
        or source.credential_enc
        or not source.secret_enc
        or not source.registrant_subject
        or not source.approval_enc
        or not source.crawl_customer_id
        or not source.crawl_generation
        or len(source.crawl_credential_hash) != 64
        or any(c not in "0123456789abcdef" for c in source.crawl_credential_hash)
        or not settings.knowledge_mirrored_sources_enabled
        or not settings.auth_actually_required()
    ):
        raise CredentialRefused("crawl source unavailable")
    Options.parse(source.crawl_options)


def open_credential(source: KnowledgeSource) -> str:
    """The source's sealed credential, only when it is the one its registration bound."""
    plain = unseal(source_ops._SECRET_PURPOSE, source.secret_enc, warn=False)
    if not plain or not secrets.compare_digest(
        hashlib.sha256(plain.encode()).hexdigest(), source.crawl_credential_hash
    ):
        raise CredentialRefused("crawl source unavailable")
    return plain


async def resolve(
    source: KnowledgeSource,
    *,
    deadline: float,
    bounds: crawl_expansion.Limits,
    presenter: source_registration.AdminPermit | None = None,
) -> Authority:
    """A worker-only checkout; ordinary live credential selection never calls this path."""
    if type(deadline) not in (float, int) or not math.isfinite(deadline) or deadline <= _now():
        raise TimeoutError("crawl deadline elapsed")
    async with asyncio.timeout_at(deadline):
        _shape(source)
        approval = source_registration.load(
            source.approval_enc, scope(source), registrant=source.registrant_subject
        )
        await approval.validate()
        authority = Authority(source, approval, deadline, bounds, presenter=presenter)
        await authority.validate()
        # Credentials are touched only after the source and registrant proof.
        authority._account = gdrive.parse_service_account(open_credential(source))
        await authority.validate()
        return authority


async def validate_indexed(source: KnowledgeSource) -> None:
    """Indexed reads require live local approval.

    No provider request or source credential is needed to check an indexed copy.
    """
    _shape(source)
    approval = source_registration.load(
        source.approval_enc, scope(source), registrant=source.registrant_subject
    )
    await approval.validate(fresh=False)
    await source_ops._require_source_namespace(source.org, source.namespace)
    await source_ops._require_no_erasure(source.org, source.namespace)


class Authority:
    __slots__ = (
        "source",
        "approval",
        "deadline",
        "bounds",
        "_account",
        "_expansion",
        "_preparing",
        "_directory_token",
        "_drive_tokens",
        "_presenter",
    )

    def __init__(
        self,
        source: KnowledgeSource,
        approval: source_registration.Approval,
        deadline: float,
        bounds: crawl_expansion.Limits,
        *,
        presenter: source_registration.AdminPermit | None = None,
    ) -> None:
        self.source, self.approval = source, approval
        self._presenter = presenter
        self.deadline, self.bounds = deadline, bounds
        self._account: gdrive.ServiceAccount | None = None
        self._expansion: Expansion | None = None
        self._preparing = asyncio.Lock()
        self._directory_token: google.DelegatedToken | None = None
        self._drive_tokens: dict[str, google.DelegatedToken] = {}

    def __repr__(self) -> str:
        return "Authority(<redacted>)"

    def time_left(self) -> float:
        """Seconds until the deadline, past which every check of this authority refuses."""
        return self.deadline - _now()

    def _listed(self, people: tuple[Person, ...]) -> None:
        if self._expansion is None or any(p not in self._expansion.people for p in people):
            raise CredentialRefused("crawl person unavailable")

    @asynccontextmanager
    async def using(self, people: tuple[Person, ...]) -> AsyncIterator[None]:
        self._listed(people)
        checkout = Checkout(self, people)
        await checkout.validate()
        marker = _CURRENT.set(checkout)
        try:
            yield
            await checkout.validate()
        finally:
            _CURRENT.reset(marker)

    async def validate(self, *, fresh: bool = False) -> None:
        """`fresh` re-reads the registrant's grants, as the turn's start and the completed
        listing need; every other check uses the cached grant reads."""
        if _now() >= self.deadline:
            raise TimeoutError("crawl deadline elapsed")
        async with asyncio.timeout_at(self.deadline):
            _shape(self.source)
            await self.approval.validate(fresh=fresh)
            if self._presenter is not None:
                await self._presenter.validate(self.source.org, fresh=fresh)
            with own_write_reads():
                current = await store.latest_source(
                    self.source.org, self.source.namespace, self.source.name
                )
            if (
                current is None
                or not current.active
                or any(
                    getattr(current, field) != getattr(self.source, field)
                    for field in (
                        "org",
                        "namespace",
                        "name",
                        "source_id",
                        "kind",
                        "credential_mode",
                        "access",
                        "items",
                        "config",
                        "crawl_options",
                        "registrant_subject",
                        "approval_enc",
                        "crawl_generation",
                        "crawl_customer_id",
                        "crawl_credential_hash",
                        "secret_enc",
                        "owner_subject",
                        "connection_id",
                        "credential_enc",
                    )
                )
            ):
                raise CredentialRefused("crawl registration changed")
            await source_ops._require_source_namespace(self.source.org, self.source.namespace)
            await source_ops._require_no_erasure(self.source.org, self.source.namespace)

    def _service_account(self) -> gdrive.ServiceAccount:
        if self._account is None:
            raise CredentialRefused("crawl source unavailable")
        return self._account

    async def prepare(self) -> Expansion:
        async with asyncio.timeout_at(self.deadline):
            async with self._preparing:
                await self.validate()
                if self._expansion is None:
                    result = await crawl_expansion.expand(
                        Options.parse(self.source.crawl_options),
                        self._service_account(),
                        standing=self,
                        limits=self.bounds,
                        deadline=self.deadline,
                        org=self.source.org,
                    )
                    if result.customer != self.source.crawl_customer_id:
                        raise CredentialRefused("crawl workspace changed")
                    await crawl_delegation.require_read_only(
                        self._service_account(),
                        subject=Options.parse(self.source.crawl_options).directory_subject,
                        standing=self,
                        deadline=self.deadline,
                        max_bytes=self.bounds.body_bytes,
                    )
                    await self.validate()
                    self._expansion = result
                return self._expansion

    async def _standing(self, *people: Person) -> None:
        """Local standing, on every use: listed this turn and not deactivated in SCIM.
        Batched: a turn-wide checkout costs one read per `scim._IDS_PER_READ` addresses,
        not one per person."""
        self._listed(people)
        addresses = [a for p in people for a in p.addresses]
        if await scim.any_deactivated(addresses, org=self.source.org):
            raise CredentialRefused("crawl person unavailable")

    async def _directory(self, person: Person) -> None:
        """The Directory still names this person: checked around each delegated grant, so a
        rebound address never selects another person's Drive."""
        if self._directory_token is None or self._directory_token.deadline <= _now():
            self._directory_token = await google.delegated_token(
                self._service_account(),
                subject=Options.parse(self.source.crawl_options).directory_subject,
                scope=gdrive.ReadScope.DIRECTORY_USERS,
                deadline=self.deadline,
                max_bytes=self.bounds.body_bytes,
            )
        current = await google.user(
            self._directory_token,
            person.id,
            customer_id=person.customer,
            max_bytes=self.bounds.body_bytes,
        )
        if (
            current.id != person.id
            or current.email != person.email
            or frozenset(current.aliases) != frozenset(person.aliases)
        ):
            raise CredentialRefused("crawl person changed")

    async def _current(self, person: Person) -> None:
        await self.validate()
        await self._standing(person)

    async def drive(self, person: Person) -> CheckedAccess:
        """The proven provider person selects sub; no caller, audit or Loom subject does."""
        async with asyncio.timeout_at(self.deadline):
            await self._current(person)
            token = self._drive_tokens.get(person.id)
            if token is None or token.deadline <= _now():
                await self._directory(person)
                token = await google.delegated_token(
                    self._service_account(),
                    subject=person.email,
                    scope=gdrive.ReadScope.DRIVE,
                    deadline=self.deadline,
                    max_bytes=self.bounds.body_bytes,
                )
                await self._directory(person)
                await self._current(person)
                self._drive_tokens[person.id] = token

            async def validate() -> None:
                await self._current(person)

            return CheckedAccess(
                token._value, kind="gdrive", deadline=token.deadline, validate=validate
            )

    @asynccontextmanager
    async def publication_guard(self, *, fresh: bool = False) -> AsyncIterator[None]:
        """No content, ACL, membership or freshness write outlives this exact authority.

        A document's write checks the cached grant reads, the ones an indexed read checks
        too, so a revoked grant reaches it within the grant cache's lifetime. Re-reading
        the grants for every document would empty the org's caches each time; the
        completed listing re-reads them before and after its writes: `fresh` there. The
        checkout validated just before, outside the lease."""
        async with source_ops.sources_lease(self.source.org, self.source.namespace):
            await self.validate(fresh=fresh)
            yield
            await self.validate(fresh=fresh)
