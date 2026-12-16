"""The code hook bundle (`integrations/code-hook/`) the plugin sync writes: its entries,
every adapter and the plugin modules they import, Cursor's session-capture script, and
`code-hook.json`; `--check` fails on a missing or stale file, an orphan, a missing
source, and a dynamic import of no string literal.
The Codex target is `tests/unit/test_codex_plugin.py`'s."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts.codegen import agent_plugin_sync as sync


def test_the_bundle_is_the_closure_of_its_entries_and_is_current() -> None:
    closure = {p.relative_to(sync.SOURCE).as_posix() for p in sync.bundle_closure()}
    assert set(sync.BUNDLE_ENTRIES) <= closure
    clients = ("claude-code", "codex", "cursor", "copilot", "gemini", "opencode")
    assert {f"lib/adapters/{c}.mjs" for c in clients} | {"opencode/plugin.mjs"} <= closure
    # what the policy and the spool need, loaded only by a literal dynamic import
    assert {"lib/code-policy.mjs", "lib/code-events.mjs", "lib/repo-due.mjs"} <= closure
    # started by path, never imported: an agent's token renewal, and the checkout check
    # `loom doctor --client` runs
    assert {"bin/loom-agent-token.mjs", "bin/loom-code-check.mjs"} <= closure
    shipped = {p.relative_to(sync.BUNDLE).as_posix() for p in sync.BUNDLE.rglob("*") if p.is_file()}
    assert shipped == closure | set(sync.BUNDLE_COPIES) | {sync.BUNDLE_MANIFEST}
    # what `loom install` runs at a Cursor session's end, executable as its source is
    session_hook = "cursor/cursor-session-hook.sh"
    assert sync.BUNDLE_COPIES[session_hook] == "integrations/cursor/cursor-session-hook.sh"
    assert os.access(sync.BUNDLE / session_hook, os.X_OK)
    manifest = json.loads((sync.BUNDLE / sync.BUNDLE_MANIFEST).read_text())
    plugin = json.loads((sync.SOURCE / ".claude-plugin" / "plugin.json").read_text())
    assert manifest == {"name": "loom-code-hook", "version": plugin["version"]}
    assert sync.check() == []


def _plugin(root: Path) -> Path:
    """A plugin of five entries, an adapter and the modules they import."""
    src = root / "plugin"
    files = {
        "hooks/loom-code-shunt.mjs": (
            'import { a } from "../lib/a.mjs";\n'
            "// import(notAnImport) in a comment\n"
            'const m = await import("../lib/later.mjs");\n'
        ),
        "hooks/loom-code-events-flush.mjs": 'import "../lib/b.mjs";\n',
        "opencode/plugin.mjs": 'const m = await import("../lib/later.mjs");\n',
        "bin/loom-agent-token.mjs": 'import { b } from "../lib/b.mjs";\n',
        "bin/loom-code-check.mjs": 'import { a } from "../lib/a.mjs";\n',
        "lib/a.mjs": 'export * from "./b.mjs";\nimport fs from "node:fs";\n',
        "lib/b.mjs": "export const b = 1;\n",
        "lib/later.mjs": "export const later = 1;\n",
        "lib/unused.mjs": "export const unused = 1;\n",
        "lib/adapters/one.mjs": 'import { b } from "../b.mjs";\n',
        ".claude-plugin/plugin.json": '{"version": "9.9.9"}\n',
    }
    for rel, text in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    script = root / "elsewhere" / "run.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    return src


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(sync, "SOURCE", _plugin(tmp_path))
    monkeypatch.setattr(sync, "TARGET", tmp_path / "codex")
    monkeypatch.setattr(sync, "BUNDLE", tmp_path / "bundle")
    monkeypatch.setattr(sync, "ROOT", tmp_path)
    monkeypatch.setattr(sync, "BUNDLE_DYNAMIC_IMPORTS", {})
    monkeypatch.setattr(sync, "BUNDLE_COPIES", {"bin/run.sh": "elsewhere/run.sh"})
    assert sync.sync() > 0
    return tmp_path / "bundle"


def test_the_sync_writes_the_closure_and_the_manifest(fake: Path) -> None:
    written = {p.relative_to(fake).as_posix() for p in fake.rglob("*") if p.is_file()}
    assert written == {
        "hooks/loom-code-shunt.mjs",
        "hooks/loom-code-events-flush.mjs",
        "opencode/plugin.mjs",
        "bin/loom-agent-token.mjs",
        "bin/loom-code-check.mjs",
        "lib/a.mjs",
        "lib/b.mjs",
        "lib/later.mjs",
        "lib/adapters/one.mjs",
        "bin/run.sh",
        "code-hook.json",
    }
    assert os.access(fake / "bin" / "run.sh", os.X_OK)
    assert json.loads((fake / "code-hook.json").read_text())["version"] == "9.9.9"
    assert sync.check() == []


def test_the_check_names_a_missing_file_and_an_orphan(fake: Path) -> None:
    (fake / "lib" / "b.mjs").unlink()
    (fake / "lib" / "stray.mjs").write_text("")
    problems = sync.check()
    assert "missing: bundle/lib/b.mjs" in problems
    assert "orphan (no source): bundle/lib/stray.mjs" in problems
    sync.sync()
    assert sync.check() == []
    assert not (fake / "lib" / "stray.mjs").exists()


def test_a_stale_manifest_is_named(fake: Path) -> None:
    (sync.SOURCE / ".claude-plugin" / "plugin.json").write_text('{"version": "9.9.10"}\n')
    assert sync.check() == ["differs: bundle/code-hook.json"]


def test_a_dynamic_import_of_no_literal_fails_unless_named(
    fake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = sync.SOURCE / "lib" / "b.mjs"
    entry.write_text("export const b = await import(where);\n")
    problems = sync.check()
    assert len(problems) == 1 and "lib/b.mjs: import(where)" in problems[0], problems
    with pytest.raises(sync.BundleError):
        sync.sync()
    monkeypatch.setattr(sync, "BUNDLE_DYNAMIC_IMPORTS", {("lib/b.mjs", "where"): "test"})
    sync.sync()
    assert sync.check() == []


def test_a_copy_is_checked_and_a_missing_source_fails(fake: Path) -> None:
    (sync.ROOT / "elsewhere" / "run.sh").write_text("#!/bin/sh\nexit 1\n")
    assert sync.check() == ["differs: bundle/bin/run.sh"]
    (sync.ROOT / "elsewhere" / "run.sh").unlink()
    assert sync.check() == ["bundle: elsewhere/run.sh is bundled but missing"]
    with pytest.raises(sync.BundleError):
        sync.sync()


def test_an_import_outside_the_plugin_fails(fake: Path) -> None:
    (sync.SOURCE / "lib" / "b.mjs").write_text('import "../../elsewhere.mjs";\n')
    assert "outside the plugin" in sync.check()[0]
