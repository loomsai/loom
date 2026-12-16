"""A single-user server only this machine reaches, and the postures that are not one
(`server.auth.single_user`), for the tests of the ops that act as its one user."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from server.auth.single_user import bind_http_peer
from server.settings import settings

LOCAL: dict[str, Any] = {
    "identity_provider": "single-user",
    "auth_required": False,
    "bind_host": "127.0.0.1",
    "public_base_url": "",
    "trusted_proxies": "127.0.0.1",
}

# Each server that is not one this machine alone reaches, as the settings that make it so.
NOT_LOCAL: dict[str, dict[str, Any]] = {
    "sign-in on": {"identity_provider": "", "auth_required": True},
    "bound beyond loopback": {"bind_host": "0.0.0.0"},
    "a public address": {"public_base_url": "https://loom.example"},
    # A proxy uvicorn trusts sets the peer address from its X-Forwarded-For.
    "a proxy beyond loopback": {"trusted_proxies": "127.0.0.1,10.0.0.0/8"},
}

# Each call that is not the user's own decision on a local server, as its HTTP peer
# address: another host, and none (the MCP transport, a worker).
NOT_THE_USER: dict[str, str] = {"another host": "10.0.0.7", "no HTTP peer": ""}


# The environment the launchers hand uvicorn, which `reachable_only_locally` reads too:
# the address it listens on and the proxies it trusts when no option names them.
LAUNCH_ENV = ("LOOM_LISTEN_HOST", "FORWARDED_ALLOW_IPS")


def serve(monkeypatch: pytest.MonkeyPatch, **over: Any) -> None:
    """The settings of a local single-user server, with `over` changed, launched with
    none of `LAUNCH_ENV` set (the image sets `LOOM_LISTEN_HOST`)."""
    for name in LAUNCH_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in {**LOCAL, **over}.items():
        monkeypatch.setattr(settings, name, value)


@contextmanager
def from_peer(host: str = "127.0.0.1") -> Iterator[None]:
    """A call over the HTTP op transport from `host`, as the transport binds it."""
    bind_http_peer(host)
    try:
        yield
    finally:
        bind_http_peer("")
