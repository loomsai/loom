"""docs/reference/environment.md and `NON_SETTINGS_ENV` name the same LOOM_* variables.

`NON_SETTINGS_ENV` (server/settings/_env.py) is the list of LOOM_* variables that are
not settings fields, which the unknown-variable warning skips; the reference page
documents each. A name added to one and not the other fails here. Each family in
`NON_SETTINGS_ENV_PREFIXES` is documented as one `<PREFIX>...` row.

The Default cells of the `LOOM_BASE_URL` and `LOOM_API_KEY` rows name, in order, what a
client command falls back to when the variable is unset: each case below asks the code
which source answers, takes that source away and asks again.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from server.cli import _client
from server.settings import Settings
from server.settings._env import NON_SETTINGS_ENV, NON_SETTINGS_ENV_PREFIXES
from tests.unit._docs_tables import code_spans, table
from tests.unit.login_session import empty_home, sign_in
from tests.unit.test_cli_printed_commands import server_parser
from tests.unit.test_sdk_cli_declaration import _leaves

PAGE = Path(__file__).resolve().parents[2] / "docs" / "reference" / "environment.md"
_COLUMNS = ["Variable", "Read by", "Default", "Meaning"]
# The variables `connect` reads for a person's command.
_CONNECT_READS = (
    "LOOM_BASE_URL",
    "LOOM_API_KEY",
    "LOOM_API_KEY_FILE",
    "LOOM_CONFIG_FILE",
    "LOOM_PROFILE",
)


def _documented() -> set[str]:
    """Every LOOM_* name in the first cell of a table row."""
    names: set[str] = set()
    for line in PAGE.read_text(encoding="utf-8").splitlines():
        if line.startswith("| `"):
            names |= set(re.findall(r"`(LOOM_[A-Z0-9_]+)`", line.split("|")[1]))
    return names


def test_every_non_setting_variable_is_documented() -> None:
    missing = sorted(NON_SETTINGS_ENV - _documented())
    assert not missing, f"document these in {PAGE.name}: {missing}"


def test_every_documented_variable_is_known() -> None:
    fields = {f"LOOM_{f.upper()}" for f in Settings.model_fields}
    unknown = sorted(_documented() - NON_SETTINGS_ENV - fields)
    assert not unknown, (
        f"{PAGE.name} names variables that are neither settings nor in NON_SETTINGS_ENV: {unknown}"
    )


def test_every_non_setting_family_is_documented() -> None:
    lines = PAGE.read_text(encoding="utf-8").splitlines()
    missing = [
        p
        for p in NON_SETTINGS_ENV_PREFIXES
        if not any(line.startswith(f"| `{p}<") for line in lines)
    ]
    assert not missing, f"document a `<PREFIX>...` row in {PAGE.name} for: {missing}"


def _row(heading: str, variable: str) -> dict[str, str]:
    """The row of `variable` in the table under `heading`."""
    rows = [r for r in table(PAGE, heading, _COLUMNS) if variable in code_spans(r["Variable"])]
    assert len(rows) == 1, f"{PAGE.name} {heading}: {len(rows)} rows for {variable}"
    return rows[0]


def _named(cell: str, sources: list[str]) -> list[str]:
    """The code spans of `cell` that name one of `sources`, in the cell's order."""
    return [span for span in code_spans(cell) if span in sources]


def _sessions(home: Path) -> Path:
    """The file `sign_in` stores its sessions in."""
    return home / ".loom" / "credentials"


def _connect(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """(server, token source) of a client command given no flag, as a new process
    resolves them."""
    monkeypatch.setattr(_client, "_session", None)
    args = argparse.Namespace(server_url=None, token=None, profile=None)
    _, source = _client.connect(args)
    return str(args.server_url), source


def test_the_server_rows_default_is_what_connect_falls_back_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = empty_home(monkeypatch, tmp_path)
    signed_in, configured = "https://signed-in.example.test", "https://config.example.test"
    sign_in(home, default=(signed_in, "T1"))
    config = home / ".loom" / "config.json"
    config.write_text(json.dumps({"url": configured}))
    # What answered, by its address: the name the page gives it and how to take it away.
    sources: dict[str, tuple[str, Callable[[], None]]] = {
        signed_in: (_client.SESSION_SOURCE, _sessions(home).unlink),
        configured: (_client.CONFIG_SOURCE, config.unlink),
    }
    order: list[str] = []
    while (server := _connect(monkeypatch)[0]) != _client.DEFAULT_BASE_URL:
        name, take_away = sources.pop(server)
        order.append(name)
        take_away()
    order.append(_client.DEFAULT_BASE_URL)
    assert len(order) == 3, f"connect skipped a source: {order}"
    cell = _row("## `loom` CLI", "LOOM_BASE_URL")["Default"]
    assert _named(cell, order) == order, f"{PAGE.name} LOOM_BASE_URL default: {cell}"


def test_the_token_rows_default_is_what_connect_falls_back_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = empty_home(monkeypatch, tmp_path)
    named = tmp_path / "named.token"
    named.write_text("NAMED\n")
    monkeypatch.setenv("LOOM_API_KEY_FILE", str(named))
    sign_in(home, default=(_client.DEFAULT_BASE_URL, "T1"))
    config = home / ".loom" / "config.json"
    config.write_text(json.dumps({"token": "CONFIGURED"}))
    saved = home / ".loom" / "token"
    saved.write_text("SAVED\n")
    # What answered, by the source `connect` names: the page's name for it and how to
    # take it away. The named file is emptied and its variable stays set.
    sources: dict[str, tuple[str, Callable[[], None]]] = {
        str(named): ("LOOM_API_KEY_FILE", lambda: named.write_text("")),
        _client.SESSION_SOURCE: (_client.SESSION_SOURCE, _sessions(home).unlink),
        _client.CONFIG_SOURCE: (_client.CONFIG_SOURCE, config.unlink),
        str(saved): (_client.TOKEN_FILE, saved.unlink),
    }
    order: list[str] = []
    while True:
        source = _connect(monkeypatch)[1]
        if source != "none":
            name, take_away = sources.pop(source)
            order.append(name)
            take_away()
        elif os.environ.get("LOOM_API_KEY_FILE"):
            # No source left answers while the variable is set: the cell names it
            # again, as the condition of the one that answers once it is unset.
            order.append("LOOM_API_KEY_FILE")
            monkeypatch.delenv("LOOM_API_KEY_FILE")
        else:
            break
    assert len(order) == 5 and not sources, f"connect skipped a source: {order}"
    cell = _row("## `loom` CLI", "LOOM_API_KEY")["Default"]
    assert _named(cell, order) == order, f"{PAGE.name} LOOM_API_KEY default: {cell}"


def test_the_cli_table_has_a_row_for_each_variable_connect_reads() -> None:
    rows = table(PAGE, "## `loom` CLI", _COLUMNS)
    documented = {span for row in rows for span in code_spans(row["Variable"])}
    missing = sorted(set(_CONNECT_READS) - documented)
    assert not missing, f"{PAGE.name}, the `loom` CLI table, has no row for: {missing}"


def test_the_config_rows_meaning_names_the_commands_whose_server_the_file_never_gives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the `LOOM_CONFIG_FILE` row leaves out a command that takes `--token` and
    a `--base-url` the file's `url` does not fill, or names one whose `--base-url` it
    fills. A command that names its server `--server-url` is not judged here."""
    home = empty_home(monkeypatch, tmp_path)
    configured = "https://config.example.test"
    (home / ".loom" / "config.json").write_text(json.dumps({"url": configured}))
    filled: dict[str, bool] = {}
    for name, command in _leaves(server_parser()):
        options = command._option_string_actions
        if "--token" in options and "--base-url" in options:
            filled[name] = options["--base-url"].default == configured
    assert True in filled.values(), f"the file's url filled no --base-url: {filled}"
    never = sorted(name for name, from_file in filled.items() if not from_file)
    cell = _row("## `loom` CLI", "LOOM_CONFIG_FILE")["Meaning"]
    assert sorted(_named(cell, list(filled))) == never, f"{PAGE.name} LOOM_CONFIG_FILE: {cell}"


def test_the_sdk_rows_default_is_what_the_sdk_falls_back_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from loom.credentials import StoredLogin
    from loom.machine import MachineLogin
    from loom.transport import TOKEN_FILE, resolve_credential

    home = empty_home(monkeypatch, tmp_path)
    monkeypatch.setenv("LOOM_CLIENT_ID", "bot-1")
    sign_in(home, default=(_client.DEFAULT_BASE_URL, "T1"))
    saved = home / ".loom" / "token"
    saved.write_text("SAVED\n")
    order: list[str] = []
    for _ in range(4):
        _, key, auth, _ = resolve_credential(None, None, None)
        if isinstance(auth, MachineLogin):
            order.append("LOOM_CLIENT_ID")
            monkeypatch.delenv("LOOM_CLIENT_ID")
        elif isinstance(auth, StoredLogin):
            order.append(_client.SESSION_SOURCE)
            _sessions(home).unlink()
        elif key:
            order.append(str(TOKEN_FILE))
            saved.unlink()
        else:
            break
    assert len(order) == 3, f"the SDK skipped a source: {order}"
    cell = _row("## SDKs", "LOOM_API_KEY")["Default"]
    assert _named(cell, order) == order, f"{PAGE.name} SDKs LOOM_API_KEY default: {cell}"


def test_an_sdk_command_finds_its_server_where_connect_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when an SDK command (`loom call`, `loom whoami`, `loom worklist`) falls back
    to its server in another order than the server package's client commands: the
    session's server, then the config file's `url`, then the default."""
    from loom import credentials

    home = empty_home(monkeypatch, tmp_path)
    monkeypatch.setattr(credentials, "CONFIG_FILE", home / ".loom" / "config.json")
    signed_in, configured = "https://signed-in.example.test", "https://config.example.test"
    sign_in(home, default=(signed_in, "T1"))
    config = home / ".loom" / "config.json"
    config.write_text(json.dumps({"url": configured}))
    sdk: list[str] = []
    while True:
        with credentials.command_order():
            server = credentials.call_server()
        assert server == _connect(monkeypatch)[0]
        sdk.append(server)
        if server == signed_in:
            _sessions(home).unlink()
        elif server == configured:
            config.unlink()
        else:
            break
    assert sdk == [signed_in, configured, _client.DEFAULT_BASE_URL]


def _connect_token(monkeypatch: pytest.MonkeyPatch) -> str:
    """The token a client command given no flag sends, as a new process resolves it."""
    monkeypatch.setattr(_client, "_session", None)
    token, _ = _client.connect(argparse.Namespace(server_url=None, token=None, profile=None))
    return token


def test_an_sdk_command_finds_its_token_where_connect_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when an SDK command presents another token than a server package's client
    command would, at any step of the sources the `loom` CLI table's LOOM_API_KEY row
    names: the file LOOM_API_KEY_FILE names, read as written and whole, the session, the
    config file's `token`, then, with that variable unset, `~/.loom/token`."""
    from loom import credentials
    from loom.credentials import StoredLogin, access_token, command_order
    from loom.transport import resolve_credential

    home = empty_home(monkeypatch, tmp_path)
    monkeypatch.setattr(credentials, "CONFIG_FILE", home / ".loom" / "config.json")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", home / ".loom" / "token")
    named = tmp_path / "named.token"
    named.write_text("NAMED\n")
    monkeypatch.setenv("LOOM_API_KEY_FILE", str(named))
    sign_in(home, default=(_client.DEFAULT_BASE_URL, "T1"))
    config = home / ".loom" / "config.json"
    config.write_text(json.dumps({"token": "CONFIGURED"}))
    saved = home / ".loom" / "token"
    saved.write_text("SAVED\n")

    def sdk_token() -> str:
        with command_order():
            _, key, auth, _ = resolve_credential(_client.DEFAULT_BASE_URL, None, None)
        if isinstance(auth, StoredLogin):
            return access_token(auth.profile, server=auth.server)
        return key or ""

    # A path is read as written: `~` is no home directory to either.
    (home / "tilde.token").write_text("TILDE\n")
    monkeypatch.setenv("LOOM_API_KEY_FILE", "~/tilde.token")
    assert sdk_token() == _connect_token(monkeypatch) == "T1"
    monkeypatch.setenv("LOOM_API_KEY_FILE", str(named))
    sent: list[str] = []
    while True:
        token = sdk_token()
        assert token == _connect_token(monkeypatch), f"after {sent}"
        sent.append(token)
        if token == "NAMED":
            named.write_text("")
        elif token == "T1":
            _sessions(home).unlink()
        elif token == "CONFIGURED":
            config.unlink()
        elif not token and os.environ.get("LOOM_API_KEY_FILE"):
            monkeypatch.delenv("LOOM_API_KEY_FILE")
        elif token == "SAVED":
            saved.unlink()
        else:
            break
    assert sent == ["NAMED", "T1", "CONFIGURED", "", "SAVED", ""]
    # Outside a command, the library's order reads neither the named file nor the config.
    named.write_text("NAMED\n")
    config.write_text(json.dumps({"token": "CONFIGURED"}))
    monkeypatch.setenv("LOOM_API_KEY_FILE", str(named))
    assert resolve_credential(_client.DEFAULT_BASE_URL, None, None).key is None
