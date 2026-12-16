"""`loom instructions sync` has four readers of one file format: the SDK's
`loom.instruction_sync`, which writes the copies, the server's twin, which the instructions
lint reads them with, the coding-agent plugins, whose setup puts its block above a
generated one, and `memory.instructions_plan`, which edits no line of one. These tests fail
when the twin is not the SDK module's code byte for byte, when a pattern differs from the
plugin's or the server's, or when a removal differs from the plugin's `withoutBlock`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from loom import instruction_sync as sdk

from server.memory.domain import instruction_lines

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = (ROOT / "integrations/claude-code-plugin/lib/agent-instructions.mjs").read_text()
HEADER = (
    "<!-- loom-sync: generated from AGENTS.md (sha256:3f2a9c1e7b4d); "
    "edit AGENTS.md, then run loom instructions sync -->"
)
SETUP = "<!-- loom:start (managed by Loom setup: edits here are overwritten) -->\n\n## Loom\n\n- Use the index.\n\n<!-- loom:end -->"


def _code(path: Path) -> str:
    """The module's text after its docstring."""
    text = path.read_text()
    end = ast.parse(text).body[0].end_lineno
    assert end is not None
    return "\n".join(text.split("\n")[end:])


def _js_regex(name: str) -> str:
    """The source of the plugin's `const <name> = /…/;` literal."""
    found = re.search(rf"const {name} =\s*/(.+)/;\n", PLUGIN)
    assert found, name
    return found[1]


def _js_string(name: str) -> str:
    found = re.search(rf'const {name} = "([^"]*)";', PLUGIN)
    assert found, name
    return found[1]


def test_the_server_copy_is_the_sdk_module() -> None:
    sdk_path = ROOT / "sdk/python/loom/instruction_sync.py"
    twin_path = ROOT / "server/code/domain/index/instruction_sync.py"
    assert _code(twin_path) == _code(sdk_path), "copy sdk/python/loom/instruction_sync.py"


def test_setup_patterns_are_the_plugins() -> None:
    assert sdk.SETUP_BLOCK_RE.pattern == _js_regex("BLOCK_RE")
    assert sdk.SETUP_MARKER_RE.pattern == _js_regex("MARKER_RE")
    has_text = re.search(r"const hasText = [^;]*\.split\(/(.+?)/\)", PLUGIN, re.S)
    assert has_text and sdk.HTML_COMMENT_RE.pattern == has_text[1]


@pytest.mark.parametrize(
    ("text", "at"),
    [
        (f"{HEADER}\nbody\n", 0),
        (f"# Rules\n{HEADER}\nbody\n", 8),
        (f"# Rules\r\n{HEADER}\r\nbody\r\n", 9),
        (f"# Rules\n{HEADER}", 8),
        (f"# Rules\n{HEADER} \t\n", 8),
        (f"# Rules\r{HEADER}\n", None),
        (f"Sync writes {HEADER}\n", None),
        (f"{HEADER} and more\n", None),
        (HEADER.replace("AGENTS.md (sha256:3f2a9c1e7b4d)", "{source} (sha256:{digest})"), None),
        (HEADER.replace("from AGENTS.md", "from AGENTS\x1c.md"), None),
        (HEADER.replace("from AGENTS.md", "from AGENTS\x85.md"), None),
        (HEADER.replace("from AGENTS.md", "from AGENTS\ufeff.md"), None),
        (HEADER.replace("3f2a9c1e7b4d", "3F2A9C1E7B4D"), None),
    ],
)
def test_sync_header_is_the_plugins(text: str, at: int | None) -> None:
    assert sdk.SYNC_END == _js_string("SYNC_END")
    assert sdk.SYNC_PREFIX == _js_string("SYNC_PREFIX")
    plugin = re.compile(_js_regex("SYNC_LINE_RE"))
    found = [m.start() for m in (plugin.search(text), sdk.SYNC_HEADER_RE.search(text)) if m]
    assert found == ([] if at is None else [at, at])


def test_lesson_marker_is_the_servers_marker() -> None:
    marker = f"<!-- {instruction_lines.marker_for('3f2a9c1e-7b4d-4e1c-9e1c-22ab00000000', '9e1c22ab' * 8)} -->"
    assert sdk.LESSON_MARKER_RE.fullmatch(marker)
    assert instruction_lines.MARKER_RE.fullmatch(marker)
    for other in ("<!-- loom:learned -->", "<!-- loom:3f2a9c1e7b4d -->", SETUP, HEADER):
        assert not sdk.LESSON_MARKER_RE.search(other)
        assert not instruction_lines.MARKER_RE.search(other)


def test_the_plan_takes_the_generated_block_sync_writes() -> None:
    block = sdk.block_text("AGENTS.md", "# Rules\n\n- Use 2 spaces.")
    assert block.startswith(instruction_lines.SYNC_START)
    assert instruction_lines.SYNC_START.startswith(sdk.SYNC_PREFIX)
    assert instruction_lines.SYNC_END == sdk.SYNC_END
    doc = instruction_lines.parse(f"# Mine\n\n{block}\n")
    assert doc.generated == set(range(2, 2 + block.count("\n") + 1))


def test_marker_families_never_match_each_other() -> None:
    lesson = "- Use 2 spaces <!-- loom:3f2a9c1e7b4d.9e1c22ab -->"
    generated = f"{HEADER}\n{lesson}\n{sdk.SYNC_END}"
    assert not sdk.SETUP_MARKER_RE.search(generated)
    assert not sdk.SETUP_BLOCK_RE.search(generated)
    assert sdk.SYNC_PREFIX not in SETUP + lesson
    assert not sdk.SYNC_HEADER_RE.search(SETUP + "\n" + lesson)
    assert sdk.parse_sync(f"{SETUP}\n\n{generated}\n") == sdk.SyncBlock(
        len(SETUP) + 2, len(SETUP) + 2 + len(generated), "AGENTS.md", "3f2a9c1e7b4d", lesson
    )


def _without_setup(text: str) -> str:
    found = sdk.SETUP_BLOCK_RE.search(text)
    return sdk.without_span(text, found.start(), found.end()) if found else text


def test_without_span_matches_the_plugins_cases() -> None:
    """The plugin's `withoutBlock undoes withBlock` cases, with `placed` as `withBlock`."""
    for original in ("", "# Rules\n", "# Rules\n\ntext\n", "# Rules\r\n"):
        assert _without_setup(sdk.placed(original, SETUP, None)) == original
    assert _without_setup(sdk.placed("# Rules", SETUP, None)) == "# Rules\n"
    assert _without_setup(sdk.placed("# Rules\n\n", SETUP, None)) == "# Rules\n"
    assert _without_setup(f"# Rules\n\n{SETUP}\n\n## After\n") == "# Rules\n\n## After\n"
    assert _without_setup(f"{SETUP}\n\n## After\n") == "## After\n"
    assert _without_setup("# Rules\n") == "# Rules\n"
