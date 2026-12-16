"""Who acts on a single-user server only this machine reaches
(`server.auth.single_user`): the one user, `you`, for a call without a token; and for a
decision, only when the call came over the HTTP op transport from a loopback peer. Every
other server, peer and transport answers no one, so the ops that need a person refuse
as before."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth.single_user import (
    acting_subject,
    bind_http_peer,
    reachable_only_locally,
    single_user_person,
    single_user_subject,
)
from server.memory.app.provenance import acting_actor, deciding_actor, writer_actor
from server.operations.registry import ALL_OPERATIONS
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal
from tests.unit.single_user import NOT_LOCAL, NOT_THE_USER, from_peer, serve


@pytest.mark.parametrize(
    ("bind_host", "public_base_url", "local"),
    [
        ("127.0.0.1", "", True),
        ("localhost", "", True),
        ("::1", "http://127.0.0.1:7777", True),
        ("127.0.0.1", "http://localhost:7777", True),
        ("0.0.0.0", "", False),
        ("10.0.0.7", "https://loom.example", False),
        # A tunnel or proxy that publishes the loopback port under another name.
        ("127.0.0.1", "https://loom.example", False),
        ("127.0.0.1", "https://abc.ngrok.app", False),
    ],
)
def test_reachable_only_locally(
    monkeypatch: pytest.MonkeyPatch, bind_host: str, public_base_url: str, local: bool
) -> None:
    """Fails when a bind or a public address others can reach counts as local."""
    serve(monkeypatch, bind_host=bind_host, public_base_url=public_base_url)
    assert reachable_only_locally() is local


@pytest.mark.parametrize(
    ("listen_host", "local"),
    [
        (None, True),
        ("127.0.0.1", True),
        ("localhost", True),
        ("::1", True),
        ("0.0.0.0", False),
        ("::", False),
        ("172.18.0.5", False),
    ],
)
def test_a_server_listening_beyond_loopback_has_no_single_user(
    monkeypatch: pytest.MonkeyPatch, listen_host: str | None, local: bool
) -> None:
    """Fails when the container stack counts as local: compose publishes the port on a
    loopback `LOOM_BIND_HOST` while uvicorn listens on `LOOM_LISTEN_HOST` 0.0.0.0, so
    every peer on the compose network (and the host's own calls, through the Docker
    gateway) reaches it."""
    serve(monkeypatch, bind_host="127.0.0.1")
    if listen_host is not None:
        monkeypatch.setenv("LOOM_LISTEN_HOST", listen_host)
    assert reachable_only_locally() is local
    with from_peer():
        expected = ("you", "you") if local else ("", "")
        assert (single_user_subject(), single_user_person()) == expected


@pytest.mark.parametrize(
    ("forwarded_allow_ips", "local"),
    [
        (None, True),
        ("127.0.0.1,::1", True),
        ("", True),
        ("*", False),
        ("10.0.0.0/8", False),
        ("127.0.0.1,172.18.0.0/16", False),
    ],
)
def test_uvicorn_s_own_proxy_variable_beyond_loopback_is_not_local(
    monkeypatch: pytest.MonkeyPatch, forwarded_allow_ips: str | None, local: bool
) -> None:
    """Fails when a server whose uvicorn takes its trusted proxies from
    FORWARDED_ALLOW_IPS (a launch that passes no --forwarded-allow-ips) counts as local
    while that variable trusts a peer beyond loopback."""
    serve(monkeypatch)
    if forwarded_allow_ips is not None:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", forwarded_allow_ips)
    assert reachable_only_locally() is local


@pytest.mark.parametrize(
    ("trusted_proxies", "local"),
    [
        ("127.0.0.1", True),
        ("", True),
        ("127.0.0.1, ::1", True),
        ("127.0.0.0/8", True),
        ("*", False),
        ("10.0.0.0/8", False),
        ("127.0.0.1,172.18.0.0/16", False),
        ("127.0.0.0/7", False),
        ("loom-proxy", False),
    ],
)
def test_a_proxy_beyond_loopback_is_not_local(
    monkeypatch: pytest.MonkeyPatch, trusted_proxies: str, local: bool
) -> None:
    """Fails when a server that applies X-Forwarded-For from a peer beyond loopback counts
    as local: that peer could name 127.0.0.1 as the client."""
    serve(monkeypatch, trusted_proxies=trusted_proxies)
    assert reachable_only_locally() is local


def test_the_local_single_user_acts_as_you(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a call without a token on a local single-user server names no one, or
    is the user's decision without the HTTP transport's loopback peer."""
    serve(monkeypatch)
    assert (single_user_subject(), acting_subject()) == ("you", "you")
    assert writer_actor() == ""  # ordinary row stamps are unchanged
    assert (single_user_person(), deciding_actor()) == ("", "")
    with from_peer("127.0.0.1"):
        assert (single_user_person(), deciding_actor()) == ("you", "human:you")
        assert acting_actor() == "human:you"
    with from_peer("::1"):
        assert single_user_person() == "you"


@pytest.mark.parametrize("posture", NOT_LOCAL)
def test_no_one_acts_on_another_server(monkeypatch: pytest.MonkeyPatch, posture: str) -> None:
    """Fails when sign-in on, a bind beyond loopback or a public address lets a call
    without a token act as the single user."""
    serve(monkeypatch, **NOT_LOCAL[posture])
    with from_peer():
        assert (single_user_subject(), single_user_person(), acting_subject()) == ("", "", "")
        assert acting_actor() == ""


@pytest.mark.parametrize("peer", NOT_THE_USER)
def test_no_decision_from_another_peer(monkeypatch: pytest.MonkeyPatch, peer: str) -> None:
    """Fails when a call from another host, or over no HTTP peer at all, decides as
    the single user. It still acts as `you` for attribution."""
    serve(monkeypatch)
    with from_peer(NOT_THE_USER[peer]):
        assert single_user_person() == ""
        assert single_user_subject() == "you"
        # The user's agent acts, never a person: `human:you` is the user's own call.
        assert (acting_actor(), deciding_actor()) == ("process:you", "")


def test_a_token_acts_as_its_own_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a request with a token is taken for the single user."""
    serve(monkeypatch)
    robot = principal("admin", subject="sa:robot")
    with acting_as(robot), from_peer():
        assert (single_user_subject(), single_user_person()) == ("", "")
        assert (acting_subject(), acting_actor()) == ("sa:robot", "process:sa:robot")


_PERSON: list[str] = []


async def _record(inp: Any) -> Any:
    _PERSON.append(single_user_person())
    raise RuntimeError("recorded; the handler's answer is not under test")


@pytest.mark.parametrize(
    ("client", "person"),
    [(("127.0.0.1", 50000), "you"), (("10.0.0.7", 50000), ""), (("testclient", 50000), "")],
)
def test_the_http_transport_binds_its_peer(
    monkeypatch: pytest.MonkeyPatch, client: tuple[str, int], person: str
) -> None:
    """Fails when the HTTP op transport decides who the person is from anything but the
    peer address uvicorn saw: a Host or Origin header naming loopback does not help."""
    from server.transport import http as http_mod
    from server.transport.http import build_router

    serve(monkeypatch)
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(settings, "default_namespace", "local")
    ops = [dataclasses.replace(op, handler=_record) for op in ALL_OPERATIONS]
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    RecordingCH(strict=False).install(monkeypatch)
    _PERSON.clear()
    app = FastAPI()
    app.include_router(build_router())
    TestClient(app, client=client, raise_server_exceptions=False).post(
        "/v1/memory.get",
        json={"memory_key": "deploy_window"},
        headers={"Host": "127.0.0.1:7777", "Origin": "http://127.0.0.1:7777"},
    )
    assert _PERSON == [person]


@pytest.mark.parametrize(
    ("forwarded_for", "person"), [(None, "you"), ("203.0.113.9", ""), ("10.0.0.7", "")]
)
def test_a_loopback_proxy_forwarding_another_host_is_no_person(
    monkeypatch: pytest.MonkeyPatch, forwarded_for: str | None, person: str
) -> None:
    """Fails when a request a local proxy forwards for another host decides as the user.
    On a local server the only proxy uvicorn trusts is loopback (`trusted_proxies`
    127.0.0.1), so the peer the transport sees is 127.0.0.1 until uvicorn's
    ProxyHeadersMiddleware replaces it with the X-Forwarded-For client, as `loom serve`
    and scripts/serve.sh run the app. Without the header the loopback peer is the user."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from server.transport import http as http_mod
    from server.transport.http import build_router

    serve(monkeypatch, trusted_proxies="127.0.0.1")
    assert reachable_only_locally()
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(settings, "default_namespace", "local")
    ops = [dataclasses.replace(op, handler=_record) for op in ALL_OPERATIONS]
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    RecordingCH(strict=False).install(monkeypatch)
    _PERSON.clear()
    app = FastAPI()
    app.include_router(build_router())
    proxied = ProxyHeadersMiddleware(app, trusted_hosts=settings.trusted_proxies)
    headers = {"Host": "127.0.0.1:7777"}
    if forwarded_for is not None:
        headers["X-Forwarded-For"] = forwarded_for
    TestClient(proxied, client=("127.0.0.1", 50000), raise_server_exceptions=False).post(
        "/v1/memory.get", json={"memory_key": "deploy_window"}, headers=headers
    )
    assert _PERSON == [person]


async def test_the_mcp_transport_never_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an MCP tool call made inside a loopback HTTP request (the assistant's
    in-process calls) inherits the single user's decisions."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_call

    serve(monkeypatch)

    async def no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_caller_defaults", no_defaults)
    bind_http_peer("127.0.0.1")
    try:
        assert single_user_person() == "you"
        await mcp_call._bind_caller_identity(
            OPERATIONS_BY_NAME["memory.verify"], {"memory_key": "k"}, None, None
        )
        assert single_user_person() == ""
    finally:
        bind_http_peer("")


_AUDITED: list[str] = []


async def _answer(inp: Any) -> Any:
    return {}


@pytest.mark.parametrize(
    ("posture", "actor"), [("local", "you"), ("bound beyond loopback", "anonymous")]
)
def test_the_op_s_audit_row_names_the_single_user(
    monkeypatch: pytest.MonkeyPatch, posture: str, actor: str
) -> None:
    """Fails when the audit row the HTTP op transport writes for a call without a token
    names someone else than the single user's subject `you`, as the audit rows its
    decisions and copies write name it, on a local single-user server; or names anyone
    but `anonymous` on any other server without sign-in."""
    import server.observability.budgets as budgets
    import server.transport._common as common
    from server.transport import http as http_mod
    from server.transport.http import build_router

    serve(monkeypatch, **NOT_LOCAL.get(posture, {}))
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(settings, "default_namespace", "local")
    ops = [
        dataclasses.replace(op, handler=_answer, audit=True) if op.name == "memory.get" else op
        for op in ALL_OPERATIONS
    ]
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    # A budget no call reaches, so the call writes no budget violation.
    monkeypatch.setattr(budgets, "judged_budget_ms", lambda op, b: 10**9)

    async def audited(**kw: Any) -> None:
        _AUDITED.append(kw["actor"])

    monkeypatch.setattr(common, "emit_op_audit", audited)
    RecordingCH(strict=False).install(monkeypatch)
    _AUDITED.clear()
    app = FastAPI()
    app.include_router(build_router())
    r = TestClient(app, client=("127.0.0.1", 50000), raise_server_exceptions=False).post(
        "/v1/memory.get", json={"memory_key": "deploy_window"}, headers={"Host": "127.0.0.1:7777"}
    )
    assert r.status_code == 200, r.text
    assert _AUDITED == [actor]


@pytest.mark.parametrize(
    ("posture", "actor"), [("local", "you"), ("bound beyond loopback", "anonymous")]
)
async def test_the_mcp_op_s_audit_row_names_the_single_user(
    monkeypatch: pytest.MonkeyPatch, posture: str, actor: str
) -> None:
    """Fails when the audit row the MCP transport writes for a call without a token
    (`mcp_outcome._success_response`) names someone else than the single user's subject
    `you` on a local single-user server, or anyone but `anonymous` on any other server
    without sign-in: the same actor the HTTP op transport records."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates, mcp_call, mcp_outcome, post_rows

    serve(monkeypatch, **NOT_LOCAL.get(posture, {}))
    actors: list[str] = []

    async def rows(op: Any, **kw: Any) -> None:
        actors.append(kw["actor"])

    monkeypatch.setattr(post_rows, "post_handler_rows", rows)
    op = OPERATIONS_BY_NAME["code.reindex"]
    inp = op.input_model(org="dev", namespace="local", git_head="a" * 40)
    target = gates.authz_target(op, org=inp.org, namespace=inp.namespace, auth=None)
    call = mcp_call._AdmittedCall(1, op, inp, {}, None, "r", "", "local", "dev", target)
    out = op.output_model(previous_head="", new_head="a" * 40)
    await mcp_outcome._success_response(call, out, 0, ("", None), None)
    assert actors == [actor]


_SUBJECT: list[str] = []


async def _subject(inp: Any) -> Any:
    _SUBJECT.append(f"{single_user_subject()}|{single_user_person()}")
    raise RuntimeError("recorded; the handler's answer is not under test")


@pytest.mark.parametrize(
    ("base_url", "who"),
    [
        ("http://127.0.0.1:7777", "you|you"),
        ("http://localhost:7777", "you|you"),
        # The address a LAN caller reaches a server listening on every interface at.
        ("http://192.168.1.5:7777", "|"),
    ],
)
def test_a_call_on_a_socket_beyond_loopback_is_no_one(
    monkeypatch: pytest.MonkeyPatch, base_url: str, who: str
) -> None:
    """Fails when a call that arrived on a local address other than loopback (ASGI
    `scope["server"]`, a server listening on 0.0.0.0 with a loopback LOOM_BIND_HOST)
    acts as the single user or decides as the person, whatever its Host header and peer
    say; or when one on a loopback address does not."""
    from server.main import attach_browser_middleware
    from server.transport import http as http_mod
    from server.transport.http import build_router

    serve(monkeypatch)
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(settings, "default_namespace", "local")
    ops = [dataclasses.replace(op, handler=_subject) for op in ALL_OPERATIONS]
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    RecordingCH(strict=False).install(monkeypatch)
    _SUBJECT.clear()
    app = FastAPI()
    app.include_router(build_router())
    attach_browser_middleware(app)
    TestClient(
        app, base_url=base_url, client=("127.0.0.1", 50000), raise_server_exceptions=False
    ).post(
        "/v1/memory.get", json={"memory_key": "deploy_window"}, headers={"Host": "127.0.0.1:7777"}
    )
    assert _SUBJECT == [who]


@pytest.mark.parametrize(
    ("server", "who"),
    [
        (("127.0.0.1", 7777), "you"),
        (("::1", 7777), "you"),
        # The assistant's in-process calls (httpx's ASGITransport on http://localhost).
        (("localhost", None), "you"),
        (("192.168.1.5", 7777), ""),
        # An HTTP server that does not know its local address.
        (None, ""),
    ],
)
def test_the_request_s_local_address_bounds_the_single_user(
    monkeypatch: pytest.MonkeyPatch, server: Any, who: str
) -> None:
    """Fails when an HTTP request on a local address other than loopback, or on none,
    acts as the single user or decides as the person; or when a call outside any HTTP
    request (a worker, a command, a handler called in process) stops acting as `you`."""
    from contextvars import copy_context

    from server.auth.single_user import bind_http_socket

    serve(monkeypatch)

    def bound() -> tuple[str, str]:
        bind_http_socket(server)
        with from_peer():
            return single_user_subject(), single_user_person()

    assert copy_context().run(bound) == (who, who)
    assert single_user_subject() == "you"
