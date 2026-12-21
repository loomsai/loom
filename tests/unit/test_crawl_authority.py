"""Native Drive calls keep source, signer and provider-person authority across awaits."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest

from server.auth import revocation, scim
from server.auth import source_registration as registration
from server.auth.gateway import effective_auth
from server.auth.jwt import verify_token
from server.clients import gdrive
from server.clients import google_workspace as google
from server.clients._vendor import CredentialRefused, VendorError
from server.core.errors import OrgSuspendedError, ValidationError
from server.core.secrets_at_rest import seal
from server.knowledge.app import crawl_authority, crawl_expansion
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.source_crawl import Person
from server.knowledge.domain.sources import KnowledgeSource
from server.operations.base import Role
from server.settings import settings
from tests.unit.principals import acting_as
from tests.unit.test_connected_source_authority import _World as _AuthorityWorld
from tests.unit.test_crawl_registration import _token
from tests.unit.test_crawl_signing_authority import key_view as key_view
from tests.unit.test_google_workspace import account as account

pytestmark = [pytest.mark.asyncio, pytest.mark.claim_cap, pytest.mark.usefixtures("draw_scope")]
_BOUNDS = crawl_expansion.Limits(16384, 10, 10)
_NATIVE_SCIM_READ = scim.any_deactivated
# An org admin's own token administers every standard namespace of its org whatever its
# grant there (`authz.org_reach`); a third-party client's sign-in session is held to it.
_HELD_TO_GRANT = {"sid": "client-session"}


class _World(_AuthorityWorld):
    def __init__(self, monkeypatch: pytest.MonkeyPatch, http: httpx.AsyncClient, account: Any):
        super().__init__(monkeypatch, http)
        self.grant = Role.ADMIN
        self.provider_calls: list[httpx.Request] = []
        self.claims_sent: list[dict[str, Any]] = []
        self.ended_people: set[str] = set()
        self.account = account
        self.customer = "workspace"
        self.person_email = "one@example.com"
        self.after_grant: Any = lambda: None
        self.after_native: Any = lambda: None
        monkeypatch.setattr(google, "get_client", lambda: http)
        monkeypatch.setattr(gdrive, "get_client", lambda: http)
        monkeypatch.setattr(scim, "any_deactivated", _NATIVE_SCIM_READ)
        monkeypatch.setattr(scim, "get_client", lambda: self)
        service = account[0]
        self.credential = json.dumps(
            {
                "type": "service_account",
                "client_email": service.client_email,
                "private_key": service.private_key,
            }
        )
        self.source = KnowledgeSource(
            org="team",
            namespace="shared-space",
            name="documents",
            kind="gdrive",
            source_id="crawl-source",
            config={"include": ["docs"]},
            items=[{"type": "file", "id": "file"}],
            access="mirrored",
            credential_mode="crawl",
            secret_enc=seal(source_ops._SECRET_PURPOSE, self.credential),
            crawl_options={
                "directory_subject": "directory@example.com",
                "subjects": [{"type": "person", "email": "one@example.com"}],
            },
            crawl_generation="crawl-generation",
            crawl_customer_id="workspace",
            crawl_credential_hash=hashlib.sha256(self.credential.encode()).hexdigest(),
            created_by="audit-attribution-is-not-authority",
        )

    async def query_one(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any):
        if query.startswith("SELECT 1 AS x FROM loom.scim_users FINAL WHERE id IN"):
            assert params is not None and set(params) == {"ids"}
            ended = self.ended_people | ({"person@example.com"} if self.scim_ended else set())
            ids = {scim.user_id(email) for email in ended}
            return {"x": 1} if ids.intersection(params["ids"]) else None
        return await super().query_one(query, params, **kwargs)

    async def setup(self, on_behalf_of: str = "", **token: Any) -> None:
        assert self.source is not None
        auth = verify_token(_token(**token))
        if on_behalf_of:
            auth = effective_auth(auth, on_behalf_of)
        with acting_as(auth):
            registrant, approval = await registration.capture(
                auth, crawl_authority.scope(self.source)
            )
            self.source = dataclasses.replace(
                self.source, registrant_subject=registrant, approval_enc=approval
            )

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.provider_calls.append(request)
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
            claims = jwt.decode(
                form["assertion"][0],
                self.account[1],
                algorithms=["RS256"],
                audience="https://oauth2.googleapis.com/token",
            )
            self.claims_sent.append(claims)
            if claims["scope"] in {write.value for write in gdrive.WriteScope}:
                assert claims["sub"] == "directory@example.com"
                return httpx.Response(400, json={"error": "unauthorized_client"})
            drive = claims["sub"] == "one@example.com"
            assert not drive or claims["scope"] == gdrive.ReadScope.DRIVE.value
            assert claims["sub"] == ("one@example.com" if drive else "directory@example.com")
            if drive:
                self.after_grant()
            return httpx.Response(
                200,
                json={
                    "access_token": "private-person-access"
                    if drive
                    else "private-directory-access",
                    "token_type": "Bearer",
                    "expires_in": 60,
                },
            )
        if request.url.host == "admin.googleapis.com":
            assert request.headers["authorization"] == "Bearer private-directory-access"
            key = request.url.path.rsplit("/", 1)[1]
            directory = key == "directory@example.com"
            assert directory or key in {"one@example.com", "provider-one"}
            return httpx.Response(
                200,
                json={
                    "id": "directory-user" if directory else "provider-one",
                    "primaryEmail": "directory@example.com" if directory else self.person_email,
                    "aliases": [],
                    "customerId": self.customer,
                    "suspended": False,
                    "archived": False,
                },
            )
        assert (
            request.url.host == "www.googleapis.com" and request.url.path == "/drive/v3/files/file"
        )
        assert request.headers["authorization"] == "Bearer private-person-access"
        self.native_requests.append(request)
        self.after_native()
        return httpx.Response(200, json={"id": "file", "name": "private-document"})


@pytest.fixture
async def crawl_world(monkeypatch: pytest.MonkeyPatch, account: Any, key_view: list[str]):
    async def handle(request: httpx.Request) -> httpx.Response:
        return await state.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        state = _World(monkeypatch, http, account)
        await state.setup()
        yield state


async def _ready(state: _World):
    assert state.source is not None
    authority = await crawl_authority.resolve(
        state.source, deadline=time.monotonic() + 10, bounds=_BOUNDS
    )
    expanded = await authority.prepare()
    (person,) = expanded.people
    return authority, person


async def test_real_checked_drive_uses_only_the_expanded_provider_person(
    crawl_world: _World,
) -> None:
    authority, person = await _ready(crawl_world)
    access = await authority.drive(person)
    assert await gdrive.file_meta(access, "file") == {"id": "file", "name": "private-document"}
    assert len(crawl_world.native_requests) == 1
    assert {c["sub"] for c in crawl_world.claims_sent} == {
        "directory@example.com",
        "one@example.com",
    }
    assert all(
        c["sub"] not in {"person", "person@example.com", crawl_world.source.created_by}
        for c in crawl_world.claims_sent
    )
    with pytest.raises(TypeError):
        str(access)


async def test_a_turn_checks_each_person_in_the_directory_only_at_its_drive_grant(
    crawl_world: _World,
) -> None:
    authority, person = await _ready(crawl_world)

    def lookups() -> int:
        return sum("/admin/directory/v1/users/" in c.url.path for c in crawl_world.provider_calls)

    expanded = lookups()
    await authority.drive(person)
    granted = lookups()
    assert granted - expanded == 2  # before and after the one delegated grant
    for _ in range(5):
        async with authority.using((person,)):
            await authority.drive(person)
    assert lookups() == granted


async def test_a_presenter_deactivated_after_its_drive_read_stops_publication(
    crawl_world: _World,
) -> None:
    authority, person = await _ready(crawl_world)
    published = False
    with pytest.raises(CredentialRefused, match="person unavailable"):
        async with authority.using((person,)):
            await authority.drive(person)
            crawl_world.ended_people.add(person.email)
            async with crawl_authority.current(crawl_world.source).publication_guard():
                published = True
    assert not published


async def test_unexpanded_or_email_shaped_loom_subject_cannot_select_delegation(
    crawl_world: _World,
) -> None:
    authority, _person = await _ready(crawl_world)
    before = len(crawl_world.provider_calls)
    with pytest.raises(CredentialRefused):
        await authority.drive(Person("workspace", "person", "person@example.com", ()))
    assert len(crawl_world.provider_calls) == before and not crawl_world.native_requests


async def test_provider_address_rebind_during_grant_stops_before_native_drive(
    crawl_world: _World,
) -> None:
    authority, person = await _ready(crawl_world)
    crawl_world.after_grant = lambda: setattr(crawl_world, "person_email", "renamed@example.com")
    with pytest.raises(CredentialRefused, match="person changed"):
        await authority.drive(person)
    assert not crawl_world.native_requests


@pytest.mark.parametrize(
    "loss", ["grant", "org-admin", "org-admin-on-behalf", "registration", "deactivation"]
)
async def test_native_response_never_returns_after_current_authority_loss(
    crawl_world: _World, loss: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if loss == "grant":
        await crawl_world.setup(**_HELD_TO_GRANT)
    elif loss == "org-admin-on-behalf":
        # A trusted caller holding org_admin registers the crawl for another subject.
        monkeypatch.setattr(settings, "trusted_callers", "person@example.com", raising=False)
        await crawl_world.setup(on_behalf_of="person")
    authority, person = await _ready(crawl_world)

    def changed() -> None:
        if loss == "grant":
            crawl_world.grant = Role.WRITER
        elif loss in ("org-admin", "org-admin-on-behalf"):
            # org.admin.remove's cutoff of the token's own subject, which ends the token at
            # a request.
            key = revocation.org_admin_key("team", "person@example.com")
            crawl_world.cutoffs[key] = int(time.time())
        elif loss == "registration":
            crawl_world.source = dataclasses.replace(
                crawl_world.source, crawl_generation="replacement"
            )
        else:
            crawl_world.ended_people.add("one@example.com")

    crawl_world.after_native = changed
    with pytest.raises((PermissionError, VendorError)):
        await gdrive.file_meta(await authority.drive(person), "file")
    assert len(crawl_world.native_requests) == 1


async def test_non_provider_wait_is_checked_before_result_delivery(crawl_world: _World) -> None:
    await crawl_world.setup(**_HELD_TO_GRANT)
    authority, person = await _ready(crawl_world)
    entered = []

    async def model_wait(_access: Any) -> str:
        entered.append(True)
        crawl_world.grant = Role.WRITER
        return "private-model-result"

    with pytest.raises(PermissionError):
        access = await authority.drive(person)
        await model_wait(access)
        await access.check()
    assert entered and not crawl_world.native_requests


async def test_an_org_the_registry_refuses_makes_zero_provider_calls(
    crawl_world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A suspended org's crawl stops at the authority's check, as its token calls do."""
    from server.auth import tenancy

    async def _suspended(org: str) -> None:
        raise OrgSuspendedError(org, "suspended")

    assert crawl_world.source is not None
    monkeypatch.setattr(tenancy, "check_registry", _suspended)
    with pytest.raises(registration.Refused):
        await crawl_authority.resolve(
            crawl_world.source, deadline=time.monotonic() + 10, bounds=_BOUNDS
        )
    assert not crawl_world.native_requests


async def test_modified_selection_without_new_approval_makes_zero_provider_calls(
    crawl_world: _World,
) -> None:
    assert crawl_world.source is not None
    crawl_world.source = dataclasses.replace(
        crawl_world.source, items=[{"type": "file", "id": "other-file"}]
    )
    with pytest.raises(registration.Refused):
        await crawl_authority.resolve(
            crawl_world.source, deadline=time.monotonic() + 10, bounds=_BOUNDS
        )
    assert not crawl_world.provider_calls


async def test_different_sealed_key_cannot_inherit_the_approved_key_hash(
    crawl_world: _World,
) -> None:
    assert crawl_world.source is not None
    crawl_world.source = dataclasses.replace(
        crawl_world.source, secret_enc=seal(source_ops._SECRET_PURPOSE, "different-secret")
    )
    with pytest.raises(CredentialRefused):
        await crawl_authority.resolve(
            crawl_world.source, deadline=time.monotonic() + 10, bounds=_BOUNDS
        )
    assert not crawl_world.provider_calls


async def test_workspace_change_is_refused_before_any_drive_grant(crawl_world: _World) -> None:
    crawl_world.customer = "different-workspace"
    with pytest.raises(CredentialRefused, match="workspace changed"):
        await _ready(crawl_world)
    assert all(c["scope"] != gdrive.ReadScope.DRIVE.value for c in crawl_world.claims_sent)
    assert not crawl_world.native_requests


async def test_ordinary_credential_selection_never_falls_back_to_a_crawl_key(
    crawl_world: _World,
) -> None:
    assert crawl_world.source is not None
    assert source_ops.credential_of(crawl_world.source) == ""
    with pytest.raises(ValidationError):
        await source_ops.credential_for(crawl_world.source, deadline=time.monotonic() + 10)
    assert not crawl_world.provider_calls


async def test_retained_native_checkout_stops_when_target_person_is_deactivated(
    crawl_world: _World,
) -> None:
    authority, person = await _ready(crawl_world)
    access = await authority.drive(person)
    before = len(crawl_world.provider_calls)
    crawl_world.ended_people.add(person.email)
    with pytest.raises(CredentialRefused, match="person unavailable"):
        await gdrive.file_meta(access, "file")
    assert len(crawl_world.provider_calls) == before and not crawl_world.native_requests


async def test_the_publication_guard_holds_the_source_lease_and_rechecks_standing(
    crawl_world: _World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    from server.core import leases

    @asynccontextmanager
    async def holding(key: str, **kwargs: Any):
        assert key == "knowledge-source:team:shared-space"
        async with crawl_world.lease(key, **kwargs):
            yield True

    monkeypatch.setattr(leases, "holding", holding)
    authority, person = await _ready(crawl_world)
    async with authority.publication_guard():
        assert crawl_world.holders.get(asyncio.current_task(), 0) == 1
    assert not crawl_world.holders.get(asyncio.current_task(), 0)
    crawl_world.ended_people.add(person.email)
    with pytest.raises(CredentialRefused, match="person unavailable"):
        async with authority.using((person,)):
            pytest.fail("a deactivated presenter opens no checkout")


async def test_only_the_completed_listing_re_reads_the_registrant_grants(
    crawl_world: _World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    from server.core import grant_cache, leases

    @asynccontextmanager
    async def holding(key: str, **kwargs: Any):
        async with crawl_world.lease(key, **kwargs):
            yield True

    monkeypatch.setattr(leases, "holding", holding)
    authority, _person = await _ready(crawl_world)
    invalidated: list[object] = []
    real = grant_cache.invalidate
    monkeypatch.setattr(
        grant_cache, "invalidate", lambda *a, **k: (invalidated.append(a), real(*a, **k))[1]
    )
    async with authority.publication_guard():
        pass
    assert not invalidated, "a document's write keeps the org's grant caches"
    async with authority.publication_guard(fresh=True):
        pass
    assert invalidated
