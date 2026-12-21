"""The parity replay's token check: `/v1/whoami` must accept the token and every role it
holds, flat or per namespace, must be viewer; anything else, an unknown role and an answer
that cannot be read after the retries included, refuses before any query."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest
from loom.parity.readonly import VIEWER_TOKEN_HINT, RefusedToken, require_read_only

from tests.unit.parity_fake import ParityServer

BASE = "http://loom.example.test"


def jwt(claims: dict[str, Any]) -> str:
    """An unsigned token carrying `claims`: the check decodes the payload and never the
    signature, which the server verified."""
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


def server(monkeypatch: pytest.MonkeyPatch, token: str, me: dict[str, Any]) -> ParityServer:
    return ParityServer({"whoami": {token: me}, "get": {}, "search": {}}).install(monkeypatch)


def viewer(**more: Any) -> dict[str, Any]:
    return {"authenticated": True, "roles": ["viewer"], "wielded_roles": ["viewer"], **more}


async def test_a_viewer_token_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    srv = server(monkeypatch, "t", viewer())
    await require_read_only(BASE, "bot", "t")
    scoped = jwt({"ns_roles": {"docs": "viewer"}})
    srv.answers["whoami"][scoped] = viewer(roles=[], wielded_roles=[], ns_roles={"docs": "viewer"})
    await require_read_only(BASE, "bot", scoped)
    assert srv.paths() == ["/v1/whoami", "/v1/whoami"]


@pytest.mark.parametrize(
    ("token", "me", "why"),
    [
        ("t", viewer(roles=["writer"]), "it holds the writer role"),
        ("t", viewer(roles=["ADMIN"], wielded_roles=["admin"]), "it holds the admin role"),
        ("t", viewer(roles=["org_admin"]), "it holds the org_admin role"),
        ("t", viewer(wielded_roles=["platform_admin"]), "it holds the platform_admin role"),
        ("t", viewer(roles=["auditor"]), "it holds the auditor role"),
        ("t", viewer(roles="viewer"), "roles that is not a list"),
        ("t", viewer(ns_roles={"docs": "writer"}), "it holds writer on namespace 'docs'"),
        ("t", viewer(ns_roles=["docs", "writer"]), "ns_roles that is not an object"),
        (
            jwt({"ns_roles": [["docs", "viewer"], ["ops", "admin"]]}),
            viewer(roles=[], wielded_roles=[]),
            "it holds admin on namespace 'ops'",
        ),
        ("t", {"authenticated": False, "reason": "expired"}, "the server does not accept it"),
        ("t", {"authenticated": False}, "the server does not accept it"),
    ],
)
async def test_a_token_above_viewer_or_not_accepted_is_refused(
    monkeypatch: pytest.MonkeyPatch, token: str, me: dict[str, Any], why: str
) -> None:
    srv = server(monkeypatch, token, me)
    with pytest.raises(RefusedToken) as e:
        await require_read_only(BASE, "bot", token)
    said = str(e.value)
    assert said.startswith("parity: the token for principal 'bot' is refused: ")
    assert why in said
    assert said.endswith(VIEWER_TOKEN_HINT)
    assert srv.paths() == ["/v1/whoami"]


UNAVAILABLE = httpx.Response(503, json={"detail": {"code": "AUTH_UNAVAILABLE", "message": "later"}})


def failing(srv: ParityServer, fault: httpx.Response | Exception, times: int) -> None:
    """Answer the first `times` requests with `fault`, the rest as scripted."""
    left = [times]

    def broken(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        if not left[0]:
            return None
        left[0] -= 1
        if isinstance(fault, Exception):
            raise fault
        return fault

    srv.override = broken


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The backoff sleeps, recorded and not slept."""
    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float, *args: Any) -> Any:
        if delay:  # the fake server yields with sleep(0)
            slept.append(delay)
        return await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return slept


@pytest.mark.parametrize("fault", [UNAVAILABLE, httpx.ConnectError("refused")])
async def test_a_whoami_that_cannot_be_read_after_the_retries_refuses(
    monkeypatch: pytest.MonkeyPatch, waits: list[float], fault: httpx.Response | Exception
) -> None:
    srv = server(monkeypatch, "t", viewer())
    failing(srv, fault, times=3)
    with pytest.raises(RefusedToken) as e:
        await require_read_only(BASE, "person", "t")
    said = str(e.value)
    assert "principal 'person'" in said and "/v1/whoami could not be read" in said
    assert said.endswith(VIEWER_TOKEN_HINT)
    assert srv.paths() == ["/v1/whoami"] * 3
    assert len(waits) == 2


async def test_a_whoami_that_fails_once_is_sent_again(
    monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    srv = server(monkeypatch, "t", viewer())
    failing(srv, UNAVAILABLE, times=1)
    await require_read_only(BASE, "person", "t")
    assert srv.paths() == ["/v1/whoami", "/v1/whoami"]
    assert len(waits) == 1


async def test_a_whoami_refused_for_good_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    srv = server(monkeypatch, "t", viewer())
    failing(srv, httpx.Response(500, json={"detail": {"code": "INTERNAL", "message": "no"}}), 1)
    with pytest.raises(RefusedToken):
        await require_read_only(BASE, "person", "t")
    assert srv.paths() == ["/v1/whoami"]
    assert waits == []


async def test_a_token_no_request_can_carry_is_refused_unsent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    srv = server(monkeypatch, "t", viewer())
    with pytest.raises(RefusedToken) as e:
        await require_read_only(BASE, "bot", "line\nbreak")
    assert "line\nbreak" not in str(e.value)
    assert str(e.value).endswith(VIEWER_TOKEN_HINT)
    assert srv.paths() == []
