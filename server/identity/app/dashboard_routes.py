"""The dashboard: the React single-page app served at the server root.

`GET /` and every page path (`/memories`, `/admin/review_queue`, ...) answer
`index.html` with the boot snippet; `/assets/*` serves the built Vite bundle
and `/favicon.svg` the tab icon. Only the first path segments of the app's
views (`PAGE_SEGMENTS`) are pages, with `assistant`, `help` and `library` for bookmarked
addresses, and `/me`, where a sign-in lands. A browser's page load of any other path that is
no API path (`missing_page`) answers the page with status 404, whose router shows that no page
is there; every other request keeps the router's JSON 404.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from server.auth import org_host
from server.auth.public_url import on_own_host
from server.core.paths import FRONTEND_DIST
from server.settings import settings

_FRONTEND_DIST = FRONTEND_DIST
# Resolving a path on disk costs its length times its depth.
MAX_ASSET_PATH_CHARS = 1024  # not a setting: longer than any bundle path

# The first URL segment of every dashboard view: `viewToPath` over `ALL_VIEWS`
# in frontend/src/lib/state.ts (a unit test keeps the two equal), and `assistant`, `help`
# and `library`, bookmarked addresses the dashboard answers: it opens the assistant over the
# account's landing page, the page a `help` address names on the docs site, or Documents
# for a `library` address, which every link the server builds names
# (docs/architecture/rolling-upgrades.md, rules 46, 71 and 434).
PAGE_SEGMENTS = frozenset(
    {
        "admin",
        "assistant",
        "conversations",
        "copy-rules",
        "documents",
        "flow",
        "graph",
        "help",
        "library",
        "memories",
        "profile",
        "recall",
        "repositories",
        "runs",
        "settings",
        "skills",
        "spaces",
        "tasks",
        "worker-connect",
    }
)
# First segments of the API and its discovery: a path under one that no route serves keeps
# the JSON 404, even for a browser's page load.
API_SEGMENTS = frozenset({"v1", "mcp", ".well-known"})


def dashboard_csp(nonce: str) -> str:
    """The dashboard page's Content-Security-Policy. Scripts run only from the
    bundle's own origin or the one boot snippet carrying `nonce`; a document
    preview is a text node or a blob: image, never a script source or a frame."""
    return (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        # Vite inlines small font subsets as data: URLs.
        "font-src 'self' data:; "
        "img-src 'self' data: blob:; "
        "frame-src 'none'; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    )


def _js_string(value: str) -> str:
    """`value` as a JS string literal safe inside a `<script>`: JSON-escaped,
    with `</` and `<!--` broken up so the HTML parser cannot end the element."""
    return json.dumps(value).replace("</", "<\\/").replace("<!--", "<\\!--")


async def favicon(request: Request) -> Response:
    """Tab icon. It lives at the dist root, outside the /assets mount."""
    from starlette.responses import FileResponse

    path = _FRONTEND_DIST / "favicon.svg"
    if not path.is_file():
        return Response(status_code=404)
    return FileResponse(path, media_type="image/svg+xml")


async def dashboard_page(request: Request) -> Response:
    """index.html for every page path; the app reads window.location itself.

    The root serves the page like every other path: the client's landing rule
    chooses the first view from the token's namespaces, so a server redirect
    to /setup would make every visit an explicit Setup deep link.
    """
    from starlette.responses import RedirectResponse

    # Federated-deployment escape hatch: send page loads to an aggregator.
    # Auth-disabled mode skips this — the solo user IS the audience there.
    if settings.dashboard_redirect_url and settings.auth_actually_required():
        return RedirectResponse(url=settings.dashboard_redirect_url, status_code=302)
    if request.url.path.startswith("/settings/connected-accounts") and org_host.current():
        # Its flows' upstream provider calls back, with a host-only cookie, on the own host.
        return RedirectResponse(url=on_own_host(request), status_code=303)
    return await _page(request)


async def missing_page(request: Request) -> Response | None:
    """The page for a browser's page load (a GET or HEAD that accepts HTML) of a path no
    route serves, outside the API (`API_SEGMENTS`): with status 404 whatever
    `dashboard_redirect_url` says, and the app's router says no page is there. None for any
    other request, and where no bundle is built, which keeps the JSON 404."""
    if request.method not in ("GET", "HEAD"):
        return None
    if "text/html" not in request.headers.get("accept", ""):
        return None
    if request.url.path.lstrip("/").split("/", 1)[0] in API_SEGMENTS:
        return None
    if not (_FRONTEND_DIST / "index.html").is_file():
        return None
    return await _page(request, 404)


async def signed_in_page(request: Request) -> Response:
    """`/me`, where a sign-in lands with its token in the URL fragment: the
    page itself, never the aggregator redirect, which the browser would follow
    carrying the fragment to another origin. The app reads the token, then
    picks its first view as at the root."""
    return await _page(request)


async def _not_a_page(request: Request) -> Response:
    """`/me/`: not the landing page, and no redirect to it either."""
    from starlette.responses import JSONResponse

    return JSONResponse({"detail": "Not Found"}, status_code=404)


def _from_own_origin(request: Request) -> bool:
    """Whether this page load was asked for by a page of Loom's own origin: the browser's
    `Sec-Fetch-Site`, else, from a browser that sends none, the `Referer`'s origin. A page
    on another site can navigate here too, so what only Loom's own pages may ask for (the
    gate starting SSO by itself on `?sign_in=sso`) is honoured only then."""
    from server.auth.public_url import own_origin, same_origin

    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site == "same-origin"
    return same_origin(request.headers.get("referer", ""), own_origin(request))


async def _page(request: Request, status_code: int = 200) -> Response:
    """index.html with the boot snippet, answered with `status_code`."""
    from starlette.responses import HTMLResponse, PlainTextResponse

    from server.auth import oauth, org_connections
    from server.auth.bearer import bearer_token
    from server.auth.jwt import TokenError
    from server.auth.single_user import single_user_subject
    from server.core.hosts import is_loopback_host
    from server.identity.app import org_find

    try:
        has_bearer = bearer_token(request.headers.get("Authorization")) is not None
    except TokenError:
        has_bearer = False

    # Single-user identity with auth_required left true is still auth-off.
    auth_disabled = not settings.auth_actually_required()
    # Auth off: the default namespace needs its loom.namespaces row (cached), and the page
    # acts as the single user, under any identity provider: its subject and the org
    # `with_single_user_identity` fills in for a call without a token on a single-user
    # server. A signed-in page carries neither.
    default_ns = settings.default_namespace
    auth_off_identity = ""
    if auth_disabled:
        from server.auth.default_namespace import (
            auth_off_subject,
            ensure_default_namespace_cached,
        )

        await ensure_default_namespace_cached()
        auth_off_identity = (
            f"window.__LOOM_AUTH_OFF_SUBJECT = {_js_string(auth_off_subject())};"
            f"window.__LOOM_AUTH_OFF_ORG = {_js_string(settings.self_signup_org)};"
        )
    # Self-signup availability rides the boot snippet rather than being probed: probing by
    # POSTing a real signup would be a read that writes (claiming a namespace on a fresh
    # instance, then a 409 on every later load). The server already knows the answer.
    # With SSO on (the deployment's, or on an org host the org's own connection), the
    # sign-in screen is one button to the identity provider: password sign-in and
    # self-signup are both refused server-side. Self-signup lands in self_signup_org, so it
    # is refused too where that org signs in through its own connection.
    sso = await oauth.sso_offered()
    signup_open = (
        settings.self_signup_served()
        and not sso
        and not await org_connections.sso_only(settings.self_signup_org)
    )
    # Whether the assistant panel's chat is set up; its starters read Loom either way.
    assistant_on = bool(settings.assistant_enabled)
    # Whether this page's user makes the single user's decisions (`server.auth.single_user`):
    # a single-user server only this machine reaches, loaded from this machine. Each op
    # call checks its own peer again; this only says which controls to offer.
    single_user = bool(single_user_subject()) and is_loopback_host(
        request.client.host if request.client else ""
    )
    nonce = secrets.token_urlsafe(16)
    boot_snippet = (
        f'<script nonce="{nonce}">'
        f"window.__LOOM_PROXY_AUTH = {'true' if has_bearer else 'false'};"
        f"window.__LOOM_AUTH_DISABLED = {'true' if auth_disabled else 'false'};"
        f"window.__LOOM_SINGLE_USER = {'true' if single_user else 'false'};"
        f"window.__LOOM_SELF_SIGNUP = {'true' if signup_open else 'false'};"
        f"window.__LOOM_ASSISTANT = {'true' if assistant_on else 'false'};"
        f"window.__LOOM_SSO = {'true' if sso else 'false'};"
        f"window.__LOOM_ORG_FIND = {'true' if org_find.served() else 'false'};"
        f"window.__LOOM_HOST_ORG = {_js_string(org_host.current())};"
        f"window.__LOOM_DEFAULT_NAMESPACE = {_js_string(default_ns)};"
        f"{auth_off_identity}"
        f"window.__LOOM_OWN_ORIGIN = {'true' if _from_own_origin(request) else 'false'};"
        f"</script>"
    )

    built_index = _FRONTEND_DIST / "index.html"
    if not built_index.is_file():
        return PlainTextResponse(
            "Dashboard not built. Run `npm --prefix frontend run build` "
            "or use the published Docker image.",
            status_code=503,
        )
    html = built_index.read_text()
    if "</head>" in html:
        html = html.replace("</head>", boot_snippet + "\n</head>", 1)
    else:
        html = boot_snippet + html
    # no-store: the HTML references content-hashed assets that rotate per
    # build; a cached HTML would point at a bundle hash that no longer exists.
    headers = {
        "Cache-Control": "no-store",
        "Content-Security-Policy": dashboard_csp(nonce),
        # No other origin's window keeps a handle on the dashboard's: a page that opened
        # it cannot navigate it to a sign-in link of its own choosing.
        "Cross-Origin-Opener-Policy": "same-origin",
    }
    path = request.url.path
    if path == "/worker-connect" or path.startswith("/worker-connect/"):
        # The address holds an authorization code until the page's script takes it out, and
        # the browser asks for the bundle before that script runs.
        headers["Referrer-Policy"] = "no-referrer"
    return HTMLResponse(content=html, status_code=status_code, headers=headers)


class _BundleAssets(StaticFiles):
    """/assets from the build: a 404 until `npm run build` lands, then served
    without a restart (`npm run dev` needs no bundle on disk)."""

    def __init__(self) -> None:
        super().__init__(directory=_FRONTEND_DIST / "assets", check_dir=False)

    async def check_config(self) -> None:
        return None

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Local disk first; a file this build lacks (a page from another build
        during a rolling upgrade) from the bundle every replica publishes."""
        from starlette.exceptions import HTTPException

        if len(path) > MAX_ASSET_PATH_CHARS:
            raise HTTPException(status_code=404)
        try:
            return await super().get_response(path, scope)
        except HTTPException as e:
            if e.status_code != 404:
                raise
            from server.storage.frontend_assets import serve_asset

            shared = await serve_asset(path)
            if shared is None:
                raise
            return shared


def _get(path: str, endpoint: Any) -> Route:
    return Route(path, endpoint, methods=["GET"], include_in_schema=False)


def attach(app: Any) -> None:
    """Mount the dashboard: the bundle, the tab icon and a page route for `/`
    and each view segment (with any deeper path)."""
    app.mount("/assets", _BundleAssets(), name="dashboard_assets")
    pages = [_get("/", dashboard_page), _get("/me", signed_in_page), _get("/me/", _not_a_page)]
    for segment in sorted(PAGE_SEGMENTS):
        pages += [
            _get(f"/{segment}", dashboard_page),
            _get(f"/{segment}/{{rest:path}}", dashboard_page),
        ]
    app.router.routes.extend(
        [
            _get("/favicon.svg", favicon),
            *pages,
        ]
    )


__all__ = [
    "API_SEGMENTS",
    "PAGE_SEGMENTS",
    "attach",
    "dashboard_csp",
    "dashboard_page",
    "missing_page",
    "signed_in_page",
]
