#!/usr/bin/env python3
"""Discover and narrow TypeScript projects for scip-typescript.

An umbrella (solution-style) root tsconfig — one that only references other
projects, typically with `"files": []` — cannot be indexed as a single
workspace: scip-typescript loads every referenced project at once and can
exhaust the heap. This helper expands that root to its member project
directories or explicit tsconfig files, and on a delta pass keeps only the
members that contain a changed path. A change to a shared config or lockfile
falls back to the full member set, and so does a TypeScript path that no
member owns when the window also selects a member or changes a manifest or
lockfile. A window whose only changes are such paths selects none: the merge
keeps a document only from a member that owns it.

`plan` turns the selected members into indexer runs. scip-typescript indexes
every project a target references, recursively, in the same process, so one
process per member indexes a shared reference once for each member that
reaches it. The plan runs each project of the members' reference closures
once, a project with references through a generated config that extends it
without them, and lists for the merge which members' walks reached each run.
A referenced project whose documents the merge would drop for every member
that reaches it does not run.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

_HERE = Path(__file__).resolve().parent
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

_TRAILING_COMMA = re.compile(r",(\s*[}\]])")

# A generated config beside the one it extends, under a fresh name: `include`
# and `${configDir}` resolve from the same directory, and the leading dot keeps
# it out of `*` globs.
NO_REFERENCES_PREFIX = ".scip-norefs."
_CONFIG_DIR = "${configdir}"
_GLOB_CHARS = re.compile(r"[*?]")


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


def load_tsconfig(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        stripped = _TRAILING_COMMA.sub(r"\1", strip_jsonc(text))
        data = json.loads(stripped)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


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


def _reference_path(entry: object) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("path"), str):
        return entry["path"]
    return None


def _project_dir_for_reference(base: Path, rel: str) -> Path | None:
    target = (base / rel).resolve()
    if target.is_file():
        return target.parent
    if target.is_dir():
        return target
    # a missing directory still names a project the harness can skip
    if rel:
        return (base / rel).resolve()
    return None


def discover_umbrella_projects(checkout: Path, tsconfig: Path | None = None) -> list[str]:
    """Member project directories or explicit tsconfig paths of an umbrella
    root, or an empty list if the root tsconfig is a regular project."""
    checkout = checkout.resolve()
    root = tsconfig or (checkout / "tsconfig.json")
    if not root.is_file():
        return []
    try:
        data = load_tsconfig(root)
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    if not is_umbrella_tsconfig(data):
        return []
    return _expand_references(checkout, root, data, seen=set())


def _expand_references(checkout: Path, tsconfig: Path, data: dict, seen: set[Path]) -> list[str]:
    checkout = checkout.resolve()
    tsconfig = tsconfig.resolve()
    if tsconfig in seen:
        return []
    seen.add(tsconfig)
    base = tsconfig.parent
    out: list[str] = []
    for entry in data.get("references") or []:
        rel = _reference_path(entry)
        if not rel:
            continue
        explicit = (base / rel).resolve() if rel.endswith(".json") else None
        if explicit is not None and explicit.is_file():
            member_tsconfig = explicit
            project_dir = explicit.parent
        else:
            project_dir = _project_dir_for_reference(base, rel)
            if project_dir is None:
                continue
            member_tsconfig = project_dir / "tsconfig.json"
        if member_tsconfig.is_file():
            try:
                member = load_tsconfig(member_tsconfig)
            except (OSError, ValueError, json.JSONDecodeError):
                member = {}
            if is_umbrella_tsconfig(member):
                out.extend(_expand_references(checkout, member_tsconfig, member, seen))
                continue
        try:
            if explicit is not None and explicit.is_file():
                rel_proj = str(explicit.relative_to(checkout))
            else:
                rel_proj = str(project_dir.relative_to(checkout))
        except ValueError:
            continue
        if rel_proj in (".", ""):
            continue
        if rel_proj not in out:
            out.append(rel_proj)
    return out


class ProjectRun(NamedTuple):
    """One scip-typescript process over the project of `config`, named by
    `target`. With `drop_references` the process gets instead a generated config
    that extends `config` without its references, which `write_plan` creates.

    `own` says the member ran alone in a single process before, so an empty run
    is still a failure; it is one question. `exclusive` says the run is a
    member's own project that no other member's merge reads, so a failure takes
    only that member's rows: another question, asked of the merge's pairs."""

    target: str
    config: Path
    drop_references: bool = False
    own: bool = False
    exclusive: bool = False


def _indexer_config(checkout: Path, root: str) -> Path:
    """The tsconfig scip-typescript reads for a project argument, as its
    `indexSingleProject` resolves it: a directory's tsconfig.json, else the path."""
    path = Path(os.path.normpath(os.path.join(checkout, root)))
    return path / "tsconfig.json" if path.is_dir() else path


def _declares_no_files(data: dict[str, Any]) -> bool:
    files = data.get("files")
    include = data.get("include")
    return (files == [] and include in (None, [])) or (files is None and include == [])


def _walk_references(checkout: Path, root: str, seen: set[str]) -> Iterator[tuple[str, bool]]:
    """Yield (project, has references) in the order scip-typescript 0.4.0
    indexes them for one target: references first, depth first, each argument
    string once per process. A reference is the absolute path it names."""
    if root in seen:
        return
    seen.add(root)
    config = _indexer_config(checkout, root)
    if not config.is_file():
        return
    try:
        data: dict[str, Any] | None = load_tsconfig(config)
    except (OSError, ValueError):
        data = None  # the indexer fails on it, as it does inside a member's process
    references = []
    for entry in (data or {}).get("references") or []:
        rel = _reference_path(entry)
        if rel:
            references.append(os.path.normpath(os.path.join(config.parent, rel)))
    for reference in references:
        yield from _walk_references(checkout, reference, seen)
    if data is None or not _declares_no_files(data):
        yield root, bool(references)


def _extended_config(config: Path, spec: str) -> Path | None:
    """The file an `extends` entry names, found as TypeScript finds a relative
    path or a config under node_modules by its path; None otherwise."""
    if spec.startswith(".") or os.path.isabs(spec):
        path = Path(os.path.normpath(os.path.join(config.parent, spec)))
        candidates = [path, path.with_name(path.name + ".json")]
    else:
        candidates = []
        for parent in (config.parent, *config.parent.parents):
            base = parent / "node_modules" / spec
            candidates += [base, base.with_name(base.name + ".json"), base / "tsconfig.json"]
    return next((path for path in candidates if path.is_file()), None)


def _files_stay_in(config: Path, directory: Path, seen: set[Path] | None = None) -> bool:
    """Whether every `files` and `include` entry of `config` and the configs it
    extends lies in `directory`, so every document the project emits does.
    False when an extended config cannot be found or read."""
    seen = set() if seen is None else seen
    if config in seen:
        return True
    seen.add(config)
    try:
        data = load_tsconfig(config)
    except (OSError, ValueError):
        return False
    for entry in [*(data.get("files") or []), *(data.get("include") or [])]:
        if not isinstance(entry, str):
            return False
        if entry.lower().startswith(_CONFIG_DIR):
            entry = str(directory) + entry[len(_CONFIG_DIR) :]
        fixed = _GLOB_CHARS.split(entry, maxsplit=1)[0]
        path = os.path.normpath(os.path.join(config.parent, fixed))
        if path != str(directory) and not path.startswith(str(directory) + os.sep):
            return False
    extends = data.get("extends") or []
    for spec in [extends] if isinstance(extends, str) else extends:
        base = _extended_config(config, spec) if isinstance(spec, str) else None
        if base is None or not _files_stay_in(base, directory, seen):
            return False
    return True


def scope_specificity(project: str) -> int:
    """Longer directory scopes win. The root scope '.' has length 1, which
    would otherwise tie a one-character member directory such as 'a'."""
    scope = project_scope(project)
    return 0 if scope in (".", "") else len(scope)


def _merge_can_keep(checkout: Path, config: Path, member: str, known: list[str]) -> bool:
    """Whether the merge can keep, for `member`, a document `config`'s project
    emits. When all of them lie in the project's directory, it cannot if that
    directory is outside the member's scope, or inside a known member more
    specific than `member`: that member owns every one of them."""
    if not config.is_relative_to(checkout) or not _files_stay_in(config, config.parent):
        return True
    directory = posix_path(str(config.parent.relative_to(checkout))) or "."
    scope = project_scope(member)
    if not project_owns(member, directory) and not project_owns(directory, scope):
        return False
    return not any(
        project_owns(other, directory) and scope_specificity(other) > scope_specificity(member)
        for other in known
    )


def plan_project_runs(
    checkout: Path, targets: list[str], known: list[str] | None = None
) -> tuple[list[ProjectRun], list[tuple[int, str]]]:
    """Runs for each project in the targets' reference closures, and the merge
    order: (run index, member) for every project each member's own process
    would have indexed, in that order, so the merge keeps the same documents.
    A pair whose documents the merge would drop is left out, and a project
    left with no pair does not run. `known` is the full member set the merge
    assigns ownership over (default: the targets).

    A run is `exclusive` when it is a member's own project and the pairs name
    that member alone. A member whose tsconfig references a sibling still runs
    alone: the generated config drops the reference, and the sibling's documents
    belong to the sibling's own run, so a failure here is that member's.

    `references` is the one tsconfig field `extends` does not inherit, so the
    generated config indexes the same files with the same options. A project
    outside the checkout, or a jsconfig.json (scip-typescript adds compiler
    options by that file name), runs as it is and still follows its references.
    """
    checkout = Path(os.path.abspath(checkout))
    known = targets if known is None else known
    member_of = {_indexer_config(checkout, target): target for target in targets}
    runs: list[ProjectRun] = []
    own_config: list[bool] = []
    run_of: dict[Path, int] = {}
    merge: list[tuple[int, str]] = []
    for target in targets:
        for root, has_references in _walk_references(checkout, target, set()):
            config = _indexer_config(checkout, root)
            if not _merge_can_keep(checkout, config, target, known):
                continue
            if config not in run_of:
                run_of[config] = len(runs)
                target_of_run = member_of.get(config, root)
                run = _project_run(checkout, target_of_run, config, has_references)
                # Only a member without references ran alone before: an empty one failed then too.
                runs.append(run._replace(own=config in member_of and not run.drop_references))
                own_config.append(config in member_of)
            merge.append((run_of[config], target))
    readers: dict[int, set[str]] = {}
    for index, member in merge:
        readers.setdefault(index, set()).add(member)
    # A member's own project read by its own merge alone is nobody else's to lose.
    for index, own_project in enumerate(own_config):
        runs[index] = runs[index]._replace(
            exclusive=own_project and len(readers.get(index, ())) == 1
        )
    return runs, merge


def _project_run(checkout: Path, target: str, config: Path, has_references: bool) -> ProjectRun:
    drop = has_references and config.name != "jsconfig.json" and config.is_relative_to(checkout)
    return ProjectRun(target, config, drop)


def _write_without_references(config: Path) -> Path:
    """Create a config that extends `config`, beside it under a fresh name: a
    file already in the tree is never overwritten, and the harness removes only
    the file created here."""
    fd, name = tempfile.mkstemp(
        prefix=NO_REFERENCES_PREFIX, suffix=f".{config.name}", dir=config.parent
    )
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:  # a created file must not outlive the attempt
        # fdopen that fails leaves the descriptor unowned; once it returns, the file
        # object closes it.
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    try:
        with handle:
            handle.write(json.dumps({"extends": f"./{config.name}"}) + "\n")
    except BaseException:  # a created file must not outlive the attempt
        # The caller removes only the paths this helper returned, so a partial file
        # goes here.
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def write_plan(
    checkout: Path, targets: list[str], known: list[str] | None = None
) -> list[tuple[str, ...]]:
    """Write the generated configs and return the plan as records of fields:
    `("config", path)` for each file written, `("index", run, target, own, exclusive)`
    for each run (own is 1 for a member that ran alone before, whose empty run still
    fails the pass; exclusive is 1 for a member's own project no other member's merge
    reads, whose failure is that member's alone) and `("merge", run, member)` in merge
    order.

    A field is a path — a member directory or a generated config — so the caller writes
    them NUL-terminated: a tab or a newline in a directory's name is a byte of the path,
    not a field break, and a tab-separated plan cut `packages/li<TAB>b` at the tab."""
    checkout = Path(os.path.abspath(checkout))
    runs, merge = plan_project_runs(checkout, targets, known)
    records: list[tuple[str, ...]] = []
    index: list[tuple[str, ...]] = []
    written: list[Path] = []
    try:
        for i, run in enumerate(runs):
            target = run.target
            if run.drop_references:
                generated = _write_without_references(run.config)
                written.append(generated)
                records.append(("config", str(generated)))
                target = str(generated.relative_to(checkout))
            index.append(("index", str(i), target, str(int(run.own)), str(int(run.exclusive))))
    except BaseException:
        # The caller learns of a config only from the returned plan: remove those written so far.
        for path in written:
            path.unlink(missing_ok=True)
        raise
    records.extend(index)
    records.extend(("merge", str(i), member) for i, member in merge)
    return records


def posix_path(path: str) -> str:
    """Normalize slashes and a `./` prefix; keep a leading hidden-directory dot."""
    path = path.replace("\\", "/")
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
        parent = str(Path(path).parent)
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


def select_projects_for_delta(projects: list[str], changed_paths: list[str]) -> list[str]:
    """Projects to index for this window. Shared config/lockfile changes keep
    the full set. A TypeScript path that no named project owns keeps the full
    set when the window also selects a project or changes a manifest or
    lockfile, and selects none when the window holds nothing else: the merge
    would drop it from every member's index.

    A non-TypeScript, non-config change inside a member (a README, for
    example) does not select that member.
    """
    if not projects:
        return []
    if any(is_shared_change(path) for path in changed_paths):
        return list(projects)
    selected = [
        project
        for project in projects
        if any(project_owns(project, path) and is_index_trigger(path) for path in changed_paths)
    ]
    unowned_ts = [
        path
        for path in changed_paths
        if is_typescript_path(path) and not any(project_owns(project, path) for project in projects)
    ]
    if unowned_ts and (selected or any(is_project_config_change(path) for path in changed_paths)):
        # The converter reads definition kinds from the members it is given, so a
        # narrower set would write fewer `calls` edges for the owned files than the
        # full set does; an unowned manifest rebuilds every member, as before.
        return list(projects)
    return selected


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    discover = sub.add_parser("discover", help="print umbrella member directories")
    discover.add_argument("checkout", type=Path)

    filt = sub.add_parser("filter", help="narrow projects to the delta's changed paths")
    filt.add_argument("--changed-file-list", type=Path)
    filt.add_argument("--deleted-file-list", type=Path)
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
    plan.add_argument(
        "--known-project",
        action="append",
        default=[],
        help="full member set the merge assigns ownership over (default: the targets)",
    )
    plan.add_argument("targets", nargs="*")

    config = sub.add_parser(
        "has-config",
        help="exit 0 if the window contains a package manifest, lockfile, or tsconfig",
    )
    config.add_argument("--changed-file-list", type=Path)
    config.add_argument("--deleted-file-list", type=Path)

    args = parser.parse_args(argv)
    if args.cmd == "discover":
        projects = discover_umbrella_projects(args.checkout)
    elif args.cmd == "plan":
        # The plan's fields are NUL-terminated: see `write_plan`.
        for record in write_plan(args.checkout, list(args.targets), args.known_project or None):
            for field in record:
                sys.stdout.buffer.write(os.fsencode(field) + b"\0")
        return 0
    elif args.cmd == "has-shared":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_shared_change(path) for path in changed) else 1
    elif args.cmd == "has-config":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_project_config_change(path) for path in changed) else 1
    else:
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        projects = select_projects_for_delta(list(args.projects), changed)
    # One NUL-terminated path per record: a member directory is a path, so a space, a
    # tab or a newline in it is a byte of the name, not a record break. The shell loads
    # the list with `mapfile -t -d ''`.
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
