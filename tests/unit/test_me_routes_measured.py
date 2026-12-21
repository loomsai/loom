"""A /v1/me route is an operation, named by its route.

The Setup page's routes (`/v1/me/service_accounts`, the
mint, the default-namespace save) are ranked with every other operation by
their rows, so the transport's middleware gives them the request id, the query tag, the work bag, both timing headers
and one `me.<route>` ledger row carrying the verified caller. The row's
operation and the handler's query tag are the route's path template; a request
under `/v1/me/` that no route answers gets the request id and the timing
header, and no row.

The header's store parts (`ch`, `pg`) are sent when the route recorded a caller whose
token reads the whole namespace, or ran with no token on a server that verifies none.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from server.auth import bearer
from server.auth.jwt import AuthInfo
from server.core import ch, request_work
from server.identity.app import me_callers, me_service_accounts
from server.observability import ledger
from server.settings import settings
from server.transport import http as http_transport
from tests.unit.principals import principal

# The header the fixture's inner layer answers 403 on, before any route runs.
_REFUSE = "X-Test-Refuse"

ME_OPERATIONS = {
    "me.aliases",
    "me.default-namespace",
    "me.personal_tokens.create",
    "me.service_accounts",
    "me.service_accounts.create",
    "me.service_accounts.revoke",
    "me.set-default-namespace",
    "me.sharing-summary",
}


def test_operation_names_follow_the_route_template() -> None:
    assert me_callers.route_operation("/v1/me/sharing_summary") == "me.sharing_summary"
    assert (
        me_callers.route_operation("/v1/me/service_accounts.create") == "me.service_accounts.create"
    )
    assert me_callers.route_operation("/v1/me/a/b_c") == "me.a.b_c"
    assert me_callers.route_operation("/v1/me/") == "me"
    # A placeholder stays as the route declares it: no value of a request is in a name.
    assert me_callers.route_operation("/v1/me/things/{thing_id}") == "me.things.{thing_id}"


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list:
    """Every ledger row emitted."""
    captured: list = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=captured.append))
    return captured


@pytest.fixture
def tags(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every query tag bound, in order."""
    bound: list[str] = []
    bind = ch.set_query_tag

    def spy(tag: str) -> None:
        bound.append(tag)
        bind(tag)

    monkeypatch.setattr(ch, "set_query_tag", spy)
    return bound


def _me_router() -> APIRouter:
    router = APIRouter()

    @router.get("/v1/me/ping")
    async def ping(request: Request) -> dict[str, str]:
        request.state.loom_caller = ("sa:claude-abc", "acme")
        return {"tag": ch.current_query_tag()}

    @router.get("/v1/me/boom")
    async def boom() -> dict[str, str]:
        raise HTTPException(status_code=401, detail={"code": "AUTH_INVALID"})

    @router.get("/v1/me/things/{thing_id}")
    async def thing(thing_id: str) -> dict[str, str]:
        return {"tag": ch.current_query_tag()}

    @router.get("/v1/me/crash")
    async def crash(request: Request) -> dict[str, str]:
        request.state.loom_caller = ("sa:claude-abc", "acme")
        raise RuntimeError("no handler of the app answers this")

    @router.get("/v1/me/token")
    async def token(request: Request) -> dict[str, str]:
        subject, org = await me_callers.require_authed_caller(request)
        request_work.note_ch_summary(dict(_SUMMARY))
        return {"subject": subject, "org": org}

    @router.get("/v1/me/info")
    async def info(request: Request) -> dict[str, str]:
        verified = await me_callers.require_authed_info(request)
        request_work.note_ch_summary(dict(_SUMMARY))
        return {"subject": verified.subject}

    @router.get("/v1/me/identity")
    async def identity(request: Request) -> dict[str, str]:
        subject, org = await me_callers.caller_identity(request)
        request_work.note_ch_summary(dict(_SUMMARY))
        return {"subject": subject, "org": org}

    @router.get("/v1/me/dev")
    async def dev(request: Request) -> dict[str, str]:
        subject, org = await me_service_accounts.dev_caller(request, request.query_params)
        request_work.note_ch_summary(dict(_SUMMARY))
        return {"subject": subject, "org": org}

    @router.get("/v1/me/unrecorded")
    async def unrecorded() -> dict[str, str]:
        request_work.note_ch_summary(dict(_SUMMARY))
        return {"ok": "yes"}

    return router


@pytest.fixture
def app(events: list, tags: list[str]) -> FastAPI:
    """Caller-API routes included the way `me_routes.attach` includes the real
    ones, one route outside `/v1/me/`, and a layer inside the transport's
    middleware that answers before routing."""
    app = FastAPI()
    app.include_router(_me_router(), dependencies=[Depends(me_callers.tag_route)])

    @app.get("/v1/other")
    async def other() -> dict[str, str]:
        return {"ok": "yes"}

    @app.middleware("http")
    async def refuse_marked(request: Request, call_next: Any) -> Any:
        if request.headers.get(_REFUSE):
            return JSONResponse({"detail": "refused"}, status_code=403)
        return await call_next(request)

    http_transport.attach(app)
    return app


def test_a_me_route_answers_with_timing_and_one_ledger_row(
    app: FastAPI, events: list, tags: list[str]
) -> None:
    r = TestClient(app).get("/v1/me/ping", headers={"X-Request-Id": "rid-1"})
    assert r.status_code == 200
    assert r.headers["X-Request-Id"] == "rid-1"
    assert r.headers["Server-Timing"].startswith("app;dur=")
    (ev,) = events
    assert ev.operation == "me.ping" and ev.request_id == "rid-1" and ev.success is True
    assert ev.org == "acme" and ev.user_id == "sa:claude-abc" and ev.subject == "sa:claude-abc"
    assert ev.namespace == "-" and ev.agent == "-" and ev.kind == "request"
    # The handler's statements carry the route's operation and the request id.
    assert r.json() == {"tag": "me.ping rid-1"}
    assert tags == ["me rid-1", "me.ping rid-1"]


def test_a_refused_me_route_is_a_failed_row_and_other_paths_pass_through(
    app: FastAPI, events: list
) -> None:
    client = TestClient(app)
    r = client.get("/v1/me/boom")
    assert r.status_code == 401 and "Server-Timing" in r.headers
    (ev,) = events
    assert ev.operation == "me.boom"
    assert ev.success is False and ev.error_code == "HTTP_401" and ev.org == "-"
    r2 = client.get("/v1/other")
    assert r2.status_code == 200 and "Server-Timing" not in r2.headers
    assert len(events) == 1


def test_a_route_whose_handler_raises_files_one_failed_row_under_the_route(
    app: FastAPI, events: list, tags: list[str]
) -> None:
    """An error no handler of the app turns into an answer is answered 500 by the
    server, and the route's row records it under the caller the handler recorded."""
    client = TestClient(app, raise_server_exceptions=False)
    r = client.get("/v1/me/crash", headers={"X-Request-Id": "rid-1"})
    assert r.status_code == 500
    (ev,) = events
    assert ev.operation == "me.crash" and ev.request_id == "rid-1"
    assert ev.success is False and ev.error_code == "HTTP_500"
    assert ev.org == "acme" and ev.user_id == "sa:claude-abc" and ev.subject == "sa:claude-abc"
    assert tags == ["me rid-1", "me.crash rid-1"]
    # An error the app's handlers answer is one row too.
    events.clear()
    assert client.get("/v1/me/boom").status_code == 401
    (ev,) = events
    assert ev.operation == "me.boom" and ev.error_code == "HTTP_401"


@pytest.mark.parametrize(
    ("token_org", "row_org"),
    [
        pytest.param("*", "-", id="org-wide-token"),
        pytest.param("acme", "acme", id="token-of-one-org"),
    ],
)
def test_a_token_route_files_its_row_under_the_org_the_caller_acted_in(
    app: FastAPI, events: list, monkeypatch: pytest.MonkeyPatch, token_org: str, row_org: str
) -> None:
    """An org-wide token acts in no single org, so its row is under `-` with the
    token's subject, as the row of its op call that names no org is. A token of
    one org files under that org."""

    async def verified(authorization: str | None, **_: Any) -> AuthInfo:
        return AuthInfo(
            subject="sa:claude-abc",
            org=token_org,
            namespaces=(),
            roles=(),
            is_service_account=True,
        )

    monkeypatch.setattr(bearer, "verify_bearer_header", verified)
    r = TestClient(app).get("/v1/me/token", headers={"Authorization": "Bearer t"})
    assert r.status_code == 200 and r.json() == {"subject": "sa:claude-abc", "org": token_org}
    (ev,) = events
    assert ev.operation == "me.token" and ev.success is True
    assert ev.org == row_org
    assert ev.user_id == "sa:claude-abc" and ev.subject == "sa:claude-abc"


# What one statement of a route reports, and the header part it makes.
_SUMMARY = {"read_rows": "1000", "read_bytes": "2400000", "elapsed_ns": "12000000"}
_CH_PART = 'ch;dur=12.0;desc="1 statement, 2.4 MB"'
_WHOLE = principal(org="acme", subject="sa:claude-abc")
_PINNED = principal(org="acme", subject="sa:claude-abc", read_user_id="u1")
_OWN_USER = principal(org="acme", subject="sa:claude-abc", read_scope="own_user")
_OWN_SESSION = principal(org="acme", subject="sa:claude-abc", read_scope="own_session")


@pytest.mark.parametrize(
    ("path", "token", "verifies", "figures"),
    [
        pytest.param("/v1/me/token", _PINNED, True, False, id="token-pinned-to-a-user"),
        pytest.param("/v1/me/token", _OWN_USER, True, False, id="own-user-token"),
        pytest.param("/v1/me/token", _OWN_SESSION, True, False, id="own-session-token"),
        pytest.param("/v1/me/token", _WHOLE, True, True, id="whole-namespace-token"),
        pytest.param("/v1/me/info", _PINNED, True, False, id="info-pinned"),
        pytest.param("/v1/me/info", _WHOLE, True, True, id="info-whole-namespace"),
        pytest.param("/v1/me/identity", _PINNED, True, False, id="identity-pinned"),
        pytest.param("/v1/me/identity", _WHOLE, True, True, id="identity-whole-namespace"),
        pytest.param("/v1/me/identity", None, False, True, id="identity-no-token-none-verified"),
        pytest.param("/v1/me/dev", None, False, True, id="dev-caller-no-token-none-verified"),
        pytest.param("/v1/me/dev", _WHOLE, False, True, id="dev-caller-whole-namespace"),
        pytest.param("/v1/me/dev", _PINNED, False, False, id="dev-caller-pinned"),
        pytest.param("/v1/me/unrecorded", _WHOLE, True, False, id="route-records-no-caller"),
    ],
)
def test_a_me_route_leaves_the_store_figures_out_for_a_narrowed_token(
    app: FastAPI,
    events: list,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    token: AuthInfo | None,
    verifies: bool,
    figures: bool,
) -> None:
    """The `ch` part is sent when the route recorded a caller whose token reads the whole
    namespace, or ran with no token on a server that verifies none (`verifies` false), by
    each of the four ways a route learns its caller. A token that reads below the
    namespace, and a route that recorded no caller, get `app` alone. A stamp that does not
    read the caller's scope fails the narrowed cases, and one that reads it only where the
    ledger's caller is recorded fails the `dev_caller` ones. The ledger row keeps the
    figure in every case."""

    async def verified(authorization: str | None, **_: Any) -> AuthInfo | None:
        return token if authorization else None

    monkeypatch.setattr(bearer, "verify_bearer_header", verified)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: verifies)
    headers = {"Authorization": "Bearer t"} if token is not None else {}
    r = TestClient(app).get(path, headers=headers)
    assert r.status_code == 200, r.text
    timing = r.headers["Server-Timing"]
    assert timing.startswith("app;dur=")
    assert (_CH_PART in timing) is figures, timing
    assert ("ch;" in timing) is figures, timing
    (ev,) = events
    assert ev.args["out_ch_statements"] == "1" and ev.args["out_ch_read_bytes"] == "2400000"


def test_a_method_the_route_does_not_take_is_a_failed_row_under_the_route(
    app: FastAPI, events: list, tags: list[str]
) -> None:
    r = TestClient(app).post("/v1/me/ping", headers={"X-Request-Id": "rid-1"})
    assert r.status_code == 405
    assert r.headers["X-Request-Id"] == "rid-1" and "Server-Timing" in r.headers
    (ev,) = events
    assert ev.operation == "me.ping" and ev.error_code == "HTTP_405" and ev.org == "-"
    assert tags == ["me rid-1"]


def test_a_request_id_that_is_not_a_token_is_replaced_on_the_response_and_the_row(
    app: FastAPI, events: list
) -> None:
    r = TestClient(app).get("/v1/me/ping", headers={"X-Request-Id": "two words"})
    made = r.headers["X-Request-Id"]
    assert made != "two words" and str(uuid.UUID(made)) == made
    (ev,) = events
    assert ev.request_id == made


def test_a_route_with_a_path_parameter_is_named_by_its_template(
    app: FastAPI, events: list, tags: list[str]
) -> None:
    """The row and the tag name the route, so every request it answers shares one
    operation."""
    r = TestClient(app).get("/v1/me/things/0123456789abcdef", headers={"X-Request-Id": "rid-1"})
    assert r.status_code == 200
    (ev,) = events
    assert ev.operation == "me.things.{thing_id}" and ev.success is True
    assert r.json() == {"tag": "me.things.{thing_id} rid-1"}
    assert tags == ["me rid-1", "me.things.{thing_id} rid-1"]


@pytest.mark.parametrize(
    ("path", "status"),
    [
        pytest.param("/v1/me/zzz-not-a-route", 404, id="unknown-name"),
        pytest.param("/v1/me/" + "a" * 10_000, 404, id="long-path"),
        pytest.param("/v1/me/a%20bc", 404, id="encoded-space"),
        pytest.param("/v1/me//ping", 404, id="doubled-slash"),
        pytest.param("/v1/me/ping/", 307, id="trailing-slash"),
        pytest.param("/v1/me/", 404, id="bare-prefix"),
    ],
)
def test_a_request_no_route_answers_keeps_its_headers_and_files_no_row(
    app: FastAPI, events: list, tags: list[str], path: str, status: int
) -> None:
    """The answer carries the request id and the timing header; the ledger gets no
    row, and the one tag bound is `me` and the request id."""
    r = TestClient(app, follow_redirects=False).get(path, headers={"X-Request-Id": "rid-1"})
    assert r.status_code == status
    assert r.headers["X-Request-Id"] == "rid-1"
    assert r.headers["Server-Timing"].startswith("app;dur=")
    assert events == []
    assert tags == ["me rid-1"]


def test_a_request_answered_before_its_route_runs_files_no_row(
    app: FastAPI, events: list, tags: list[str]
) -> None:
    """A layer inside the middleware answered, so no route did: the answer keeps
    its status and both headers, and the ledger gets no row."""
    r = TestClient(app).get("/v1/me/ping", headers={"X-Request-Id": "rid-1", _REFUSE: "1"})
    assert r.status_code == 403 and r.json() == {"detail": "refused"}
    assert r.headers["X-Request-Id"] == "rid-1"
    assert r.headers["Server-Timing"].startswith("app;dur=")
    assert events == []
    assert tags == ["me rid-1"]


@pytest.mark.parametrize(
    "host",
    [
        pytest.param("loom.example?x", id="question-mark"),
        pytest.param("loom.example#x", id="hash"),
        pytest.param("loom.example/x", id="slash"),
    ],
)
def test_a_route_files_its_row_whatever_the_host_header_holds(
    app: FastAPI, events: list, tags: list[str], host: str
) -> None:
    """The middleware selects a request by the path the router matches, which no
    header is part of."""
    r = TestClient(app).get("/v1/me/ping", headers={"X-Request-Id": "rid-1", "Host": host})
    assert r.status_code == 200
    assert r.headers["X-Request-Id"] == "rid-1"
    assert r.headers["Server-Timing"].startswith("app;dur=")
    (ev,) = events
    assert ev.operation == "me.ping" and ev.request_id == "rid-1"
    assert tags == ["me rid-1", "me.ping rid-1"]


def test_a_path_the_router_reads_outside_the_caller_api_passes_through(
    app: FastAPI, events: list, tags: list[str]
) -> None:
    """The prefix is tested on the path the router matches, character for
    character: a path that differs from it by one character is no caller-API
    request, so it gets no request id, no timing header, no tag and no row."""
    r = TestClient(app).get("/v1/m%09e/ping", headers={"X-Request-Id": "rid-1"})
    assert r.status_code == 404
    assert "X-Request-Id" not in r.headers and "Server-Timing" not in r.headers
    assert events == [] and tags == []


def test_a_route_reached_with_no_request_id_is_tagged_with_its_operation_alone(
    tags: list[str],
) -> None:
    """An app without the transport's middleware binds no request id."""
    app = FastAPI()
    app.include_router(_me_router(), dependencies=[Depends(me_callers.tag_route)])
    r = TestClient(app).get("/v1/me/ping")
    assert r.status_code == 200 and r.json() == {"tag": "me.ping"}
    assert tags == ["me.ping"]


def _routes(routes: list[Any]) -> Iterator[Any]:
    for route in routes:
        included = getattr(route, "original_router", None)
        yield from _routes(included.routes) if included is not None else (route,)


@pytest.mark.skipif(os.environ.get("LOOM_SKIP_APP_IMPORT") == "1", reason="app import disabled")
def test_every_caller_api_route_of_the_server_files_its_own_operation(
    events: list, tags: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each `/v1/me/` route the server mounts is named by its template, and a
    request it refuses for a missing bearer is one row and two tags under that
    name. A router included with a prefix, or without the tag dependency, fails
    here."""
    from server.main import app
    from server.settings import settings

    me_routes = [r for r in _routes(app.routes) if getattr(r, "path", "").startswith("/v1/me/")]
    assert all(isinstance(r, APIRoute) for r in me_routes)
    assert {me_callers.route_operation(r.path) for r in me_routes} == ME_OPERATIONS
    assert len(me_routes) == len(ME_OPERATIONS)

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    client = TestClient(app, base_url="http://localhost:7777")
    for route in me_routes:
        operation = me_callers.route_operation(route.path)
        (method,) = route.methods
        events.clear()
        tags.clear()
        r = client.request(
            method,
            route.path,
            headers={"X-Request-Id": "rid-9"},
            json={} if method == "POST" else None,
        )
        assert r.status_code == 401, operation
        assert r.headers["X-Request-Id"] == "rid-9"
        (ev,) = events
        assert ev.operation == operation and ev.error_code == "HTTP_401" and ev.org == "-"
        assert tags[0] == "me rid-9", operation
        assert f"{operation} rid-9" in tags[1:], operation


@pytest.mark.skipif(os.environ.get("LOOM_SKIP_APP_IMPORT") == "1", reason="app import disabled")
def test_the_server_files_no_row_for_a_refusal_before_routing_and_one_for_a_method_not_taken(
    events: list, tags: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the server's own layers: a request its web gate refuses is answered
    before a route runs, so it files no row and no tag names a route; a method a
    route does not take is the router's answer for that route, so it is the
    route's row."""
    from server.main import app
    from server.settings import settings

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    client = TestClient(app, base_url="http://localhost:7777")

    r = client.post(
        "/v1/me/set-default-namespace",
        headers={
            "X-Request-Id": "rid-9",
            "Origin": "https://other.example",
            "Sec-Fetch-Site": "cross-site",
        },
        json={},
    )
    assert r.status_code == 403 and r.json()["detail"]["code"] == "CROSS_SITE_REQUEST"
    assert r.headers["X-Request-Id"] == "rid-9" and "Server-Timing" in r.headers
    assert events == []
    assert tags[0] == "me rid-9" and not any(tag.startswith("me.") for tag in tags)

    tags.clear()
    r = client.head("/v1/me/service_accounts", headers={"X-Request-Id": "rid-9"})
    assert r.status_code == 405
    assert r.headers["X-Request-Id"] == "rid-9" and "Server-Timing" in r.headers
    (ev,) = events
    assert ev.operation == "me.service_accounts" and ev.error_code == "HTTP_405"
    assert ev.org == "-" and ev.user_id == "-"
    assert tags[0] == "me rid-9" and not any(tag.startswith("me.") for tag in tags)
