"""Unit coverage for SDK credential resolution from the environment.

Server-free: reads only what the Transport derives when it is built, its
Authorization header or the sign-in its repr names. `LOOM_API_KEY` is the one
variable an `api_key` is read from.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from loom import Agent, credentials
from loom.reference_client import ReferenceClient
from loom.transport import Transport

_SERVER = "http://loom.example"
#: A key that is empty once stripped.
_BLANKS = ("", "   ", "\t\n")
#: What a client shows of the source it picked, in the order of the search.
_PICKS = {
    "variable": "Bearer env-key",
    "bot": "login:bot-1",
    "login": "login:default",
    "file": "Bearer file-token",
    "nothing": "none",
}


def _auth_header(agent: Agent) -> str | None:
    # The credential lives only in the httpx client's headers.
    return agent.transport._client.headers.get("Authorization")


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for var in (
        "LOOM_API_KEY",
        "LOOM_BASE_URL",
        "LOOM_CLIENT_ID",
        "LOOM_PROFILE",
        "LOOM_WORKLOAD_TOKEN",
        "LOOM_CLIENT_KEY",
        "LOOM_CLIENT_KEY_FILE",
        "LOOM_CLIENT_KEY_SECRET",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no ~/.loom/token to fall back to
    return monkeypatch


def _close(agent: Agent) -> None:
    asyncio.run(agent.close())


def _give(env: pytest.MonkeyPatch, home: Path, *sources: str) -> None:
    """Sets each named source: the key variable, a bot, a stored login for `_SERVER`,
    `~/.loom/token`."""
    if "variable" in sources:
        env.setenv("LOOM_API_KEY", "env-key")
    if "bot" in sources:
        env.setenv("LOOM_CLIENT_ID", "bot-1")
        env.setenv("LOOM_WORKLOAD_TOKEN", "wl")
    if "login" in sources:
        credentials._save("default", _SERVER, {"access_token": "a0"}, session="s")
    if "file" in sources:
        (home / ".loom").mkdir(exist_ok=True)
        (home / ".loom" / "token").write_text("file-token\n", encoding="utf-8")


def _picked(transport: Transport) -> str:
    """The credential a transport holds: its `Authorization` header, else the sign-in
    its repr names, else `none`."""
    header = transport._client.headers.get("Authorization")
    return str(header or repr(transport).split("api_key=")[1].split(",")[0])


def _agent_picks(base_url: str | None = _SERVER, **given: Any) -> str:
    """What an `Agent` built with `given` picked."""
    agent = Agent(org="dev", namespace="ns", agent="bot", base_url=base_url, **given)
    try:
        return _picked(agent.transport)
    finally:
        _close(agent)


def test_loom_api_key_is_read(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("LOOM_API_KEY", "tok-from-env")
    agent = Agent(org="dev", namespace="ns", agent="bot")
    try:
        assert _auth_header(agent) == "Bearer tok-from-env"
    finally:
        _close(agent)


def test_loom_token_is_not_read(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("LOOM_TOKEN", "tok-old-name")
    agent = Agent(org="dev", namespace="ns", agent="bot")
    try:
        assert _auth_header(agent) is None
    finally:
        _close(agent)


def test_explicit_api_key_kwarg_wins(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("LOOM_API_KEY", "tok-canonical")
    agent = Agent(org="dev", namespace="ns", agent="bot", api_key="tok-kwarg")
    try:
        assert _auth_header(agent) == "Bearer tok-kwarg"
    finally:
        _close(agent)


def test_no_credential_means_no_auth_header(clean_env: pytest.MonkeyPatch) -> None:
    agent = Agent(org="dev", namespace="ns", agent="bot")
    try:
        assert _auth_header(agent) is None
    finally:
        _close(agent)


@pytest.mark.parametrize("later", ["bot", "login", "file", "nothing"])
@pytest.mark.parametrize("blank", _BLANKS)
def test_a_blank_key_variable_goes_on_to_the_next_source(
    clean_env: pytest.MonkeyPatch, tmp_path: Path, blank: str, later: str
) -> None:
    """Fails when a `LOOM_API_KEY` of only whitespace ends the search, so a client that
    holds a bot, a stored login or a token file sends no credential."""
    clean_env.setenv("LOOM_API_KEY", blank)
    _give(clean_env, tmp_path, later)
    assert _agent_picks() == _PICKS[later]


@pytest.mark.parametrize("later", list(_PICKS))
@pytest.mark.parametrize("blank", _BLANKS)
def test_a_blank_key_argument_goes_on_to_the_next_source(
    clean_env: pytest.MonkeyPatch, tmp_path: Path, blank: str, later: str
) -> None:
    """Fails when an `api_key` of only whitespace ends the search, so the client ignores
    the `LOOM_API_KEY` or the later source it holds."""
    _give(clean_env, tmp_path, later)
    assert _agent_picks(api_key=blank) == _PICKS[later]


@pytest.mark.parametrize("blank", _BLANKS)
def test_a_blank_key_beside_a_profile_is_no_second_credential(
    clean_env: pytest.MonkeyPatch, blank: str
) -> None:
    """Fails when an `api_key` of only whitespace beside `profile=` is refused as a
    second credential."""
    credentials._save("work", _SERVER, {"access_token": "a0"}, session="s")
    assert _agent_picks(None, profile="work", api_key=blank) == "login:work"


@pytest.mark.parametrize("blank", _BLANKS)
def test_a_reference_client_with_a_blank_key_reads_the_key_variable(
    clean_env: pytest.MonkeyPatch, blank: str
) -> None:
    """Fails when a `ReferenceClient` given an `api_key` of only whitespace does not read
    `LOOM_API_KEY`."""
    clean_env.setenv("LOOM_API_KEY", "env-key")
    client = ReferenceClient("dev", "ns", consumer="test", base_url=_SERVER, api_key=blank)
    try:
        assert _picked(client.transport) == "Bearer env-key"
    finally:
        asyncio.run(client.close())


@pytest.mark.parametrize("blank", _BLANKS)
def test_a_reference_client_with_a_blank_key_variable_sends_no_header(
    clean_env: pytest.MonkeyPatch, tmp_path: Path, blank: str
) -> None:
    """Fails when a `ReferenceClient` sends a header for a blank `LOOM_API_KEY`, or reads
    a source after that variable."""
    clean_env.setenv("LOOM_API_KEY", blank)
    _give(clean_env, tmp_path, "bot", "login", "file")
    client = ReferenceClient("dev", "ns", consumer="test", base_url=_SERVER)
    try:
        assert _picked(client.transport) == "none"
    finally:
        asyncio.run(client.close())


@pytest.mark.parametrize("key", [None, *_BLANKS])
def test_a_transport_built_with_no_key_reads_no_other_source(
    clean_env: pytest.MonkeyPatch, tmp_path: Path, key: str | None
) -> None:
    """Fails when a `Transport` built with no key or a blank one reads the environment,
    a stored login or the token file: it is the client that sends no credential."""
    _give(clean_env, tmp_path, "variable", "bot", "login", "file")
    transport = Transport(_SERVER, api_key=key)
    try:
        assert transport.has_credential is False
        assert _picked(transport) == "none"
    finally:
        asyncio.run(transport.close())


@pytest.mark.parametrize("text", ["", "   ", "\n\n \n"])
def test_a_blank_token_file_is_no_credential(
    clean_env: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    """Fails when a `~/.loom/token` that is empty, only spaces or only blank lines is
    sent as a credential, or keeps a client from its stored login."""
    (tmp_path / ".loom").mkdir()
    (tmp_path / ".loom" / "token").write_text(text, encoding="utf-8")
    assert _agent_picks() == "none"
    _give(clean_env, tmp_path, "login")
    assert _agent_picks() == "login:default"


def test_the_first_source_found_wins_in_the_documented_order(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the search is not `api_key`, then `LOOM_API_KEY`, then a bot, then the
    stored login, then `~/.loom/token`."""
    _give(clean_env, tmp_path, "variable", "bot", "login", "file")
    assert _agent_picks(api_key="explicit") == "Bearer explicit"
    assert _agent_picks() == "Bearer env-key"
    clean_env.delenv("LOOM_API_KEY")
    assert _agent_picks() == "login:bot-1"
    clean_env.delenv("LOOM_CLIENT_ID")
    assert _agent_picks() == "login:default"
    # A stored login goes only to its own server, so another server gets the file's token.
    assert _agent_picks("http://other.example") == "Bearer file-token"
