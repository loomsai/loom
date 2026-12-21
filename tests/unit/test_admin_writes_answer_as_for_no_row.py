"""A platform-admin account route that finds its row by a name its body gave answers a
row in an org that refuses the caller as it answers a name nobody holds.

`bots.disable`, `bots.provision_agent`, `sso.unlink`, `sso.password_link` and `sso.adopt`
read the row first and its org from the row. In an org where the subject the token acts
for is refused the row reads as missing: the answer is that of a name no org holds, and
nothing is written. `bots.create` over a name such an org holds answers 403 and names the
bot alone, since a bot's name is one across the deployment; its refusal of a name or of
a token another trust could take names that trust only where its org admits the caller.
`sso.link` to an address an account of such an org names answers its 422 and names the
address alone. The reason an `sso.adopt` plan gives for an address that already signs in
with SSO is read across the deployment and names no org. A call whose body names the org
answers that org's 403, the same for a held and an unheld name. On a route that acts in
the org of the row it finds, an org that admits the subject and that the cell refuses,
and a decision that cannot be read, answer as they do for a call naming the org. The
trust or the account a 422 would name is in an org the route does not act in, so only
the subject's decision is asked there: one in a suspended org is still named, and a
decision that cannot be read answers 503. An `sso.adopt` that applies without
`keep_tokens` cuts off the tokens of each owner it links by a cutoff that names no org, so
it is applied only for a caller every org admits; any other caller answers one 403, the
same for every body whose org is active here and admits the caller, before the plan is
read. A body whose org admits the caller and is suspended answers 403 `ORG_SUSPENDED`."""

from __future__ import annotations

import ast
import contextlib
import inspect
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from server.auth import agents, machines, revocation, sso_links
from server.auth.jwt import mint_token
from server.core import leases, org_registry
from server.core.ch import current_query_tag
from server.identity.app import account_admin, admin_account_routes
from server.identity.app import password_link as links
from server.identity.store import namespaces
from server.insights.app import admin_routes
from tests.unit.test_admin_listings_keep_to_admitted_orgs import _client, _refusing

_KEY = machines.generate_key()[1].decode()
# The org that refuses the caller. No bot, email or namespace below holds its name, so an
# answer that carries it names the org.
_REFUSING = "globex"

_ISSUER = "https://ci.example"
_BOTS: dict[str, dict[str, Any]] = {
    "fleet": {
        "name": "fleet",
        "org": _REFUSING,
        "agent_claim": "sub",
        "active": 1,
        "issuer": _ISSUER,
        "claims": {"tenant_id": "g"},
    },
    "paused-bot": {"name": "paused-bot", "org": "paused", "agent_claim": "sub", "active": 1},
    "acme-ci": {"name": "acme-ci", "org": "acme", "agent_claim": "sub", "active": 1},
}
# (email, org, namespace) of each SSO account, linked and with no password.
_SSO = (
    ("gil@corp.example", _REFUSING, "gil"),
    ("lee@corp.example", "acme", "lee"),
    ("lee@corp.example", _REFUSING, "lee-g"),
    ("kim@corp.example", "acme", "kim"),
    ("kim@corp.example", "initech", "kim-i"),
    ("sue@corp.example", "paused", "sue"),
)
# (email, org, namespace) of each password account no link reaches.
_PASSWORD = (
    ("pat@old.example", "acme", "pat"),
    ("pat@old.example", _REFUSING, "pat-g"),
    ("bot@old.example", _REFUSING, "bot"),
    ("ren@solo.example", _REFUSING, "ren"),
    ("amy@paused.example", "paused", "amy"),
)
# The password account `sso.link` points at an address.
_LINKED = {
    "org": "acme",
    "namespace": "pat",
    "active": True,
    "password_hash": "h",
    "contact_email": "pat@old.example",
    "owner_email": "pat",
    "tags": [],
    "updated_at": datetime(2026, 1, 1),
}


class _World:
    """Stand-ins for what the seven routes read, and `writes`, what they would write.
    `on_sso` holds the addresses that already sign in with SSO, in whichever org. The
    namespace directory holds the orgs of the accounts above; `tags` is the query tag of
    each read of it, and `directory_down` makes the read fail."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.writes: list[tuple[Any, ...]] = []
        self.suspended: dict[str, str] = {}
        self.on_sso: set[str] = set()
        self.tags: list[str] = []
        self.directory_down = False
        patch = monkeypatch.setattr

        async def directory_orgs(**_: Any) -> list[str]:
            self.tags.append(current_query_tag())
            if self.directory_down:
                raise OSError("the statement failed")
            return sorted({org for _, org, _ in (*_SSO, *_PASSWORD)})

        async def get(name: str, *, active_only: bool = True, ch: Any = None) -> Any:
            return dict(_BOTS[name]) if name in _BOTS else None

        async def listed() -> list[dict[str, Any]]:
            return [{"issuer": "", "claims": {}, **bot} for bot in _BOTS.values()]

        async def fetch_row(org: str, namespace: str) -> Any:
            return dict(_LINKED) if (org, namespace) == ("acme", "pat") else None

        async def linked(email: str) -> list[tuple[str, str]]:
            return [(org, ns) for e, org, ns in _SSO if e == email]

        async def sso_accounts(email: str, org: str = "") -> list[dict[str, Any]]:
            return [
                {"org": o, "namespace": ns} for e, o, ns in _SSO if e == email and org in ("", o)
            ]

        async def unlinked_in_domain(domain: str, org: str = "") -> list[dict[str, Any]]:
            return [
                {
                    "contact_email": e,
                    "org": o,
                    "namespace": ns,
                    "owner_email": e,
                    "created_at": "2026-01-01 00:00:00",
                }
                for e, o, ns in _PASSWORD
                if e.endswith("@" + domain) and org in ("", o)
            ]

        async def reached_by_sso(emails: list[str]) -> dict[str, bool]:
            return dict.fromkeys(self.on_sso & set(emails), True)

        async def unlink(email: str, accounts: list[tuple[str, str]], by: str) -> None:
            if accounts:  # an email with no account unlinks nothing
                self.writes.append(("unlink", email, accounts))

        async def link_live(email: str, accounts: Any, by: str) -> Any:
            self.writes.append(("link", email, accounts))
            return accounts

        async def make_link(email: str, accounts: Any, *, by: str) -> str:
            self.writes.append(("password_link", email, [a["namespace"] for a in accounts]))
            return "the-code"

        async def local_states() -> dict[str, str]:
            return self.suspended

        @contextlib.asynccontextmanager
        async def holding(key: str, **_: Any) -> AsyncIterator[bool]:
            yield True  # the address's claim, which a link holds while it reads and writes

        async def is_active(org: str, namespace: str) -> bool:
            return True

        async def not_revoked(subject: str) -> bool:
            return False

        patch(admin_routes.admin_repo, "directory_orgs", directory_orgs)
        patch(machines, "get", get)
        patch(machines, "listed", listed)
        patch(machines, "save", self._write("save"))
        patch(namespaces, "fetch_row", fetch_row)
        patch("server.core.ch.get_client", lambda: self)
        patch(agents, "ensure_namespace", self._write("ensure_namespace"))
        patch(account_admin, "end_tokens", self._write("end_tokens"))
        patch(account_admin.audit, "emit", self._write("audit"))
        patch(revocation, "cut_off", self._write("cut_off"))
        patch(revocation, "wait_out", self._write("wait_out"))
        patch(revocation, "revoked_outright", not_revoked)
        patch(namespaces, "is_active", is_active)
        patch(sso_links, "linked", linked)
        patch(sso_links, "unlink", unlink)
        patch(sso_links, "unlinked_in_domain", unlinked_in_domain)
        patch(sso_links, "reached_by_sso", reached_by_sso)
        patch(sso_links, "link_live", link_live)
        patch(links, "sso_accounts", sso_accounts)
        patch(links, "make_link", make_link)
        patch(org_registry, "local_states", local_states)
        patch(leases, "holding", holding)
        patch(account_admin.settings, "oauth_login_provider", "oidc")
        patch(admin_account_routes.oauth.settings, "oauth_issuer", "https://loom.example")

    async def query_one(self, sql: str, params: Any = None) -> Any:
        """The one statement a link reads here: an active account that names the address."""
        assert "contact_email = {email:String}" in sql, sql
        held = [(o, ns) for e, o, ns in (*_SSO, *_PASSWORD) if e == params["email"]]
        return {"org": held[0][0], "namespace": held[0][1]} if held else None

    def _write(self, what: str) -> Any:
        async def write(*args: Any, **kwargs: Any) -> Any:
            if what != "wait_out":  # the wait for a cutoff writes nothing
                self.writes.append((what, *args))
            return None

        return write


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """Auth on, the rows above, and `globex` refusing the caller."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _refusing(monkeypatch, _REFUSING)
    return _World(monkeypatch)


def _post(route: str, body: dict[str, Any]) -> Any:
    """The call of a person signed in as a platform admin of org `acme`: a service
    account's token may not change how an account signs in."""
    token = mint_token(
        "ops",
        "acme",
        ["*"],
        ["platform_admin"],
        is_service_account=False,
        session_id="s-1",
        first_party=True,
    )
    return _client().post(
        f"/v1/admin/{route}", json=body, headers={"Authorization": f"Bearer {token}"}
    )


def _refusal(answer: Any) -> dict[str, Any]:
    refusal: dict[str, Any] = answer.json()["detail"]
    return refusal


_CREATE = {"org": "acme", "namespace_roles": ["triage=writer"], "public_key_pem": _KEY}
# Each route that finds a row by a name its body gave: the name a refusing org holds, a
# name nobody holds, and the rest of the body.
_FOUND_BY_NAME: dict[str, tuple[str, str, str, dict[str, Any]]] = {
    "bots.disable": ("name", "fleet", "nosuch", {}),
    "bots.provision_agent": ("name", "fleet", "nosuch", {"agent": "a1"}),
    "sso.unlink": ("email", "gil@corp.example", "nobody@corp.example", {}),
    "sso.password_link": ("email", "gil@corp.example", "nobody@corp.example", {}),
    "sso.adopt": ("domain", "solo.example", "empty.example", {}),
    "bots.create": ("name", "fleet", "nosuch", _CREATE),
    "sso.link": (
        "email",
        "gil@corp.example",
        "nobody@corp.example",
        {"org": "acme", "namespace": "pat"},
    ),
}
# What each answers for the name nobody holds.
_NO_ROW = {
    "bots.disable": (200, {"disabled": False}),
    "bots.provision_agent": (422, "no active bot '<name>' with an agent claim"),
    "sso.unlink": (200, {"unlinked": []}),
    "sso.password_link": (422, "<name> has no SSO account (one without a password)"),
    "sso.adopt": (200, {"accounts": [], "applied": False, "linked": 0, "revokes_tokens": True}),
}


@pytest.mark.parametrize("route", sorted(_FOUND_BY_NAME))
def test_a_row_in_a_refusing_org_is_answered_as_no_row(world: _World, route: str) -> None:
    """The census of the rule. Fails when a route answers a row of the refusing org with
    anything but its answer for a name nobody holds, when it names the org, or when it
    writes."""
    field, held, unheld, rest = _FOUND_BY_NAME[route]
    answer = _post(route, {field: held, **rest})
    assert _REFUSING not in answer.text
    assert world.writes == []
    if route == "bots.create":
        # The name is one across the deployment, so the create cannot answer as if it
        # were free: it is refused, naming the bot the body named.
        for replace in (False, True):
            refused = _post(route, {field: held, **rest, "replace": replace})
            assert refused.status_code == 403, refused.text
            assert _refusal(refused)["code"] == "AUTH_INSUFFICIENT"
            assert repr(held) in _refusal(refused)["message"]
            assert _REFUSING not in refused.text and world.writes == []
        return
    if route == "sso.link":
        # An address is one across the deployment, so the link cannot go on as if no
        # account named it: it is refused, naming the address the body named and neither
        # the account nor a command that would name it.
        assert (answer.status_code, _refusal(answer)["code"]) == (422, "VALIDATION_FAILED")
        message = _refusal(answer)["message"]
        assert message.startswith(f"{held} is already ")
        assert not {"/gil", "--org", "--namespace", "claim-release"} & set(message.split())
        assert "/" not in message and "`" not in message
        return
    no_row = _post(route, {field: unheld, **rest})
    status, body = _NO_ROW[route]
    assert (answer.status_code, no_row.status_code) == (status, status), answer.text
    if isinstance(body, dict):
        assert answer.json() == no_row.json() == body
    else:
        assert _refusal(no_row)["message"] == body.replace("<name>", unheld)
        assert _refusal(answer)["message"] == body.replace("<name>", held)
        assert _refusal(answer)["code"] == _refusal(no_row)["code"] == "VALIDATION_FAILED"


def test_every_route_that_admits_a_found_row_is_in_the_table() -> None:
    """Fails when a route of the module passes a verdict of a found row's org to
    `account_admin`, to act on the row or to name it in a refusal, and has no row in the
    census table above."""
    admits = set()
    for node in ast.parse(inspect.getsource(admin_account_routes)).body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        paths = [
            d.args[0].value
            for d in node.decorator_list
            if isinstance(d, ast.Call) and isinstance(d.args[0], ast.Constant)
        ]
        calls = {
            c.func.id
            for c in ast.walk(node)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
        }
        if paths and calls & {"_admit", "_may_name"}:
            admits.add(paths[0].removeprefix("/v1/admin/"))
    assert admits == set(_FOUND_BY_NAME)


def test_sso_unlink_naming_no_org_unlinks_where_the_caller_is_admitted(world: _World) -> None:
    """Fails when an unlink naming no org stops at an org that refuses the caller, or
    unlinks or lists an account there."""
    answer = _post("sso.unlink", {"email": "lee@corp.example"})
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"unlinked": [{"org": "acme", "namespace": "lee"}]}
    assert world.writes[0] == ("unlink", "lee@corp.example", [("acme", "lee")])
    assert [w[0] for w in world.writes] == ["unlink", "audit"]


def test_sso_password_link_counts_the_accounts_of_admitting_orgs(world: _World) -> None:
    """Fails when an account in a refusing org counts toward the orgs of an email: one
    admitting org answers the link, several the refusal that lists them."""
    one = _post("sso.password_link", {"email": "lee@corp.example"})
    assert one.status_code == 200, one.text
    assert one.json()["namespaces"] == ["lee"]
    assert world.writes == [("password_link", "lee@corp.example", ["lee"])]

    several = _post("sso.password_link", {"email": "kim@corp.example"})
    assert several.status_code == 422, several.text
    assert _refusal(several)["message"] == (
        "kim@corp.example has accounts in ['acme', 'initech']; name the org"
    )
    assert len(world.writes) == 1


@pytest.mark.parametrize("apply", [False, True])
def test_sso_adopt_plans_as_a_call_naming_each_admitting_org(world: _World, apply: bool) -> None:
    """Fails when a plan naming no org differs from the plan of the one admitting org: a
    row of a refusing org listed, a skip reason that counts its accounts, or a `skip`
    email only it holds accepted."""
    # An org refuses the caller, so the plan is applied with the tokens kept.
    body = {"domain": "old.example", "apply": apply, "keep_tokens": apply}
    spanning = _post("sso.adopt", body)
    assert spanning.status_code == 200, spanning.text
    # Applied, the one account of the admitting org is linked and nothing else is.
    assert [w[0] for w in world.writes] == (["link", "audit"] if apply else [])
    assert [w[1:] for w in world.writes if w[0] == "link"] == (
        [("pat@old.example", [("acme", "pat")])] if apply else []
    )
    world.writes.clear()
    named = _post("sso.adopt", {**body, "org": "acme"})
    assert spanning.json() == named.json()
    (account,) = spanning.json()["accounts"]
    # Its other account is in the refusing org: not "accounts in several orgs".
    assert (account["org"], account["namespace"], account["skip"]) == ("acme", "pat", "")
    assert spanning.json()["linked"] == (1 if apply else 0)

    world.writes.clear()
    skipped = _post("sso.adopt", {**body, "skip": ["bot@old.example"]})
    unmatched = _post("sso.adopt", {**body, "skip": ["nobody@old.example"]})
    assert skipped.status_code == unmatched.status_code == 422
    assert _refusal(skipped)["message"] == (
        "no unlinked account at old.example has email bot@old.example"
    )
    assert _refusal(unmatched)["message"].endswith("has email nobody@old.example")
    assert world.writes == []


def test_sso_link_names_the_account_of_an_org_that_admits_the_caller(world: _World) -> None:
    """Fails when a link to an address an account of an admitting org names loses the
    account, or the command that releases it, from its refusal."""
    answer = _post("sso.link", {"email": "kim@corp.example", "org": "acme", "namespace": "pat"})
    assert answer.status_code == 422, answer.text
    assert _refusal(answer)["message"] == (
        "kim@corp.example is already acme/kim's (an earlier SSO sign-in made it?): "
        "`loom claim-release --org acme --namespace kim` first; its memories stay behind "
        "in it, and grants made to it must be made again"
    )
    assert world.writes == []


def test_sso_link_names_the_account_of_a_suspended_org_that_admits_the_caller(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a link to an address an account of a suspended org names answers the
    cell's refusal of that org, in which the link does nothing, in place of its 422 with
    the account and the command that releases it; when a decision on that org that cannot
    be read answers anything but 503; or when either writes."""
    body = {"email": "sue@corp.example", "org": "acme", "namespace": "pat"}
    world.suspended = {"paused": "suspended"}
    named = _post("sso.link", body)
    assert (named.status_code, _refusal(named)["code"]) == (422, "VALIDATION_FAILED")
    assert _refusal(named)["message"] == (
        "sue@corp.example is already paused/sue's (an earlier SSO sign-in made it?): "
        "`loom claim-release --org paused --namespace sue` first; its memories stay behind "
        "in it, and grants made to it must be made again"
    )

    world.suspended = {}
    _refusing(monkeypatch, unreadable="paused")
    assert _post("sso.link", body).status_code == 503
    assert world.writes == []


_TRUST = {
    "org": "acme",
    "namespace_roles": ["triage=writer"],
    "audience": "loom",
    "claims": ["repository=acme/app"],
}
# A create that the trust `fleet` of the refusing org stands in the way of: by its name,
# whose agents' namespaces it would share, and by a token both trusts could take.
_COLLIDING = {
    "name": (
        {"name": "fleet-east", "issuer": "https://east.example", "agent_claim": "sub", **_TRUST},
        "name: its agents' namespaces could be those of {}",
        "trust 'fleet'",
    ),
    "token": (
        {"name": "team-x", "issuer": _ISSUER, "agent_claim": "agent_id", **_TRUST},
        "a token this trust takes could also meet {}",
        "'fleet'",
    ),
}


@pytest.mark.parametrize("collides_by", sorted(_COLLIDING))
def test_a_bot_create_names_a_colliding_trust_only_where_its_org_admits_the_caller(
    world: _World, monkeypatch: pytest.MonkeyPatch, collides_by: str
) -> None:
    """Fails when the 422 of a create that collides with a trust of a refusing org names
    that trust; when the status or the code changes; when a caller every org admits loses
    the name; or when a trust in a suspended org that admits the caller turns the 422
    into the cell's refusal."""
    body, text, named = _COLLIDING[collides_by]
    refused = _post("bots.create", body)
    assert (refused.status_code, _refusal(refused)["code"]) == (422, "VALIDATION_FAILED")
    assert _refusal(refused)["message"] == text.format("another trust")
    assert "fleet'" not in refused.text and _REFUSING not in refused.text

    _refusing(monkeypatch)
    world.suspended = {_REFUSING: "suspended"}
    admitted = _post("bots.create", body)
    assert (admitted.status_code, _refusal(admitted)["code"]) == (422, "VALIDATION_FAILED")
    assert _refusal(admitted)["message"] == text.format(named)

    world.suspended = {}
    _refusing(monkeypatch, unreadable=_REFUSING)
    assert _post("bots.create", body).status_code == 503
    assert world.writes == []


@pytest.mark.parametrize("apply", [False, True])
def test_sso_adopt_reads_an_sso_sign_in_across_the_deployment_and_names_no_org(
    world: _World, apply: bool
) -> None:
    """Fails when the reason an address that already signs in with SSO is skipped for,
    which is read across every org, names an org or a namespace, or when such an
    account is adopted. The account of the refusing org is not listed."""
    world.on_sso = {"pat@old.example"}
    body = {"domain": "old.example", "apply": apply, "keep_tokens": apply}
    answer = _post("sso.adopt", body)
    assert answer.status_code == 200, answer.text
    (account,) = answer.json()["accounts"]
    assert (account["org"], account["namespace"]) == ("acme", "pat")
    assert account["skip"] == "already signs in with SSO; link by its password instead"
    assert _REFUSING not in answer.text and "pat-g" not in answer.text
    assert answer.json()["linked"] == 0 and world.writes == []


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("bots.disable", {"name": "paused-bot"}),
        ("bots.provision_agent", {"name": "paused-bot", "agent": "a1"}),
        ("bots.create", {"name": "paused-bot", **_CREATE, "replace": True}),
        ("sso.unlink", {"email": "sue@corp.example"}),
        ("sso.password_link", {"email": "sue@corp.example"}),
        ("sso.adopt", {"domain": "paused.example", "apply": True, "keep_tokens": True}),
    ],
)
def test_a_cells_refusal_and_an_unread_decision_still_answer(
    world: _World, monkeypatch: pytest.MonkeyPatch, route: str, body: dict[str, Any]
) -> None:
    """Fails when a row in an org that admits the subject and is suspended, or in one
    whose decision cannot be read, is answered as no row or written to."""
    world.suspended = {"paused": "suspended"}
    suspended = _post(route, body)
    assert (suspended.status_code, _refusal(suspended)["code"]) == (403, "ORG_SUSPENDED")

    world.suspended = {}
    _refusing(monkeypatch, unreadable="paused")
    unread = _post(route, body)
    assert unread.status_code == 503, unread.text
    assert world.writes == []


@pytest.mark.parametrize(
    ("route", "field", "held", "unheld"),
    [
        ("sso.unlink", "email", "gil@corp.example", "nobody@corp.example"),
        ("sso.password_link", "email", "gil@corp.example", "nobody@corp.example"),
        ("sso.adopt", "domain", "solo.example", "empty.example"),
    ],
)
def test_a_call_naming_the_org_answers_its_403(
    world: _World, route: str, field: str, held: str, unheld: str
) -> None:
    """Fails when a call that names the refusing org answers differently for a name the
    org holds and one it does not: the caller named the org, and learns nothing more."""
    answers = [_post(route, {field: name, "org": _REFUSING}) for name in (held, unheld)]
    assert [a.status_code for a in answers] == [403, 403]
    assert answers[0].json() == answers[1].json()
    assert _refusal(answers[0])["code"] == "AUTH_INSUFFICIENT"
    assert f"org {_REFUSING!r}" in _refusal(answers[0])["message"]
    assert world.writes == []


_ADOPT_REFUSED = (
    "an adopt cuts off the tokens of the accounts' owners in every org, and an org refuses "
    "the subject this token acts for: send it with `keep_tokens`, as a caller every org "
    "admits, or run `loom sso adopt` on the host"
)


def test_an_adopt_that_cuts_tokens_off_is_applied_only_for_a_caller_every_org_admits(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An adopt that applies without `keep_tokens` cuts off each owner it links by a
    cutoff that names no org and holds in every org. Fails when a caller one org refuses
    applies one, when the refusal differs among the bodies whose org is active here and
    admits the caller, names an org, a domain or an account, or when a refused call
    writes; when a body that names an org that refuses the caller is answered anything
    but that org's 403, or one that names a suspended org that admits the caller
    anything but 403 `ORG_SUSPENDED`, or either after every org was asked; when a
    service account's token applies one with `keep_tokens`; when a person's same call
    with `keep_tokens` does not link or writes a cutoff; when the plan is not answered;
    when a caller every org admits is refused; or when the directory is read under
    another query tag."""
    bodies: list[dict[str, Any]] = [
        {"domain": "old.example", "apply": True},
        {"domain": "old.example", "org": "acme", "apply": True},
        {"domain": "empty.example", "apply": True},
        {"domain": "old.example", "apply": True, "skip": ["nobody@old.example"]},
    ]
    refused = [_post("sso.adopt", body) for body in bodies]
    assert [r.status_code for r in refused] == [403] * 4
    assert len({r.text for r in refused}) == 1  # one message, whatever the body
    detail = _refusal(refused[0])
    assert (detail["code"], detail["message"]) == ("AUTH_INSUFFICIENT", _ADOPT_REFUSED)
    assert not [n for n in (_REFUSING, "acme", "pat", ".example") if n in refused[0].text]
    assert world.writes == []
    assert world.tags == ["admin.sso_adopt"] * 4

    named = _post("sso.adopt", {"domain": "old.example", "org": _REFUSING, "apply": True})
    assert (named.status_code, _refusal(named)["code"]) == (403, "AUTH_INSUFFICIENT")
    assert _refusal(named)["message"] != _ADOPT_REFUSED
    assert _REFUSING in _refusal(named)["message"]
    assert world.writes == []
    assert len(world.tags) == 4  # the org the body names refuses before every org is asked

    world.suspended = {"paused": "suspended"}
    paused = _post("sso.adopt", {"domain": "paused.example", "org": "paused", "apply": True})
    assert (paused.status_code, _refusal(paused)["code"]) == (403, "ORG_SUSPENDED")
    assert world.writes == []
    assert len(world.tags) == 4  # the org's state answers before every org is asked
    world.suspended = {}

    bot = mint_token("ops", "acme", ["*"], ["platform_admin"], is_service_account=True)
    body = {"domain": "old.example", "apply": True, "keep_tokens": True}
    by_bot = _client().post(
        "/v1/admin/sso.adopt", json=body, headers={"Authorization": f"Bearer {bot}"}
    )
    assert (by_bot.status_code, _refusal(by_bot)["code"]) == (403, "AUTH_INSUFFICIENT")
    assert "never with a service account's token" in _refusal(by_bot)["message"]
    assert world.writes == []

    kept = _post("sso.adopt", {"domain": "old.example", "apply": True, "keep_tokens": True})
    assert kept.status_code == 200, kept.text
    assert (kept.json()["linked"], kept.json()["revokes_tokens"]) == (1, False)
    assert [w[0] for w in world.writes] == ["link", "audit"]
    world.writes.clear()

    plan = _post("sso.adopt", {"domain": "old.example"})
    assert plan.status_code == 200, plan.text
    assert [a["namespace"] for a in plan.json()["accounts"]] == ["pat"]
    assert plan.json()["applied"] is False and world.writes == []
    assert len(world.tags) == 4  # neither asks every org

    _refusing(monkeypatch)
    admitted = _post("sso.adopt", {"domain": "old.example", "org": "acme", "apply": True})
    assert admitted.status_code == 200, admitted.text
    assert (admitted.json()["linked"], admitted.json()["revokes_tokens"]) == (1, True)
    assert [w[:2] for w in world.writes[:2]] == [
        ("cut_off", "pat@old.example"),
        ("link", "pat@old.example"),
    ]
    assert [w[0] for w in world.writes] == ["cut_off", "link", "audit"]


@pytest.mark.parametrize("unread", ["one decision", "the orgs"])
def test_an_adopt_that_cuts_tokens_off_answers_503_while_it_cannot_tell(
    world: _World, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when an org's decision or the orgs to ask cannot be read and an adopt that
    cuts tokens off is applied, is answered anything but 503 `BACKEND_UNAVAILABLE`, or
    carries the text of what failed."""
    _refusing(monkeypatch, unreadable="initech" if unread == "one decision" else "")
    world.directory_down = unread == "the orgs"
    answer = _post("sso.adopt", {"domain": "old.example", "org": "acme", "apply": True})
    assert (answer.status_code, _refusal(answer)["code"]) == (503, "BACKEND_UNAVAILABLE")
    assert "statement failed" not in answer.text
    assert "provisioning is unavailable" not in answer.text
    assert world.writes == []
