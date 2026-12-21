"""Prove a code path sends nothing: a transport that records the hosts a client asked for,
and a guard that fails any socket connect or name lookup while it is open."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest


class Recorder:
    """An `httpx.MockTransport` that records each request's host and answers 599, a status
    no real server sends, so a test tells a sent request from a refused one."""

    def __init__(self) -> None:
        self.hosts: list[str] = []

    def transport(self) -> httpx.MockTransport:
        def answer(request: httpx.Request) -> httpx.Response:
            self.hosts.append(request.url.host)
            return httpx.Response(599)

        return httpx.MockTransport(answer)


@contextmanager
def no_sockets() -> Iterator[None]:
    """Fails any `socket.connect`, `create_connection` or `getaddrinfo` while open."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        pytest.fail(f"a connection or lookup was attempted: {args[:2]!r}")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket.socket, "connect", refuse)
        mp.setattr(socket.socket, "connect_ex", refuse)
        mp.setattr(socket, "create_connection", refuse)
        mp.setattr(socket, "getaddrinfo", refuse)
        yield
