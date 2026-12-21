"""Projects and file ownership as the TypeScript compiler's file lists give them.

These run the real compiler through `tsconfig_files.mjs`; a tree without node or
the `typescript` package skips them (`ts_compiler`). Nothing here is a
hand-written compiler answer.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"
_VENDOR = _HARNESS / "vendor"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, _HARNESS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PROJECTS = _load("scip_ts_projects")
_MERGE = _load("scip_merge_indexes")


def _repo(root: Path, files: dict[str, Any]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)


def _discover(root: Path) -> list[str]:
    return _PROJECTS.discover_umbrella_projects(root)


@pytest.mark.usefixtures("ts_compiler")
def test_projects_are_found_under_include_and_under_references(tmp_path: Path) -> None:
    """A root that reaches its sources through `include` has the
    member configs beneath it as its projects, as one that references them has."""
    by_include = tmp_path / "include"
    _repo(
        by_include,
        {
            "tsconfig.json": {"files": [], "include": ["packages/*/src"]},
            "packages/a/tsconfig.json": {"include": ["src"]},
            "packages/a/src/a.ts": "export const a = 1;\n",
            "packages/b/tsconfig.json": {"include": ["src"]},
            "packages/b/src/b.ts": "export const b = 1;\n",
        },
    )
    # the root's own files are the residual member, empty here
    assert _discover(by_include) == ["packages/a", "packages/b", "."]

    by_reference = tmp_path / "references"
    _repo(
        by_reference,
        {
            "tsconfig.json": {"files": [], "references": [{"path": "a"}, {"path": "b"}]},
            "a/tsconfig.json": {"include": ["*.ts"]},
            "a/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": {"include": ["*.ts"]},
            "b/b.ts": "export const b = 1;\n",
        },
    )
    assert _discover(by_reference) == ["a", "b"]


def _documents(path: Path) -> dict[str, str]:
    sys.path.insert(0, str(_VENDOR))
    try:
        import scip_pb2
    finally:
        sys.path.remove(str(_VENDOR))
    index = scip_pb2.Index()
    index.ParseFromString(path.read_bytes())
    return {doc.relative_path: doc.text for doc in index.documents}


def _merge_runs(root: Path, targets: list[str], known: list[str], tmp: Path) -> dict[str, str]:
    """What the merge keeps when each target's indexer emitted the files its
    compiler list holds, tagged with the target that emitted them."""
    tmp.mkdir()
    tree = _PROJECTS.load_tree(root)
    sys.path.insert(0, str(_VENDOR))
    try:
        import scip_pb2
    finally:
        sys.path.remove(str(_VENDOR))
    parts = []
    for target in targets:
        index = scip_pb2.Index()
        index.metadata.project_root = "file:///repo"
        for name in tree.entry(_PROJECTS._member_config(target, root))["fileNames"]:
            doc = index.documents.add()
            doc.relative_path = name
            doc.text = target
        part = tmp / f"{len(parts)}.scip"
        part.write_bytes(index.SerializeToString())
        parts.append(part)
    out = tmp / "merged.scip"
    _MERGE.merge_indexes(parts, out, targets, known, None, root, tree)
    return _documents(out)


@pytest.mark.usefixtures("ts_compiler")
def test_a_file_outside_every_directory_is_kept_by_its_owner_and_reindexed_when_it_changes(
    tmp_path: Path,
) -> None:
    """`a` compiles `shared/x.ts`, which lies in no project's directory. The merge keeps its document from `a` whether or not `b` ran,
    and a change to it reindexes `a`, which the directory rule alone does not."""
    _repo(
        tmp_path / "repo",
        {
            "tsconfig.json": {"files": [], "references": [{"path": "a"}, {"path": "b"}]},
            "a/tsconfig.json": {"files": ["a.ts", "../shared/x.ts"]},
            "a/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": {"files": ["b.ts"]},
            "b/b.ts": "export const b = 1;\n",
            "shared/x.ts": "export const x = 1;\n",
        },
    )
    repo = tmp_path / "repo"
    members = _discover(repo)
    assert members == ["a", "b"]
    changed = ["shared/x.ts"]
    # the rule looks at directories, and no directory holds the file
    assert _PROJECTS.select_projects_for_delta(members, changed) == []
    changed_list = tmp_path / "changed"
    changed_list.write_bytes(b"shared/x.ts\0")
    proc = subprocess.run(
        [sys.executable, str(_HARNESS / "scip_ts_projects.py"), "filter"]
        + ["--changed-file-list", str(changed_list), "--checkout", str(repo), "--", *members],
        env={**os.environ},
        check=True,
        capture_output=True,
    )
    assert proc.stdout == b"a\0"
    # a full run and a run of `a` alone write the same rows for `a`
    full = _merge_runs(repo, members, members, tmp_path / "full")
    only_a = _merge_runs(repo, ["a"], members, tmp_path / "delta")
    assert full == {"a/a.ts": "a", "shared/x.ts": "a", "b/b.ts": "b"}
    assert only_a == {"a/a.ts": "a", "shared/x.ts": "a"}


def _delta_members(repo: Path, members: list[str], changed: list[str], tmp: Path) -> list[str]:
    """The members a delta over the changed files indexes again."""
    tmp.mkdir()
    changed_list = tmp / "changed"
    changed_list.write_bytes("".join(f"{path}\0" for path in changed).encode())
    proc = subprocess.run(
        [sys.executable, str(_HARNESS / "scip_ts_projects.py"), "filter"]
        + ["--changed-file-list", str(changed_list), "--checkout", str(repo), "--", *members],
        env={**os.environ},
        check=True,
        capture_output=True,
    )
    return [member for member in proc.stdout.decode().split("\0") if member]


@pytest.mark.usefixtures("ts_compiler")
@pytest.mark.parametrize("by", ["include", "references"])
def test_a_delta_indexes_the_member_a_full_pass_keeps_a_file_from(tmp_path: Path, by: str) -> None:
    """The merge keeps a file from the project that owns it, wherever the file lies, and a
    delta indexes that project again: `app` compiles `shared/x.ts` outside every member
    directory and `lib/x.ts` inside `lib`'s, beside a root that lists neither."""
    root = (
        {"files": [], "include": ["app/a.ts", "lib/b.ts"]}
        if by == "include"
        else {"files": [], "references": [{"path": "app"}, {"path": "lib"}]}
    )
    repo = tmp_path / "repo"
    _repo(
        repo,
        {
            "tsconfig.json": root,
            "app/tsconfig.json": {"files": ["a.ts", "../shared/x.ts", "../lib/x.ts"]},
            "app/a.ts": "export const a = 1;\n",
            "lib/tsconfig.json": {"files": ["b.ts"]},
            "lib/b.ts": "export const b = 1;\n",
            "lib/x.ts": "export const lx = 1;\n",
            "shared/x.ts": "export const x = 1;\n",
        },
    )
    members = _discover(repo)
    full = _merge_runs(repo, members, members, tmp_path / "full")
    for n, changed in enumerate(["shared/x.ts", "lib/x.ts"]):
        assert full[changed] == "app"
        assert "app" in _delta_members(repo, members, [changed], tmp_path / f"delta{n}")


def _planned_merge(root: Path, targets: list[str], known: list[str], tmp: Path) -> dict[str, str]:
    """What the merge keeps for the plan of `targets`: each run emits the files its project
    lists (a residual run, its own), tagged with the project that emitted them."""
    tmp.mkdir()
    tree = _PROJECTS.load_tree(root)
    runs, merge = _PROJECTS.plan_project_runs(root, targets, known, tree)
    sys.path.insert(0, str(_VENDOR))
    try:
        import scip_pb2
    finally:
        sys.path.remove(str(_VENDOR))
    parts = []
    for run_index, _member in merge:
        run = runs[run_index]
        entry = tree.entry(_PROJECTS._checkout_rel(root, run.config))
        index = scip_pb2.Index()
        index.metadata.project_root = "file:///repo"
        for name in run.residual_files if run.residual_files is not None else entry["fileNames"]:
            doc = index.documents.add()
            doc.relative_path = name
            doc.text = run.emitter
        part = tmp / f"{len(parts)}.scip"
        part.write_bytes(index.SerializeToString())
        parts.append(part)
    out = tmp / "merged.scip"
    _MERGE.merge_indexes(
        parts,
        out,
        [member for _i, member in merge],
        known,
        [runs[i].emitter for i, _member in merge],
        root,
        tree,
    )
    return _documents(out)


_X = "export const x = 1;\n"
_KEPT_FILES = {
    # a reference no member names, whose files only a member's closure reaches
    "a reference of a member": {
        "tsconfig.json": {"files": [], "references": [{"path": "app"}]},
        "app/tsconfig.json": {"files": ["a.ts"], "references": [{"path": "../lib"}]},
        "app/a.ts": _X,
        "lib/tsconfig.json": {"files": ["b.ts"]},
        "lib/b.ts": _X,
    },
    "a reference two levels deep": {
        "tsconfig.json": {"files": [], "references": [{"path": "app"}]},
        "app/tsconfig.json": {"files": ["a.ts"], "references": [{"path": "../mid"}]},
        "app/a.ts": _X,
        "mid/tsconfig.json": {"files": ["m.ts"], "references": [{"path": "../lib"}]},
        "mid/m.ts": _X,
        "lib/tsconfig.json": {"files": ["b.ts", "../shared/s.ts"]},
        "lib/b.ts": _X,
        "shared/s.ts": _X,
    },
    "one reference of two members": {
        "tsconfig.json": {"files": [], "references": [{"path": "a"}, {"path": "b"}]},
        "a/tsconfig.json": {"files": ["a.ts"], "references": [{"path": "../lib"}]},
        "a/a.ts": _X,
        "b/tsconfig.json": {"files": ["b.ts"], "references": [{"path": "../lib"}]},
        "b/b.ts": _X,
        "lib/tsconfig.json": {"files": ["l.ts"]},
        "lib/l.ts": _X,
    },
    "a reference cycle": {
        "tsconfig.json": {"files": [], "references": [{"path": "a"}]},
        "a/tsconfig.json": {"files": ["a.ts"], "references": [{"path": "../b"}]},
        "a/a.ts": _X,
        "b/tsconfig.json": {"files": ["b.ts"], "references": [{"path": "../a"}]},
        "b/b.ts": _X,
    },
    "a file two members list": {
        "tsconfig.json": {"files": [], "references": [{"path": "a"}, {"path": "b"}]},
        "a/tsconfig.json": {"files": ["a.ts", "../shared/s.ts"]},
        "a/a.ts": _X,
        "b/tsconfig.json": {"files": ["b.ts", "../shared/s.ts"]},
        "b/b.ts": _X,
        "shared/s.ts": _X,
    },
    "a file outside every directory": {
        "tsconfig.json": {"files": [], "include": ["app/a.ts", "lib/b.ts"]},
        "app/tsconfig.json": {"files": ["a.ts", "../shared/x.ts", "../lib/x.ts"]},
        "app/a.ts": _X,
        "lib/tsconfig.json": {"files": ["b.ts"]},
        "lib/b.ts": _X,
        "lib/x.ts": _X,
        "shared/x.ts": _X,
    },
}


@pytest.mark.usefixtures("ts_compiler")
@pytest.mark.parametrize("shape", sorted(_KEPT_FILES))
def test_a_delta_on_a_file_a_full_pass_keeps_indexes_the_member_it_is_kept_from(
    tmp_path: Path, shape: str
) -> None:
    """For every file the merge of a full pass keeps, a delta over that file alone selects a
    member whose runs emit it, and the merged result of the delta holds the document the
    full pass holds."""
    repo = tmp_path / "repo"
    _repo(repo, _KEPT_FILES[shape])
    members = _discover(repo)
    full = _planned_merge(repo, members, members, tmp_path / "full")
    sources = sorted(name for name in full if name.endswith(".ts"))
    assert sources, full
    for n, changed in enumerate(sources):
        delta = _delta_members(repo, members, [changed], tmp_path / f"delta{n}")
        assert delta, (changed, members)
        merged = _planned_merge(repo, delta, members, tmp_path / f"merged{n}")
        assert merged.get(changed) == full[changed], (changed, delta, merged, full)


@pytest.mark.usefixtures("ts_compiler")
def test_two_configs_of_one_directory_are_two_projects(tmp_path: Path) -> None:
    """A tracked `tsconfig.scip.json` beside a `tsconfig.json` keeps its own files."""
    _repo(
        tmp_path / "repo",
        {
            "tsconfig.json": {
                "files": [],
                "references": [{"path": "app"}, {"path": "app/tsconfig.scip.json"}],
            },
            "app/tsconfig.json": {"files": ["a.ts"]},
            "app/a.ts": "export const a = 1;\n",
            "app/tsconfig.scip.json": {"files": ["b.ts"]},
            "app/b.ts": "export const b = 1;\n",
        },
    )
    members = _discover(tmp_path / "repo")
    assert members == ["app", "app/tsconfig.scip.json"]
    assert _merge_runs(tmp_path / "repo", members, members, tmp_path / "full") == {
        "app/a.ts": "app",
        "app/b.ts": "app/tsconfig.scip.json",
    }


@pytest.mark.usefixtures("ts_compiler")
def test_a_failed_project_keeps_the_rows_of_its_files_outside_its_directory(
    tmp_path: Path,
) -> None:
    """`a` failed: its files are listed as skipped, `shared/x.ts` with them, so a full
    pass leaves their rows; a file no project holds is not."""
    repo = tmp_path / "repo"
    _repo(
        repo,
        {
            "tsconfig.json": {"files": [], "references": [{"path": "a"}, {"path": "b"}]},
            "a/tsconfig.json": {"files": ["a.ts", "../shared/x.ts"]},
            "a/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": {"files": ["b.ts"]},
            "b/b.ts": "export const b = 1;\n",
            "shared/x.ts": "export const x = 1;\n",
            "shared/unused.ts": "export const u = 1;\n",
        },
    )
    owner_of = _PROJECTS.ownership_of(_PROJECTS.load_tree(repo), repo, ["a", "b"])
    paths = ["a/a.ts", "b/b.ts", "shared/unused.ts", "shared/x.ts"]
    assert _MERGE.owned_by(paths, ["a"], ["a", "b"], {b"b/b.ts"}, owner_of) == [
        "a/a.ts",
        "shared/x.ts",
    ]


@pytest.mark.usefixtures("ts_compiler")
def test_a_failed_config_skips_only_its_own_files_beside_a_config_of_its_directory(
    tmp_path: Path,
) -> None:
    """`app/tsconfig.json` and a tracked `app/tsconfig.scip.json` are two projects, each
    compiling a file outside the directory: the failure of one skips its files, not the
    other's."""
    repo = tmp_path / "repo"
    _repo(
        repo,
        {
            "tsconfig.json": {
                "files": [],
                "references": [{"path": "app"}, {"path": "app/tsconfig.scip.json"}],
            },
            "app/tsconfig.json": {"files": ["a.ts", "../shared/x.ts"]},
            "app/a.ts": "export const a = 1;\n",
            "app/tsconfig.scip.json": {"files": ["b.ts", "../shared/y.ts"]},
            "app/b.ts": "export const b = 1;\n",
            "shared/x.ts": "export const x = 1;\n",
            "shared/y.ts": "export const y = 1;\n",
        },
    )
    known = ["app", "app/tsconfig.scip.json"]
    owner_of = _PROJECTS.ownership_of(_PROJECTS.load_tree(repo), repo, known)
    paths = ["app/a.ts", "app/b.ts", "shared/x.ts", "shared/y.ts"]
    scip = "app/tsconfig.scip.json"
    # the failed one's sibling indexed its directory's files, and none of the others
    assert _MERGE.owned_by(paths, ["app"], known, {b"app/b.ts"}, owner_of) == [
        "app/a.ts",
        "shared/x.ts",
    ]
    assert _MERGE.owned_by(paths, [scip], known, {b"app/a.ts"}, owner_of) == [
        "app/b.ts",
        "shared/y.ts",
    ]


def test_a_pass_that_cannot_read_the_compiler_stops_with_a_message(tmp_path: Path) -> None:
    _repo(tmp_path, {"tsconfig.json": {"include": ["*.ts"]}, "a.ts": "export const a = 1;\n"})
    proc = subprocess.run(
        [sys.executable, str(_HARNESS / "scip_ts_projects.py"), "discover", str(tmp_path)],
        env={**os.environ, "SCIP_TS_NODE": str(tmp_path / "no-node")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "cannot read the TypeScript projects" in proc.stderr
    assert proc.stdout == ""
