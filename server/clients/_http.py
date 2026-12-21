"""Process-wide shared httpx.AsyncClients for provider APIs.

Two pools, each built lazily on first use: `get_model_client()` for model
calls (the LLM and embedding providers, the inference gateway's token
endpoint), and `get_client()` for everything else (GitHub, an issuer's
discovery document). A pool keeps the socket count flat and skips a handshake
per call; the lifespan in server/main.py calls `aclose()` at shutdown.
Callers pass their own per-request timeout when the default is too short.

A request goes to the address its sender was given. These clients follow a
redirect only to the scheme, host and port of the request it answers (a model
server that adds a trailing slash, a repository's new path on its forge), with
the request's headers: a 307 or a 308 keeps the method and the body, and a POST
answered a 301, a 302 or a 303 is sent again as a GET without the body. A
redirect to any other address is the answer, with its status and its body, and
no request goes there: a caller reads it as it reads any status that is no
success. A call that passes `follow_redirects=False` follows none, and a client
for a caller-supplied address (webhook delivery) builds its own.

Every server client is built here: the shared ones by `_build`, a client of its own
(its transport, TLS or redirect rule) by `new_client`, and a core module, which cannot
import this package, builds one with `server.core.hosts.egress_client`, which
`new_client` is. Each runs `hosts.egress_hook` before any other request hook, so a
request to a host the outbound host allowlist does not list is reported, or refused
before any byte is sent (`EgressRefused`, never an httpx error that a retry would
resend), as `outbound_hosts_mode` says.

The model client runs `_on_request` before every request it sends: while the
gateway is required no model call leaves for a host
LOOM_INFERENCE_GATEWAY_HOSTS does not list; a restricted scope's call goes to a
plain-HTTP or keyless endpoint only at a loopback host or one
LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED lists (`server.llm.endpoint_posture`); the
identity headers go only to a host the gateway list names; and a job's call for an
identity the gateway holds is refused unsent (`server.llm.gateway.sending`).
`_on_response` runs after every answer, which tells the gateway's bearer and its
identity holds what it said (`server.llm.gateway.answered`).
"""

from __future__ import annotations

import ssl
import threading
from typing import Any

import httpx

from server.core import hosts
from server.core.errors import GatewayRequiredError
from server.settings import settings
from server.settings.catalog import url_host

_lock = threading.Lock()
_client: httpx.AsyncClient | None = None
_model_client: httpx.AsyncClient | None = None
_ca_clients: dict[str, httpx.AsyncClient] = {}

# Provider credentials that ride a header other than Authorization.
KEY_HEADERS = ("x-api-key", "x-goog-api-key", "api-key")


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


class _ProviderClient(httpx.AsyncClient):
    """Sends a request, with its headers and its body, only to the scheme, host
    and port it was built for. A redirect within them is followed, up to
    `max_redirects` times; a redirect to another address is returned as the
    answer, and no request is sent to the address it names or kept for it."""

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        from server.llm import gateway

        try:
            return await self._send_within_origin(request, **kwargs)
        except gateway.RetryIdentityCall as retry:
            await retry.response.aclose()
            await gateway._sleep(retry.seconds)
            request.extensions["loom_identity_retried"] = True
            return await self._send_within_origin(request, **kwargs)

    async def _send_within_origin(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        asked = kwargs.pop("follow_redirects", httpx.USE_CLIENT_DEFAULT)
        follow = asked if isinstance(asked, bool) else self.follow_redirects
        for _ in range(self.max_redirects + 1):
            # The library follows nothing: each hop is decided here.
            response = await super().send(request, follow_redirects=False, **kwargs)
            hop = response.next_request
            if hop is None or not follow or _origin(hop.url) != _origin(request.url):
                response.next_request = None
                return response
            await response.aclose()
            request = hop
        raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)

    def _build_redirect_request(
        self, request: httpx.Request, response: httpx.Response
    ) -> httpx.Request:
        redirected = super()._build_redirect_request(request, response)
        if isinstance(redirected.stream, httpx.ByteStream):
            redirected.read()
        return redirected


def refuse_off_gateway(url: str) -> None:
    """Refuses a send to `url` while the gateway is required and does not list
    its host, whatever named it (a model named per request, the dashboard's
    check, a namespace's endpoint): neither a key nor content goes there."""
    host = settings.off_gateway(url)
    if host:
        raise GatewayRequiredError(
            f"{host} is not in LOOM_INFERENCE_GATEWAY_HOSTS: model calls go only to the gateway"
        )


async def _on_request(request: httpx.Request) -> None:
    refuse_off_gateway(str(request.url))
    from server.llm import endpoint_posture

    await endpoint_posture.check_request(request)
    identity = settings.identity_headers()
    if identity and url_host(str(request.url)) not in settings.gateway_hosts():
        # Whom a call is for is the gateway's to know: a reranker, a classifier or a
        # provider elsewhere never gets the identity headers.
        for name, _ in identity:
            request.headers.pop(name, None)
    from server.llm import gateway

    await gateway.sending(request)
    from server.observability import provider_budget

    provider_budget.sending(request)


async def _on_response(response: httpx.Response) -> None:
    from server.llm import gateway

    await gateway.answered(response)


def new_client(**kwargs: Any) -> httpx.AsyncClient:
    """A one-off server client (its own transport, TLS or redirect rule): a plain
    `httpx.AsyncClient` with the egress hook first (`hosts.egress_client`)."""
    return hosts.egress_client(**kwargs)


def _build(**extra: Any) -> httpx.AsyncClient:
    extra["event_hooks"] = hosts.egress_hooks(extra.get("event_hooks"))
    return _ProviderClient(
        timeout=httpx.Timeout(
            settings.http_client_timeout_s, connect=settings.http_client_connect_timeout_s
        ),
        limits=httpx.Limits(
            max_connections=settings.http_client_max_connections,
            max_keepalive_connections=settings.http_client_max_keepalive_connections,
        ),
        # Within the request's scheme, host and port only (`_ProviderClient`): a
        # provider's trailing-slash redirect, a repository's new path on its forge.
        follow_redirects=True,
        **extra,
    )


def get_client() -> httpx.AsyncClient:
    """Return the shared client for calls that are not model calls."""
    global _client
    if _client is not None:
        return _client
    with _lock:
        if _client is None:
            _client = _build()
    return _client


def get_ca_client(ca_file: str) -> httpx.AsyncClient:
    """Return the shared client for a server under a private certificate authority:
    it verifies against the PEM bundle `ca_file` in place of the default roots, the way
    git does with `http.sslCAInfo`. An empty `ca_file` is `get_client()`. An unreadable
    bundle raises `OSError` (`ssl.SSLError` for a malformed PEM) and leaves no client behind."""
    if not ca_file:
        return get_client()
    with _lock:
        client = _ca_clients.get(ca_file)
        if client is None:
            client = _ca_clients[ca_file] = _build(
                verify=ssl.create_default_context(cafile=ca_file)
            )
    return client


def get_model_client() -> httpx.AsyncClient:
    """Return the shared client for model calls, its gateway hook in place."""
    global _model_client
    if _model_client is not None:
        return _model_client
    with _lock:
        if _model_client is None:
            _model_client = _build(
                event_hooks={"request": [_on_request], "response": [_on_response]}
            )
    return _model_client


async def aclose() -> None:
    """Drain every connection pool. Idempotent; safe at shutdown."""
    global _client, _model_client
    clients = [c for c in (_client, _model_client, *_ca_clients.values()) if c is not None]
    _client = _model_client = None
    _ca_clients.clear()
    for c in clients:
        await c.aclose()
