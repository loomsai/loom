"""The server wheel carries what the server reads at runtime: every path
`server.core.paths` resolves from SHIPPED_ROOT is one the build hook (hatch_build.py)
ships, and the docs it ships are the pages help.search reads. The hook imports
hatchling, which the test environment does not install, so its lists are read as
literals."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from server.core import paths
from server.help.app import docs


def _hook_literal(name: str) -> Any:
    tree = ast.parse((paths.REPO_ROOT / "hatch_build.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", "") for t in node.targets] == [name]:
            value = node.value
            if isinstance(value, ast.Call):  # frozenset({...})
                value = value.args[0]
            return ast.literal_eval(value)
    raise AssertionError(f"hatch_build.py assigns no {name}")


def test_every_path_the_server_reads_from_the_shipped_root_is_in_the_wheel() -> None:
    shipped = [Path(p) for p in _hook_literal("SHIPPED")] + [Path("docs")]
    package = paths.REPO_ROOT / "server"  # the package itself is the wheel's code
    read = {
        name: value
        for name, value in vars(paths).items()
        if isinstance(value, Path)
        and value.is_relative_to(paths.SHIPPED_ROOT)
        and value not in (paths.REPO_ROOT, paths.SHIPPED_ROOT)
        and not value.is_relative_to(package)
    }
    assert {"MIGRATIONS_DIR", "FRONTEND_DIST", "DOCS_DIR", "CODE_CALIBRATION_PROBES"} <= set(read)
    for name, value in read.items():
        rel = value.relative_to(paths.SHIPPED_ROOT)
        assert any(rel.is_relative_to(s) for s in shipped), f"{name} ({rel}) is not shipped"


def test_the_wheel_puts_its_files_where_the_server_reads_them() -> None:
    assert paths._WHEEL_FILES == paths.REPO_ROOT / _hook_literal("DESTINATION")


def test_the_wheel_ships_the_pages_help_reads() -> None:
    assert _hook_literal("DOCS_SKIPPED") == docs._SKIPPED_DIRS


def test_the_wheel_ships_the_code_hook_bundle() -> None:
    """The code hook bundle the plugin sync writes, for a client that runs no Loom
    plugin, is in the wheel whole."""
    assert "integrations/code-hook" in _hook_literal("SHIPPED")
    bundle = paths.REPO_ROOT / "integrations" / "code-hook"
    for need in (
        "hooks/loom-code-shunt.mjs",
        "hooks/loom-code-events-flush.mjs",
        "opencode/plugin.mjs",
        "bin/loom-agent-token.mjs",
        "code-hook.json",
    ):
        assert (bundle / need).is_file(), need


def test_the_wheel_leaves_out_the_transcriber_clip_and_no_module() -> None:
    """The server wheel carries the reference extractor without the transcriber's
    bundled clip, which it cannot run, and every module beside it."""
    skipped = _hook_literal("EXTRACTOR_SKIPPED")
    package = paths.REPO_ROOT / "extractor" / "loom_extractor"
    left_out = [d for d in package.rglob("*") if d.is_dir() and d.name in skipped]
    assert left_out == [package / "stt" / "fixtures"]
    assert not list(left_out[0].rglob("*.py"))
