"""A Forgejo host under a private certificate authority: its REST requests verify the
server against the bundle `LOOM_CODE_GIT_CA_FILE` names, the one git uses for the same
host, and against the default roots when none is set."""

from __future__ import annotations

import asyncio
import logging
import ssl
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from server.clients import _http, forgejo
from server.clients.github import GitHubError
from server.settings import settings
from tests.unit.test_code_git_proxy_wire import _terminating_as

_BODY = b"[]"


@pytest.fixture(autouse=True)
async def _fresh_pools() -> AsyncIterator[None]:
    await _http.aclose()
    yield
    await _http.aclose()


async def _forgejo(tls: ssl.SSLContext) -> asyncio.Server:
    """A TLS server on a free loopback port answering every request with an empty list."""

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            head = (
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(_BODY)}"
            )
            writer.write(f"{head}\r\nConnection: close\r\n\r\n".encode() + _BODY)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass  # the client hung up: it does not trust the certificate it was shown
        finally:
            writer.close()

    return await asyncio.start_server(answer, "127.0.0.1", 0, ssl=tls)


def _pulls(server: asyncio.Server) -> str:
    return f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/v1/repos/acme/widgets/pulls"


async def test_a_forgejo_request_verifies_against_the_configured_ca(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tls, authority, _ = _terminating_as("127.0.0.1", tmp_path)
    monkeypatch.setattr(settings, "code_git_ca_file", str(authority))
    server = await _forgejo(tls)
    async with server:
        assert await forgejo._get_page(_pulls(server), "", {}) == ([], False)


@pytest.mark.parametrize("which", ["unset", "another authority"])
async def test_a_certificate_the_bundle_does_not_vouch_for_is_refused(
    which: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tls, _, other = _terminating_as("127.0.0.1", tmp_path)
    monkeypatch.setattr(settings, "code_git_ca_file", str(other) if which != "unset" else "")
    server = await _forgejo(tls)
    async with server:
        with pytest.raises(GitHubError, match="ConnectError"):
            await forgejo._get_page(_pulls(server), "", {})


async def test_an_unreadable_bundle_is_a_github_error_that_names_only_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = str(tmp_path / "missing.pem")
    monkeypatch.setattr(settings, "code_git_ca_file", missing)
    with caplog.at_level(logging.WARNING, logger="loom.clients.forgejo"):
        with pytest.raises(GitHubError) as raised:
            await forgejo._get_page("https://127.0.0.1:1/api/v1/repos/a/b/pulls", "", {})
    assert str(raised.value) == "LOOM_CODE_GIT_CA_FILE cannot be read"
    [record] = [r for r in caplog.records if r.name == "loom.clients.forgejo"]
    assert record.levelno == logging.WARNING
    assert missing in record.getMessage()
    assert "No such file or directory" in record.getMessage()
