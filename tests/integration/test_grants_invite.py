"""An admin invites a person by an email no account holds; the person, signed in under
another login handle, accepts the link once and holds the role under that handle,
granted by the admin. Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL,
LOOM_CH_*)."""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from tests.integration._resources import unique_org


def _post(base: str, token: str, op: str, payload: dict) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=payload, headers={"Authorization": f"Bearer {token}"})


def _register(base: str, token: str, org: str, namespace: str, owner: str) -> None:
    body = {"org": org, "namespace": namespace, "owner_email": owner}
    r = _post(base, token, "namespace.register", body)
    assert r.status_code == 200, r.text


def test_an_invited_email_is_accepted_once_under_the_accepters_handle(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("invite")
    ns = f"ns-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(
        is_service_account=False, org=org, subject="ann-admin", namespaces=[ns], roles=["admin"]
    )
    _register(control_plane_url, admin, org, ns, "ann-admin")

    r = _post(
        control_plane_url,
        admin,
        "grants.invite",
        {"org": org, "namespace": ns, "to": "robin@example.com", "role": "writer"},
    )
    assert r.status_code == 200, r.text
    made = r.json()
    assert made["outcome"] == "invited"
    secret = parse_qs(urlsplit(made["link_path"]).fragment)["invite"][0]
    listed = _post(control_plane_url, admin, "grants.list_invites", {"org": org, "namespace": ns})
    assert [row["email"] for row in listed.json()["rows"]] == ["robin@example.com"]

    # The person signs in under a handle that is not the email.
    person = mint_test_token(
        is_service_account=False,
        org=org,
        subject="robin",
        namespaces=[f"home-{ns}"],
        roles=["viewer"],
    )
    body = {"org": org, "namespace": ns, "secret": secret}
    r = _post(control_plane_url, person, "grants.accept_invite", body)
    assert r.status_code == 200, r.text
    assert r.json() == {"namespace": ns, "role": "writer", "kind": "memory"}

    grants = _post(control_plane_url, admin, "grants.list", {"org": org, "namespace": ns})
    mine = [g for g in grants.json()["rows"] if g["subject"] == "robin"]
    assert [(g["role"], g["granted_by"]) for g in mine] == [("writer", "ann-admin")]

    # Its accepter opening it again (a lost reply) is answered the role held.
    r = _post(control_plane_url, person, "grants.accept_invite", body)
    assert (r.status_code, r.json()) == (
        200,
        {"namespace": ns, "role": "writer", "kind": "memory"},
    ), r.text

    # Spent: a second open of the link admits nobody, and it is no longer listed.
    other = mint_test_token(
        is_service_account=False,
        org=org,
        subject="someone",
        namespaces=[f"x-{ns}"],
        roles=["viewer"],
    )
    again = _post(control_plane_url, other, "grants.accept_invite", body)
    assert again.status_code == 404, again.text
    listed = _post(control_plane_url, admin, "grants.list_invites", {"org": org, "namespace": ns})
    assert listed.json()["rows"] == []


def test_a_handle_no_account_holds_is_refused(control_plane_url: str, mint_test_token: Any) -> None:
    org = unique_org("invite")
    ns = f"ns-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(
        is_service_account=False, org=org, subject="ann-admin", namespaces=[ns], roles=["admin"]
    )
    _register(control_plane_url, admin, org, ns, "ann-admin")
    r = _post(
        control_plane_url,
        admin,
        "grants.invite",
        {"org": org, "namespace": ns, "to": "no-such-handle", "role": "viewer"},
    )
    assert r.status_code == 404, r.text
    grants = _post(control_plane_url, admin, "grants.list", {"org": org, "namespace": ns})
    assert all(g["subject"] != "no-such-handle" for g in grants.json()["rows"])


def test_a_handle_an_account_signs_in_as_is_granted_at_once(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("invite")
    ns = f"ns-{uuid.uuid4().hex[:8]}"
    home = f"home-{ns}"
    person = mint_test_token(
        is_service_account=False, org=org, subject="robin", namespaces=[home], roles=["admin"]
    )
    _register(control_plane_url, person, org, home, "robin")
    admin = mint_test_token(
        is_service_account=False, org=org, subject="ann-admin", namespaces=[ns], roles=["admin"]
    )
    _register(control_plane_url, admin, org, ns, "ann-admin")
    r = _post(
        control_plane_url,
        admin,
        "grants.invite",
        {"org": org, "namespace": ns, "to": "Robin", "role": "viewer"},
    )
    assert r.status_code == 200, r.text
    assert (r.json()["outcome"], r.json()["subject"], r.json()["link_path"]) == (
        "granted",
        "robin",
        "",
    )


def test_a_handle_a_grant_names_is_held_and_an_email_a_row_names_is_not(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A grant under a handle is a person the org knows; an email a row's owner or a
    grant names is whatever its writer typed, so it still gets a link."""
    org = unique_org("invite")
    ns, other = f"ns-{uuid.uuid4().hex[:8]}", f"ops-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(
        is_service_account=False,
        org=org,
        subject="ann-admin",
        namespaces=[ns, other],
        roles=["admin"],
    )
    _register(control_plane_url, admin, org, ns, "ann-admin")
    _register(control_plane_url, admin, org, other, "platform@acme.example")
    body = {"org": org, "namespace": other, "subject": "Dana-Ext", "role": "viewer"}
    assert _post(control_plane_url, admin, "grants.create", body).status_code == 200

    def _to(to: str) -> dict:
        body = {"org": org, "namespace": ns, "to": to, "role": "viewer"}
        r = _post(control_plane_url, admin, "grants.invite", body)
        assert r.status_code == 200, r.text
        return r.json()

    held = _to("dana-ext")
    assert (held["outcome"], held["subject"]) == ("granted", "Dana-Ext")
    assert _to("platform@acme.example")["outcome"] == "invited"


def _invite(base: str, token: str, org: str, ns: str, to: str) -> tuple[str, str]:
    r = _post(
        base, token, "grants.invite", {"org": org, "namespace": ns, "to": to, "role": "writer"}
    )
    assert r.status_code == 200, r.text
    made = r.json()
    return made["invite_id"], parse_qs(urlsplit(made["link_path"]).fragment)["invite"][0]


def test_a_cancelled_link_is_unlisted_and_admits_nobody(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("invite")
    ns = f"ns-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(
        is_service_account=False, org=org, subject="ann-admin", namespaces=[ns], roles=["admin"]
    )
    _register(control_plane_url, admin, org, ns, "ann-admin")
    invite_id, secret = _invite(control_plane_url, admin, org, ns, "robin@example.com")

    body = {"org": org, "namespace": ns, "invite_id": invite_id}
    r = _post(control_plane_url, admin, "grants.cancel_invite", body)
    assert (r.status_code, r.json()) == (200, {"cancelled": True}), r.text
    listed = _post(control_plane_url, admin, "grants.list_invites", {"org": org, "namespace": ns})
    assert listed.json()["rows"] == []
    person = mint_test_token(
        is_service_account=False,
        org=org,
        subject="robin",
        namespaces=[f"home-{ns}"],
        roles=["viewer"],
    )
    accept = {"org": org, "namespace": ns, "secret": secret}
    assert _post(control_plane_url, person, "grants.accept_invite", accept).status_code == 404


def test_a_link_stops_when_its_maker_loses_admin(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("invite")
    ns = f"ns-{uuid.uuid4().hex[:8]}"
    ann = mint_test_token(
        is_service_account=False, org=org, subject="ann-admin", namespaces=[ns], roles=["admin"]
    )
    _register(control_plane_url, ann, org, ns, "ann-admin")  # ann's admin role is a grant
    invite_id, secret = _invite(control_plane_url, ann, org, ns, "robin@example.com")

    # Another admin stays, so ann's grant can go.
    grant = {"org": org, "namespace": ns, "subject": "bea-admin", "role": "admin"}
    assert _post(control_plane_url, ann, "grants.create", grant).status_code == 200
    bea = mint_test_token(
        is_service_account=False, org=org, subject="bea-admin", namespaces=[ns], roles=["admin"]
    )
    revoke = {"org": org, "namespace": ns, "subject": "ann-admin"}
    r = _post(control_plane_url, bea, "grants.revoke", revoke)
    assert r.status_code == 200 and r.json()["revoked"] is True, r.text

    person = mint_test_token(
        is_service_account=False,
        org=org,
        subject="robin",
        namespaces=[f"home-{ns}"],
        roles=["viewer"],
    )
    accept = {"org": org, "namespace": ns, "secret": secret}
    r = _post(control_plane_url, person, "grants.accept_invite", accept)
    assert r.status_code == 404, r.text

    # Stopped by its maker, not used or expired: listed as stopped, for another admin to
    # cancel.
    scope = {"org": org, "namespace": ns}
    r = _post(control_plane_url, bea, "grants.list_invites", scope)
    assert r.status_code == 200, r.text
    assert [(x["invite_id"], x["stopped"]) for x in r.json()["rows"]] == [(invite_id, True)]
    r = _post(control_plane_url, bea, "grants.cancel_invite", {**scope, "invite_id": invite_id})
    assert r.status_code == 200 and r.json()["cancelled"] is True, r.text


def _accept_as_robin(base: str, mint_test_token: Any, org: str, ns: str, made: dict) -> dict:
    assert made["outcome"] == "invited", made
    secret = parse_qs(urlsplit(made["link_path"]).fragment)["invite"][0]
    person = mint_test_token(
        is_service_account=False,
        org=org,
        subject="robin",
        namespaces=[f"home-{ns}"],
        roles=["viewer"],
    )
    r = _post(base, person, "grants.accept_invite", {"org": org, "namespace": ns, "secret": secret})
    assert r.status_code == 200, r.text
    return dict(r.json())


def test_a_repository_invitation_gives_a_reader_and_a_writer_link_is_refused(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("invite")
    ns = f"repo-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(
        is_service_account=False, org=org, subject="ann-admin", namespaces=[ns], roles=["admin"]
    )
    body = {"org": org, "namespace": ns, "owner_email": "ann-admin", "kind": "code"}
    r = _post(control_plane_url, admin, "namespace.register", body)
    assert r.status_code == 200, r.text

    ask = {"org": org, "namespace": ns, "to": "robin@example.com"}
    r = _post(control_plane_url, admin, "grants.invite", {**ask, "role": "writer"})
    assert r.status_code == 422, r.text
    r = _post(control_plane_url, admin, "grants.invite", {**ask, "role": "viewer"})
    assert r.status_code == 200, r.text
    accepted = _accept_as_robin(control_plane_url, mint_test_token, org, ns, r.json())
    assert accepted == {"namespace": ns, "role": "viewer", "kind": "code"}

    grants = _post(control_plane_url, admin, "grants.list", {"org": org, "namespace": ns})
    mine = [g for g in grants.json()["rows"] if g["subject"] == "robin"]
    assert [(g["role"], g["granted_by"]) for g in mine] == [("viewer", "ann-admin")]


def test_a_collection_invitation_is_accepted_as_granted_by_its_maker(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("invite")
    ns = f"col-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(
        is_service_account=False, org=org, subject="ann-admin", namespaces=[ns], roles=["admin"]
    )
    r = _post(control_plane_url, admin, "collection.create", {"org": org, "namespace": ns})
    assert r.status_code == 200, r.text

    ask = {"org": org, "namespace": ns, "to": "robin@example.com", "role": "writer"}
    r = _post(control_plane_url, admin, "grants.invite", ask)
    assert r.status_code == 200, r.text
    accepted = _accept_as_robin(control_plane_url, mint_test_token, org, ns, r.json())
    assert accepted == {"namespace": ns, "role": "writer", "kind": "collection"}

    grants = _post(control_plane_url, admin, "grants.list", {"org": org, "namespace": ns})
    mine = [g for g in grants.json()["rows"] if g["subject"] == "robin"]
    assert [(g["role"], g["granted_by"]) for g in mine] == [("writer", "ann-admin")]
