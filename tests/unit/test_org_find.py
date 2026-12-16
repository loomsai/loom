"""Finding one's org from the shared host (docs/architecture/cells.md, "Platform sign-in"):
`/org/find` answers one page for every address, counts every request before it reads the
router's email-to-org index, and mails the sign-in link of each org only to an email with an
account in one, after the page is sent."""

from __future__ import annotations

import asyncio
import logging
import threading
from email.message import EmailMessage
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from server.auth import identity_index, oauth, org_connections, org_host
from server.auth.attempts import address_key
from server.auth.self_signup import human_signups
from server.core import cell
from server.core.errors import BackendUnavailableError
from server.core.hashing import index_email
from server.identity.app import dashboard_routes, mail, org_find
from server.main import attach_browser_middleware
from server.settings import settings

pytestmark = pytest.mark.usefixtures("auth_attempts")

OWN = "https://loom.example.test"
SUFFIX = "orgs.example.test"
BOB = "bob@acme.com"


def _row(org: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": org,
        "display_name": f"{org.title()} Display",
        "legacy_name": False,
        "role": "member",
        "verified": True,
        "cell": "first",
        "host": "loom.example.test",
        **kw,
    }


@pytest.fixture(autouse=True)
def shared_host(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The first cell under `personal`, with mail; the index lists acme, a legacy org on
    another cell and an invitation for bob@acme.com, an account for bob@bücher.de, an
    invitation alone for ann@acme.com, and nothing for anyone else. Each lookup and each
    message sent is recorded in `events`."""
    monkeypatch.setattr(settings, "public_base_url", OWN)
    monkeypatch.setattr(settings, "org_host_suffix", SUFFIX)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "cors_origins", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "personal")
    monkeypatch.setattr(settings, "cell", "first")
    monkeypatch.setattr(settings, "smtp_url", "smtp://mail.example.test")
    monkeypatch.setattr(settings, "mail_from", "loom@example.test")
    monkeypatch.setattr(cell, "is_first", lambda: True)
    state: dict[str, Any] = {
        "events": [],
        "sent": [],
        "rows": {
            BOB: [
                _row("acme"),
                _row("Old_Org", legacy_name=True, verified=False, host="eu-2.example.test"),
                _row("beta", role="invited", verified=False),
            ],
            "bob@bücher.de": [_row("acme")],
            "ann@acme.com": [_row("beta", role="invited", verified=False)],
        },
    }

    async def lookup(email: str) -> identity_index.Reach:
        state["events"].append("lookup")
        # A domain org is no org of the person's: the mail lists none.
        return identity_index.Reach(list(state["rows"].get(index_email(email), [])), _row("corp"))

    def send(msg: EmailMessage) -> None:
        state["events"].append("mail")
        state["sent"].append(msg)

    monkeypatch.setattr(identity_index, "lookup", lookup)
    monkeypatch.setattr(mail, "_send", send)
    return state


def _app() -> FastAPI:
    app = FastAPI()
    attach_browser_middleware(app)
    org_find.attach(app)
    return app


def _client() -> TestClient:
    return TestClient(_app(), base_url=OWN)


def _ask(client: TestClient, email: str) -> Any:
    return client.post("/org/find", data={"email": email})


async def _answered(app: FastAPI, events: list[str], email: str) -> tuple[int, bytes]:
    """POST `email` to the app as a server would, recording "answered" in `events` when
    the last byte of the answer is sent: the call itself returns only once the task
    started after the answer has finished."""
    body = urlencode({"email": email}).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/org/find",
        "raw_path": b"/org/find",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"loom.example.test"),
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("203.0.113.7", 50000),
        "server": ("loom.example.test", 443),
    }
    received = False
    status = 0
    chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()  # the client stays connected
        raise AssertionError

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                events.append("answered")

    await app(scope, receive, send)
    return status, b"".join(chunks)


async def test_the_answer_is_one_page_sent_before_any_lookup_or_mail(
    shared_host: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With a mail server that stalls past smtp_timeout_seconds, an email with orgs gets
    the same bytes as one without, and both are answered before the index is read."""
    monkeypatch.setattr(settings, "smtp_timeout_seconds", 0.2)
    relay = threading.Event()

    def stalls(msg: EmailMessage) -> None:
        shared_host["events"].append("mail")
        relay.wait(10)

    monkeypatch.setattr(mail, "_send", stalls)
    app = _app()
    events: list[str] = shared_host["events"]
    try:
        with caplog.at_level(logging.WARNING, logger=mail.__name__):
            with_orgs = await _answered(app, events, BOB)
    finally:
        relay.set()
    assert events == ["answered", "lookup", "mail"]
    assert "not sent" in caplog.text and BOB not in caplog.text
    events.clear()
    without = await _answered(app, events, "nobody@example.com")
    assert events == ["answered", "lookup"]
    assert with_orgs == without
    assert with_orgs[0] == 200 and b"Check your email" in with_orgs[1]


def test_the_mail_goes_to_the_email_and_holds_only_the_names_and_links_of_its_accounts(
    shared_host: dict[str, Any],
) -> None:
    assert _ask(_client(), BOB).status_code == 200
    [msg] = shared_host["sent"]
    assert msg["To"] == BOB and msg["Subject"] == "Your Loom orgs"
    text = msg.get_content()
    assert f"acme: https://acme.{SUFFIX}/\n" in text
    # A legacy org signs in on its cell's host, naming the org.
    assert "Old_Org: https://eu-2.example.test/oauth/sso?org=Old_Org\n" in text
    # No invitation, which an org's admin can make for any address.
    assert "beta" not in text
    assert "Display" not in text  # no display name, which an org's admin wrote


def test_an_email_with_only_an_invitation_gets_no_mail(shared_host: dict[str, Any]) -> None:
    r = _ask(_client(), "ann@acme.com")
    assert r.status_code == 200 and "Check your email" in r.text
    assert shared_host["events"] == ["lookup"] and shared_host["sent"] == []


def test_a_capital_in_a_non_ascii_domain_still_gets_the_mail(
    shared_host: dict[str, Any],
) -> None:
    assert _ask(_client(), "bob@Bücher.de").status_code == 200
    [msg] = shared_host["sent"]
    assert msg["To"] == "bob@xn--bcher-kva.de"


def test_nothing_is_mailed_to_an_email_with_no_org(shared_host: dict[str, Any]) -> None:
    r = _ask(_client(), "Nobody@Example.com")
    assert r.status_code == 200 and "Check your email" in r.text
    assert shared_host["events"] == ["lookup"] and shared_host["sent"] == []


def test_a_lookup_that_fails_mails_nothing_and_logs_no_address(
    shared_host: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def away(email: str) -> identity_index.Reach:
        raise BackendUnavailableError("the router is away")

    monkeypatch.setattr(identity_index, "lookup", away)
    with caplog.at_level(logging.WARNING, logger=org_find.__name__):
        r = _ask(_client(), BOB)
    assert r.status_code == 200 and "Check your email" in r.text
    assert shared_host["sent"] == []
    assert "did not answer" in caplog.text and BOB not in caplog.text


@pytest.mark.parametrize("email", [BOB, "nobody@gmail.com"])
def test_the_fourth_request_an_hour_for_a_mailbox_is_refused_however_it_is_spelled(
    email: str, shared_host: dict[str, Any]
) -> None:
    """Every request counts before the lookup, so an email with orgs and one without are
    refused alike, and a refused one reads nothing."""
    local, _, domain = email.partition("@")
    spellings = [email, email.upper(), f"{local}+a@{domain}", f"{local}+b@{domain}"]
    if domain == "gmail.com":
        spellings[3] = "no.body@googlemail.com"
    client = _client()
    assert [_ask(client, s).status_code for s in spellings[:3]] == [200, 200, 200]
    lookups = shared_host["events"].count("lookup")
    refused = _ask(client, spellings[3])
    assert refused.status_code == 429 and refused.headers["retry-after"] == "3600"
    assert shared_host["events"].count("lookup") == lookups


async def test_one_address_is_held_to_twenty_an_hour_apart_from_sign_ups(
    shared_host: dict[str, Any],
) -> None:
    client = _client()
    for n in range(20):
        assert _ask(client, f"p{n}@example.com").status_code == 200
    assert _ask(client, "p20@example.com").status_code == 429
    # A lookup makes nothing, so it spends none of the address's sign-ups.
    assert await human_signups.allow(address_key("testclient"))  # TestClient's address


def test_an_address_that_is_not_one_is_refused_before_any_count(
    shared_host: dict[str, Any], auth_attempts: Any
) -> None:
    r = _ask(_client(), "not an address")
    assert r.status_code == 400 and "valid email" in r.text
    assert auth_attempts.rows == [] and shared_host["events"] == []


def test_the_form_posts_an_email_to_the_find_route() -> None:
    page = _client().get("/org/find")
    assert page.status_code == 200
    assert 'action="/org/find"' in page.text and 'name="email"' in page.text
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "setting",
    [
        {"oidc_jit_org_mode": "fixed"},
        {"smtp_url": ""},
    ],
)
def test_the_form_is_served_only_under_personal_with_mail(
    setting: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in setting.items():
        monkeypatch.setattr(settings, name, value)
    client = _client()
    assert client.get("/org/find").status_code == 404
    assert _ask(client, BOB).status_code == 404


def test_only_the_shared_host_serves_the_form(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org_host, "current", lambda: "acme")
    assert _client().get("/org/find").status_code == 404
    monkeypatch.setattr(org_host, "current", lambda: "")
    monkeypatch.setattr(cell, "is_first", lambda: False)  # a later cell's host
    assert _client().get("/org/find").status_code == 404


async def test_the_dashboard_links_to_the_form_where_it_is_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    (tmp_path / "index.html").write_text("<html><head></head><body></body></html>")
    monkeypatch.setattr(dashboard_routes, "_FRONTEND_DIST", tmp_path)
    monkeypatch.setattr(oauth, "sso_offered", AsyncMock(return_value=True))
    monkeypatch.setattr(org_connections, "sso_only", AsyncMock(return_value=False))

    async def flag() -> str:
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
        page = (await dashboard_routes.dashboard_page(request)).body.decode()
        return page.split("window.__LOOM_ORG_FIND = ", 1)[1].split(";", 1)[0]

    assert await flag() == "true"
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "fixed")
    assert await flag() == "false"
