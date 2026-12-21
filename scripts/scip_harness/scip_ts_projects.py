#!/usr/bin/env python3
"""Discover TypeScript projects for scip-typescript, through the TypeScript
compiler's own parser, and narrow them for a delta pass.

Membership is never reimplemented here: `tsconfig_files.mjs` runs one node
process over every tsconfig of the checkout and returns, per config, the
`fileNames`, `projectReferences` and parse diagnostics the compiler itself
produces. Without that compiler there is no index at all, so a pass that
cannot read it fails with a message. This module turns the oracle into:

* `discover`: an umbrella (solution-style) root, or an ancestor whose parsed
  files are covered by member configs beneath it, expands to those members,
  plus a generated root member listing only its own residual files, if any.
  scip-typescript loads every referenced project in one process and can
  exhaust the heap on such a root, so the harness indexes the members instead.
* `filter`: the members to reindex. The rule goes by directory: a
  changed path selects the member whose directory holds it, a shared config
  or lockfile keeps the full set. A changed source that lies in no member's
  directory selects the members whose compiler file list holds it.
* `plan`: each project of the members' reference closures runs once; a
  project with references runs through a generated config that extends it
  without them, and the merge is told which members' walks reached each run.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple, NoReturn

_HERE = Path(__file__).resolve().parent
_ORACLE = _HERE / "tsconfig_files.mjs"
TS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
LOCKFILE_NAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "npm-shrinkwrap.json",
}
ROOT_SHARED_NAMES = {
    "package.json",
    "pnpm-workspace.yaml",
    "lerna.json",
    "nx.json",
    "turbo.json",
    "rush.json",
}

# A generated config beside the one it extends, under a fresh name: a leading
# dot keeps it out of `*` globs, and the harness removes only what it wrote.
NO_REFERENCES_PREFIX = ".scip-norefs."
ROOT_MEMBER_PREFIX = ".scip-root."

_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def _log(message: str) -> None:
    print(f">> ts oracle: {message}", file=sys.stderr)


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments without treating text inside strings as comments."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\n\r":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def is_umbrella_tsconfig(data: dict) -> bool:
    references = data.get("references")
    if not isinstance(references, list) or not references:
        return False
    files = data.get("files")
    include = data.get("include")
    if files == [] and include in (None, []):
        return True
    if files is None and include == []:
        return True
    return False


# ---------------------------------------------------------------------------
# the oracle: one node process over every tsconfig of the checkout
# ---------------------------------------------------------------------------


def _toolchain_typescript_dir() -> str | None:
    """Where the TypeScript tier installs the typescript package scip-typescript
    runs on: an explicit override, else the toolchain prefix's node_modules."""
    override = os.environ.get("SCIP_TS_ORACLE_TYPESCRIPT")
    if override:
        return override
    prefix = os.environ.get("LOOM_CODE_TOOLCHAIN_PREFIX") or os.path.join(
        str(_HERE.parents[1]), "var", "code-toolchains"
    )
    installed = os.path.join(prefix, "lib", "loom-node-tools", "node_modules")
    return installed if os.path.isdir(installed) else None


def run_oracle(checkout: Path, configs: list[str]) -> dict[str, Any]:
    """The oracle's JSON for every config. scip-typescript ships the compiler
    this reads, so a pass that cannot read it has no index to build: it stops."""

    def unreadable(why: str) -> NoReturn:
        raise SystemExit(f"scip_ts_projects: cannot read the TypeScript projects: {why}")

    node = os.environ.get("SCIP_TS_NODE") or shutil.which("node")
    if not node:
        unreadable("node is not on PATH")
    typescript = _toolchain_typescript_dir()
    argv = [node, str(_ORACLE), "--configs-from-stdin"]
    if typescript:
        argv += ["--typescript", typescript]
    argv += [str(checkout)]
    payload_in = b"\0".join(os.fsencode(config) for config in configs)
    try:
        proc = subprocess.run(argv, input=payload_in, capture_output=True, check=False, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as err:
        unreadable(f"the oracle could not run ({err})")
    if proc.stderr:
        for line in proc.stderr.decode("utf-8", "replace").splitlines():
            if line:
                print(f">> ts oracle: {line}", file=sys.stderr)
    try:
        payload: dict[str, Any] = json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError:
        unreadable("the oracle returned no JSON")
    if payload.get("fallback"):
        unreadable(str(payload["fallback"]))
    return payload


def _tracked_paths(root: Path) -> list[str] | None:
    """The paths `git` tracks under `root`, or None outside a repository. A
    member is a directory whose tsconfig the commit holds, so a stub or a
    leftover config a killed pass left in the working tree never adds one.
    `core.quotePath=false` and `-z` carry a name whole, and one that is not
    UTF-8 is dropped as the window's list drops it."""
    try:
        out = subprocess.run(
            [
                "git",
                "-c",
                "core.quotePath=false",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--recurse-submodules",
            ],
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from utf8_paths import utf8_names

    return list(utf8_names(name for name in out.split(b"\0") if name))


def _is_tsconfig_name(name: str) -> bool:
    return name.startswith("tsconfig") and name.endswith(".json")


def _tsconfig_paths(checkout: Path) -> list[str]:
    """Every tracked tsconfig*.json of the checkout (outside a repository the
    working tree stands in), node_modules and hidden directories left out:
    the configs the tier may care about."""
    out: set[str] = set()
    tracked = _tracked_paths(checkout)
    if tracked is not None:
        for name in tracked:
            rel = posix_path(name)
            parts = rel.split("/")
            if _is_tsconfig_name(parts[-1]) and not any(
                part in ("node_modules", "") or part.startswith(".") for part in parts[:-1]
            ):
                out.add(rel)
    else:
        for dirpath, dirnames, filenames in os.walk(checkout):
            dirnames[:] = [
                name for name in dirnames if name != "node_modules" and not name.startswith(".")
            ]
            for name in filenames:
                if _is_tsconfig_name(name):
                    rel = os.path.relpath(os.path.join(dirpath, name), checkout)
                    out.add(posix_path(rel))
    return sorted(out)


class _Tree:
    """The oracle's answer for one checkout, keyed by config path."""

    def __init__(self, configs: dict[str, dict[str, Any]]) -> None:
        self.configs = configs
        self._ownership_cache: dict[tuple[str, tuple[str, ...]], dict[str, str]] = {}
        self._extended_cache: set[str] | None = None
        self._referenced_cache: set[str] | None = None

    def entry(self, rel: str) -> dict[str, Any] | None:
        return self.configs.get(posix_path(rel))


def load_tree(checkout: Path, extra_configs: list[str] | None = None) -> _Tree:
    """Parse every tsconfig of the checkout once. A
    reference or an extends chain may name a config no tsconfig is named
    (`app/hub/build.json`, `packages/base.json`): the parsed paths name those
    files, and a second pass reads them too, so discovery and delta selection
    see them whatever their name. `extra_configs` seeds the scan with configs
    the caller named explicitly (`SCIP_TS_PROJECTS=app/build.json`): the tree
    scan never sees one no tsconfig references, and an owner map without it
    would identify no project for its files."""
    checkout = checkout.resolve()
    paths = _tsconfig_paths(checkout)
    for rel in extra_configs or ():
        rel = posix_path(rel)
        if rel.endswith(".json") and (checkout / rel).is_file() and rel not in paths:
            paths.append(rel)
    paths = sorted(set(paths))
    payload = run_oracle(checkout, paths)
    configs: dict[str, dict[str, Any]] = {}

    def absorb(records: list[Any]) -> None:
        for entry in records:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                configs[posix_path(entry["path"])] = _normalize_entry(entry)

    absorb(payload.get("configs") or [])
    for _round in range(6):
        named = {
            target
            for entry in configs.values()
            if entry["parsed"]
            for target in [*entry["projectReferences"], *entry["extendedSourceFiles"]]
            if target.endswith(".json") and target not in configs and (checkout / target).is_file()
        }
        if not named:
            break
        before = len(configs)
        absorb(run_oracle(checkout, sorted(named)).get("configs") or [])
        if len(configs) == before:
            break
    return _Tree(configs)


def load_or_build_tree(
    checkout: Path,
    tree_path: Path | None = None,
    extra_configs: list[str] | None = None,
) -> _Tree:
    """The pass's persisted tree, or one oracle run, persisted so the pass's
    later steps read it instead of running node again."""
    if tree_path is not None and tree_path.is_file():
        payload = json.loads(tree_path.read_text(encoding="utf-8"))
        return _Tree({entry["path"]: entry for entry in payload})
    tree = load_tree(checkout, extra_configs)
    if tree_path is not None:
        tree_path.parent.mkdir(parents=True, exist_ok=True)
        tree_path.write_text(json.dumps(list(tree.configs.values())), encoding="utf-8")
    return tree


def _normalize_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """The oracle's record with list fields typed for the callers below."""

    def names(key: str) -> list[str]:
        value = entry.get(key)
        return [posix_path(str(item)) for item in value] if isinstance(value, list) else []

    return {
        "path": posix_path(str(entry.get("path") or "")),
        "fileNames": names("fileNames"),
        "projectReferences": names("projectReferences"),
        "extendedSourceFiles": names("extendedSourceFiles"),
        "wildcardDirectories": names("wildcardDirectories"),
        "declaresFiles": bool(entry.get("declaresFiles", True)),
        "parsed": bool(entry.get("parsed", False)),
        "errors": [str(item) for item in entry.get("errors") or []],
    }


def _config_dir(rel: str) -> str:
    return posix_path(str(PurePosixPath(posix_path(rel)).parent))


def _under(directory: str, rel: str) -> bool:
    path = posix_path(rel)
    if directory in ("", "."):
        return True
    return path == directory or path.startswith(directory + "/")


def _reference_project(config: str, ref: str) -> str:
    """The project a reference of `config` names, checkout-relative: the oracle
    returns its references already resolved."""
    return posix_path(ref)


def _member_config(project: str, checkout: Path | None = None) -> str:
    """The config a member is indexed through: its own file, or the directory
    member's `tsconfig.json`.
    A member *directory* named like a config (`x.json/`) is read through its
    own `tsconfig.json` whenever the checkout says it is a directory."""
    path = posix_path(project)
    if path in (".", ""):
        return "tsconfig.json"
    if path.endswith(".json") and checkout is not None and (checkout / path).is_dir():
        return f"{path}/tsconfig.json"
    if path.endswith(".json"):
        return path
    return f"{path.rstrip('/')}/tsconfig.json"


# ---------------------------------------------------------------------------
# path and scope helpers
# ---------------------------------------------------------------------------


def posix_path(path: str) -> str:
    """Normalize slashes and a `./` prefix; keep a leading hidden-directory dot.

    A bare `./` is the checkout root spelled with a prefix: it normalizes to
    `.`, the same identity `.` carries, never to the empty string."""
    path = path.replace("\\", "/")
    if path == "./":
        return "."
    while path.startswith("./"):
        path = path[2:]
    return path


def project_scope(project: str) -> str:
    """Directory a discovered target owns: the file's parent for an explicit tsconfig.

    A root-level file such as tsconfig.app.json owns the checkout root ('.').
    An empty scope would make project_owns reject every document, and merge
    would drop the index for the common Vite/Angular solution-style layout.
    """
    path = posix_path(project).rstrip("/")
    if path.endswith(".json"):
        parent = str(PurePosixPath(path).parent)
        if parent in (".", ""):
            return "."
        return posix_path(parent)
    return path


def project_owns(project: str, relpath: str) -> bool:
    proj = project_scope(project)
    path = posix_path(relpath)
    if not proj:
        return False
    if proj == ".":
        return True
    return path == proj or path.startswith(proj + "/")


def scope_specificity(project: str) -> int:
    """Longer directory scopes win. The root scope '.' has length 1, which
    would otherwise tie a one-character member directory such as 'a'."""
    scope = project_scope(project)
    return 0 if scope in (".", "") else len(scope)


def is_typescript_path(relpath: str) -> bool:
    name = posix_path(relpath)
    return name.endswith(TS_SUFFIXES)


def is_shared_change(relpath: str) -> bool:
    path = posix_path(relpath)
    name = Path(path).name
    if name in LOCKFILE_NAMES:
        return True
    if "/" in path:
        return False
    if name in ROOT_SHARED_NAMES:
        return True
    return name.startswith("tsconfig") and name.endswith(".json")


def is_project_config_change(relpath: str) -> bool:
    """A package manifest, lockfile, or tsconfig that can change resolution."""
    name = Path(posix_path(relpath)).name
    if name in LOCKFILE_NAMES or name in ROOT_SHARED_NAMES:
        return True
    return name.startswith("tsconfig") and name.endswith(".json")


def is_index_trigger(relpath: str) -> bool:
    """A path that should select its owning member for (re)indexing."""
    return is_typescript_path(relpath) or is_project_config_change(relpath)


def _member_stop_config(project: str) -> str:
    """The config `discover` reads and stops at for a member: the explicit
    file a member named by a config is, or the directory member's own
    `tsconfig.json`."""
    path = posix_path(project)
    return path if path.endswith(".json") else f"{path.rstrip('/')}/tsconfig.json"


def is_member_config_change(
    relpath: str, projects: list[str], expanded: set[str] | None = None
) -> bool:
    """A change that can rebuild a member: `is_project_config_change`, an
    explicit member's own config whatever it is named (`app/build.json`,
    `web/jsconfig.json`), or a config `discover` expanded through at HEAD
    (`expanded`) — the same set the selector treats as a member's own or a
    walked change, deleted cases included: a deleted member config is that
    member's own change, and the member survives discovery as a phantom (a
    reference to a missing target is still a member), so the pass reindexes
    it, the indexer fails it, and its rows stay as skipped — as for a
    deleted `tsconfig.json`. A member *directory* named `x.json` cannot
    collide: its changes ride under `x.json/`, never as the bare path."""
    return (
        is_project_config_change(relpath)
        or posix_path(relpath) in {_member_stop_config(project) for project in projects}
        or (expanded is not None and posix_path(relpath) in expanded)
    )


# ---------------------------------------------------------------------------
# one ownership function: parsed fileNames choose the emitting project
# ---------------------------------------------------------------------------


def _config_project_name(rel: str) -> str:
    """The project identity a config path names: a directory tsconfig.json is
    that directory (the checkout root tsconfig.json is '.'), an explicit config
    is its own path."""
    path = posix_path(rel)
    if path == "tsconfig.json":
        return "."
    if path.endswith("/tsconfig.json"):
        return path[: -len("/tsconfig.json")]
    return path


def project_identity(project: str, checkout: Path | None = None) -> str:
    """The canonical project name used by the ownership map."""
    return _config_project_name(_member_config(project, checkout))


def _extended_config_paths(tree: _Tree) -> set[str]:
    if tree._extended_cache is None:
        out: set[str] = set()
        for entry in tree.configs.values():
            if entry["parsed"]:
                out.update(posix_path(path) for path in entry["extendedSourceFiles"])
        tree._extended_cache = out
    return tree._extended_cache


def _referenced_config_paths(tree: _Tree) -> set[str]:
    """Configs named as projectReferences by another config: a config that is
    both extended and referenced is a project, not a shared base."""
    if tree._referenced_cache is None:
        out: set[str] = set()
        for entry in tree.configs.values():
            if not entry["parsed"]:
                continue
            for ref in entry["projectReferences"]:
                out.add(_member_config(ref))
        tree._referenced_cache = out
    return tree._referenced_cache


def _is_base_config(tree: _Tree, rel: str, extended: set[str] | None = None) -> bool:
    """A shared base config another config extends: not a project of its own.
    The checkout root tsconfig stays a project (the root residual member), and
    a config another config references as a project stays a project too."""
    ext = extended if extended is not None else _extended_config_paths(tree)
    path = posix_path(rel)
    if path in _referenced_config_paths(tree):
        return False
    return path in ext and path != "tsconfig.json"


def _canonical_in(base: str, rel: str) -> str | None:
    target = os.path.realpath(os.path.join(base, rel))
    if target == base:
        return "."
    if target.startswith(base + os.sep):
        return posix_path(os.path.relpath(target, base))
    return None


def _ownership_pool(
    tree: _Tree, checkout: Path | None, members: list[str] | tuple[str, ...]
) -> dict[str, str]:
    """The owner candidate set: the selected/known member identities plus the
    project identities of every config path reachable by a cycle-safe
    transitive walk over projectReferences starting at each member's config.
    Extension-only shared bases and unreferenced configs never enter."""
    names: dict[str, str] = {}
    for project in members:
        ident = project_identity(project, checkout)
        names.setdefault(ident, _member_config(project, checkout))
        for config in _closure_configs(tree, project, checkout):
            names.setdefault(_config_project_name(config), config)
    return names


def _owners_for_pool(tree: _Tree, checkout: Path | None, names: dict[str, str]) -> dict[str, str]:
    cache_key = (str(checkout) if checkout is not None else "", tuple(sorted(names)))
    cached = tree._ownership_cache.get(cache_key)
    if cached is not None:
        return cached
    holders: dict[str, list[str]] = {}
    errored: set[str] = set()
    for name, config in names.items():
        entry = tree.entry(config)
        if entry is None or not entry["parsed"]:
            continue
        if entry["errors"]:
            errored.add(name)
        seen: set[str] = set()
        for rel in entry["fileNames"]:
            if rel in seen:
                continue
            seen.add(rel)
            holders.setdefault(rel, []).append(name)
    canonical: dict[str, str] = {}
    groups: dict[str, list[tuple[str, str]]] = {}
    base = os.path.realpath(str(checkout)) if checkout is not None else None
    for rel, candidates in holders.items():
        key = canonical.get(rel)
        if key is None:
            key = (_canonical_in(base, rel) if base is not None else None) or rel
            canonical[rel] = key
        for name in candidates:
            groups.setdefault(key, []).append((rel, name))
    owners: dict[str, str] = {}
    for key, entries in groups.items():
        order: list[str] = []
        for _rel, name in entries:
            if name not in order:
                order.append(name)
        # scip-typescript refuses a config with any non-18003 diagnostic and
        # indexes nothing; a clean co-emitter must own the file, and an errored
        # config keeps ownership only when no clean holder exists.
        clean = [name for name in order if name not in errored]
        pool = clean or order
        in_scope = [name for name in pool if project_owns(name, key)]
        pool = in_scope or pool
        chosen = min(pool, key=lambda name: (-scope_specificity(name), posix_path(name)))
        for rel, _name in entries:
            owners[rel] = chosen
        owners.setdefault(key, chosen)
    tree._ownership_cache[cache_key] = owners
    return owners


def ownership_of(
    tree: _Tree, checkout: Path | None = None, extra_projects: list[str] | tuple[str, ...] = ()
) -> dict[str, str]:
    """`owner(file)`: the emitting project chosen deterministically among the
    candidate projects whose parsed fileNames hold the file, preferring an
    error-free holder (a config with a non-TS18003 diagnostic indexes nothing),
    then the most specific in-scope member. Candidates are exactly the member
    set plus its transitive projectReferences closure (`_ownership_pool`). Files that
    resolve to one physical path through symlinks form one ownership group; the
    chosen owner is recorded under every spelling and the canonical path."""
    return _owners_for_pool(tree, checkout, _ownership_pool(tree, checkout, extra_projects))


def _scope_beneath(scope: str, other: str) -> bool:
    """Whether `other`'s scope is strictly below `scope`; the root scope owns
    everything beneath it."""
    other_scope = project_scope(other)
    if other_scope in ("", ".") or other_scope == scope:
        return False
    return _under(scope, other_scope)


def _is_root_member(target: str) -> bool:
    """The member named by the checkout root: the root's own files."""
    return posix_path(target).rstrip("/") in (".", "")


def _residual_files(
    tree: _Tree, checkout: Path, known: list[str], member: str
) -> tuple[str, ...] | None:
    """The files a covered umbrella member keeps for itself: the files its
    parsed fileNames hold that owner(file) assigns to it. None when the member
    has no child members (and is not the checkout root), or when nothing is left
    for a non-root member."""
    entry = tree.entry(_checkout_rel(checkout, _indexer_config(checkout, member)))
    if entry is None or not entry["parsed"] or not entry["fileNames"]:
        return None
    scope = project_scope(member)
    others = [other for other in known if other != member and _scope_beneath(scope, other)]
    if not others and not _is_root_member(member):
        return None
    owners = ownership_of(tree, checkout, known)
    ident = project_identity(member, checkout)
    other_ids = {project_identity(other, checkout) for other in others}
    seen_any = False
    for name in entry["fileNames"]:
        owner = owners.get(name)
        if owner is not None and owner != ident and owner in other_ids:
            seen_any = True
            break
    if not seen_any:
        return None  # no child compiles any of its files: a regular project
    seen: set[str] = set()
    residual: list[str] = []
    for name in entry["fileNames"]:
        if name in seen:
            continue
        seen.add(name)
        if owners.get(name) == ident:
            residual.append(name)
    if not residual and not _is_root_member(member):
        return None
    return tuple(residual)


def _emitting_project(checkout: Path, config: Path, root: str) -> str:
    """A referenced project that is not a member, named by its config relative
    to the checkout (a directory member by its directory) for merge tie-breaks."""
    try:
        rel = config.relative_to(checkout)
    except ValueError:
        return posix_path(str(root))
    if rel.name == "tsconfig.json" and str(rel.parent) != ".":
        return posix_path(str(rel.parent))
    return posix_path(str(rel))


def _is_workspace(root: Path) -> bool:
    if (root / "pnpm-workspace.yaml").is_file():
        return True
    try:
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(pkg, dict) and isinstance(pkg.get("workspaces"), (list, dict, str))


def _workspace_package_dirs(root: Path) -> list[str]:
    if not _is_workspace(root):
        return []
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from scip_ts_paths import workspace_packages

    dirs = set()
    for _name, directory, _data in workspace_packages(root):
        if (directory / "tsconfig.json").is_file():
            dirs.add(posix_path(str(directory.relative_to(root))) or ".")
    dirs.discard(".")
    return sorted(dirs, key=lambda d: (d.count("/"), d))


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


class _Discovery:
    """One umbrella expansion: the members found and the configs expanded
    through, keyed by resolved config path (two configs in one directory are
    two projects)."""

    def __init__(self, checkout: Path, tree: _Tree) -> None:
        self.checkout = checkout
        self.tree = tree
        self.members: list[str] = []
        self.expanded: set[str] = set()
        self._configs: set[str] = set()

    def add(self, project: str, scope_dedupe: bool = False) -> None:
        if project in ("",) or project in self.members:
            return
        config = _member_config(project, self.checkout)
        if config in self._configs:
            return
        if scope_dedupe:
            scope = project_scope(project)
            if any(project_scope(member) == scope for member in self.members):
                return
        self._configs.add(config)
        self.members.append(project)

    def adopt(self, members: list[str]) -> list[str]:
        self.members = list(members)
        self._configs = {_member_config(member, self.checkout) for member in members}
        return self.members


def _member_file_names(tree: _Tree, checkout: Path | None, member: str) -> set[str] | None:
    """The parsed file set of the config a member names; None when unknown."""
    entry = tree.entry(_member_config(member, checkout))
    if entry is None or not entry["parsed"] or not entry["fileNames"]:
        return None
    return set(entry["fileNames"])


def _is_solution_entry(entry: dict[str, Any]) -> bool:
    """A config the compiler loads with references and no files of its own,
    read from the fields `extends` never rewrites. Diagnostics are advisory."""
    return bool(entry["projectReferences"]) and not entry["declaresFiles"]


def _covered_umbrella(disc: _Discovery, entry: dict[str, Any], seen: set[str]) -> list[str] | None:
    """The members beneath an ancestor whose parsed files reach them; None
    when the ancestor is a regular project. A member is a parsed config under
    the ancestor's directory whose parsed file set intersects the ancestor's,
    or a solution-style config beneath it expanding to reached members. A
    file no member's parsed file set owns stays residual."""
    if not entry["parsed"] or not entry["fileNames"]:
        return None
    tree = disc.tree
    checkout = disc.checkout
    extended = _extended_config_paths(tree)
    scope = _config_dir(entry["path"])
    entry_files = set(entry["fileNames"])
    deeper = sorted(
        (
            other
            for other in tree.configs.values()
            if other["path"] != entry["path"]
            and _under(scope, other["path"])
            and _config_dir(other["path"]) != scope
            and not _is_base_config(tree, other["path"], extended)
        ),
        key=lambda other: (other["path"].count("/"), other["path"]),
    )
    members: list[str] = []

    def reached(other: dict[str, Any]) -> bool:
        return bool(entry_files & set(other["fileNames"]))

    def reference_reached(other: dict[str, Any], ref: str) -> bool:
        project = _reference_project(other["path"], ref)
        names = _member_file_names(tree, checkout, project)
        return names is not None and bool(names & entry_files)

    for other in deeper:
        if other["path"] in seen or not other["parsed"]:
            continue
        if _is_solution_entry(other):
            if not any(
                _under(_config_dir(other["path"]), _reference_project(other["path"], ref))
                and reference_reached(other, ref)
                for ref in other["projectReferences"]
            ):
                continue
            disc.expanded.add(other["path"])
            nested = _Discovery(checkout, tree)
            nested.adopt(members)
            _expand_references(nested, other["path"], seen)
            members = nested.adopt(nested.members)
            disc.expanded.update(nested.expanded)
            continue
        if not other["fileNames"] or not reached(other):
            continue
        member = (
            posix_path(str(PurePosixPath(other["path"]).parent))
            if other["path"].endswith("tsconfig.json")
            else other["path"]
        )
        if member not in members:
            members.append(member)
    entry_id = _config_project_name(entry["path"])
    names = _ownership_pool(tree, checkout, members)
    names.setdefault(entry_id, entry["path"])
    owners = _owners_for_pool(tree, checkout, names)
    member_ids = {project_identity(member, checkout) for member in members}
    if owners is None or not any(
        owners.get(name) in member_ids and owners.get(name) != entry_id for name in entry_files
    ):
        return None  # nothing beneath owns any of the ancestor's files
    return members


def _expand_references(disc: _Discovery, config: str, seen: set[str]) -> None:
    """The members a solution-style config's references name, nested umbrellas
    expanded in place. A reference to an unreadable or missing config is still
    a member: discovery stops at it, the indexer fails it, its rows stay."""
    entry = disc.tree.entry(config)
    if entry is None or config in seen:
        return
    seen.add(config)
    for ref in entry["projectReferences"]:
        project = _reference_project(config, ref)
        if posix_path(project).startswith("../") or posix_path(project) in ("", "."):
            _log(f"reference {config} -> {ref} is outside the checkout — left out")
            continue
        member_config = _member_config(project)
        member = disc.tree.entry(member_config)
        if member is not None and _is_solution_entry(member):
            disc.expanded.add(member_config)
            _expand_references(disc, member_config, seen)
            continue
        if member is not None and member["parsed"]:
            covered = _covered_umbrella(disc, member, seen)
            if covered:
                disc.expanded.add(member_config)
                for member_path in covered:
                    disc.add(member_path)
                owners = ownership_of(disc.tree, disc.checkout, [project, *covered])
                project_id = project_identity(project, disc.checkout)
                parent_added = False
                if any(owners.get(name) == project_id for name in member["fileNames"]):
                    before = len(disc.members)
                    disc.add(project)
                    parent_added = len(disc.members) > before
                if not parent_added:
                    # With no residual member of its own, nothing would walk
                    # this covered umbrella's references in the plan.
                    _expand_references(disc, member_config, seen)
                continue
        disc.add(project)


def discover_umbrella_projects(
    checkout: Path,
    tsconfig: Path | None = None,
    expanded: set[str] | None = None,
    tree_path: Path | None = None,
) -> list[str]:
    """Member project directories or explicit tsconfig files of an umbrella
    root — its references, or the member configs covering its include — plus
    the root's own residual files as one more member; an empty list when the
    root is a regular project. `expanded` collects each config discovery read
    and expanded through, so a change to one can count as a walked change."""
    checkout = checkout.resolve()
    root = tsconfig or checkout / "tsconfig.json"
    if not root.is_file():
        return []
    tree = load_or_build_tree(checkout, tree_path)
    try:
        root_rel = posix_path(str(root.resolve().relative_to(checkout)))
    except ValueError:
        return []
    entry = tree.entry(root_rel)
    if entry is None:
        return []
    if not entry["parsed"]:
        _log(f"root tsconfig is not readable: {root} ({'; '.join(entry['errors'])})")
        return []
    disc = _Discovery(checkout, tree)
    seen: set[str] = set()
    if entry["projectReferences"]:
        _expand_references(disc, root_rel, seen)
    if covered := _covered_umbrella(disc, entry, seen):
        for member in covered:
            disc.add(member)
    for directory in _workspace_package_dirs(checkout):
        disc.add(directory, scope_dedupe=True)
    if not disc.members:
        return []  # the root names no member at all: a regular single project
    if entry["fileNames"] or entry["declaresFiles"]:
        disc.add(".")
    if expanded is not None:
        expanded.update(disc.expanded)
    return disc.members


def expanded_config_paths(checkout: Path, tree_path: Path | None = None) -> set[str]:
    """The checkout-relative configs `discover` reads and expands through at
    HEAD: umbrellas a reference named, absent from the member list it returns.
    A change to one adds or removes members."""
    expanded: set[str] = set()
    discover_umbrella_projects(checkout, expanded=expanded, tree_path=tree_path)
    return expanded


def _closure_configs(tree: _Tree, project: str, checkout: Path | None) -> set[str]:
    """Every config path in a project's reference closure (including its own)."""
    start = _member_config(project, checkout)
    seen: set[str] = set()
    stack = [start]
    out: set[str] = set()
    while stack:
        config = stack.pop()
        if config in seen:
            continue
        seen.add(config)
        out.add(config)
        entry = tree.entry(config)
        if entry is None or not entry["parsed"]:
            continue
        for ref in entry["projectReferences"]:
            stack.append(_member_config(_reference_project(config, ref), checkout))
    return out


# ---------------------------------------------------------------------------
# the delta filter
# ---------------------------------------------------------------------------


def _read_lines(path: Path | None) -> list[str]:
    """A `git_paths` list: NUL-separated names. A name may hold a newline, so the list is
    split on NUL only and nothing is stripped. A name that is not UTF-8 is dropped with a
    warning, as the converter drops it (`utf8_names`): no tier holds a row under one, so
    it selects no member."""
    if path is None or not path.is_file():
        return []
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from utf8_paths import utf8_names

    return list(utf8_names(name for name in path.read_bytes().split(b"\0") if name))


def _walked_config_change(
    projects: list[str],
    relpath: str,
    base_configs: dict[str, dict] | None = None,
    expanded: set[str] | None = None,
) -> bool:
    """A tsconfig `discover` may have walked, whose change adds or removes
    members, so it counts as shared. Discovery reads every config a reference
    names and expands each umbrella it finds, and a reference may name a config
    beside or below a member: a root config may reference `configs/tsconfig.json`
    whose own references name sibling directories, or `app/hub` inside the
    member `app`, whose references name members outside `app`. Without the tree
    the selector cannot tell an umbrella from a leaf, so any config below a
    member's scope is a walked one unless it is exactly the config discovery
    stopped at for some member — the member's own `tsconfig.json`, or the
    explicit file a member named by a config is (any `.json`: discovery names
    a member by whatever explicit reference it holds). A config below no member's
    scope is a walked one too: a nested umbrella in a member's ancestor
    directory or a sibling umbrella beside the members. A config `discover`
    expanded through at HEAD — `expanded`, its paths — is one by name: it is
    absent from the member list, its name may be no tsconfig, and its change
    swaps the members it expands. A stop config selects
    only its member: it is a leaf now (a member's own config is the config
    discovery stopped at, never one it expanded through), so its change adds
    and removes no member — unless it was an umbrella at BASE, the collapse
    case: the change retired the members it expanded there, and only the full
    set retires their rows. `base_configs` holds each changed config's parsed
    content at BASE; without it the selector cannot tell a collapsed hub from
    a leaf that always was one, so it falls back to the tree shape: a stop
    config below another member's scope (a nested hub that collapsed) stays a
    walked one, and a stop config at the root or in its own member's directory
    stays narrow."""
    path = posix_path(relpath)
    name = Path(path).name
    stop = next((p for p in projects if path == _member_stop_config(p)), None)
    if stop is None:
        if expanded is not None and path in expanded:
            return True
        if base_configs is not None and is_umbrella_tsconfig(base_configs.get(path, {})):
            # a hub the window deleted: it expanded members at BASE, and the
            # pass that drops it retires their rows as a full pass
            return True
        return "/" in path and name.startswith("tsconfig") and name.endswith(".json")
    if base_configs is not None:
        base = base_configs.get(path)
        # absent at BASE: the member existed there too (a reference to a
        # directory without a tsconfig is still a member), so its change
        # retires no member; a leaf at BASE was a member there too.
        return base is not None and is_umbrella_tsconfig(base)
    if "/" not in path:
        return False  # a root tsconfig is shared already; without BASE the
        # selector cannot tell a root member that collapsed from one that
        # always was a leaf
    directory = posix_path(str(PurePosixPath(path).parent))
    return any(
        (scope := project_scope(project)) not in ("", ".")
        and project != stop
        and (directory == scope or directory.startswith(scope + "/"))
        for project in projects
    )


def _base_config(checkout: Path, base_rev: str, relpath: str) -> dict | None:
    """The config's parsed content at BASE, or None when BASE holds no
    readable copy of it (the file is new, git cannot read the rev, or it is
    not a JSON object — a fixture like `[1, 2]` is no config, as
    `load_tsconfig` also refuses)."""
    proc = subprocess.run(
        ["git", "-C", str(checkout), "show", f"{base_rev}:{relpath}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(_TRAILING_COMMA.sub(r"\1", strip_jsonc(proc.stdout.decode("utf-8"))))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def select_projects_for_delta(
    projects: list[str],
    changed_paths: list[str],
    base_configs: dict[str, dict] | None = None,
    expanded: set[str] | None = None,
) -> list[str]:
    """Projects to index for this window. Shared config/lockfile changes keep
    the full set, and so does a config `discover` walked, however it was
    reached, one it expanded through at HEAD (`expanded`, see
    `_walked_config_change`), or one that was an umbrella at BASE (see
    `_walked_config_change`; `base_configs` is their content at BASE, keyed by
    normalized path). A TypeScript path that no named
    project owns keeps the full set when the window also selects a project or
    changes a manifest or
    lockfile, and selects none when the window holds nothing else: the merge
    would drop it from every member's index.

    A non-TypeScript, non-config change inside a member (a README, for
    example) does not select that member.
    """
    if not projects:
        return []
    if any(is_shared_change(path) for path in changed_paths) or any(
        _walked_config_change(projects, path, base_configs, expanded) for path in changed_paths
    ):
        return list(projects)
    selected = [
        project
        for project in projects
        if any(
            (project_owns(project, path) and is_index_trigger(path))
            # a member named by a config file: its own change is its own,
            # whatever the file is named — discovery made it a member
            or posix_path(path) == _member_stop_config(project)
            for path in changed_paths
        )
    ]
    unowned_ts = [
        path
        for path in changed_paths
        if is_typescript_path(path) and not any(project_owns(project, path) for project in projects)
    ]
    if unowned_ts and (
        selected or any(is_member_config_change(path, projects, expanded) for path in changed_paths)
    ):
        # The converter reads definition kinds from the members it is given, so a
        # narrower set would write fewer `calls` edges for the owned files than the
        # full set does; an unowned manifest rebuilds every member, as before.
        return list(projects)
    return selected


def members_listing(
    tree: _Tree, checkout: Path, projects: list[str], changed_paths: list[str]
) -> list[str]:
    """The members whose runs emit a changed source's document as the merge keeps it: the
    document comes from the project `ownership_of` names, wherever the file lies, and the plan
    says which members run that project (`ProjectRun.emitter`). `select_projects_for_delta`
    looks only at directories, and a config may list a file from anywhere."""
    owner_of = ownership_of(tree, checkout, projects)
    owners = {owner_of.get(posix_path(path)) for path in changed_paths if is_typescript_path(path)}
    runs, merge = plan_project_runs(checkout, projects, tree=tree)
    emitting = {
        member
        for index, member in merge
        if project_identity(runs[index].emitter, checkout) in owners
    }
    return [project for project in projects if project in emitting]


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------


class ProjectRun(NamedTuple):
    """One scip-typescript process over the project of `config`, named by
    `target`. With `drop_references` the process gets instead a generated config
    that extends `config` without its references, which `write_plan` creates.
    A `residual_files` run is a covered umbrella's own member: it runs a
    generated config listing exactly those files.

    `own` says the member ran alone in a single process before, so an empty run
    is still a failure; it is one question. `exclusive` says the run is a
    member's own project that no other member's merge reads, so a failure takes
    only that member's rows: another question, asked of the merge's pairs.
    `emitter` names the project that actually emitted the run's documents,
    when a merge pair follows another member's reference walk into it."""

    target: str
    config: Path
    drop_references: bool = False
    own: bool = False
    exclusive: bool = False
    emitter: str = ""
    residual_files: tuple[str, ...] | None = None


def _indexer_config(checkout: Path, root: str) -> Path:
    path = Path(os.path.normpath(os.path.join(checkout, root)))
    return path / "tsconfig.json" if path.is_dir() else path


def _checkout_rel(checkout: Path, path: Path) -> str:
    """`path` as a checkout-relative key of the oracle tree. The tree is keyed
    against the resolved checkout (`load_tree` resolves it before the oracle
    runs), so resolve the checkout too: under a symlinked checkout (macOS
    `/tmp`, a linked workdir) an unresolved `relative_to` raises on the
    resolved path and the caller reads a tree it does not key."""
    base = Path(os.path.realpath(str(checkout)))
    for candidate in (path.resolve(), path):
        try:
            return posix_path(str(candidate.relative_to(base)))
        except ValueError:
            continue
    return posix_path(str(path))


def _walk_references(
    checkout: Path, tree: _Tree, root: str, seen: set[str]
) -> Iterator[tuple[str, bool]]:
    """Yield (project, has references) in the order scip-typescript 0.4.0
    indexes them for one target: references first, depth first, each argument
    string once per process. The oracle's parsed references drive the walk."""
    if root in seen:
        return
    seen.add(root)
    config = _indexer_config(checkout, root)
    rel = _checkout_rel(checkout, config)
    entry = tree.entry(rel)
    if entry is None or not entry["parsed"]:
        # a config the oracle did not read is run as it is, one that is absent is skipped
        if entry is not None or config.is_file():
            yield root, False
        return
    references = [_reference_project(rel, ref) for ref in entry["projectReferences"]]
    for reference in references:
        yield from _walk_references(checkout, tree, os.path.join(str(checkout), reference), seen)
    if entry["declaresFiles"] or not references:
        yield root, bool(references)


def _files_stay_in(tree: _Tree, checkout: Path, config: Path) -> bool:
    entry = tree.entry(_checkout_rel(checkout, config))
    if entry is None or not entry["parsed"] or entry["errors"]:
        return False
    directory = _checkout_rel(checkout, config.parent)
    return all(
        _under(directory, name) for name in [*entry["fileNames"], *entry["wildcardDirectories"]]
    )


def _merge_can_keep(
    tree: _Tree, checkout: Path, config: Path, member: str, known: list[str]
) -> bool:
    if not config.is_relative_to(checkout):
        return True
    config_identity = _config_project_name(_checkout_rel(checkout, config))
    if config_identity not in {project_identity(other, checkout) for other in known}:
        # A referenced project no member names is indexed only through this
        # member's closure: its documents are the closure's own and must run,
        # even when they all lie under the referenced project's directory.
        return True
    if not _files_stay_in(tree, checkout, config):
        return True
    directory = _checkout_rel(checkout, config.parent) or "."
    scope = project_scope(member)
    if not project_owns(member, directory) and not project_owns(directory, scope):
        return False
    return not any(
        project_owns(other, directory) and scope_specificity(other) > scope_specificity(member)
        for other in known
    )


def plan_project_runs(
    checkout: Path,
    targets: list[str],
    known: list[str] | None = None,
    tree: _Tree | None = None,
) -> tuple[list[ProjectRun], list[tuple[int, str]]]:
    """Runs for each project in the targets' reference closures, and the merge
    order: (run index, member) for every project each member's own process
    would have indexed, in that order, so the merge keeps the same documents.
    A residual member runs a generated config over its owned files and still
    walks its own references, so a referenced project is never skipped because
    a child owns part of the parent."""
    checkout = Path(os.path.abspath(checkout))
    known = targets if known is None else known
    tree = tree if tree is not None else load_tree(checkout)
    member_of = {_indexer_config(checkout, target): target for target in targets}
    runs: list[ProjectRun] = []
    own_config: list[bool] = []
    run_of: dict[Path, int] = {}
    merge: list[tuple[int, str]] = []

    def add_run(
        config: Path,
        target_of_run: str,
        emitter: str,
        own: bool,
        drop: bool,
        residual,
        member_owned: bool,
    ) -> int:
        if config not in run_of:
            run_of[config] = len(runs)
            runs.append(
                ProjectRun(
                    target_of_run,
                    config,
                    drop_references=drop,
                    own=own,
                    emitter=emitter,
                    residual_files=residual,
                )
            )
            own_config.append(member_owned)
        return run_of[config]

    for target in targets:
        residual = _residual_files(tree, checkout, known, target)
        target_config = _indexer_config(checkout, target)
        if residual is not None:
            if not target_config.is_file():
                continue
            index = add_run(target_config, target, target, False, False, tuple(residual), False)
            merge.append((index, target))
            for root, has_references in _walk_references(checkout, tree, target, set()):
                config = _indexer_config(checkout, root)
                if config == target_config:
                    continue
                if not _merge_can_keep(tree, checkout, config, target, known):
                    continue
                target_of_run = member_of.get(config, root)
                run = _project_run(checkout, target_of_run, config, has_references)
                index = add_run(
                    config,
                    target_of_run,
                    target_of_run
                    if config in member_of
                    else _emitting_project(checkout, config, root),
                    config in member_of and not run.drop_references,
                    run.drop_references,
                    None,
                    config in member_of,
                )
                merge.append((index, target))
            continue
        for root, has_references in _walk_references(checkout, tree, target, set()):
            config = _indexer_config(checkout, root)
            if not _merge_can_keep(tree, checkout, config, target, known):
                continue
            target_of_run = member_of.get(config, root)
            run = _project_run(checkout, target_of_run, config, has_references)
            index = add_run(
                config,
                target_of_run,
                target_of_run if config in member_of else _emitting_project(checkout, config, root),
                config in member_of and not run.drop_references,
                run.drop_references,
                None,
                config in member_of,
            )
            merge.append((index, target))
    readers: dict[int, set[str]] = {}
    for index, member in merge:
        readers.setdefault(index, set()).add(member)
    for index, own_project in enumerate(own_config):
        runs[index] = runs[index]._replace(
            exclusive=own_project and len(readers.get(index, ())) == 1
        )
    # a residual run (own=False) is the member's own project: not exclusive
    for index, run in enumerate(runs):
        if run.residual_files is not None:
            runs[index] = runs[index]._replace(exclusive=False)
    return runs, merge


def _project_run(checkout: Path, target: str, config: Path, has_references: bool) -> ProjectRun:
    drop = has_references and config.name != "jsconfig.json" and config.is_relative_to(checkout)
    return ProjectRun(target, config, drop)


def _write_generated(config: Path, prefix: str, spec: dict[str, Any]) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=f".{config.name}", dir=config.parent)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    try:
        with handle:
            handle.write(json.dumps(spec) + "\n")
    except BaseException:
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def _write_without_references(config: Path) -> Path:
    return _write_generated(config, NO_REFERENCES_PREFIX, {"extends": f"./{config.name}"})


def _config_relative_files(checkout: Path, config: Path, names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        posix_path(os.path.relpath(os.path.join(str(checkout), name), str(config.parent)))
        for name in names
    )


def _write_root_member(config: Path, files: tuple[str, ...]) -> Path:
    return _write_generated(
        config,
        ROOT_MEMBER_PREFIX,
        {"extends": f"./{config.name}", "files": list(files), "include": []},
    )


def write_plan(
    checkout: Path,
    targets: list[str],
    known: list[str] | None = None,
    tree: _Tree | None = None,
) -> list[tuple[str, ...]]:
    checkout = Path(os.path.abspath(checkout))
    runs, merge = plan_project_runs(checkout, targets, known, tree)
    records: list[tuple[str, ...]] = []
    index: list[tuple[str, ...]] = []
    written: list[Path] = []
    try:
        for i, run in enumerate(runs):
            target = run.target
            if run.residual_files is not None:
                generated = _write_root_member(
                    run.config,
                    _config_relative_files(checkout, run.config, run.residual_files),
                )
                written.append(generated)
                records.append(("config", str(generated)))
                target = str(generated.relative_to(checkout))
            elif run.drop_references:
                generated = _write_without_references(run.config)
                written.append(generated)
                records.append(("config", str(generated)))
                target = str(generated.relative_to(checkout))
            index.append(("index", str(i), target, str(int(run.own)), str(int(run.exclusive))))
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    records.extend(index)
    for i, run in enumerate(runs):
        if run.emitter and any(
            member != run.emitter for pair_run, member in merge if pair_run == i
        ):
            records.append(("emitter", str(i), run.emitter))
    records.extend(("merge", str(i), member) for i, member in merge)
    return records


# ---------------------------------------------------------------------------
# the CLI the shell caller drives
# ---------------------------------------------------------------------------


def _explicit_configs(names: list[str]) -> list[str]:
    return [posix_path(name) for name in names if posix_path(name).endswith(".json")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    discover = sub.add_parser("discover", help="print umbrella member directories")
    discover.add_argument("checkout", type=Path)
    discover.add_argument("--tree", type=Path, help="oracle tree of the pass, read or written")

    filt = sub.add_parser("filter", help="narrow projects to the delta's changed paths")
    filt.add_argument("--changed-file-list", type=Path)
    filt.add_argument("--deleted-file-list", type=Path)
    filt.add_argument(
        "--base-rev",
        help="read each changed tsconfig's content at this rev, so a config that "
        "was an umbrella there (a hub that collapsed to a leaf) keeps every member",
    )
    filt.add_argument("--checkout", type=Path, help="checkout to read BASE configs from")
    filt.add_argument("--tree", type=Path, help="oracle tree of the pass, read or written")
    filt.add_argument("projects", nargs="*")

    shared = sub.add_parser(
        "has-shared",
        help="exit 0 if the window contains a shared config or lockfile",
    )
    shared.add_argument("--changed-file-list", type=Path)
    shared.add_argument("--deleted-file-list", type=Path)

    plan = sub.add_parser(
        "plan",
        help="write the generated configs and print the indexer runs for member targets",
    )
    plan.add_argument("checkout", type=Path)
    plan.add_argument("--tree", type=Path, help="oracle tree of the pass, read or written")
    plan.add_argument(
        "--known-project",
        action="append",
        default=[],
        help="full member set the merge assigns ownership over (default: the targets)",
    )
    plan.add_argument("targets", nargs="*")

    config = sub.add_parser(
        "has-config",
        help="exit 0 if the window contains a package manifest, lockfile, tsconfig, "
        "or a discovered member's own config",
    )
    config.add_argument("--changed-file-list", type=Path)
    config.add_argument("--deleted-file-list", type=Path)
    config.add_argument(
        "--checkout",
        type=Path,
        help="checkout to discover expanded configs from, so a hub change that "
        "is no member's own config still sets the config-only rebuild",
    )
    config.add_argument("--tree", type=Path, help="oracle tree of the pass, read or written")
    config.add_argument(
        "projects",
        nargs="*",
        help="discovered members, so an explicit member config named something "
        "but tsconfig* (build.json, jsconfig.json) counts as its member's change",
    )

    args = parser.parse_args(argv)
    if args.cmd == "discover":
        projects = discover_umbrella_projects(args.checkout, tree_path=args.tree)
    elif args.cmd == "plan":
        # A member named by a config file is one the tree scan may never see.
        tree = load_or_build_tree(
            args.checkout, args.tree, _explicit_configs(list(args.targets) + args.known_project)
        )
        # The plan's fields are NUL-terminated: see `write_plan`.
        for record in write_plan(
            args.checkout, list(args.targets), args.known_project or None, tree
        ):
            for field in record:
                sys.stdout.buffer.write(os.fsencode(field) + b"\0")
        return 0
    elif args.cmd == "has-shared":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_shared_change(path) for path in changed) else 1
    elif args.cmd == "has-config":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        projects = list(args.projects)
        expanded = expanded_config_paths(args.checkout, args.tree) if args.checkout else set()
        return (
            0 if any(is_member_config_change(path, projects, expanded) for path in changed) else 1
        )
    else:
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        if args.checkout is not None:
            # read once, with the members a config names: `expanded` and the lookup below reuse it
            tree = load_or_build_tree(args.checkout, args.tree, _explicit_configs(args.projects))
        expanded = expanded_config_paths(args.checkout, args.tree) if args.checkout else None
        base_configs: dict[str, dict] | None = None
        if args.base_rev and args.checkout is not None:
            # A config that was an umbrella at BASE and is a member's stop
            # config now collapsed the hub; one that is no config of any
            # member now was an expanded hub the window deleted. Either way
            # only the full set retires the members it expanded at BASE.
            base_configs = {}
            stop_configs = {_member_stop_config(p) for p in args.projects}
            for path in changed:
                path = posix_path(path)
                name = Path(path).name
                # only configs: a JSON fixture in the window is not one, and
                # loading it would hand a list to the umbrella test
                if (name.startswith("tsconfig") and name.endswith(".json")) or (
                    name.endswith(".json") and (path in stop_configs or path in expanded)
                ):
                    parsed = _base_config(args.checkout, args.base_rev, path)
                    if parsed is not None:
                        base_configs[path] = parsed
        projects = select_projects_for_delta(list(args.projects), changed, base_configs, expanded)
        if args.checkout is not None:
            # the rule above looks only at directories; see `members_listing`
            listed = members_listing(tree, args.checkout, list(args.projects), changed)
            projects = [p for p in args.projects if p in projects or p in listed]
    # One NUL-terminated path per record: a member directory is a path, so a space, a
    # tab or a newline in it is a byte of the name, not a record break. The shell loads
    # the list with `mapfile -t -d ''`.
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
