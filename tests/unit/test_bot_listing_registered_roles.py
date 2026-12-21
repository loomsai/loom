"""The bot listing answers a platform admin, and the host command an operator, the
registry as it is saved: every bot of the orgs that admit the caller (the host command:
of every org) with each `namespace=role` it is registered with, a restricted namespace's
included. The listing asks no classification, reads no grant and writes no audit row. A
registration on a restricted namespace admits no bot by itself: the gate asks for a live
direct grant on the token's own subject."""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth import aliases, machines
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo, mint_token, verify_token
from server.cli import bots as bot_cli
from server.identity.app import admin_account_routes
from server.operations.base import Role

RESTRICTED = {"acme": frozenset({"vault"}), "globex": frozenset({"crypt"})}
# name -> (active, namespace_roles), as the listing answers the three bots of `registry`
REGISTERED = {
    "acme-ci": (True, ["triage=writer", "vault=writer"]),
    "globex-ci": (True, ["crypt=admin"]),
    "globex-old": (False, ["crypt=viewer"]),
}
# The keys of one listed bot.
LISTED = {
    "name",
    "org",
    "active",
    "namespace_roles",
    "key",
    "issuer",
    "audience",
    "claims",
    "agent_claim",
    "jwks_uri",
    "max_token_s",
    "max_agents",
    "max_access_token_s",
    "platform_admin",
    "updated_by",
}


def _row(
    name: str, org: str, ns_roles: list[tuple[str, str]], *, active: int = 1
) -> dict[str, Any]:
    return {
        "name": name,
        "org": org,
        "active": active,
        "ns_roles": ns_roles,
        "has_key": 1,
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1000,
        "max_access_token_s": 3600,
        "platform_admin": 0,
        "updated_by": "cli:root",
    }


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Three registered bots; `vault` is restricted in `acme` and `crypt` in `globex`, and
    each org's classification snapshot is warm, as on a replica whose gate has read it.
    Grants come from `state["grants"]`; `state["asked"]` holds each org whose
    classification was read, `state["granted"]` each grant read and `state["audit"]`
    each audit row written."""
    import server.code.domain.index.repos as repos
    import server.settings as st
    from server.insights.app import admin_routes
    from server.observability import audit

    state: dict[str, Any] = {
        "grants": {},
        "asked": [],
        "granted": [],
        "audit": [],
        "unreadable": False,
    }

    async def listed() -> list[dict[str, Any]]:
        return [
            _row("acme-ci", "acme", [("triage", "writer"), ("vault", "writer")]),
            _row("globex-ci", "globex", [("crypt", "admin")]),
            _row("globex-old", "globex", [("crypt", "viewer")], active=0),
        ]

    async def restricted_set(org: str) -> frozenset[str]:
        state["asked"].append(org)
        if state["unreadable"]:
            raise ClassificationUnavailable("the directory cannot be read")
        return RESTRICTED.get(org, frozenset())

    async def grant(org: str, namespace: str, subject: str) -> Role | None:
        state["granted"].append((org, namespace, subject))
        return state["grants"].get((org, namespace, subject))

    async def emit(event_type: str, **row: Any) -> str:
        state["audit"].append((event_type, row))
        return ""

    monkeypatch.setattr(machines, "listed", listed)
    monkeypatch.setattr(nc, "restricted_set", restricted_set)
    # The snapshot the real `restricted_set` fills, so `is_restricted_cached` answers.
    monkeypatch.setattr(
        nc, "_cache", {org: (float("inf"), names) for org, names in RESTRICTED.items()}
    )
    monkeypatch.setattr(repos, "config_entry", lambda org, namespace: None)
    monkeypatch.setattr(authz, "grant_role_for", grant)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(st.settings, "restricted_serve", True)
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    return state


def _platform_admin() -> str:
    return mint_token(subject="ops", org="acme", namespaces=["*"], roles=["platform_admin"])


def _bot_token() -> AuthInfo:
    """The token `acme-ci` is issued: its subject, and the namespaces and the role map
    of its registration."""
    return verify_token(
        mint_token(
            subject="sa:acme-ci",
            org="acme",
            namespaces=["triage", "vault"],
            roles=[],
            ns_roles={"triage": "writer", "vault": "writer"},
            ttl_seconds=3600,
            is_service_account=True,
        )
    )


def _listing(token: str) -> Any:
    app = FastAPI()
    app.include_router(admin_account_routes.router)
    return TestClient(app).post("/v1/admin/bots.list", headers={"Authorization": f"Bearer {token}"})


def _registered(answer: Any) -> dict[str, tuple[bool, list[str]]]:
    assert answer.status_code == 200, answer.text
    listed = answer.json()["bots"]
    for b in listed:
        assert set(b) == LISTED, b["name"]
    return {b["name"]: (b["active"], b["namespace_roles"]) for b in listed}


def _reads(registry: dict[str, Any]) -> tuple[list[Any], ...]:
    """What the fixture recorded so far: the classification reads, the grant reads and
    the audit rows."""
    return tuple(list(registry[k]) for k in ("asked", "granted", "audit"))


async def _refused(auth: AuthInfo, role: Role, org: str, namespace: str) -> None:
    with pytest.raises(PermissionError):
        await authz.check_authorized(auth, role, org=org, namespace=namespace)


async def test_the_listing_shows_every_registered_role_in_every_org(registry) -> None:
    token = _platform_admin()
    assert _registered(_listing(token)) == REGISTERED
    # The registry is answered as saved: no classification read, no grant read, no audit row.
    assert _reads(registry) == ([], [], [])
    # The same caller reads neither restricted namespace, and reads the standard one.
    caller = verify_token(token)
    await _refused(caller, Role.VIEWER, "acme", "vault")
    await _refused(caller, Role.VIEWER, "globex", "crypt")
    await authz.check_authorized(caller, Role.VIEWER, org="acme", namespace="triage")
    # The gate read the classification of each org it was asked about.
    assert set(registry["asked"]) == {"acme", "globex"}


async def test_the_listing_answers_while_the_classification_cannot_be_read(registry) -> None:
    registry["unreadable"] = True
    assert _registered(_listing(_platform_admin())) == REGISTERED
    assert _reads(registry) == ([], [], [])
    # The gate does ask it: the bot's granted token is refused until it can be read.
    registry["grants"][("acme", "vault", "sa:acme-ci")] = Role.WRITER
    await _refused(_bot_token(), Role.WRITER, "acme", "vault")
    registry["unreadable"] = False
    await authz.check_authorized(_bot_token(), Role.WRITER, org="acme", namespace="vault")


async def test_the_listing_answers_with_restricted_reads_switched_off(
    registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.settings as st

    registry["grants"][("acme", "vault", "sa:acme-ci")] = Role.WRITER
    await authz.check_authorized(_bot_token(), Role.WRITER, org="acme", namespace="vault")
    monkeypatch.setattr(st.settings, "restricted_serve", False)
    await _refused(_bot_token(), Role.WRITER, "acme", "vault")
    before = _reads(registry)
    assert _registered(_listing(_platform_admin())) == REGISTERED
    assert _reads(registry) == before


def test_the_host_command_prints_every_registered_role(
    registry, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(bot_cli, "run_connected", lambda run, **_declared: asyncio.run(run(None)))
    assert bot_cli._cmd_list(argparse.Namespace()) == 0
    printed = {line.split()[0]: line for line in capsys.readouterr().out.splitlines()}
    assert printed.keys() == REGISTERED.keys()
    for name, (_active, pairs) in REGISTERED.items():
        assert ", ".join(pairs) in printed[name]
    assert _reads(registry) == ([], [], [])


@pytest.mark.parametrize("role", ["writer", "admin", "org_admin"])
def test_only_a_platform_admin_reads_the_listing(registry, role: str) -> None:
    answer = _listing(mint_token(subject="lee", org="acme", namespaces=["*"], roles=[role]))
    assert answer.status_code == 403, answer.text
    assert answer.json()["detail"]["code"] == "AUTH_INSUFFICIENT"


def test_a_scoped_platform_admin_token_is_refused(registry) -> None:
    scoped = mint_token(
        subject="ops",
        org="acme",
        namespaces=["triage"],
        roles=["platform_admin"],
        ns_roles={"triage": "admin"},
    )
    answer = _listing(scoped)
    assert answer.status_code == 403, answer.text
    assert answer.json()["detail"]["code"] == "AUTH_INSUFFICIENT"


async def test_a_registration_on_a_restricted_namespace_admits_only_with_a_direct_grant(
    registry,
) -> None:
    bot = _bot_token()
    # A standard namespace: the registration alone admits.
    await authz.check_authorized(bot, Role.WRITER, org="acme", namespace="triage")
    # The restricted one: the token names it at writer and no grant is live.
    await _refused(bot, Role.VIEWER, "acme", "vault")
    await _refused(bot, Role.WRITER, "acme", "vault")
    # On a namespace that is not a repository, the lower of the registered role and the
    # direct grant is the ceiling.
    registry["grants"][("acme", "vault", "sa:acme-ci")] = Role.VIEWER
    await authz.check_authorized(bot, Role.VIEWER, org="acme", namespace="vault")
    await _refused(bot, Role.WRITER, "acme", "vault")
    registry["grants"][("acme", "vault", "sa:acme-ci")] = Role.ADMIN
    await authz.check_authorized(bot, Role.WRITER, org="acme", namespace="vault")
    await _refused(bot, Role.ADMIN, "acme", "vault")


async def test_an_agent_of_a_trust_needs_the_grant_on_its_own_subject(registry) -> None:
    agent = AuthInfo(
        subject="sa:fleet:a1",
        org="acme",
        namespaces=("fleet-a1", "vault"),
        roles=(),
        is_service_account=True,
        ns_roles=(("fleet-a1", "writer"), ("vault", "writer")),
        parent_subjects=("sa:fleet",),
    )
    await _refused(agent, Role.VIEWER, "acme", "vault")
    # A grant on the trust's subject does not reach its agents: the gate reads the grant
    # of the agent's subject, and no alias ties that subject to another.
    assert await aliases.aliases_of("acme", "sa:fleet:a1") == ["sa:fleet:a1"]
    registry["grants"][("acme", "vault", "sa:fleet")] = Role.WRITER
    await _refused(agent, Role.VIEWER, "acme", "vault")
    registry["grants"][("acme", "vault", "sa:fleet:a1")] = Role.WRITER
    await authz.check_authorized(agent, Role.WRITER, org="acme", namespace="vault")
