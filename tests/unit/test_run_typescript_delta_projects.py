"""run_typescript_delta.sh with SCIP_TS_PROJECTS indexes each named project through its
own tsconfig, or through an untracked tsconfig.scip.json (plus a package.json stub when
the directory has none) that reads its JavaScript, and leaves the tree as it found it.
A named or discovered project directory with no file tracked by the repository or one of
its submodules is skipped, and a checkout git cannot read stops the pass.
scip-typescript and the converter are stubs; git runs for real."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

# The harness reads the project file lists with the TypeScript compiler.
pytestmark = pytest.mark.usefixtures("ts_compiler")

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_typescript_delta.sh"
)

_FAKE_SCIP = """#!/usr/bin/env bash
{
  printf 'run'
  for a in "$@"; do printf '\t%s' "$a"; done
  printf '\n'
} >>"$CALLS"
for f in plug/tsconfig.scip.json plug/package.json lib/tsconfig.scip.json lib/package.json; do
  [[ -f "$f" ]] && echo "present $f $(head -c 40 "$f")" >>"$CALLS"
done
while [[ $# -gt 0 ]]; do [[ "$1" == "--output" ]] && : >"$2"; shift; done
"""

_FAKE_PYTHON = """#!/usr/bin/env bash
case "${1-}" in
  *scip_merge_indexes.py|*scip_ts_projects.py) exec "$REAL_PYTHON" "$@" ;;
esac
while [[ $# -gt 0 ]]; do [[ "$1" == "--dry-run" ]] && echo '{}' >"$2"; shift; done
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _harness_env(tmp_path: Path, projects: str | None) -> tuple[dict[str, str], Path]:
    """The harness's environment with stub binaries, and the file the stub indexer logs to."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("scip-typescript", _FAKE_SCIP), ("python", _FAKE_PYTHON)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        **os.environ,
        "CALLS": str(calls),
        "DELTA_OUT": str(tmp_path / "delta.json"),
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": shutil.which("python3") or "python3",
        "SCIP_TYPESCRIPT": str(bin_dir / "scip-typescript"),
    }
    if projects is not None:
        env["SCIP_TS_PROJECTS"] = projects
    return env, calls


def test_named_projects_are_indexed_through_their_own_or_a_generated_tsconfig(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    for rel, text in {
        "app/tsconfig.json": "{}",
        "app/src/a.ts": "export const a = 1;\n",
        "plug/bin/x.mjs": "export function x() {}\n",
        "lib/package.json": '{"name": "lib"}',
        "lib/y.js": "module.exports = 1;\n",
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    # A project the commit removed, kept on disk by a stub an earlier pass left.
    (repo / "gone").mkdir()
    (repo / "gone/package.json").write_text('{"name": "scip-gone"}')
    env, calls = _harness_env(tmp_path, "app plug lib missing gone")
    subprocess.run(
        ["bash", str(_SCRIPT), str(repo), "--full", head],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    log = calls.read_text().splitlines()
    runs = [line.split("\t")[1:] for line in log if line.startswith("run")]
    targets = []
    for run in runs:
        assert run[0] == "index"
        assert run[2] == "--output"
        targets.append(run[1])
        assert "--infer-tsconfig" not in run, "inference writes a tsconfig.json into the tree"
    assert targets == ["app", "plug/tsconfig.scip.json", "lib/tsconfig.scip.json"]
    present = {line.split()[1]: line for line in log if line.startswith("present ")}
    assert set(present) == {
        "plug/tsconfig.scip.json",
        "plug/package.json",
        "lib/tsconfig.scip.json",
        "lib/package.json",
    }
    assert '"scip-plug"' in present["plug/package.json"]
    assert '"lib"' in present["lib/package.json"], "an existing package.json is kept as it is"
    assert _git(repo, "status", "--porcelain") == "?? gone/", "generated files are removed on exit"
    assert (repo / "lib/package.json").read_text() == '{"name": "lib"}'


def test_an_umbrella_member_with_no_tracked_file_is_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    root = {"files": [], "references": [{"path": "app"}, {"path": "gone"}]}
    for rel, text in {
        "tsconfig.json": json.dumps(root),
        "app/tsconfig.json": "{}",
        "app/src/a.ts": "export const a = 1;\n",
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    # The member the root still references was removed; a stub keeps its directory.
    (repo / "gone").mkdir()
    (repo / "gone/package.json").write_text('{"name": "scip-gone"}')
    env, calls = _harness_env(tmp_path, None)
    result = subprocess.run(
        ["bash", str(_SCRIPT), str(repo), "--full", head], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "project gone has no tracked file" in result.stderr
    runs = [line.split("\t") for line in calls.read_text().splitlines() if line.startswith("run")]
    assert [run[2] for run in runs] == ["app"]


def test_a_project_inside_a_submodule_is_indexed(tmp_path: Path) -> None:
    """A project's files tracked by a submodule count as tracked."""
    sub = tmp_path / "sub"
    (sub / "inner").mkdir(parents=True)
    (sub / "inner/a.ts").write_text("export const a = 1;\n")
    _git(tmp_path, "init", "-q", str(sub))
    _git(sub, "add", "-A")
    _git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "sub")
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    env, calls = _harness_env(tmp_path, "sub/inner")
    result = subprocess.run(
        ["bash", str(_SCRIPT), str(repo), "--full", head], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    runs = [line.split("\t") for line in calls.read_text().splitlines() if line.startswith("run")]
    assert [run[2] for run in runs] == ["sub/inner/tsconfig.scip.json"]


def test_a_checkout_git_cannot_read_stops_the_pass(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "app").mkdir(parents=True)
    (tree / "app/a.ts").write_text("export const a = 1;\n")
    env, calls = _harness_env(tmp_path, "app")
    env["GIT_CEILING_DIRECTORIES"] = str(tmp_path)
    result = subprocess.run(
        ["bash", str(_SCRIPT), str(tree), "--full", "0" * 40],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 128, result.stderr
    assert "not a git repository" in result.stderr
    assert not calls.exists(), "the indexer never runs"
