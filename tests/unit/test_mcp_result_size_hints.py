"""A long reply of the tools whose replies run long reaches the model whole: their
`tools/list` entries raise Claude Code's inline limit, and a Codex setup gives each its
own output token limit."""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import re
import shutil
import subprocess
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from server.cli import install
from server.code.domain.scope import reset_code_scope, set_code_scope
from server.code.domain.units import LARGE_REPLY_TOOLS, result_size_hint_chars
from server.identity.app import token_clients
from server.settings import settings
from server.transport import mcp_tools as mt

ROOT = Path(__file__).resolve().parents[2]
HINT = "anthropic/maxResultSizeChars"
LIMIT = {"output_token_limit": 25_000}
TABLES = {tool: LIMIT for tool in LARGE_REPLY_TOOLS}


def _listing(toolset: str, code: bool = False, profile: str | None = None) -> list[dict]:
    monkey = pytest.MonkeyPatch()
    monkey.setattr(settings, "mcp_toolset", toolset)
    monkey.setattr(settings, "mcp_code_tools", code)
    try:
        return asyncio.run(mt._tools_descriptor(schema_profile=profile))
    finally:
        monkey.undo()


_LISTINGS = [
    ("core", False, None),
    ("core", True, None),
    ("coding", False, None),
    ("coding", False, "compact"),
    ("coding", False, "plugin"),
    ("atomic", False, None),
    ("coding+tracker", False, "full"),
]


@pytest.mark.parametrize(("toolset", "code", "profile"), _LISTINGS)
def test_only_the_long_reply_tools_carry_the_size_hint(
    toolset: str, code: bool, profile: str | None
):
    tools = _listing(toolset, code, profile)
    hinted = {t["name"] for t in tools if HINT in t.get("_meta", {})}
    assert hinted == {t["name"] for t in tools} & set(LARGE_REPLY_TOOLS)
    assert all(t["_meta"][HINT] == result_size_hint_chars() for t in tools if t["name"] in hinted)


# A run of backticked tool names in prose: "`a`", "`a` or `b`", "`a`, `b` and `c`".
_NAMES = r"((?:`loom_\w+`(?:,? (?:or|and) |, )?)+)"


@pytest.mark.parametrize(
    ("page", "sentence"),
    [
        ("docs/features/integrations/codex.md", "Codex cuts a long " + _NAMES + " reply"),
        ("docs/guides/headless-bots.md", "Codex cuts a long " + _NAMES + " reply"),
        ("docs/reference/mcp.md", "The entries of " + _NAMES + " set"),
    ],
)
def test_the_pages_name_the_long_reply_tools(page: str, sentence: str):
    text = " ".join((ROOT / page).read_text().split())
    found = re.search(sentence, text)
    assert found, f"{page} no longer has the sentence naming the long-reply tools"
    assert set(re.findall(r"`(loom_\w+)`", found.group(1))) == set(LARGE_REPLY_TOOLS)


def test_the_coding_listing_hints_every_long_reply_tool():
    names = {t["name"] for t in _listing("coding") if HINT in t.get("_meta", {})}
    assert set(LARGE_REPLY_TOOLS) <= names


# Listed code tools left at the client's default output limit: their replies are not paged
# to `mcp_reply_max_chars`.
DEFAULT_LIMIT_CODE_TOOLS = {
    "loom_code_ask",
    "loom_code_bisect_candidates",
    "loom_code_callers",
    "loom_code_context_pack",
    "loom_code_edit_context",
    "loom_code_enclosing",
    "loom_code_grep",
    "loom_code_impact",
    "loom_code_outline",
    "loom_code_pr_check",
    "loom_code_search",
    "loom_code_symbol",
}


def test_each_listed_code_tool_is_a_long_reply_tool_or_left_at_the_default_limit():
    mcp = ROOT / "integrations/codex-plugin/.mcp.json"
    url = json.loads(mcp.read_text())["mcpServers"]["loom"]["url"]
    plugin_toolset = parse_qs(urlsplit(url).query)["toolset"][0]
    listed = _listing("coding") + _listing(plugin_toolset)
    code = {t["name"] for t in listed if t["name"].startswith("loom_code_")}
    assert code - set(LARGE_REPLY_TOOLS) == DEFAULT_LIMIT_CODE_TOOLS, (
        "a tool whose reply pages to mcp_reply_max_chars goes on the coding roster and joins "
        "LARGE_REPLY_TOOLS; any other joins DEFAULT_LIMIT_CODE_TOOLS; a tool that leaves the "
        "listings leaves the set too"
    )


def test_the_listing_of_code_tools_alone_hints_code_read():
    bound = set_code_scope("acme/code-repo")
    try:
        tools = _listing("coding", profile="compact")
    finally:
        reset_code_scope(bound)
    by_name = {t["name"]: t for t in tools}
    assert by_name["loom_code_read"]["_meta"][HINT] == result_size_hint_chars()


def test_the_size_hint_keeps_the_loading_hint():
    tools = _listing("core")
    loom_op = next(t for t in tools if t["name"] == "loom_op")
    assert loom_op["_meta"] == {"anthropic/alwaysLoad": True, HINT: result_size_hint_chars()}
    loaded = [t for t in tools if t.get("_meta", {}).get("anthropic/alwaysLoad")]
    assert len(loaded) > 1, "the other tools loaded up front keep their hint"
    assert all(HINT not in t["_meta"] for t in loaded if t["name"] not in LARGE_REPLY_TOOLS)


# ---- Codex


def test_the_token_mint_codex_setup_carries_the_output_limits():
    setup = token_clients.client_config("codex", "https://h/mcp", "T")
    parsed = tomllib.loads(str(setup["config_toml"]))
    assert parsed == setup["config"]
    server = parsed["mcp_servers"]["loom"]
    assert server["url"] == "https://h/mcp?toolset=coding"
    assert server["tools"] == TABLES
    for tool in LARGE_REPLY_TOOLS:
        assert f"[mcp_servers.loom.tools.{tool}]\noutput_token_limit = 25000\n" in str(
            setup["config_toml"]
        )


def test_no_other_client_setup_names_codex_tool_tables():
    for client in token_clients.MCP_CLIENTS:
        if client != "codex":
            setup = token_clients.client_config(client, "https://h/mcp", "T")
            assert "output_token_limit" not in repr(setup), client


def _toml_under(printed: str, heading: str) -> dict[str, Any]:
    """The TOML printed indented under the line that ends with `heading`."""
    rows = printed.split(heading + "\n", 1)[1].splitlines()
    block = itertools.takewhile(lambda row: not row or row.startswith("    "), rows)
    return tomllib.loads("\n".join(row.removeprefix("    ") for row in block))


THEN_APPEND = "each of these tables it lacks, as `codex mcp add` sets no output limit:"


def test_the_install_prints_the_hand_edit_toml_with_the_tables(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    out = io.StringIO()
    with redirect_stdout(out):
        assert install._install_codex_mcp(
            server_url="https://h/", name="mem", dry_run=True, toolset="coding"
        )
    printed = out.getvalue()
    parsed = _toml_under(printed, f"or put this in {tmp_path / 'config.toml'}:")
    assert parsed["mcp_servers"]["mem"]["tools"] == TABLES
    assert parsed["mcp_servers"]["mem"]["bearer_token_env_var"] == "LOOM_API_KEY"
    assert not any(row.isspace() for row in printed.splitlines()), "no whitespace-only rows"


def test_a_codex_mcp_add_left_to_the_user_is_followed_by_the_tables(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    out = io.StringIO()
    with redirect_stdout(out):
        assert install._install_codex_mcp(
            server_url="https://h/", name="mem", dry_run=False, toolset="coding"
        )
    command = install._shell_words(
        install._codex_mcp_add_argv(name="mem", mcp_url="https://h/mcp?toolset=coding")
    )
    heading = f"    {command}\n  then append to {tmp_path / 'config.toml'} {THEN_APPEND}"
    assert _toml_under(out.getvalue(), heading) == {"mcp_servers": {"mem": {"tools": TABLES}}}


ADDED = '[mcp_servers.loom]\nurl = "https://h/mcp?toolset=coding"\nbearer_token_env_var = "LOOM_API_KEY"\n'


def _add(path: Path, name: str = "loom") -> tuple[str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        install._add_codex_tool_limits(path, name)
    return out.getvalue(), err.getvalue()


def test_the_append_adds_the_missing_tables_once_and_keeps_every_byte(tmp_path: Path):
    path = tmp_path / "config.toml"
    original = '# my settings\r\nmodel = "x"\r\n\r\n' + ADDED
    path.write_bytes(original.encode())
    out, err = _add(path)
    assert err == "" and "output limits" in out
    text = path.read_bytes().decode()
    assert text.startswith(original), "nothing already there changes, line ends included"
    parsed = tomllib.loads(text)
    assert parsed["model"] == "x"
    assert parsed["mcp_servers"]["loom"]["tools"] == TABLES
    out, err = _add(path)
    assert (out, err) == ("", "")
    assert path.read_bytes().decode() == text, "a second run changes nothing"


def test_the_append_keeps_a_users_own_table(tmp_path: Path):
    path = tmp_path / "config.toml"
    own = ADDED + "\n[mcp_servers.loom.tools.loom_op]\noutput_token_limit = 9000\nenabled = true\n"
    path.write_text(own.rstrip("\n"))  # and a file without a final newline
    _add(path)
    parsed = tomllib.loads(path.read_text())
    tools = parsed["mcp_servers"]["loom"]["tools"]
    assert tools == TABLES | {"loom_op": {"output_token_limit": 9000, "enabled": True}}
    assert path.read_text().count("[mcp_servers.loom.tools.loom_op]") == 1


def test_the_append_writes_under_the_registered_name_only(tmp_path: Path):
    path = tmp_path / "config.toml"
    loom = ADDED + "\n[mcp_servers.loom.tools.loom_op]\noutput_token_limit = 1\n"
    path.write_text(loom + "\n" + ADDED.replace("[mcp_servers.loom]", "[mcp_servers.mem]"))
    _add(path, name="mem")
    parsed = tomllib.loads(path.read_text())
    assert parsed["mcp_servers"]["mem"]["tools"] == TABLES
    assert parsed["mcp_servers"]["loom"]["tools"] == {"loom_op": {"output_token_limit": 1}}


@pytest.mark.parametrize(
    "content",
    [
        ADDED,  # another server only
        "",
        "[mcp_servers.mem.tools.loom_op]\noutput_token_limit = 1\n",  # tables, no url or command
    ],
)
def test_a_file_without_the_named_server_is_left_alone_with_the_tables_printed(
    tmp_path: Path, content: str
):
    path = tmp_path / "config.toml"
    path.write_text(content)
    out, err = _add(path, name="mem")
    assert path.read_text() == content
    assert out == ""
    assert "no [mcp_servers.mem] server" in err
    assert _toml_under(err, "or Codex cuts a long Loom reply:") == {
        "mcp_servers": {"mem": {"tools": TABLES}}
    }


@pytest.mark.parametrize(
    "content",
    [
        ADDED + "tools = { loom_op = { output_token_limit = 1 } }\n",  # an inline table clashes
        "this is = not toml [",
    ],
)
def test_a_file_the_tables_cannot_join_is_left_alone_with_the_tables_printed(
    tmp_path: Path, content: str
):
    path = tmp_path / "config.toml"
    path.write_text(content)
    out, err = _add(path)
    assert path.read_text() == content
    assert out == ""
    assert "was not changed" in err
    assert _toml_under(err, "or Codex cuts a long Loom reply:") == {
        "mcp_servers": {"loom": {"tools": TABLES}}
    }


def test_a_missing_file_is_reported_not_created(tmp_path: Path):
    path = tmp_path / "config.toml"
    _, err = _add(path)
    assert not path.exists()
    assert "was not changed" in err


def test_the_config_path_follows_codex_home(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    assert install._codex_config_path() == tmp_path / "codex-home" / "config.toml"
    monkeypatch.delenv("CODEX_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert install._codex_config_path() == tmp_path / ".codex" / "config.toml"


def test_a_codex_install_appends_the_tables_after_codex_mcp_add(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/codex")
    calls: list[list[str]] = []

    def codex_mcp_add(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        (tmp_path / "config.toml").write_text(ADDED)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", codex_mcp_add)
    with redirect_stdout(io.StringIO()):
        assert install._install_codex_mcp(
            server_url="https://h/", name="loom", dry_run=False, toolset="coding"
        )
    assert calls and calls[0][:3] == ["codex", "mcp", "add"]
    tools = tomllib.loads((tmp_path / "config.toml").read_text())["mcp_servers"]["loom"]["tools"]
    assert tools == TABLES


def test_a_dry_run_or_a_failed_codex_mcp_add_edits_nothing(monkeypatch, tmp_path: Path):
    path = tmp_path / "config.toml"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    path.write_text(ADDED)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/codex")
    monkeypatch.setattr(subprocess, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 1))
    dry, failed = io.StringIO(), io.StringIO()
    with redirect_stdout(dry), redirect_stderr(io.StringIO()):
        install._install_codex_mcp(
            server_url="https://h/", name="loom", dry_run=True, toolset="coding"
        )
    with redirect_stdout(io.StringIO()), redirect_stderr(failed):
        assert not install._install_codex_mcp(
            server_url="https://h/", name="loom", dry_run=False, toolset="coding"
        )
    assert path.read_text() == ADDED
    # each lists the tables a real run, or the command re-run by hand, would add
    tables = {"mcp_servers": {"loom": {"tools": TABLES}}}
    assert (
        _toml_under(dry.getvalue(), f"would append to {path} each of these tables it lacks:")
        == tables
    )
    assert _toml_under(failed.getvalue(), f"then append to {path} {THEN_APPEND}") == tables
