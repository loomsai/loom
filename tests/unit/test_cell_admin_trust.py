"""Operator TLS trust does not enable proxy, redirect or verification bypasses."""

from __future__ import annotations

import json
import ssl
import time

import httpx
import pytest
from fastapi import HTTPException

from server.insights.api.models_cell_admin import CellTargetContext
from server.insights.app import cell_admin_auth as authority
from server.settings import settings


@pytest.mark.asyncio
async def test_router_authority_uses_explicit_default_trust_without_proxies(monkeypatch):
    context = CellTargetContext(
        version=1, expected_cell="alpha", expected_deployment_id="deployment", expected_bot="auto"
    )
    monkeypatch.setattr(settings, "cell", "alpha")
    monkeypatch.setattr(settings, "cell_router_url", "https://router.example")
    monkeypatch.setattr(settings, "cell_router_token", "private-cell-token")
    trust = ssl.create_default_context()
    monkeypatch.setattr(authority.ssl, "create_default_context", lambda: trust)
    original = httpx.AsyncClient
    observed = []

    def reply(request):
        observed.append(request)
        value = {
            "version": 1,
            "cell": "alpha",
            "deployment_id": "deployment",
            "automation": {"name": "auto", "thumbprint": "A" * 43},
            "recovery": {"name": "recovery", "thumbprint": "B" * 43},
        }
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))

    def client(**kwargs):
        assert kwargs["verify"] is trust
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        assert trust.verify_mode == ssl.CERT_REQUIRED and trust.check_hostname
        return original(**kwargs, transport=httpx.MockTransport(reply))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    binding = await authority._authority(context, time.monotonic() + 5)
    assert binding.name == "auto" and binding.thumbprint == "A" * 43
    assert len(observed) == 1
    assert str(observed[0].url) == "https://router.example/cells/v1/cells/alpha/administration"
    assert observed[0].headers["Authorization"] == "Bearer private-cell-token"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "answer"),
    [
        (429, "security_unavailable", 503),
        (500, "security_unavailable", 503),
        (503, "security_unavailable", 503),
        (401, "automation_unprovisioned", 409),
        (404, "automation_unprovisioned", 409),
    ],
)
async def test_router_identity_refusal_says_whether_a_retry_may_pass(
    monkeypatch, status, code, answer
):
    context = CellTargetContext(
        version=1, expected_cell="alpha", expected_deployment_id="deployment", expected_bot="auto"
    )
    monkeypatch.setattr(settings, "cell", "alpha")
    monkeypatch.setattr(settings, "cell_router_url", "https://router.example")
    monkeypatch.setattr(settings, "cell_router_token", "private-cell-token")
    original = httpx.AsyncClient

    def client(**kwargs):
        transport = httpx.MockTransport(lambda request: httpx.Response(status))
        return original(**kwargs, transport=transport)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(HTTPException) as refused:
        await authority._authority(context, time.monotonic() + 5)
    assert refused.value.status_code == answer
    assert refused.value.detail == {"code": code}


@pytest.mark.parametrize(
    ("url", "base"),
    [
        ("https://router.example", "https://router.example"),
        ("http://router.internal:7780/", "http://router.internal:7780"),
        ("https://router.example/base/", "https://router.example/base"),
        ("ftp://router.example", None),
        ("https://router.example/?a=1", None),
        ("https://router.example/?", None),
        ("https://router.example/#", None),
        ("https://user@router.example", None),
        ("https://:pw@router.example", None),
        ("https://router.example:0", None),
        ("https://router.example/a b", None),
        ("https://router.example/\t", None),
        ("https://router.example/\x7f", None),
        ("https://router.example\\base", None),
    ],
)
def test_router_base_is_the_one_the_cell_calls_its_router_with(monkeypatch, url, base):
    monkeypatch.setattr(settings, "cell_router_url", url)
    monkeypatch.setattr(settings, "cell_router_token", "private-cell-token")
    if base is None:
        with pytest.raises(HTTPException) as refused:
            authority._router_base()
        assert refused.value.detail == {"code": "automation_unprovisioned"}
    else:
        assert authority._router_base() == base


async def test_router_authority_reads_under_the_routers_path_prefix(monkeypatch):
    context = CellTargetContext(
        version=1, expected_cell="alpha", expected_deployment_id="deployment", expected_bot="auto"
    )
    monkeypatch.setattr(settings, "cell", "alpha")
    monkeypatch.setattr(settings, "cell_router_url", "https://router.example/base/")
    monkeypatch.setattr(settings, "cell_router_token", "private-cell-token")
    asked = []
    original = httpx.AsyncClient

    def client(**kwargs):
        def reply(request):
            asked.append(str(request.url))
            return httpx.Response(404)

        return original(**kwargs, transport=httpx.MockTransport(reply))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(HTTPException):
        await authority._authority(context, time.monotonic() + 5)
    assert asked == ["https://router.example/base/cells/v1/cells/alpha/administration"]
