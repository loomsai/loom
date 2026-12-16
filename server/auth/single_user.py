"""Who acts on a single-user server that only this machine reaches.

With sign-in off and the single-user identity provider a request carries no principal,
and every op that needs one refuses. On a server only this machine reaches
(`reachable_only_locally`: a loopback bind and listen address, no public address naming
another host, and no trusted proxy beyond loopback) the caller without a token is the
one user, subject `auth_off_subject()` ("you"), when its HTTP request arrived on a
loopback address of this machine (`bind_http_socket`, which also covers a server started
by hand on 0.0.0.0 that the settings take for a loopback one). Two answers:

- `single_user_subject()`: who a request without a token acts as, for the ops that need
  a subject (a fork, a copy, a copy rule, a correction) and for attribution.
- `single_user_person()`: the same subject when the request is the user's own decision
  on content other callers wrote or will read (a skill publish, a proposal accept, a
  curator draft promote, a waiting item's review, a correction accept, a verification).
  It holds only for a call over the HTTP op transport whose ASGI peer address is
  loopback (`bind_http_peer`), never the MCP transport. uvicorn replaces that address
  with the X-Forwarded-For client only for a peer it trusts as a proxy, and every such
  peer is loopback here, so a header can turn a loopback peer into another host and
  never the other way.

A signed-in server gets those decisions from a person independent of the agents that
wrote the content; one user has no second person, so the agents' tool connection is
kept from deciding instead, and its acts are recorded as the user's agent, never as the
person (`server.memory.app.provenance.acting_actor`). A local process that calls the
HTTP port still decides as the user, as it can already write memories and procedures
that agents load.

Everywhere else (sign-in on, another identity provider, a bind, listen or public address
others reach, a request on a local address other than loopback, a request with a token)
both answer '' and every op refuses as before.
"""

from __future__ import annotations

import ipaddress
import os
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

from server.auth import context
from server.auth.public_url import is_loopback_host

# Whether the request in flight came over the HTTP op transport from a loopback peer.
_from_loopback_peer: ContextVar[bool] = ContextVar("loom_http_loopback_peer", default=False)
# Whether the HTTP request in flight arrived on a loopback address of this machine; None
# outside any HTTP request (a worker, a command or a test calling a handler in process).
_on_loopback_socket: ContextVar[bool | None] = ContextVar("loom_http_loopback_socket", default=None)


def bind_http_socket(server: Any) -> None:
    """Record the local address an HTTP request arrived on, the ASGI `scope["server"]`
    (`(host, port)`, or None when the server does not know it). Every request the app
    serves binds it (`server.main`): a request on an address other than loopback, or on
    none, has no single user, whatever LOOM_BIND_HOST says: a LAN caller of a server
    started by hand with `uvicorn --host 0.0.0.0` arrives on the machine's LAN address."""
    host = server[0] if isinstance(server, list | tuple) and server else ""
    _on_loopback_socket.set(bool(host) and is_loopback_host(str(host)))


def bind_http_peer(host: str) -> None:
    """Record the ASGI peer address of an HTTP op call ('' for none, as on a unix
    socket). The MCP transport binds '' for its calls."""
    _from_loopback_peer.set(bool(host) and is_loopback_host(host))


def _trusts_only_loopback(trusted_proxies: str) -> bool:
    """Whether every peer whose X-Forwarded-For uvicorn applies (`trusted_proxies`, its
    `forwarded_allow_ips`) is a loopback address or network. `*`, a host name and
    anything else that is no loopback network answer False."""
    for entry in trusted_proxies.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            if not ipaddress.ip_network(entry, strict=False).is_loopback:
                return False
        except ValueError:
            return False
    return True


def _launch_reaches_only_locally() -> bool:
    """Whether the environment the launchers hand uvicorn keeps it local:
    `LOOM_LISTEN_HOST`, the address scripts/serve.sh listens on (the image sets 0.0.0.0
    and a compose stack publishes that port on a loopback `LOOM_BIND_HOST`), is unset or
    loopback; and `FORWARDED_ALLOW_IPS`, the proxies uvicorn trusts when no
    `--forwarded-allow-ips` names them, is unset or names only loopback."""
    listen = os.environ.get("LOOM_LISTEN_HOST", "").strip()
    if listen and not is_loopback_host(listen):
        return False
    return _trusts_only_loopback(os.environ.get("FORWARDED_ALLOW_IPS", ""))


def reachable_only_locally() -> bool:
    """Whether only this machine reaches the server: a loopback `bind_host` and listen
    address (`_launch_reaches_only_locally`), no `public_base_url` naming another host (a
    tunnel or proxy to the loopback port), and no trusted proxy beyond loopback, in
    `trusted_proxies` or uvicorn's own variable, whose X-Forwarded-For would set the peer
    address `bind_http_peer` reads."""
    from server.settings import settings

    if not is_loopback_host(settings.bind_host):
        return False
    if not _trusts_only_loopback(settings.trusted_proxies):
        return False
    if not _launch_reaches_only_locally():
        return False
    public = settings.public_base_url.strip()
    return not public or is_loopback_host(urlsplit(public).hostname or "")


def single_user_subject() -> str:
    """'you' for a request without a token on a single-user server only this machine
    reaches, unless it is an HTTP request that arrived on an address other than loopback
    (`bind_http_socket`); '' otherwise."""
    from server.auth.default_namespace import auth_off_subject
    from server.settings import settings

    if context.current_auth() is not None:
        return ""
    if _on_loopback_socket.get() is False:
        return ""
    if settings.effective_identity_provider() != "single-user":
        return ""
    if not reachable_only_locally():
        return ""
    return auth_off_subject()


def single_user_person() -> str:
    """`single_user_subject()` for a call over the HTTP op transport from a loopback
    peer; '' otherwise."""
    return single_user_subject() if _from_loopback_peer.get() else ""


def acting_subject() -> str:
    """The caller's subject: the token's, else `single_user_subject()`; '' for neither."""
    auth = context.current_auth()
    if auth is not None:
        return auth.subject or ""
    return single_user_subject()
