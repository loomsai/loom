"""An org's own SCIM token (`server.auth.org_scim_tokens`, org.scim.issue and
org.scim.revoke), over an in-memory token table: a token is answered once and stored as its
hash, taken on its org's host alone and refused there at once once revoked; its requests
read and write the org's own users alone, under ids of the org's; a deactivation by it
revokes the subject in that org alone, at the token check and at every reader of a
subject's revocations; and with ClickHouse alone the ops answer 503, nothing reads a token,
and the person checks and revocation reads send the statements they sent before. The rows
against a real Postgres: tests/integration/test_org_scim_pg.py."""

from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from server.auth import jwt, org_host, org_scim_tokens, revocation, scim, scim_people, scim_routes
from server.core import ch, pg
from server.core.errors import OrgRegistryUnavailableError, PreconditionFailedError
from server.identity.api.models_org_scim import OrgScimIssueInput, OrgScimRevokeInput
from server.identity.app import invites, org_scim, scim_groups
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.principals import acting_as, principal

CELL_TOKEN = "c" * 40


class _Tokens:
    """loom.org_scim_tokens, (org, token_hash) to whether the token is live, and the
    statements the module runs."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], bool] = {}

    async def fetchval(self, sql: str, *args: Any) -> bool:
        assert sql == org_scim_tokens._LIVE
        return self.rows.get((args[0], args[1]), False)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == org_scim_tokens._LIVE_ORGS
        return [{"org": org} for org in sorted({o for (o, _), live in self.rows.items() if live})]

    async def execute(self, sql: str, *args: Any) -> str:
        if sql.startswith("INSERT INTO loom.org_scim_tokens"):
            self.rows[(args[0], args[1])] = True
            return "INSERT 0 1"
        assert sql.startswith("UPDATE loom.org_scim_tokens SET revoked_at")
        hit = [
            key
            for key, live in self.rows.items()
            if live and key[0] == args[0] and args[1:] in ((), (key[1],))
        ]
        for key in hit:
            self.rows[key] = False
        return f"UPDATE {len(hit)}"


@pytest.fixture
def tokens(monkeypatch: pytest.MonkeyPatch) -> Any:
    table = _Tokens()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", table.fetch)
    monkeypatch.setattr(pg, "fetchval", table.fetchval)
    monkeypatch.setattr(pg, "execute", table.execute)
    monkeypatch.setattr(settings, "org_host_suffix", "loom.example")
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    monkeypatch.setattr(settings, "cell", "")
    org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)
    yield table
    org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)


@pytest.fixture(autouse=True)
def _platform_admin():
    """The ops change how the org's people are provisioned: a platform admin calls them here
    (`org_admin.own_authority`); test_org_admin_reach.py holds who else may."""
    with acting_as(principal("PLATFORM_ADMIN", service_account=False)):
        yield


async def _on_host(org: str, presented: str) -> str | None:
    bound = org_host.bind(org)
    try:
        return await org_scim_tokens.org_of(presented)
    finally:
        org_host.unbind(bound)


async def test_a_token_is_answered_once_stored_as_its_hash_and_revoked(tokens: _Tokens) -> None:
    body = OrgScimIssueInput(org="acme")
    issued = await org_scim.handle_issue(body)
    assert issued.token.startswith("lsco_") and len(issued.token) == len("lsco_") + 64
    assert issued.token_id == hashlib.sha256(issued.token.encode()).hexdigest()
    assert tokens.rows == {("acme", issued.token_id): True}
    assert issued.scim_url == "https://acme.loom.example/scim/v2"
    assert issued.token not in repr(issued)
    # The audit row, the replay cache and the diagnostics keep no copy of the token.
    audited = org_scim.issue_audit_subject(body, issued.model_dump())
    assert audited == {"org": "acme", "token_id": issued.token_id}
    op = OPERATIONS_BY_NAME["org.scim.issue"]
    assert op.retains_no_payload and not op.replays and not op.idempotent

    second = await org_scim.handle_issue(body)
    revoke = org_scim.handle_revoke
    one = OrgScimRevokeInput(org="acme", token_id=issued.token_id)
    # The revoke's audit row names the id in clear, as the issue's does, so the two match.
    assert OPERATIONS_BY_NAME["org.scim.revoke"].audit_subject is org_scim.revoke_audit_subject
    assert org_scim.revoke_audit_subject(one, {"revoked": 1}) == audited
    assert (await revoke(one)).revoked == 1
    assert (await revoke(one)).revoked == 0
    assert tokens.rows[("acme", second.token_id)]
    # Another org's revoke reaches none of this org's tokens; an empty id revokes them all.
    assert (await revoke(OrgScimRevokeInput(org="beta"))).revoked == 0
    assert (await revoke(OrgScimRevokeInput(org="acme"))).revoked == 1
    assert not any(tokens.rows.values())


async def test_an_issue_needs_org_hosts(tokens: _Tokens, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "org_host_suffix", "")
    with pytest.raises(PreconditionFailedError, match="LOOM_ORG_HOST_SUFFIX"):
        await org_scim.handle_issue(OrgScimIssueInput(org="acme"))
    assert not tokens.rows


async def test_an_org_whose_name_is_no_dns_label_takes_no_token_and_no_orgs_key(
    tokens: _Tokens, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org named before the name rule may hold a `/`, and then org `acme`'s revocation of
    `b/ana` is the key org `acme/b`'s of `ana` would be. Such an org has no host to take a
    token on: the issue refuses it, and no reader takes a key under its name."""
    key = revocation.org_scim_key("acme", "b/ana@example.com")
    assert revocation.org_scim_key("acme/b", "ana@example.com") == key
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({key}))
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({key.lower()}))
    now = int(time.time())
    assert revocation.is_revoked("b/ana@example.com", issued_at=now, org="acme")
    for org in ("acme/b", "Acme", "xn--acme"):
        assert revocation.scim_org(org) == ""
        assert not revocation.is_revoked("ana@example.com", issued_at=now, org=org)
        assert not revocation.revoked_outright_any_case("ana@example.com", org)
        jwt._check_org_scim({"sub": "ana@example.com", "iat": now}, org)
        with pytest.raises(PreconditionFailedError, match="has no org host"):
            await org_scim.handle_issue(OrgScimIssueInput(org=org))
    assert not tokens.rows


async def test_an_org_whose_name_is_reserved_takes_no_token(
    tokens: _Tokens, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org whose name is reserved, built-in or LOOM_ORG_RESERVED_NAMES, is a DNS label
    with no host: its host answers 421, so a token issued for it could never be used."""
    monkeypatch.setattr(settings, "org_reserved_names", "acme")
    for org in ("admin", "acme"):
        assert revocation.scim_org(org) == org
        assert not org_host.serves(org)
        with pytest.raises(PreconditionFailedError, match="has no org host"):
            await org_scim.handle_issue(OrgScimIssueInput(org=org))
    assert not tokens.rows


async def test_a_token_is_taken_on_its_orgs_host_alone_and_stops_once_revoked(
    tokens: _Tokens,
) -> None:
    token, token_id = await org_scim_tokens.issue("acme")
    assert await _on_host("acme", token) == "acme"
    assert await _on_host("beta", token) is None  # another org's host
    assert await _on_host("", token) is None  # the deployment's own host
    assert await _on_host("acme", CELL_TOKEN) is None
    assert await org_scim_tokens.holding_orgs() == frozenset({"acme"})
    assert await org_scim_tokens.holds_token("acme")
    assert not await org_scim_tokens.holds_token("beta")

    await org_scim_tokens.revoke("acme", token_id)
    assert await _on_host("acme", token) is None  # each request reads the row
    assert not await org_scim_tokens.holds_token("acme")  # this process at once


@pytest.fixture
def client(tokens: _Tokens, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The SCIM routes behind the host binding the server's gate makes, the users' reads and
    writes recorded with the org each was asked for."""
    asked: list[tuple[str, str]] = []

    async def page(start: int, count: int, **kw: Any) -> tuple[int, list[Any]]:
        asked.append(("page", kw.get("org", "")))
        return 0, []

    async def get(uid: str, *, org: str = "") -> None:
        asked.append(("get", org))

    async def delete(uid: str, *, org: str = "") -> bool:
        asked.append(("delete", org))
        return False

    async def create(user_name: str, email: str, *, org: str, **_: Any) -> dict[str, Any]:
        asked.append(("create", org))
        at = datetime(2026, 1, 1, tzinfo=UTC)
        return {
            "id": "u1",
            "user_name": user_name,
            "active": 1,
            "emails": "[]",
            "created_at": at,
            "updated_at": at,
        }

    monkeypatch.setattr(scim, "page", page)
    monkeypatch.setattr(scim, "create", create)
    monkeypatch.setattr(scim, "get", get)
    monkeypatch.setattr(scim, "delete", delete)
    monkeypatch.setattr(settings, "scim_token", CELL_TOKEN)
    app = FastAPI()

    @app.middleware("http")
    async def host(request: Request, call_next: Any) -> Any:
        bound = org_host.bind(org_host.org_of(request.headers.get("host", "")) or "")
        try:
            return await call_next(request)
        finally:
            org_host.unbind(bound)

    scim_groups.attach(app)
    scim_routes.attach(app)
    return TestClient(app), asked


async def test_an_org_tokens_requests_read_and_write_the_orgs_users_alone(
    tokens: _Tokens, client: Any
) -> None:
    c, asked = client
    token, token_id = await org_scim_tokens.issue("acme")

    def call(method: str, path: str, host: str, bearer: str = token) -> int:
        headers = {"Authorization": f"Bearer {bearer}", "Host": host}
        return int(c.request(method, f"/scim/v2{path}", headers=headers).status_code)

    assert call("GET", "/Users", "acme.loom.example") == 200
    assert call("GET", "/Users/u1", "acme.loom.example") == 404
    assert call("DELETE", "/Users/u1", "acme.loom.example") == 404
    # A new user's location is on the org's host, where alone the token is taken.
    created = c.post(
        "/scim/v2/Users",
        json={"userName": "ana@example.com", "emails": [{"value": "ana@example.com"}]},
        headers={"Authorization": f"Bearer {token}", "Host": "acme.loom.example"},
    )
    location = "https://acme.loom.example/scim/v2/Users/u1"
    assert created.status_code == 201 and created.headers["location"] == location
    assert created.json()["meta"]["location"] == location
    assert asked == [("page", "acme"), ("get", "acme"), ("delete", "acme"), ("create", "acme")]
    # Groups take it as they take the cell's token: an empty list, and nothing written.
    r = c.get(
        "/scim/v2/Groups", headers={"Authorization": f"Bearer {token}", "Host": "acme.loom.example"}
    )
    assert r.status_code == 200 and r.json()["Resources"] == []

    asked.clear()
    for host in ("beta.loom.example", "loom.example"):
        assert call("GET", "/Users", host) == 401
        assert call("GET", "/Groups", host) == 401
    # The cell's token keeps the cell's users, on any host.
    assert call("GET", "/Users", "acme.loom.example", CELL_TOKEN) == 200
    assert asked == [("page", "")]

    await org_scim_tokens.revoke("acme", token_id)
    assert call("GET", "/Users", "acme.loom.example") == 401


def test_an_orgs_users_have_ids_of_their_own() -> None:
    cell = scim.user_id("Ana@Example.com")
    assert cell == scim.user_id("ana@example.com")
    assert scim.user_id("ana@example.com", "acme") == scim.user_id(" ANA@example.com", "acme")
    assert (
        len(
            {cell, scim.user_id("ana@example.com", "acme"), scim.user_id("ana@example.com", "beta")}
        )
        == 3
    )


def test_a_deactivation_by_an_org_token_refuses_the_subjects_tokens_in_that_org_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    key = revocation.org_scim_key("acme", "ana@example.com")
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({key}))
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({key.lower()}))
    now = int(time.time())

    def check(org: str, **claims: Any) -> None:
        jwt._check_org_scim({"sub": "ana@example.com", "iat": now, **claims}, org)

    with pytest.raises(jwt.TokenError, match="deprovisioned in its org"):
        check("acme")
    # A token the person made, held by its creator, is refused with it.
    with pytest.raises(jwt.TokenError, match="deprovisioned in its org"):
        jwt._check_org_scim({"sub": "sa:bot", "creator": "ana@example.com", "iat": now}, "acme")
    check("beta")  # the same name in another org is another account
    check("*")
    # Every reader that takes SCIM's revocation as the subject's own row takes the org's in
    # that org: an invite's maker, a steward, an acted-for subject.
    assert revocation.is_revoked("ana@example.com", issued_at=now, org="acme")
    assert revocation.revoked_outright_any_case("Ana@Example.com", "acme")
    for org in ("", "beta", "-"):
        assert not revocation.is_revoked("ana@example.com", issued_at=now, org=org)
        assert not revocation.revoked_outright_any_case("ana@example.com", org)
    assert invites._revoked("acme", "ana@example.com", now)
    assert not invites._revoked("beta", "ana@example.com", now)


async def test_a_store_read_of_a_subjects_revocations_takes_the_orgs_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[str]] = []

    async def stored(keys: list[str]) -> list[dict[str, Any]]:
        asked.append(keys)
        key = revocation.org_scim_key("acme", "ana")
        return [{"jti": key, "issued_before": None}] if key in keys else []

    monkeypatch.setattr(revocation, "_read_revocations", stored)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await revocation.cutoffs(["ana"], org="acme") == {"ana": None}
    assert await revocation.subjects_revoked(["ana"], issued_at=1, org="acme")
    assert await revocation.cutoffs(["ana"], org="beta") == {}
    assert await revocation.cutoffs(["ana"], org="") == {}
    # One statement each: an org's key is read beside the subject's own.
    assert [len(keys) for keys in asked] == [4, 4, 4, 3]


async def test_clickhouse_alone_answers_503_and_reads_no_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_store(*_: Any) -> Any:
        raise AssertionError("ClickHouse alone reads no org SCIM token")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchval", "execute"):
        monkeypatch.setattr(pg, name, no_store)
    monkeypatch.setattr(settings, "org_host_suffix", "loom.example")
    with pytest.raises(OrgRegistryUnavailableError, match="LOOM_SCIM_TOKEN"):
        await org_scim.handle_issue(OrgScimIssueInput(org="acme"))
    with pytest.raises(OrgRegistryUnavailableError):
        await org_scim.handle_revoke(OrgScimRevokeInput(org="acme"))
    assert await _on_host("acme", "lsco_" + "a" * 64) is None
    assert not await org_scim_tokens.holds_token("acme")
    assert revocation.scim_org("acme") == ""
    # No org's key is read, not even one this process holds.
    key = revocation.org_scim_key("acme", "ana@example.com")
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({key}))
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({key}))
    assert not revocation.is_revoked("ana@example.com", issued_at=1, org="acme")
    assert not revocation.revoked_outright_any_case("ana@example.com", "acme")
    assert revocation._keys_of(["ana"], "acme") == revocation._keys_of(["ana"])
    jwt._check_org_scim({"sub": "ana@example.com", "iat": 1}, "acme")
    # With no cell token the routes are not mounted: no org token can reach them.
    monkeypatch.setattr(settings, "scim_token", "")
    app = FastAPI()
    scim_routes.attach(app)
    assert TestClient(app).get("/scim/v2/Users").status_code == 404


async def test_clickhouse_alone_sends_the_person_checks_statements_it_sent_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every ClickHouse statement of the reads that now take an org: the deactivation and
    delete checks, the reach of an email, an enforced cell's person decision and the
    revocation reads."""
    sent: list[tuple[str, Any]] = []

    class Recorder:
        async def query_one(self, sql: str, *, params: Any = None, **_: Any) -> Any:
            sent.append((sql, params))
            return {"qualified": []} if "qualified" in sql else None

        async def query_all(self, sql: str, *, params: Any = None, **_: Any) -> list[Any]:
            sent.append((sql, params))
            return []

    async def addresses(self: Any, subject: str) -> tuple[set[str], set[str]]:
        return {"ana@example.com"}, {"ana@example.com"}

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(scim, "get_client", lambda: Recorder())
    monkeypatch.setattr(ch, "get_client", lambda: Recorder())
    monkeypatch.setattr(scim_people._Decision, "account_emails", addresses)
    emails = ["ana@example.com", "bo@example.com"]

    async def checks(org: str) -> list[tuple[str, Any]]:
        sent.clear()
        assert not await scim.any_deactivated(emails, org=org)
        assert not await scim.deleted_subjects(["ana"], org=org)
        assert await scim._subjects("ana@example.com", org) == {}
        decision = scim_people._Decision(org, "ana", "", time.monotonic() + 10)
        assert await decision.person_refused("ana")
        assert await revocation.cutoffs(["ana"], org=org) == {}
        assert not await revocation.subjects_revoked(["ana"], issued_at=1, org=org)
        return list(sent)

    assert await checks("acme") == await checks("")
