"""The recording switch against a server that enforces auth: a person turns recording on and
off in their own namespace with a "My coding agent" token, which is what the plugin's
`record_sessions` does once; a token their sign-in made, which is not them, is told it needs
one; and a shared namespace's switch stays with its admins.

A turn-off stands: once the switch was set, `namespace.get` answers `logging_never_set`
false, the only answer on which `record_sessions` turns recording on."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org


def _post(base: str, token: str | None, op: str, body: dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.post(f"{base}/v1/{op}", json=body, headers=headers, timeout=60)


class _Person:
    """Ana, signed in, with her personal namespace, which the server provisions on her first
    request."""

    def __init__(self, base: str) -> None:
        from server.auth.jwt import mint_token
        from server.auth.personal_namespace import derive_personal_slug

        if _post(base, None, "namespace.list_mine", {}).status_code != 401:
            pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
        self.base = base
        self.nonce = uuid.uuid4().hex[:10]
        self.org = unique_org("own-rec")
        self.email = f"ana-{self.nonce}@example.com"
        self.home = derive_personal_slug(self.email)
        self.sign_in = mint_token(
            self.email,
            self.org,
            [self.home],
            ["writer"],
            is_service_account=False,
            session_id=f"sign-in-{self.nonce}",
            first_party=True,
            ttl_seconds=900,
        )

    def call(
        self, token: str, op: str, body: dict[str, Any], namespace: str = ""
    ) -> httpx.Response:
        scope = {"org": self.org, "namespace": namespace or self.home}
        return _post(self.base, token, op, {**scope, **body})

    def ok(self, token: str, op: str, body: dict[str, Any], namespace: str = "") -> dict[str, Any]:
        r = self.call(token, op, body, namespace)
        assert r.status_code == 200, (op, r.status_code, r.text[:300])
        return dict(r.json())

    def made_token(self, kind: str) -> str:
        """A token the sign-in mints as the dashboard does: `personal_tokens` for a "My coding
        agent" token, `service_accounts` for a Standard one."""
        body: dict[str, Any] = {"name": f"{kind}-{self.nonce}", "namespaces": [self.home]}
        if kind == "service_accounts":
            body["role"] = "writer"
        r = httpx.post(
            f"{self.base}/v1/me/{kind}.create",
            json={**body, "ttl_days": 1},
            headers={"Authorization": f"Bearer {self.sign_in}"},
            timeout=60,
        )
        assert r.status_code == 200, r.text[:300]
        return str(r.json()["token"])


@pytest.fixture
def ana(control_plane_url: str) -> _Person:
    person = _Person(control_plane_url)
    # The first request provisions her personal namespace, owned by her.
    got = person.ok(person.sign_in, "namespace.get", {})
    assert got["found"] is True and got["own"] is True, got
    return person


def test_personal_token_turns_recording_on(ana: _Person) -> None:
    agent = ana.made_token("personal_tokens")
    before = ana.ok(agent, "namespace.get", {})
    assert before["own"] is True and before["logging_never_set"] is True
    assert before["conversation_logging_enabled"] is False

    on = ana.ok(agent, "conversation.set_logging", {"enabled": True})
    assert on["enabled"] is True and on["set_at"] > 0
    after = ana.ok(agent, "namespace.get", {})
    assert after["conversation_logging_enabled"] is True
    assert after["conversation_logging_set_at"] == on["set_at"]
    assert after["logging_never_set"] is False

    # A turn-off stands: the switch was set, so record_sessions never turns it on again.
    off = ana.ok(agent, "conversation.set_logging", {"enabled": False})
    assert off["enabled"] is False and off["set_at"] >= on["set_at"]
    stood = ana.ok(agent, "namespace.get", {})
    assert stood["conversation_logging_enabled"] is False
    assert stood["logging_never_set"] is False


def test_a_token_that_is_not_the_person_is_refused(ana: _Person) -> None:
    # A Standard token her sign-in made is its own writer, not her.
    standard = ana.made_token("service_accounts")
    got = ana.ok(standard, "namespace.get", {})
    assert got["own"] is False and got["own_with_personal_token"] is True
    assert got["logging_never_set"] is False
    r = ana.call(standard, "conversation.set_logging", {"enabled": True})
    assert r.status_code == 403, r.text[:300]
    assert "this token is not you" in r.text
    assert ana.ok(ana.sign_in, "namespace.get", {})["conversation_logging_enabled"] is False


def test_a_shared_namespace_is_its_admins(ana: _Person) -> None:
    from server.auth.jwt import mint_token

    team = f"team-{ana.nonce}"

    def person(name: str, role: str) -> str:
        return mint_token(
            f"{name}-{ana.nonce}@example.com",
            ana.org,
            [team],
            [role],
            is_service_account=False,
            ttl_seconds=900,
        )

    admin, ben = person("admin", "admin"), person("ben", "writer")
    assert ana.ok(admin, "conversation.set_logging", {"enabled": False}, team)["enabled"] is False
    r = ana.call(ben, "conversation.set_logging", {"enabled": True}, team)
    assert r.status_code == 403, r.text[:300]
    assert f"only an admin of '{team}'" in r.text
    assert ana.ok(ben, "namespace.get", {}, team)["conversation_logging_enabled"] is False
