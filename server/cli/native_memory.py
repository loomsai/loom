"""The native memory beside Loom, as `loom doctor --client` reports it.

Claude Code's auto memory (on or off in the start directory, its folder and
its notes) and Codex's memories (`[features] memories` in config.toml, and the
rollout summaries its memory pass keeps for all projects). The twin of the
plugins' `lib/native-memory.mjs` and `lib/main-root.mjs`: both read
`integrations/claude-code-plugin/tests/fixtures/native-memory-wire.json` and
print the same line. Read only: nothing here writes a settings file, a native
memory file or Loom's own marker, which the plugin's session start keeps.
"""

from __future__ import annotations

import dataclasses
import glob
import hashlib
import json
import os
import re
import subprocess
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from server.cli._client import loom_config
from server.cli.doctor_client import (
    PASS,
    Check,
    _claude_project_folder,
    _claude_settings_docs,
    _object,
    claude_dir,
)
from server.code.domain.index.remote import without_user_info

SCAN_CAP = 1000  # not a setting: the plugins' lib/native-memory.mjs counts as many notes
_ENV_SWITCH = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"
# CLAUDE_CODE_DISABLE_AUTO_MEMORY's words, as Claude Code reads them: a true
# one turns auto memory off, a false one forces it on over every file.
_ENV_DECIDES = dict.fromkeys(("1", "true", "yes", "on"), False) | dict.fromkeys(
    ("0", "false", "no", "off"), True
)


@dataclass(frozen=True)
class MainRoot:
    """The main checkout a start directory belongs to. `known`: git answered,
    or no ancestor of the start holds `.git`."""

    path: Path
    known: bool


@dataclass(frozen=True)
class NativeState:
    client: str
    known: bool
    enabled: bool
    decided_kind: str
    decided_label: str
    dir: Path | None
    count: int
    newest_ms: int
    global_store: bool
    # Claude: the per-project folder's name (cut to 200) when its folder is
    # the per-project default and the main root is known; "" otherwise, which
    # an import counts for every session record.
    project_folder: str = ""


def _git(args: list[str], cwd: Path) -> str | None:
    """git's stdout, stripped; None on a non-zero exit, a timeout, no git or
    output that is not UTF-8 (the twin's U+FFFD check)."""
    try:
        done = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, timeout=1.5, check=False
        )
        return done.stdout.decode("utf-8").strip() if done.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError, UnicodeDecodeError):
        return None


def checkout_remote(project: Path, env: Mapping[str, str]) -> str:
    """The URL the plugins' `resolveRemote` takes a checkout's `repo:<id>` from, without
    its index cache: `LOOM_REPO_REMOTE`, the `upstream` remote, `origin`, else the first
    remote with a URL; "" outside a repository or without a remote. It is returned
    without the user info of a URL with a scheme, as the plugins read it. The id an
    import tags from it (`reference_tag`) is the one the plugins stamp from the same
    remote: both reduce it by the server's rule for a reference. The plugins name no
    repository for a remote of more than 1,024 characters once read (its user info is
    not counted), a bound an import does not have."""
    if override := env.get("LOOM_REPO_REMOTE", "").strip():
        return without_user_info(override)
    for name in ("upstream", "origin", *(_git(["remote"], project) or "").split()):
        if url := _git(["config", "--get", f"remote.{name}.url"], project):
            return without_user_info(url)
    return ""


def main_root(start: Path, *, run: Callable[[list[str], Path], str | None] = _git) -> MainRoot:
    """The main checkout of a linked worktree, the top of a checkout or of a
    submodule; `start` outside any checkout (known) or where git gave no
    usable answer inside one (not known). No `--path-format`: a git older
    than 2.31 echoes it."""
    real = start.resolve()
    out = run(["rev-parse", "--git-common-dir", "--show-toplevel"], start)
    lines = [] if out is None else [line.strip() for line in out.split("\n")]
    if len(lines) == 2 and Path(lines[1]).is_absolute():
        printed, top = lines
        # git 2.13+ prints the main checkout's common dir relative to its
        # working directory; one that does not exist there is an older git's.
        absolute = Path(printed).is_absolute()
        common = Path(printed) if absolute else Path(os.path.normpath(real / printed))
        if absolute or os.path.lexists(common):
            return MainRoot(common.parent if common.name == ".git" else Path(top), True)
    inside = any(os.path.lexists(d / ".git") for d in (real, *real.parents))
    return MainRoot(start, not inside)


def project_folder(root: Path) -> str:
    """The name Claude Code gives `root`'s project folder, cut to 200."""
    return _claude_project_folder(root)[:200]


def _tilde(label: str | Path, home: Path) -> str:
    try:
        rel = Path(label).relative_to(home)
    except ValueError:
        return str(label)
    return f"~/{rel.as_posix()}" if rel.parts else str(label)


def _files(directory: Path | None, sub: str, limit: int) -> list[tuple[str, int, int]]:
    if directory is None:
        return []
    try:
        with os.scandir(directory / sub) as it:
            names = sorted(
                e.name
                for e in it
                if e.is_file(follow_symlinks=False)
                and e.name.endswith(".md")
                and not e.name.startswith(".")
                and e.name != "MEMORY.md"
            )
    except OSError:
        return []
    out: list[tuple[str, int, int]] = []
    for name in names[:limit]:
        rel = f"{sub}/{name}" if sub else name
        try:
            st = (directory / rel).lstat()
        except OSError:
            continue
        out.append((rel, st.st_mtime_ns // 1_000_000, st.st_size))
    return out


def native_files(state: NativeState, *, limit: int = SCAN_CAP) -> list[tuple[str, int, int]]:
    """The notes under the folder as (rel, mtime_ms, size), by name: Claude
    Code's topic files (`*.md` but the MEMORY.md index), Codex's rollout
    summaries; regular, not hidden, at most `limit`."""
    return _files(state.dir, "rollout_summaries" if state.client == "codex" else "", limit)


def _counted(state: NativeState) -> NativeState:
    files = native_files(state)
    newest = max((mtime for _, mtime, _ in files), default=0)
    return dataclasses.replace(state, count=len(files), newest_ms=newest)


def claude_memory_state(home: Path, env: Mapping[str, str], start: Path) -> NativeState:
    """Claude Code auto memory in `start`: on or off and the settings that
    decide it, its folder and its notes. `known` is false only when a long
    project path's cut folder is not unique."""
    root = main_root(start)
    config = claude_dir(home, env)
    # Each file as the lines print it: under the home directory with `~/`.
    # Claude Code reads the project files from the start directory only.
    docs = [
        (_tilde(where, home), doc, managed)
        for where, doc, managed in _claude_settings_docs(home, start, env)
    ]
    enabled, kind, label = True, "default", "default"
    for where, doc, managed in docs:
        value = doc.get("autoMemoryEnabled")
        if isinstance(value, bool):
            enabled = value
            kind, label = ("managed", "managed settings") if managed else ("file", where)
    # Claude Code copies the settings `env` into its sessions, so a settings
    # block wins over what this shell exports.
    block = next(
        (
            (where, managed, v)
            for where, doc, managed in reversed(docs)
            if isinstance(v := _object(doc, "env").get(_ENV_SWITCH), str)
        ),
        None,
    )
    block_file, block_managed, raw = block or ("", False, env.get(_ENV_SWITCH))
    decides = None if raw is None else _ENV_DECIDES.get(raw.strip().lower())
    if decides is not None:
        enabled = decides
        if block_managed:
            kind, label = "managed", "managed settings"
        else:
            kind = "env"
            label = f"{_ENV_SWITCH}={raw}" + (f" under env in {block_file}" if block_file else "")
    # The project's shared settings.json, unless it is the user's own file
    # (Claude Code started in the home directory).
    project_file = start / ".claude" / "settings.json"
    shared = (
        _tilde(project_file, home)
        if project_file.resolve() != (config / "settings.json").resolve()
        else None
    )
    custom = next(
        (
            v
            for where, doc, _ in reversed(docs)
            if where != shared
            and isinstance(v := doc.get("autoMemoryDirectory"), str)
            and (v.startswith("~/") or Path(v).is_absolute())
        ),
        None,
    )
    folder = ""
    named = env.get("CLAUDE_CODE_PROJECT_DIR_NAME", "")
    directory: Path | None
    if custom:
        directory = home / custom[2:] if custom.startswith("~/") else Path(custom)
    elif env.get("CLAUDE_CONFIG_DIR") and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", named):
        directory = config / "projects" / named / "memory"
    else:
        slug = _claude_project_folder(root.path)
        if len(slug) <= 200:
            directory = config / "projects" / slug / "memory"
        else:
            # Claude Code cuts a long name and adds a suffix: one match or none.
            found = list((config / "projects").glob(f"{glob.escape(slug[:200])}-*"))
            directory = found[0] / "memory" if len(found) == 1 else None
        folder = project_folder(root.path) if root.known and directory is not None else ""
    state = NativeState(
        client="claude-code",
        known=directory is not None,
        enabled=enabled,
        decided_kind=kind,
        decided_label=label,
        dir=None if directory is None else Path(os.path.abspath(directory)),
        count=0,
        newest_ms=0,
        global_store=False,
        project_folder=folder,
    )
    return _counted(state)


def _toml(path: Path) -> dict[str, Any] | None:
    """A config.toml's tables; {} when it is missing, None when it does not parse."""
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _dig(doc: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(doc, dict):
            return None
        doc = doc.get(key)
    return doc


def codex_memory_state(home: Path, env: Mapping[str, str], start: Path) -> NativeState:
    """Codex memories: on or off and the config.toml that decides it, its
    folder for all projects and its rollout summaries. `known` is false when
    a config.toml does not parse or names an unknown memories version."""
    codex_home = Path(env.get("CODEX_HOME") or home / ".codex")
    user_file = codex_home / "config.toml"
    user = _toml(user_file)
    unknown = NativeState("codex", False, False, "default", "default", None, 0, 0, True)
    if user is None:
        return unknown
    root = main_root(start)
    layers = [(user_file, user)]
    # A project's own config.toml applies only where the person trusted it.
    if _dig(user, "projects", str(root.path), "trust_level") == "trusted":
        project = _toml(root.path / ".codex" / "config.toml")
        if project is None:
            return unknown
        layers.append((root.path / ".codex" / "config.toml", project))

    def last(*keys: str) -> tuple[Path, Any] | None:
        found = None
        for path, doc in layers:
            if (value := _dig(doc, *keys)) is not None:
                found = (path, value)
        return found

    flag, use = last("features", "memories"), last("memories", "use_memories")
    enabled = flag is not None and flag[1] is True and (use is None or use[1] is not False)
    decider = use if not enabled and use is not None and use[1] is False else flag
    kind, label = ("default", "default") if decider is None else ("file", _tilde(decider[0], home))
    version = last("memories", "version")
    dual = last("memories", "dual_write")
    if version is None:
        v1 = (codex_home / "memories").exists() or (dual is not None and dual[1] is False)
        v = 1 if v1 else 2
    else:
        raw = version[1]
        v = {"1": 1, "2": 2, "v1": 1, "v2": 2}.get(str(raw), 0) if not isinstance(raw, bool) else 0
    if v == 0:
        return NativeState("codex", False, False, kind, label, None, 0, 0, True)
    directory = Path(os.path.abspath(codex_home / ("memories" if v == 1 else "memories_v2")))
    return _counted(NativeState("codex", True, enabled, kind, label, directory, 0, 0, True))


def native_mark_path(state: NativeState, home: Path) -> Path:
    """The marker session start keeps for `state`'s folder (the plugin's
    `nativeMarkPath`): ~/.loom/state/loom-native-memory-<12 hex>.json."""
    digest = hashlib.sha1(f"{state.client}|{state.dir or ''}".encode()).hexdigest()[:12]
    return home / ".loom" / "state" / f"loom-native-memory-{digest}.json"


def native_mark(state: NativeState, home: Path) -> dict[str, Any] | None:
    """The marker's object, read only; None when it is missing or not one."""
    try:
        mark = json.loads(native_mark_path(state, home).read_text())
    except (OSError, ValueError):
        return None
    return mark if isinstance(mark, dict) else None


def _written_while_off(mark: dict[str, Any] | None) -> bool:
    if not mark or mark.get("enabled") is not False:
        return False
    written, seen = mark.get("written_off_ms"), mark.get("off_seen_ms")
    if not isinstance(written, int | float) or not isinstance(seen, int | float):
        return False
    return written > seen


def native_memory_mode(home: Path, env: Mapping[str, str]) -> str:
    """ "both" when the person keeps native memory beside Loom on purpose:
    LOOM_NATIVE_MEMORY, else ~/.loom/config.json's `native_memory`; the first
    one set decides. The plugin's `native_memory` option reaches its hooks
    alone, never a shell."""
    for value in (env.get("LOOM_NATIVE_MEMORY"), loom_config(home, env).get("native_memory")):
        if isinstance(value, str) and value.strip():
            return "both" if value.strip().lower() == "both" else ""
    return ""


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def native_memory_line(
    state: NativeState, home: Path, *, mark: dict[str, Any] | None, mode: str = ""
) -> str:
    """The doctor's line and loom-status's `native memory` row, in the same
    words; "" when Codex's config could not be read."""
    if state.client == "codex" and not state.known:
        return ""
    src = f"(decided by {state.decided_label})"
    where = _tilde(str(state.dir), home) if state.dir else ""
    off = _written_while_off(mark)
    if state.client == "codex":
        if not state.enabled:
            line = f"Codex memories are off {src}" + (
                "; summaries were written after they were switched off" if off else ""
            )
        elif state.count:
            n = _plural(state.count, "summary", "summaries")
            line = f"Codex memories are on for all projects: {n} in {where} {src}"
            line += "; Loom works beside them"
        else:
            line = f"Codex memories are on, with no summaries yet {src}"
    elif not state.enabled:
        line = f"Claude Code auto memory is off for this project {src}" + (
            "; notes were written after it was switched off" if off else ""
        )
    elif not state.known:
        line = f"Claude Code auto memory is on, but its folder for this project was not found {src}"
    elif state.count:
        n = _plural(state.count, "note", "notes")
        line = f"Claude Code auto memory is on for this project: {n} in {where} {src}"
        line += "; Loom works beside it"
    else:
        line = f"Claude Code auto memory is on for this project, with no notes yet {src}"
    if mode == "both":
        line += "; native_memory=both keeps session start quiet about it"
    return line


def native_memory_checks(home: Path, env: Mapping[str, str], start: Path) -> list[Check]:
    """One PASS line per client installed here: the native memory beside Loom."""
    mode = native_memory_mode(home, env)
    checks: list[Check] = []
    readers = (
        (claude_dir(home, env).is_dir(), claude_memory_state),
        (Path(env.get("CODEX_HOME") or home / ".codex").is_dir(), codex_memory_state),
    )
    for installed, read in readers:
        if not installed:
            continue
        state = read(home, env, start)
        mark = native_mark(state, home) if state.known else None
        if line := native_memory_line(state, home, mark=mark, mode=mode):
            checks.append((f"client:{state.client}:native-memory", PASS, line))
    return checks
