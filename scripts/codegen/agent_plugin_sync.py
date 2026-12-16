"""Keep the Codex plugin's copies and the code hook bundle byte-identical to their sources.

The two coding-agent plugins differ only in their manifests and hook wiring
(`hooks/hooks.json`); the hook scripts (`hooks/*.mjs`), the shared library
(`lib/*.mjs` and the data it reads, `lib/*.json`, with the code hook's client
adapters in `lib/adapters/`), the `bin/` helpers, the skills (`skills/**`) and the listing
icon (`assets/`) are one source of truth under `integrations/claude-code-plugin/`,
copied here so each plugin is a self-contained directory a marketplace can
check out on its own (Codex supports sparse checkouts; a `../` reference would
break there).

The second target, `integrations/code-hook/`, is the code hook alone for a
client that runs no Loom plugin: its entry
(`hooks/loom-code-shunt.mjs`), its spool's flusher, the OpenCode plugin module
(`opencode/plugin.mjs`), the agent token's renewal script
(`bin/loom-agent-token.mjs`), the check `loom doctor --client` runs
(`bin/loom-code-check.mjs`), every client adapter, the library modules they
import, the files BUNDLE_COPIES names from outside the plugin (Cursor's
session-capture script), and `code-hook.json`, which names the bundle and the
plugin version it was cut from. The import closure follows `import … from
"…"`, `export … from "…"` and `import("…")` string literals; a dynamic import of
anything else fails the sync unless BUNDLE_DYNAMIC_IMPORTS names it and says
why it needs no file of its own.

    python scripts/codegen/agent_plugin_sync.py           # copy
    python scripts/codegen/agent_plugin_sync.py --check   # exit 1 when a copy is stale (CI)

A copy matches its source in bytes and in the executable bit.

Adding a hook script or a skill to the Claude Code plugin: run this once and
commit the copies; wire the new hook into the Codex `hooks.json` by hand if
Codex should run it (the Codex file carries the client name as argv[3]).
"""

from __future__ import annotations

import argparse
import filecmp
import json
import re
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.codegen.common import write_atomic  # noqa: E402

SOURCE = ROOT / "integrations" / "claude-code-plugin"
TARGET = ROOT / "integrations" / "codex-plugin"
BUNDLE = ROOT / "integrations" / "code-hook"
COMMAND = "python scripts/codegen/agent_plugin_sync.py"

# The code hook bundle's entries, relative to SOURCE; their import closure comes with them.
BUNDLE_ENTRIES: tuple[str, ...] = (
    "hooks/loom-code-shunt.mjs",
    "hooks/loom-code-events-flush.mjs",
    "opencode/plugin.mjs",
    # Started, not imported: lib/loom-client.mjs runs it to renew an agent's token.
    "bin/loom-agent-token.mjs",
    # Run by `loom doctor --client`: what the hook does in the current checkout.
    "bin/loom-code-check.mjs",
)
# Bundled whole: the entry imports the adapter its client names (ADAPTERS).
BUNDLE_DIRS: tuple[tuple[str, str], ...] = (("lib/adapters", "*.mjs"),)
# (file, expression) of each dynamic import that is no string literal, and why the
# bundle holds what it loads: anything else fails the sync.
BUNDLE_DYNAMIC_IMPORTS: dict[tuple[str, str], str] = {
    ("hooks/loom-code-shunt.mjs", "ADAPTERS[client]"): "the adapters are bundled whole",
    ("lib/loom-client.mjs", "url"): "runHooksTogether loads plugin hooks the code hook never runs",
}
# Bundle path -> source relative to ROOT, for a file the bundle carries from outside
# the plugin: what `loom install` runs from the bundle besides the hook.
BUNDLE_COPIES: dict[str, str] = {
    "cursor/cursor-session-hook.sh": "integrations/cursor/cursor-session-hook.sh",
}
BUNDLE_MANIFEST = "code-hook.json"

# (subdirectory, glob) mirrored from SOURCE into TARGET
MIRRORED: tuple[tuple[str, str], ...] = (
    ("hooks", "*.mjs"),
    ("bin", "*"),  # every bin/ helper
    ("lib", "*.mjs"),
    ("lib", "*.json"),  # data the library reads: pr-lines.json
    ("lib/adapters", "*.mjs"),  # the code hook's client adapters
    ("skills", "**/*"),
    ("assets", "*"),  # the listing icon
)


def _files(root: Path) -> list[Path]:
    return [
        p
        for subdir, pattern in MIRRORED
        for p in sorted((root / subdir).glob(pattern))
        if p.is_file()
    ]


def _pairs() -> list[tuple[Path, Path]]:
    return [(src, TARGET / src.relative_to(SOURCE)) for src in _files(SOURCE)]


def _stale_targets() -> list[Path]:
    """Files under the mirrored target dirs that no source file produces."""
    produced = {dst for _, dst in _pairs()}
    return [p for p in _files(TARGET) if p not in produced]


# Comments that open a line: a glob such as "lib/*.mjs" or a URL inside a string is
# not one. A comment after code is scanned, and an import it names fails loudly.
_COMMENTS = re.compile(r"^[ \t]*(?:/\*.*?\*/|//[^\n]*)", re.M | re.S)
_STATIC_IMPORT = re.compile(
    r"""(?:^|[;\s])(?:import|export)\s+(?:[\w*{}\s,$]+?\s+from\s+)?["']([^"']+)["']"""
)
_DYNAMIC_IMPORT = re.compile(r"\bimport\s*\(\s*([^)]*?)\s*\)")
_LITERAL = re.compile(r"""^(["'`])([^"'`$]*)\1$""")


class BundleError(Exception):
    """The bundle cannot be computed: a dynamic import of no literal that
    BUNDLE_DYNAMIC_IMPORTS does not name, an import that leaves the plugin, or a
    missing source."""


def _imports(src: Path) -> list[str]:
    """The module specifiers `src` imports, statically or by a dynamic import of a
    string literal. Raises BundleError for any other dynamic import."""
    text = _COMMENTS.sub("", src.read_text())
    rel = src.relative_to(SOURCE).as_posix()
    found = _STATIC_IMPORT.findall(text)
    for expr in _DYNAMIC_IMPORT.findall(text):
        literal = _LITERAL.match(expr)
        if literal:
            found.append(literal.group(2))
        elif (rel, expr) not in BUNDLE_DYNAMIC_IMPORTS:
            raise BundleError(f"{rel}: import({expr}) names no file; bundle what it loads")
    return found


def bundle_closure() -> list[Path]:
    """The bundle's source files: its entries, BUNDLE_DIRS, and every plugin module
    they import, directly or through another, sorted."""
    todo = [SOURCE / e for e in BUNDLE_ENTRIES]
    todo += [p for subdir, pattern in BUNDLE_DIRS for p in sorted((SOURCE / subdir).glob(pattern))]
    seen: set[Path] = set()
    while todo:
        src = todo.pop()
        if src in seen:
            continue
        if not src.is_file():
            raise BundleError(f"{src.relative_to(ROOT)} is imported but missing")
        seen.add(src)
        for spec in _imports(src):
            if spec.startswith("node:"):
                continue
            if not spec.startswith((".", "/")):
                raise BundleError(f"{src.relative_to(SOURCE)}: imports package {spec!r}")
            dep = (src.parent / spec).resolve()
            if not dep.is_relative_to(SOURCE):
                raise BundleError(f"{src.relative_to(SOURCE)}: {spec} is outside the plugin")
            todo.append(dep)
    return sorted(seen)


def bundle_manifest() -> bytes:
    """`code-hook.json`: the bundle's name and the Claude Code plugin version it was cut from."""
    version = json.loads((SOURCE / ".claude-plugin" / "plugin.json").read_text())["version"]
    return (json.dumps({"name": "loom-code-hook", "version": version}, indent=2) + "\n").encode()


def _bundle_pairs() -> list[tuple[Path, Path]]:
    pairs = [(src, BUNDLE / src.relative_to(SOURCE)) for src in bundle_closure()]
    for dst, src in BUNDLE_COPIES.items():
        if not (ROOT / src).is_file():
            raise BundleError(f"{src} is bundled but missing")
        pairs.append((ROOT / src, BUNDLE / dst))
    return pairs


def _bundle_orphans() -> list[Path]:
    """Files under the bundle that no closure file, BUNDLE_COPIES entry or manifest produces."""
    produced = {dst for _, dst in _bundle_pairs()} | {BUNDLE / BUNDLE_MANIFEST}
    return [p for p in sorted(BUNDLE.rglob("*")) if p.is_file() and p not in produced]


def _executable(path: Path) -> bool:
    """The one mode bit git records: whether the owner may execute the file."""
    return bool(path.stat().st_mode & stat.S_IXUSR)


def _mirror_mode(src: Path, dst: Path) -> bool:
    """Give `dst` the executable bit of `src`; True when that changed it."""
    if _executable(src) == _executable(dst):
        return False
    mode = dst.stat().st_mode
    exec_bits = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    # A new executable bit follows the read bits, as git's checkout does.
    wanted = mode | ((mode & 0o444) >> 2) if _executable(src) else mode & ~exec_bits
    dst.chmod(stat.S_IMODE(wanted))
    return True


def check() -> list[str]:
    problems: list[str] = []
    try:
        pairs = _pairs() + _bundle_pairs()
    except BundleError as e:
        return [f"bundle: {e}"]
    manifest = BUNDLE / BUNDLE_MANIFEST
    if not manifest.exists():
        problems.append(f"missing: {manifest.relative_to(ROOT)}")
    elif manifest.read_bytes() != bundle_manifest():
        problems.append(f"differs: {manifest.relative_to(ROOT)}")
    for src, dst in pairs:
        if not dst.exists():
            problems.append(f"missing: {dst.relative_to(ROOT)}")
        elif not filecmp.cmp(src, dst, shallow=False):
            problems.append(f"differs: {dst.relative_to(ROOT)}")
        elif _executable(src) != _executable(dst):
            problems.append(f"mode differs (executable bit): {dst.relative_to(ROOT)}")
    for p in _stale_targets() + _bundle_orphans():
        problems.append(f"orphan (no source): {p.relative_to(ROOT)}")
    return problems


def sync() -> int:
    """Write every stale copy and remove every orphan; the number of files changed.
    Raises BundleError before writing anything when the bundle cannot be computed."""
    pairs = _pairs() + _bundle_pairs()
    n = int(write_atomic(BUNDLE / BUNDLE_MANIFEST, bundle_manifest()))
    for src, dst in pairs:
        wrote = write_atomic(dst, src.read_bytes())
        n += _mirror_mode(src, dst) or wrote
    for p in _stale_targets() + _bundle_orphans():
        p.unlink()
        n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 when a copy is stale")
    args = ap.parse_args(argv)
    if args.check:
        problems = check()
        for p in problems:
            print(p, file=sys.stderr)
        if problems:
            print(f"plugin copies are stale — run: {COMMAND}", file=sys.stderr)
            return 1
        print("codex plugin copies and the code hook bundle are current")
        return 0
    try:
        n = sync()
    except BundleError as e:
        print(f"bundle: {e}", file=sys.stderr)
        return 1
    print(f"synced {n} file(s) into {TARGET.relative_to(ROOT)} and {BUNDLE.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
