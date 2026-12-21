"""Actual Directory HTTP and crawl identity rules, without a provider or database."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest

from server.auth import scim
from server.clients._vendor import CredentialRefused, TooLarge, VendorError
from server.knowledge.app import crawl_authority
from server.knowledge.app.crawl_expansion import Limits, expand
from server.knowledge.domain.source_crawl import Options
from server.settings import settings
from tests.unit.test_google_workspace import _http
from tests.unit.test_google_workspace import account as account

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("draw_scope")]
_NATIVE_SCIM_READ = scim.any_deactivated


class _ScimRows:
    """loom.scim_users as the batched deactivation read sees it."""

    def __init__(self) -> None:
        self.ended: set[str] = set()
        self.asked: list[list[str]] = []

    async def query_one(self, sql: str, *, params: dict[str, Any]):
        self.asked.append(params["ids"])
        return {"x": 1} if self.ended.intersection(params["ids"]) else None


@pytest.fixture(autouse=True)
def scim_rows(monkeypatch: pytest.MonkeyPatch) -> _ScimRows:
    rows = _ScimRows()
    monkeypatch.setattr(scim, "any_deactivated", _NATIVE_SCIM_READ)
    monkeypatch.setattr(scim, "get_client", lambda: rows)
    return rows


class _Standing:
    current = True

    async def validate(self) -> None:
        if not self.current:
            raise PermissionError("source authority ended")


class _Directory:
    def __init__(self) -> None:
        self.members: dict[str, list[dict[str, Any]]] = {
            "team@example.com": [
                {"type": "USER", "id": "one", "email": "one@example.com"},
                {"type": "GROUP", "id": "nested", "email": "nested@example.com"},
            ],
            "nested": [{"type": "USER", "id": "two", "email": "two@example.com"}],
        }
        self.customer = "workspace"
        self.after_user: Any = lambda: None

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            claims = jwt.decode(form["assertion"][0], options={"verify_signature": False})
            assert claims["sub"] == "directory@example.com"
            return httpx.Response(
                200,
                json={"access_token": "private-token", "token_type": "Bearer", "expires_in": 60},
            )
        assert request.url.host == "admin.googleapis.com"
        assert request.headers["authorization"] == "Bearer private-token"
        if "/groups/" in request.url.path:
            key = request.url.path.split("/groups/", 1)[1].removesuffix("/members")
            return httpx.Response(200, json={"members": self.members[key]})
        key = request.url.path.rsplit("/", 1)[1]
        identifier = {"one@example.com": "one", "alias@example.com": "one"}.get(key, key)
        principal = key == "directory@example.com"
        self.after_user()
        return httpx.Response(
            200,
            json={
                "id": identifier,
                "primaryEmail": key if principal else f"{identifier}@example.com",
                "aliases": ["alias@example.com"] if identifier == "one" else [],
                "customerId": "workspace" if principal else self.customer,
                "suspended": False,
                "archived": False,
            },
        )


def _options(*subjects: tuple[str, str]) -> Options:
    return Options.parse(
        {
            "directory_subject": "directory@example.com",
            "subjects": [{"type": kind, "email": email} for kind, email in subjects],
        }
    )


async def _run(
    options: Options,
    account: Any,
    standing: _Standing,
    *,
    limits: Limits | None = None,
):
    return await expand(
        options,
        account[0],
        standing=standing,
        limits=limits or Limits(body_bytes=16384, member_pages=10, groups=10),
        deadline=time.monotonic() + 10,
        org="team",
    )


async def test_current_scim_deletion_excludes_a_person_and_every_group_entry(
    monkeypatch: pytest.MonkeyPatch, account: Any, scim_rows: _ScimRows
) -> None:
    directory = _Directory()
    # Deactivated under an alias only: every Workspace address of the person is read.
    scim_rows.ended.add(scim.user_id("alias@example.com"))
    async with _http(monkeypatch, directory.answer):
        result = await _run(
            _options(("person", "one@example.com"), ("group", "team@example.com")),
            account,
            _Standing(),
        )
    assert [person.id for person in result.people] == ["two"]
    assert all("one@example.com" not in members for _, members in result.groups)


async def test_complete_nested_groups_and_explicit_alias_share_stable_provider_identity(
    monkeypatch: pytest.MonkeyPatch,
    account: Any,
) -> None:
    directory = _Directory()
    async with _http(monkeypatch, directory.answer) as calls:
        result = await _run(
            _options(("group", "team@example.com"), ("person", "alias@example.com")),
            account,
            _Standing(),
        )
    assert [(p.customer, p.id, p.email) for p in result.people] == [
        ("workspace", "one", "one@example.com"),
        ("workspace", "two", "two@example.com"),
    ]
    assert dict(result.groups) == {
        "nested@example.com": ("two@example.com",),
        "team@example.com": ("one@example.com", "two@example.com"),
    }
    assert sum(r.url.path.endswith("/users/one") for r in calls) == 1
    assert not any(r.url.path.endswith("/users/alias@example.com") for r in calls)
    assert "example.com" not in repr(result) and "example.com" not in repr(result.people[0])


async def test_deactivated_person_is_absent_from_direct_and_all_nested_membership(
    monkeypatch: pytest.MonkeyPatch,
    account: Any,
    scim_rows: _ScimRows,
) -> None:
    directory = _Directory()
    scim_rows.ended.add(scim.user_id("two@example.com"))
    async with _http(monkeypatch, directory.answer):
        result = await _run(
            _options(("group", "team@example.com"), ("person", "two@example.com")),
            account,
            _Standing(),
        )
    assert [p.id for p in result.people] == ["one"]
    assert dict(result.groups) == {
        "nested@example.com": (),
        "team@example.com": ("one@example.com",),
    }
    # One batched read per person, over every Workspace address it has.
    assert sorted(scim_rows.asked) == sorted(
        [
            sorted(scim.user_id(a) for a in ("one@example.com", "alias@example.com")),
            [scim.user_id("two@example.com")],
        ]
    )


@pytest.mark.parametrize("failure", ["cycle", "customer", "group-bound"])
async def test_unproven_or_incomplete_expansion_never_returns_partial_readers(
    monkeypatch: pytest.MonkeyPatch,
    account: Any,
    failure: str,
) -> None:
    directory = _Directory()
    monkeypatch.setattr(
        settings, "knowledge_crawl_max_groups", 1 if failure == "group-bound" else 10
    )
    limits = crawl_authority.configured_bounds()
    if failure == "cycle":
        directory.members["nested"] = [{"type": "GROUP", "id": "team", "email": "team@example.com"}]
    elif failure == "customer":
        directory.members["nested"] = [{"type": "CUSTOMER", "id": "workspace"}]
    async with _http(monkeypatch, directory.answer):
        with pytest.raises((VendorError, CredentialRefused, TooLarge)):
            await _run(
                _options(("group", "team@example.com")),
                account,
                _Standing(),
                limits=limits,
            )


@pytest.mark.parametrize("state", ["suspended", "external", "missing"])
async def test_a_selected_person_the_workspace_no_longer_holds_is_left_out(
    monkeypatch: pytest.MonkeyPatch, account: Any, state: str
) -> None:
    directory = _Directory()
    answer = directory.answer

    def unavailable_two(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if not request.url.path.endswith("/users/two@example.com"):
            return response
        if state == "missing":
            return httpx.Response(404, json={"error": {"code": 404}})
        body = {**response.json(), "id": "two", "primaryEmail": "two@example.com"}
        if state == "external":
            body["customerId"] = "foreign-workspace"
        else:
            body["suspended"] = True
        return httpx.Response(200, json=body)

    options = _options(("person", "one@example.com"), ("person", "two@example.com"))
    async with _http(monkeypatch, unavailable_two):
        if state == "missing":
            # An address the Directory does not know may be a typo: the selection refuses.
            with pytest.raises((VendorError, CredentialRefused)):
                await _run(options, account, _Standing())
            return
        result = await _run(options, account, _Standing())
    assert [p.id for p in result.people] == ["one"]


@pytest.mark.parametrize("state", ["suspended", "archived", "external", "missing"])
async def test_an_unavailable_group_member_is_left_out_of_the_readers(
    monkeypatch: pytest.MonkeyPatch, account: Any, state: str
) -> None:
    directory = _Directory()
    answer = directory.answer

    def unavailable_two(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if not request.url.path.endswith("/users/two"):
            return response
        if state == "missing":
            return httpx.Response(404, json={"error": {"code": 404}})
        body = response.json()
        if state == "external":
            body["customerId"] = "foreign-workspace"
        else:
            body[state] = True
        return httpx.Response(200, json=body)

    async with _http(monkeypatch, unavailable_two):
        result = await _run(_options(("group", "team@example.com")), account, _Standing())
    assert [p.id for p in result.people] == ["one"]
    assert dict(result.groups) == {
        "nested@example.com": (),
        "team@example.com": ("one@example.com",),
    }


async def test_loss_during_directory_response_stops_before_another_provider_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    account: Any,
) -> None:
    directory, standing = _Directory(), _Standing()

    def changed() -> None:
        standing.current = False

    directory.after_user = changed
    async with _http(monkeypatch, directory.answer) as calls:
        with pytest.raises(PermissionError):
            await _run(_options(("group", "team@example.com")), account, standing)
    assert len(calls) == 2  # Token and identity response; no members or person request.


async def test_directory_page_budget_is_global_across_selected_groups(
    monkeypatch: pytest.MonkeyPatch,
    account: Any,
) -> None:
    directory = _Directory()
    directory.members["team@example.com"] = []
    directory.members["other@example.com"] = []
    monkeypatch.setattr(settings, "knowledge_crawl_directory_max_pages", 1)
    async with _http(monkeypatch, directory.answer) as calls:
        with pytest.raises(TooLarge, match="page bound"):
            await _run(
                _options(("group", "team@example.com"), ("group", "other@example.com")),
                account,
                _Standing(),
                limits=crawl_authority.configured_bounds(),
            )
    assert sum("/groups/" in r.url.path for r in calls) == 1
