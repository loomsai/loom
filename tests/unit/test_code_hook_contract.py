"""The code hook's closed sets and limits (`lib/code-contract.mjs` in the Claude Code
plugin) are the server's: the clients (`server/code/domain/clients.py`), the decisions,
reasons, follow-ups, tool grammar, answer ops and field bounds of `code.hook_events`
(`server/code/domain/hook_events.py`), the cap of `code.changed_paths`, and the most
`changed_paths` `code.rename_plan` takes. The server drops an event whose values it does
not hold, so a drift loses events without an error, and refuses a longer list.
Also: the hook entry has an adapter for every client whose plugin ships the hook, each
client's tool-list fixture names only Loom tools MCP serves, and
`index_unanswered`, which only the code.outcome rows of an older plugin carry, is gone
from the plugin. CH-free."""

from __future__ import annotations

import json
import re
from pathlib import Path

from server.code.api.models_hooks import CHANGED_PATHS_CAP
from server.code.api.models_outcome import SHUNT_PASS_REASONS
from server.code.api.models_rename import CodeRenamePlanInput
from server.code.domain import clients, hook_events
from server.operations import toolsets
from server.operations.registry import ALL_OPERATIONS
from server.transport.mcp_tools import SYNTHETIC_TOOL_NAMES

_PLUGIN = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-plugin"
_CONTRACT = (_PLUGIN / "lib" / "code-contract.mjs").read_text()


def _list(name: str) -> list[str]:
    """The strings of `export const <name> = Object.freeze([...]);`, in order."""
    block = re.search(rf"export const {name} = Object\.freeze\(\[(.*?)\]\);", _CONTRACT, re.S)
    assert block, f"code-contract.mjs has no {name}"
    return re.findall(r'"([^"]*)"', re.sub(r"//[^\n]*", "", block.group(1)))


def _regex(name: str) -> str:
    """The source of `export const <name> = /.../;`, a regex literal."""
    found = re.search(rf"export const {name} =\s*/(.*)/;", _CONTRACT)
    assert found, f"code-contract.mjs has no {name}"
    return found.group(1)


def _number(name: str) -> int:
    """The value of `export const <name> = <digits>;`, which may group them with `_`."""
    found = re.search(rf"export const {name} = (\d[\d_]*);", _CONTRACT)
    assert found, f"code-contract.mjs has no {name}"
    return int(found.group(1))


def _bound(field: str, kind: str) -> int:
    """`kind` (`max_length`, `le`) of `CodeHookEvent.<field>`."""
    meta = hook_events.CodeHookEvent.model_fields[field].metadata
    return next(getattr(m, kind) for m in meta if hasattr(m, kind))


def test_the_clients_are_the_server_s_in_order() -> None:
    assert _list("CLIENT_IDS") == list(clients.CLIENT_IDS)


def test_the_decisions_reasons_and_follows_are_the_server_s() -> None:
    assert _list("DECISIONS") == list(hook_events.DECISIONS)
    assert _list("FOLLOWS") == list(hook_events.FOLLOWS)
    by_decision = hook_events.REASONS_BY_DECISION
    assert set(_list("RAN_LOCALLY_REASONS")) == by_decision["ran_locally"]
    assert set(_list("NO_FULL_ANSWER_REASONS")) == by_decision["no_full_answer"]
    assert set(_list("OBSERVED_REASONS")) == by_decision["observed"]
    for name in ("RAN_LOCALLY_REASONS", "NO_FULL_ANSWER_REASONS", "OBSERVED_REASONS"):
        assert len(_list(name)) == len(set(_list(name))), f"{name} repeats a reason"


def test_the_tool_grammar_is_the_server_s() -> None:
    assert _regex("TOOL_RE") == hook_events.TOOL_RE


def test_the_id_rule_takes_what_the_server_takes() -> None:
    plugin = re.compile(_regex("ID_RE"))
    server = re.compile(clients.ID_RE)
    for probe in [chr(c) for c in range(32, 127)] + ["a" * 128, "a" * 129, "", "s-1:2.x_Y"]:
        assert bool(plugin.match(probe)) == bool(server.match(probe)), repr(probe)


def test_the_limits_are_the_server_s() -> None:
    assert _number("PATH_MAX") == _bound("path", "max_length")
    assert _number("PATTERN_MAX") == _bound("pattern", "max_length")
    assert _number("TOKENS_MAX") == _bound("tokens", "le")
    assert _number("CHANGED_PATHS_CAP") == CHANGED_PATHS_CAP
    changed = CodeRenamePlanInput.model_fields["changed_paths"].metadata
    assert _number("RENAME_CHANGED_PATHS_MAX") == next(
        m.max_length for m in changed if hasattr(m, "max_length")
    )


def test_each_hook_client_s_tools_are_the_server_s() -> None:
    block = re.search(r"export const HOOK_TOOLS = Object\.freeze\(\{(.*?)\n\}\);", _CONTRACT, re.S)
    assert block
    rows = re.findall(
        r'^\s*"?([a-z-]+)"?: \{ judged: \[([^\]]*)\], observed: \[([^\]]*)\] \},$',
        block.group(1),
        re.M,
    )
    tools = {
        client: (re.findall(r'"([^"]+)"', judged), re.findall(r'"([^"]+)"', observed))
        for client, judged, observed in rows
    }
    assert tools == {
        c.id: (list(c.judged_tools), list(c.observed_tools)) for c in clients.HOOK_CLIENTS.values()
    }


def test_the_answer_ops_are_the_server_s_and_every_answer_names_one() -> None:
    assert _list("ANSWER_TOOLS") == list(hook_events.ANSWER_OPS)
    policy = (_PLUGIN / "lib" / "code-policy.mjs").read_text()
    named = set(re.findall(r'\bop: "(code\.[a-z_]+)"', policy))
    for tools in re.findall(r"\btools: \[([^\]]*)\]", policy):
        named |= set(re.findall(r'"(code\.[a-z_]+)"', tools))
    assert named, "code-policy.mjs names no answer op"
    assert named <= set(hook_events.ANSWER_OPS), named - set(hook_events.ANSWER_OPS)


def test_every_plugin_hook_client_has_an_adapter() -> None:
    entry = (_PLUGIN / "hooks" / "loom-code-shunt.mjs").read_text()
    block = re.search(r"const ADAPTERS = Object\.freeze\(\{(.*?)\}\);", entry, re.S)
    assert block
    adapters = dict(
        re.findall(r'"?([a-z-]+)"?: "\.\./lib/adapters/([a-z-]+)\.mjs"', block.group(1))
    )
    assert adapters, "the entry names no adapter"
    assert clients.PLUGIN_HOOK_CLIENTS <= set(adapters)
    assert set(adapters) <= set(clients.HOOK_CLIENTS)
    for client, stem in adapters.items():
        assert stem == client
        source = (_PLUGIN / "lib" / "adapters" / f"{stem}.mjs").read_text()
        assert f'export const CLIENT = "{client}";' in source
        for export in ("READ_CAPS", "SHELL_PREFIX"):
            assert f"export const {export}" in source, (stem, export)
        assert re.search(r"^export (?:function sessionOf\(|\{ sessionOf \};)", source, re.M), stem


# The prefix a client puts before an MCP tool's name, as its adapter's `mcpTool` writes
# it for the `loom` server; Cursor and Copilot list the bare name.
_MCP_PREFIX = {"gemini": "mcp_loom_", "opencode": "tools.loom."}


def test_each_client_s_tool_list_names_loom_tools_mcp_serves() -> None:
    """A refusal names Loom tools by `mcpTool`; the adapter tests check each one it names
    is in the client's tool list, and this, that the list's Loom tools are ones a client's
    model can see: an op hidden from MCP is registered but never reaches it. A list
    recorded from a client's request also holds the tools no op backs (`loom_op`)."""
    served = SYNTHETIC_TOOL_NAMES | {
        op.mcp_tool_name
        for op in ALL_OPERATIONS
        if not toolsets.hidden_from_mcp(op.name, code_upload_tools=False)
    }
    lists = sorted((_PLUGIN / "tests" / "fixtures" / "hook-clients").glob("*/tools.json"))
    assert lists
    for path in lists:
        fixture = json.loads(path.read_text())
        assert fixture["client"] == path.parent.name, path
        assert path.parent.name in clients.HOOK_CLIENTS, path
        prefix = _MCP_PREFIX.get(path.parent.name, "")
        loom = {t.removeprefix(prefix) for t in fixture["tools"] if t.startswith(f"{prefix}loom_")}
        assert {"loom_code_symbol", "loom_code_callers", "loom_code_outline"} <= loom, path
        assert loom <= served, (path.parent.name, loom - served)


def test_index_unanswered_is_only_an_older_plugin_s_pass_reason() -> None:
    assert "index_unanswered" in SHUNT_PASS_REASONS
    for sub in ("lib", "hooks", "bin"):
        for path in sorted((_PLUGIN / sub).rglob("*.mjs")):
            assert "index_unanswered" not in path.read_text(), path.relative_to(_PLUGIN)
