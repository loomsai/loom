"""run_typescript_delta.sh expands an umbrella root and indexes only the
projects touched by a delta. scip-typescript and the converter are stubs."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_typescript_delta.sh"
)

# Discovery, plan and merge read project file lists with the TypeScript compiler.
pytestmark = pytest.mark.usefixtures("ts_compiler")

_FAKE_SCIP = """#!/usr/bin/env bash
{
  printf 'run'
  for a in "$@"; do printf '\\t%s' "$a"; done
  printf '\\n'
} >>"$CALLS"
# The member tsconfig the indexer reads, one line per target.
for a in "$@"; do
  if [[ -f "$a/tsconfig.json" ]]; then
    printf '%s\\t%s\\n' "$a" "$(tr -d '\\n' <"$a/tsconfig.json")" >>"$CALLS.tsconfig"
  elif [[ "$a" == *.json && -f "$a" ]]; then
    # A member named by its config file, and the package tsconfig.json beside it.
    for c in "$a" "${a%/*}/tsconfig.json"; do
      [[ -f "$c" ]] && printf '%s\\t%s\\n' "$c" "$(tr -d '\\n' <"$c")" >>"$CALLS.tsconfig"
    done
  fi
  if [[ -n "${FAIL_TARGET:-}" && "$a" == "$FAIL_TARGET" ]]; then
    echo "error TS5023: Unknown compiler option" >&2
    exit "${FAIL_RC:-1}"
  fi
done
while [[ $# -gt 0 ]]; do [[ "$1" == "--output" ]] && : >"$2"; shift; done
"""

_FAKE_PYTHON = """#!/usr/bin/env bash
# Forward discover/filter/merge/paths/utf8 to the real helpers; stub only the converter.
case "${1-}" in
  *scip_ts_projects.py|*scip_merge_indexes.py|*scip_ts_paths.py|*utf8_paths.py) exec "$REAL_PYTHON" "$@" ;;
  *scip_to_delta.py) [[ -n "${REAL_CONVERT:-}" ]] && exec "$REAL_PYTHON" "$@" ;;
esac
{
  printf 'convert'
  for a in "$@"; do printf '\\t%s' "$a"; done
  printf '\\n'
} >>"$CALLS"
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [[ "${args[i]}" == --failed-files ]]; then
    f="${args[i + 1]}"
    # A name holding a tab or a newline rides the list NUL-separated, one entry, as
    # the merge writes it; a plain list stays newline-separated. Read either shape,
    # as the converter's `_path_list` reads it.
    if [[ $(wc -c <"$f") -ne $(tr -d '\\000' <"$f" | wc -c) ]]; then
      while IFS= read -r -d '' p; do printf 'failed\\t%s\\n' "${p//$'\\n'/\\\\n}" >>"$CALLS"; done <"$f"
    else
      while IFS= read -r p; do printf 'failed\\t%s\\n' "$p" >>"$CALLS"; done <"$f"
    fi
  fi
done
while [[ $# -gt 0 ]]; do
  [[ "$1" == "--dry-run" ]] && echo '{}' >"$2"
  [[ "$1" == "--index" && -n "${MERGED-}" ]] && cp "$2" "$MERGED"
  shift
done
"""

# Indexes like scip-typescript 0.4.0: each target, after the projects it
# references (depth first, each argument once per process), writes one
# document per project and logs the tsconfig of every project it indexes.
_FAKE_SCIP_INDEXING = """#!/usr/bin/env bash
{
  printf 'run'
  for a in "$@"; do printf '\\t%s' "$a"; done
  printf '\\n'
} >>"$CALLS"
if [[ -n "${KILL_PROJECT-}" && "$2" == *"$KILL_PROJECT"* ]]; then
  echo "error: no files got indexed. To fix this problem, make sure that the TypeScript projects"
  exit 137
fi
if [[ -n "${BROKEN_PROJECT-}" && "$2" == *"$BROKEN_PROJECT"* ]]; then
  # A tsconfig that fails to load: the diagnostics go to stdout, then the same report.
  echo "error TS5023: Unknown compiler option 'bogusOption'."
  echo
  echo "error: no files got indexed. To fix this problem, make sure that the TypeScript projects"
  exit 1
fi
exec "$REAL_PYTHON" "$SCIP_WRITER" "$@"
"""

_SCIP_WRITER = """
import json, os, sys
sys.path.insert(0, os.environ["SCIP_VENDOR"])
import scip_pb2

args = sys.argv[2:]
out = args[args.index("--output") + 1]
targets = [a for a in args[: args.index("--output")] if not a.startswith("-")]
index = scip_pb2.Index()
seen = set()

def walk(root):
    if root in seen:
        return
    seen.add(root)
    path = os.path.abspath(root)
    config = os.path.join(path, "tsconfig.json") if os.path.isdir(path) else path
    data = json.load(open(config))
    for ref in data.get("references", []):
        walk(os.path.normpath(os.path.join(os.path.dirname(config), ref["path"])))
    if data.get("files") == [] or any("nothing" in i for i in data.get("include", [])):
        return
    with open(os.environ["INDEXED"], "a") as log:
        log.write(os.path.relpath(config) + "\\n")
    doc = index.documents.add()
    doc.relative_path = os.path.relpath(os.path.dirname(config)) + "/indexed.ts"

for target in targets:
    walk(target)
if not index.documents:
    # 0.4.0: a process that indexed no document exits 1 and deletes its output.
    print(
        "error: no files got indexed. To fix this problem, make sure that the TypeScript"
        f" projects {json.dumps(targets)} contain input files or reference other projects."
    )
    sys.exit(1)
open(out, "wb").write(index.SerializeToString())
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _run(
    tmp_path: Path,
    repo: Path,
    base: str,
    head: str,
    extra_env: dict[str, str] | None = None,
    scip: str = _FAKE_SCIP,
) -> str:
    proc, log = _run_status(tmp_path, repo, base, head, extra_env, scip=scip)
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, proc.args, output=proc.stdout, stderr=proc.stderr
        )
    return log


def _run_status(
    tmp_path: Path,
    repo: Path,
    base: str,
    head: str,
    extra_env: dict[str, str] | None = None,
    scip: str = _FAKE_SCIP,
) -> tuple[subprocess.CompletedProcess[str], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    calls.unlink(missing_ok=True)
    Path(f"{calls}.tsconfig").unlink(missing_ok=True)
    for name, body in (("scip-typescript", scip), ("python", _FAKE_PYTHON)):
        dest = bin_dir / name
        dest.write_text(body)
        dest.chmod(0o755)
    import shutil

    # The wrapper must call the real helper; record its path.
    env = {
        **os.environ,
        "CALLS": str(calls),
        "DELTA_OUT": str(tmp_path / "delta.json"),
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": shutil.which("python3") or "python3",
        "SCIP_TYPESCRIPT": str(bin_dir / "scip-typescript"),
        **(extra_env or {}),
    }
    # Don't leak a parent SCIP_TS_PROJECTS into the test.
    env.pop("SCIP_TS_PROJECTS", None)
    env.pop("SCIP_STOP_ON_FAILED_DOCUMENT", None)
    env.pop("SCIP_TS_PATHS", None)
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(_SCRIPT), str(repo), base, head],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    return proc, calls.read_text() if calls.exists() else ""


def _runs(log: str) -> list[list[str]]:
    """Indexer invocations, each a list of argv (tabs, so a path may contain a space)."""
    runs = []
    for line in log.splitlines():
        if line.startswith("run"):
            runs.append(line.split("\t")[1:])
    return runs


def _targets(runs: list[list[str]]) -> list[str]:
    out = []
    for run in runs:
        assert run[0] == "index"
        output_at = run.index("--output")
        # One process per member: a single target between `index` and `--output`.
        assert output_at == 2, run
        out.append(run[1])
    return out


def _indexed_tsconfigs(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """The tsconfig.json each member had when the indexer ran, by target."""
    out = {}
    for line in (tmp_path / "calls.tsconfig").read_text().splitlines():
        target, text = line.split("\t", 1)
        out[target] = json.loads(text)
    return out


def test_umbrella_workspace_members_resolve_unbuilt_packages(tmp_path: Path) -> None:
    """An umbrella over an unbuilt workspace keeps the dist-export paths rewrite.

    `@x/lib` exports `dist/`, which exists only after a build. Each member is
    indexed through its own tsconfig, so the rewrite must reach that tsconfig
    or `app`'s import of `@x/lib` resolves to nothing and its edges are lost.
    """
    repo = tmp_path / "repo"
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": 'import { b } from "@x/lib";\nexport const a = b;\n',
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    app = _indexed_tsconfigs(tmp_path)["packages/app"]
    assert app["compilerOptions"]["paths"] == {"@x/lib": ["../lib/src/index.ts"]}
    # The rewrite is undone once the pass ends.
    assert json.loads((repo / "packages/app/tsconfig.json").read_text()) == {"include": ["src"]}


def test_umbrella_root_is_indexed_as_member_projects(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    runs = _runs(log)
    assert _targets(runs) == ["packages/app", "packages/lib"]
    assert all("--pnpm-workspaces" not in run and "--infer-tsconfig" not in run for run in runs)


def test_delta_indexes_only_the_project_that_changed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch app")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]


def _failed(log: str) -> list[str]:
    return [line.split("\t", 1)[1] for line in log.splitlines() if line.startswith("failed\t")]


def test_a_failing_member_leaves_the_others_and_lists_its_files(tmp_path: Path) -> None:
    """A full pass: packages/lib's indexer exits non-zero. packages/app's index is
    still merged and converted, and packages/lib's files go to the converter as
    failed, so the server keeps their rows and marks them stale."""
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(tmp_path, repo, "--full", head, {"FAIL_TARGET": "packages/lib"})
    assert proc.returncode == 0, proc.stderr
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    assert "packages/lib failed (exit 1)" in proc.stderr
    assert _failed(log) == ["packages/lib/src/b.ts"]
    assert "--full" in _convert_args(log)


def test_a_member_whose_directory_name_is_one_newline_still_counts_as_a_survivor(
    tmp_path: Path,
) -> None:
    """A member directory is a whole path. A pass whose only member is named by a
    single newline used to report every member failed: the survivor was tracked as a
    newline-separated list and stripped, which erases that name."""
    repo = tmp_path / "repo"
    member = "\n"
    (repo / member / "src").mkdir(parents=True)
    (repo / member / "tsconfig.json").write_text(json.dumps({"include": ["src"]}))
    (repo / member / "src" / "n.ts").write_text("export const n = 1;\n")
    (repo / "tsconfig.json").write_text(json.dumps({"files": [], "references": [{"path": member}]}))
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _ = _run_status(tmp_path, repo, "--full", head)
    assert "every member failed" not in proc.stderr
    assert proc.returncode == 0, proc.stderr


def test_a_failed_members_file_with_a_tab_in_its_name_is_listed_as_failed(
    tmp_path: Path,
) -> None:
    """git C-quotes a name holding a tab on a line list, and the quoted line names
    no path; `ls-files -z` carries the raw bytes to the merge, so the failed member's
    file still reaches the converter and keeps its rows, marked stale."""
    repo = _repo(tmp_path)
    (repo / "packages/lib/src/a\tb.ts").write_text("export const ab = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tab")
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(tmp_path, repo, "--full", head, {"FAIL_TARGET": "packages/lib"})
    assert proc.returncode == 0, proc.stderr
    assert _failed(log) == ["packages/lib/src/a\tb.ts", "packages/lib/src/b.ts"]


def test_a_full_pass_lists_a_failed_file_whose_name_holds_a_tab(tmp_path: Path) -> None:
    """The skip record survives the whole way: `ls-files -z` names the file, the
    merge writes the failed list NUL-separated, and the real converter lists the file
    as skipped, so the server keeps its rows and marks them stale."""
    repo = _repo(tmp_path)
    (repo / "packages/lib/src/a\tb.ts").write_text("export const ab = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tab")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _ = _run_status(
        tmp_path, repo, "--full", head, {"FAIL_TARGET": "packages/lib", "REAL_CONVERT": "1"}
    )
    assert proc.returncode == 0, proc.stderr
    delta = json.loads((tmp_path / "delta.json").read_text())
    assert delta["skipped_files"] == [
        "packages/lib/src/a\tb.ts",
        "packages/lib/src/b.ts",
    ]


def test_a_failing_member_in_a_delta_lists_every_file_it_owns(tmp_path: Path) -> None:
    """The converter lists only the window's files as skipped; it needs the rest to
    know which references in the window lost their definition."""
    repo = _repo(tmp_path)
    (repo / "packages/lib/src/c.ts").write_text("export const c = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add c")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "packages/lib/src/b.ts").write_text("export const b = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "both")
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(tmp_path, repo, base, head, {"FAIL_TARGET": "packages/lib"})
    assert proc.returncode == 0, proc.stderr
    assert _failed(log) == ["packages/lib/src/b.ts", "packages/lib/src/c.ts"]
    assert "--changed-files" in _convert_args(log)


@pytest.mark.parametrize("rc", [134, 137])
def test_a_member_killed_by_a_signal_fails_the_pass(tmp_path: Path, rc: int) -> None:
    """A V8 heap abort (134) or a SIGKILL (137) says nothing about the member's
    sources: the pass fails, so the watermark stays and the next pass retries it."""
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    env = {"FAIL_TARGET": "packages/lib", "FAIL_RC": str(rc)}
    proc, log = _run_status(tmp_path, repo, "--full", head, env)
    assert proc.returncode == rc
    assert not any(line.startswith("convert") for line in log.splitlines())
    assert not (tmp_path / "delta.json").exists()


def test_a_pass_whose_every_member_failed_fails(tmp_path: Path) -> None:
    """Nothing converted: the pass fails and the watermark stays, as before."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/lib/src/b.ts").write_text("export const b = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "lib")
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(tmp_path, repo, base, head, {"FAIL_TARGET": "packages/lib"})
    assert proc.returncode != 0
    assert not any(line.startswith("convert") for line in log.splitlines())
    assert not (tmp_path / "delta.json").exists()


def test_the_stop_switch_fails_the_pass_on_a_failing_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(
        tmp_path,
        repo,
        "--full",
        head,
        {"FAIL_TARGET": "packages/app", "SCIP_STOP_ON_FAILED_DOCUMENT": "1"},
    )
    assert proc.returncode != 0
    assert _targets(_runs(log)) == ["packages/app"]
    assert not (tmp_path / "delta.json").exists()


def test_delta_with_shared_config_indexes_every_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "package.json").write_text('{"name": "root", "private": true}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add package")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "package.json").write_text('{"name": "root", "private": true, "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "app and package")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]


def test_inline_jsonc_umbrella_is_expanded(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "tsconfig.json").write_text(
        """{
  "files": [], // solution-style
  "compilerOptions": { "paths": { "@/*": ["./src/*"] } },
  "references": [
    { "path": "packages/app" },
    { "path": "packages/lib" },
  ],
}
"""
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "jsonc root")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]


def test_explicit_tsconfig_file_is_passed_to_the_indexer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app/tsconfig.build.json"}]}
        ),
        "packages/app/tsconfig.build.json": json.dumps(
            {"include": ["src/index.ts"], "compilerOptions": {"strict": True}}
        ),
        "packages/app/src/index.ts": "export const a = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app/tsconfig.build.json"]
    assert not (repo / "packages/app/tsconfig.scip.json").exists()


def test_delta_with_owned_and_unowned_typescript_indexes_every_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "outside.ts").write_text("export const o = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "outside")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "outside.ts").write_text("export const o = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "mixed")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]


def test_delta_with_only_an_unowned_typescript_path_runs_no_indexer(tmp_path: Path) -> None:
    """No member owns tools/build.ts, so no member index can hold it. The harness
    runs no indexer, neither the members nor the checkout root, and still writes
    the window's delta."""
    repo = _repo(tmp_path)
    (repo / "tools").mkdir()
    (repo / "tools/build.ts").write_text("export const t = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tools")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "tools/build.ts").write_text("export const t = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit tools")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _runs(log) == []
    assert "--changed-files" in _convert_args(log)
    assert (tmp_path / "delta.json").is_file()


def test_member_path_with_a_space_survives_full_and_delta_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [{"path": "packages/my app"}, {"path": "packages/lib"}],
            }
        ),
        "packages/my app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/my app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/my app", "packages/lib"]

    base = head
    (repo / "packages/my app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch spaced")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/my app"]


def test_a_failed_member_whose_name_is_a_token_of_another_is_not_skipped(
    tmp_path: Path,
) -> None:
    """`app` is a word inside `packages/my app`, not the same member.

    Both indexers fail. The failed-member list must hold both names, so the
    converter receives both members' files: a spaced name read as a token of
    another would drop `app`'s paths, and a full pass could retire the
    compiler rows of a member whose indexer failed.
    """
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/my app"},
                    {"path": "app"},
                    {"path": "packages/lib"},
                ],
            }
        ),
        "packages/my app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/my app/src/a.ts": "export const a = 1;\n",
        "app/tsconfig.json": json.dumps({"include": ["src"]}),
        "app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    writer = tmp_path / "scip_writer.py"
    writer.write_text(_SCIP_WRITER)
    # Both names hold "app", so both indexers fail; packages/lib still converts.
    proc, log = _run_status(
        tmp_path,
        repo,
        "--full",
        head,
        {
            "BROKEN_PROJECT": "app",
            "INDEXED": str(tmp_path / "indexed"),
            "MERGED": str(tmp_path / "merged.scip"),
            "SCIP_VENDOR": str(_SCRIPT.parent / "vendor"),
            "SCIP_WRITER": str(writer),
        },
        scip=_FAKE_SCIP_INDEXING,
    )
    assert proc.returncode == 0, proc.stderr
    assert _failed(log) == ["app/src/a.ts", "packages/my app/src/a.ts"]


def test_a_failed_member_is_not_conflated_with_a_line_of_another_members_name(
    tmp_path: Path,
) -> None:
    """`packages/long\\npackages/lib` holds a line that is the member `packages/lib`.

    Both indexers fail. Each is its own member: the failed list carries the files of
    both, so the shorter member's rows are not retired as if it had not failed.
    """
    repo = tmp_path / "repo"
    long_member = "packages/long\npackages/lib"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/app"},
                    {"path": long_member},
                    {"path": "packages/lib"},
                ],
            }
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        f"{long_member}/tsconfig.json": json.dumps({"include": ["src"]}),
        f"{long_member}/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    writer = tmp_path / "scip_writer.py"
    writer.write_text(_SCIP_WRITER)
    # Both names hold "packages/lib", so both indexers fail; packages/app still converts.
    proc, log = _run_status(
        tmp_path,
        repo,
        "--full",
        head,
        {
            "BROKEN_PROJECT": "packages/lib",
            "INDEXED": str(tmp_path / "indexed"),
            "MERGED": str(tmp_path / "merged.scip"),
            "SCIP_VENDOR": str(_SCRIPT.parent / "vendor"),
            "SCIP_WRITER": str(writer),
        },
        scip=_FAKE_SCIP_INDEXING,
    )
    assert proc.returncode == 0, proc.stderr
    # The stub prints a newline in a name as a backslash and an n, so one entry stays on one line.
    assert _failed(log) == ["packages/lib/src/b.ts", "packages/long\\npackages/lib/src/a.ts"]


def test_full_pass_starts_one_indexer_process_per_member(tmp_path: Path) -> None:
    """A full pass must not hand every member to one scip-typescript process.

    The pinned indexer shares its source-file cache across targets in one
    process; isolating runs is what drops that heap between members.
    """
    repo = tmp_path / "repo"
    references = []
    files: dict[str, str] = {}
    names = [f"packages/pkg{i:02d}" for i in range(24)]
    for name in names:
        references.append({"path": name})
        files[f"{name}/tsconfig.json"] = json.dumps({"include": ["src"]})
        files[f"{name}/src/index.ts"] = "export const n = 1;\n"
    files["tsconfig.json"] = json.dumps({"files": [], "references": references})
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    runs = _runs(log)
    assert len(runs) == 24
    assert _targets(runs) == names


def _root_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps({"compilerOptions": {"strict": True}, "include": ["src"]}),
        "src/a.ts": "export const a = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _project_args(run: list[str]) -> list[str]:
    output_at = run.index("--output")
    return [a for a in run[1:output_at] if not a.startswith("-")]


def test_regular_root_tsconfig_is_indexed_as_the_workspace_on_a_full_pass(tmp_path: Path) -> None:
    repo = _root_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    runs = _runs(log)
    assert len(runs) == 1
    assert runs[0][0] == "index"
    assert _project_args(runs[0]) == []


def test_regular_root_tsconfig_is_indexed_as_the_workspace_on_a_delta(tmp_path: Path) -> None:
    repo = _root_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit a")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    runs = _runs(log)
    assert len(runs) == 1
    assert runs[0][0] == "index"
    assert _project_args(runs[0]) == []


def test_delta_config_only_reindexes_every_member(tmp_path: Path) -> None:
    """A root package.json change must still index members and write a delta."""
    repo = _repo(tmp_path)
    (repo / "package.json").write_text('{"name": "root", "private": true}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add package")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "package.json").write_text('{"name": "root", "private": true, "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "bump version")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    assert (tmp_path / "delta.json").is_file()
    convert_lines = [line for line in log.splitlines() if line.startswith("convert")]
    assert convert_lines, log
    convert_args = convert_lines[-1].split("\t")[1:]
    assert "--changed-files" not in convert_args
    assert "--deleted-files" not in convert_args
    assert "--base" in convert_args


def test_delta_with_only_an_unrelated_non_ts_change_skips_the_indexer(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("hello\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "readme")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("hello world\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit readme")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _runs(log) == []
    assert not (tmp_path / "delta.json").exists()


def _convert_args(log: str) -> list[str]:
    convert_lines = [line for line in log.splitlines() if line.startswith("convert")]
    assert convert_lines, log
    return convert_lines[-1].split("\t")[1:]


def test_mixed_window_converts_full_member_indexes_and_keeps_deletions(
    tmp_path: Path,
) -> None:
    """A root package.json plus a TypeScript edit must not pass --changed-files.

    Both members are indexed because resolution may have changed. The converter
    still receives TypeScript deletions so those rows drop out.
    """
    repo = _repo(tmp_path)
    (repo / "package.json").write_text('{"name": "root", "private": true}\n')
    (repo / "packages/app/src/gone.ts").write_text("export const gone = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add package and gone")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "packages/app/src/gone.ts").unlink()
    (repo / "package.json").write_text('{"name": "root", "private": true, "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "mixed window")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args
    assert "--deleted-files" in convert_args


def test_member_readme_change_skips_the_indexer(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    readme = repo / "packages/app/README.md"
    readme.write_text("hello\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add member readme")
    base = _git(repo, "rev-parse", "HEAD")
    readme.write_text("hello world\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit member readme")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _runs(log) == []
    assert not (tmp_path / "delta.json").exists()


def test_delta_member_tsconfig_only_reindexes_that_member(tmp_path: Path) -> None:
    """A nested tsconfig change must not take the empty-delta early exit."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/tsconfig.json").write_text(json.dumps({"include": ["src", "extra"]}))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "member tsconfig")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args


def test_delta_explicit_json_member_config_only_rebuilds(tmp_path: Path) -> None:
    """A root may name a member by an explicit config that is not a tsconfig
    (a `build.json`). The selector rebuilds that member for its own change,
    so a window holding only that config must set the config-only rebuild:
    the pass converts what it reindexed (no --changed-files window) instead
    of exiting empty and advancing the watermark over a delta never made."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [{"path": "packages/app/build.json"}, {"path": "libs/core"}],
            }
        ),
        "packages/app/build.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "libs/core/tsconfig.json": json.dumps({"include": ["src"]}),
        "libs/core/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/build.json").write_text(json.dumps({"include": ["src", "extra"]}))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "member build.json")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app/build.json"]
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args


def test_mixed_member_tsconfig_and_typescript_converts_full_member_index(
    tmp_path: Path,
) -> None:
    """A member tsconfig plus a TypeScript edit must not pass --changed-files."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/tsconfig.json").write_text(json.dumps({"include": ["src", "extra"]}))
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "member config and ts")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args


def test_unowned_package_json_skips_the_indexer(tmp_path: Path) -> None:
    """A config path no member owns must not reindex the full member set."""
    repo = _repo(tmp_path)
    other = repo / "tools/cli/package.json"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text('{"name": "cli"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add unowned package")
    base = _git(repo, "rev-parse", "HEAD")
    other.write_text('{"name": "cli", "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit unowned package")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _runs(log) == []
    assert not (tmp_path / "delta.json").exists()


def test_umbrella_member_keeps_aliases_inherited_from_a_base_tsconfig(tmp_path: Path) -> None:
    """The rewrite adds workspace paths to the aliases a member inherits.

    `app` extends a base whose `baseUrl` and `paths` map `@local/internal`.
    A `paths` written into `app` replaces the inherited one, so the rewrite
    must carry the inherited aliases over and must not replace the inherited
    `baseUrl`, against which the added paths are written.
    """
    repo = tmp_path / "repo"
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "tsconfig.base.json": json.dumps(
            {
                "compilerOptions": {
                    "baseUrl": ".",
                    "paths": {"@local/internal": ["internal/index.ts"]},
                }
            }
        ),
        "internal/index.ts": "export const i = 1;\n",
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        "packages/app/tsconfig.json": json.dumps(
            {"extends": "../../tsconfig.base.json", "include": ["src"]}
        ),
        "packages/app/src/a.ts": (
            'import { b } from "@x/lib";\nimport { i } from "@local/internal";\n'
            "export const a = b + i;\n"
        ),
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    _run(tmp_path, repo, "--full", head)
    options = _indexed_tsconfigs(tmp_path)["packages/app"]["compilerOptions"]
    assert options["paths"] == {
        "@x/lib": ["packages/lib/src/index.ts"],
        "@local/internal": ["internal/index.ts"],
    }
    assert "baseUrl" not in options


def test_umbrella_member_named_by_its_config_file_gets_the_paths(tmp_path: Path) -> None:
    """An umbrella reference to `packages/app/tsconfig.build.json` is indexed
    through that file, so the rewrite must land there, not in the package's
    `tsconfig.json`, and the restore must undo that same file."""
    repo = tmp_path / "repo"
    build = {"compilerOptions": {"strict": True}, "include": ["src"]}
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/app/tsconfig.build.json"},
                    {"path": "packages/lib"},
                ],
            }
        ),
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        # not referenced by the umbrella, so not the config the indexer reads
        "packages/app/tsconfig.json": json.dumps({"include": ["src", "test"]}),
        "packages/app/tsconfig.build.json": json.dumps(build),
        "packages/app/src/a.ts": 'import { b } from "@x/lib";\nexport const a = b;\n',
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app/tsconfig.build.json", "packages/lib"]
    indexed = _indexed_tsconfigs(tmp_path)
    assert indexed["packages/app/tsconfig.build.json"]["compilerOptions"] == {
        "strict": True,
        "paths": {"@x/lib": ["../lib/src/index.ts"]},
    }
    assert indexed["packages/app/tsconfig.json"] == {"include": ["src", "test"]}
    # Every file the rewrite touched is back, and no backup is left behind.
    assert _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all") == ""


def test_umbrella_member_without_a_tsconfig_gets_the_paths_in_its_generated_one(
    tmp_path: Path,
) -> None:
    """A member directory with no `tsconfig.json` is indexed through the
    `tsconfig.scip.json` the harness writes, so the rewrite must reach that
    file too, and the file must be gone again afterwards."""
    repo = tmp_path / "repo"
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        "packages/app/src/a.ts": 'import { b } from "@x/lib";\nexport const a = b;\n',
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app/tsconfig.scip.json", "packages/lib"]
    generated = _indexed_tsconfigs(tmp_path)["packages/app/tsconfig.scip.json"]
    assert generated["compilerOptions"]["paths"] == {"@x/lib": ["../lib/src/index.ts"]}
    # The generated config and its backup are gone, and the tree is as committed.
    assert _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all") == ""


def _commit_tree_files(repo: Path, parent: str, files: dict[bytes, bytes]) -> str:
    """Commit `files` on top of `parent` with Git plumbing and return the new sha.

    Nothing is written to the working tree, so a name that is not valid UTF-8
    reaches Git without the filesystem (macOS rejects it) having to create it.
    """
    for name, content in files.items():
        blob = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=content,
            check=True,
            capture_output=True,
        ).stdout.strip()
        entry = b"100644," + blob + b"," + name
        _git(repo, "update-index", "--add", "--cacheinfo", os.fsdecode(entry))
    tree = _git(repo, "write-tree")
    return _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit-tree",
        tree,
        "-p",
        parent,
        "-m",
        "latin-1 name",
    )


def test_delta_with_a_non_utf8_file_name_in_the_window(tmp_path: Path) -> None:
    """git prints a name as the tree stores it; a Latin-1 byte must not fail the pass."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit_tree_files(
        repo,
        base,
        {
            b"packages/app/src/a.ts": b"export const a = 2;\n",
            b"packages/lib/caf\xe9.md": b"notes\n",
        },
    )
    window = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotePath=false", "diff", "--name-only", base, head],
        check=True,
        capture_output=True,
    ).stdout
    assert b"packages/lib/caf\xe9.md" in window.split(b"\n")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]


def _closure_repo(tmp_path: Path) -> Path:
    """`app` references `lib`, a member, and `app/tools`, which no member names."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps(
            {"include": ["src"], "references": [{"path": "../lib"}, {"path": "./tools"}]}
        ),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/app/tools/tsconfig.json": json.dumps({"include": ["*.ts"]}),
        "packages/app/tools/t.ts": "export const t = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _run_indexing(
    tmp_path: Path,
    repo: Path,
    base: str,
    head: str,
    kill_project: str = "",
    broken_project: str = "",
) -> tuple[list[str], set[str]]:
    """Run the harness with an indexer that follows references; return the
    tsconfig of every project indexed, in order, and the merged documents.
    The indexer exits 137 after its report line for a target containing `kill_project`;
    for one containing `broken_project` it prints a TypeScript error, then the report, and exits 1."""
    import sys

    vendor = _SCRIPT.parent / "vendor"
    writer = tmp_path / "scip_writer.py"
    writer.write_text(_SCIP_WRITER)
    indexed = tmp_path / "indexed"
    indexed.unlink(missing_ok=True)
    merged = tmp_path / "merged.scip"
    merged.unlink(missing_ok=True)
    _run(
        tmp_path,
        repo,
        base,
        head,
        scip=_FAKE_SCIP_INDEXING,
        extra_env={
            "BROKEN_PROJECT": broken_project,
            "INDEXED": str(indexed),
            "KILL_PROJECT": kill_project,
            "MERGED": str(merged),
            "SCIP_VENDOR": str(vendor),
            "SCIP_WRITER": str(writer),
        },
    )
    sys.path.insert(0, str(vendor))
    import scip_pb2

    index = scip_pb2.Index()
    index.ParseFromString(merged.read_bytes())
    # A generated config has a fresh name on every pass.
    indexed_configs = [
        re.sub(r"\.scip-norefs\.\w{8}\.", ".scip-norefs.*.", line)
        for line in indexed.read_text().splitlines()
    ]
    return indexed_configs, {doc.relative_path for doc in index.documents}


def test_full_pass_indexes_each_project_of_a_shared_closure_once(tmp_path: Path) -> None:
    """One process per member indexed `lib` twice, once inside `app`'s process.
    Each project is indexed once and the merge keeps the same documents."""
    repo = _closure_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    indexed, documents = _run_indexing(tmp_path, repo, "--full", head)
    assert sorted(indexed) == [
        "packages/app/.scip-norefs.*.tsconfig.json",
        "packages/app/tools/tsconfig.json",
        "packages/lib/tsconfig.json",
    ]
    assert documents == {
        "packages/app/indexed.ts",
        "packages/app/tools/indexed.ts",
        "packages/lib/indexed.ts",
    }
    assert _git(repo, "status", "--porcelain", "--ignored") == ""


def test_delta_indexes_the_closure_of_the_selected_member_only(tmp_path: Path) -> None:
    """An edit in `app` runs `app` and `tools`. `lib` does not run: its files
    lie in packages/lib, so the merge drops them for `app`, as it dropped the
    copies `app`'s own process made."""
    repo = _closure_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch app")
    head = _git(repo, "rev-parse", "HEAD")
    indexed, documents = _run_indexing(tmp_path, repo, base, head)
    assert sorted(indexed) == [
        "packages/app/.scip-norefs.*.tsconfig.json",
        "packages/app/tools/tsconfig.json",
    ]
    assert documents == {"packages/app/indexed.ts", "packages/app/tools/indexed.ts"}

    base = head
    (repo / "packages/lib/src/b.ts").write_text("export const b = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch lib")
    head = _git(repo, "rev-parse", "HEAD")
    indexed, documents = _run_indexing(tmp_path, repo, base, head)
    assert indexed == ["packages/lib/tsconfig.json"]
    assert documents == {"packages/lib/indexed.ts"}


def test_a_referenced_project_that_matches_no_file_does_not_fail_the_pass(
    tmp_path: Path,
) -> None:
    """Inside `app`'s process the empty `shared` was harmless: `app`'s own
    documents kept the count above zero. Run alone, scip-typescript 0.4.0
    exits 1 and deletes its output; the pass reads that run as empty."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": [{"path": "packages/app"}]}),
        "packages/app/tsconfig.json": json.dumps(
            {"include": ["src"], "references": [{"path": "../shared"}]}
        ),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/shared/tsconfig.json": json.dumps({"include": ["../nothing/*.ts"]}),
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    indexed, documents = _run_indexing(tmp_path, repo, "--full", head)
    assert indexed == ["packages/app/.scip-norefs.*.tsconfig.json"]
    assert documents == {"packages/app/indexed.ts"}
    assert _git(repo, "status", "--porcelain", "--ignored") == ""


def test_a_referenced_indexer_killed_before_its_output_fails_the_pass(tmp_path: Path) -> None:
    """`tools` owns no member and is killed before it writes: the pass fails with
    the indexer's exit status instead of converting an index without `tools`."""
    repo = _closure_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError) as failed:
        _run_indexing(tmp_path, repo, "--full", head, kill_project="tools")
    assert failed.value.returncode == 137
    assert "convert" not in (tmp_path / "calls").read_text()


def test_a_referenced_project_whose_tsconfig_fails_to_load_fails_the_pass(
    tmp_path: Path,
) -> None:
    """scip-typescript prints a config's diagnostics on stdout and skips the project, then
    ends like an empty run: exit 1, the report on stdout, nothing on stderr. Only a stdout
    holding nothing but the report is an empty project, so this pass fails with the exit
    status instead of dropping the project's files."""
    repo = _closure_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError) as failed:
        _run_indexing(tmp_path, repo, "--full", head, broken_project="tools")
    assert failed.value.returncode == 1
    assert "convert" not in (tmp_path / "calls").read_text()


def _sibling_repo(tmp_path: Path) -> Path:
    """`lib` references `app`, the sibling the umbrella also names. `lib`'s run
    drops that reference, so its process reads no document of `app`'s."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps(
            {"include": ["src"], "references": [{"path": "../app"}]}
        ),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def test_a_members_run_that_drops_a_sibling_reference_keeps_its_own_failure(
    tmp_path: Path,
) -> None:
    """`lib` references `app`, and its generated config drops that reference: the
    process reads `lib`'s documents alone, so no other member's delta needs them.
    Its config fails to load and the run exits 1 — `lib`'s failure, not the pass's:
    `app`'s index is merged and converted, and `lib`'s files go to the converter as
    failed, so the server keeps their rows and marks them stale."""
    repo = _sibling_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    vendor = _SCRIPT.parent / "vendor"
    writer = tmp_path / "scip_writer.py"
    writer.write_text(_SCIP_WRITER)
    indexed = tmp_path / "indexed"
    merged = tmp_path / "merged.scip"
    proc, log = _run_status(
        tmp_path,
        repo,
        "--full",
        head,
        scip=_FAKE_SCIP_INDEXING,
        extra_env={
            "BROKEN_PROJECT": "packages/lib",
            "INDEXED": str(indexed),
            "MERGED": str(merged),
            "SCIP_VENDOR": str(vendor),
            "SCIP_WRITER": str(writer),
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert indexed.read_text().splitlines() == ["packages/app/tsconfig.json"]
    assert _failed(log) == ["packages/lib/src/b.ts"]
    assert "--full" in _convert_args(log)
    import sys

    sys.path.insert(0, str(vendor))
    import scip_pb2

    index = scip_pb2.Index()
    index.ParseFromString(merged.read_bytes())
    assert {doc.relative_path for doc in index.documents} == {"packages/app/indexed.ts"}
    assert _git(repo, "status", "--porcelain", "--ignored") == ""


def test_a_tracked_file_with_the_generated_config_name_is_left_as_it_is(
    tmp_path: Path,
) -> None:
    repo = _closure_repo(tmp_path)
    tracked = repo / "packages/app/.scip-norefs.tsconfig.json"
    tracked.write_text('{"compilerOptions": {"strict": true}}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tracked")
    head = _git(repo, "rev-parse", "HEAD")
    _, documents = _run_indexing(tmp_path, repo, "--full", head)
    assert tracked.read_bytes() == b'{"compilerOptions": {"strict": true}}\n'
    assert _git(repo, "status", "--porcelain", "--ignored") == ""
    assert documents == {
        "packages/app/indexed.ts",
        "packages/app/tools/indexed.ts",
        "packages/lib/indexed.ts",
    }


def _plan_targets(log: str) -> list[str]:
    """Each indexer run's target, read from its raw line: `run\tindex\t<target>\t--output\t<file>`.

    `_targets` splits the line on tabs, which is what the harness's own reader must not do
    to a path; this reader takes everything between the record kind and `--output` whole.
    """
    return [m.group(1) for m in re.finditer(r"^run\tindex\t(.*)\t--output\t", log, re.M)]


def test_a_member_directory_holding_a_tab_is_indexed_whole(tmp_path: Path) -> None:
    """The plan's fields are NUL-separated, so a member directory with a tab in its name
    reaches the indexer as one target and its rows land.

    Read as tab-separated fields, `packages/li<TAB>b` is cut at the tab: the indexer runs
    `packages/li`, the delta exits successfully and carries no skip record for the member,
    and the worker retires the compiler rows the member held.
    """
    repo = tmp_path / "repo"
    member = "packages/li\tb"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": member}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        f"{member}/tsconfig.json": json.dumps({"include": ["src"]}),
        f"{member}/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _plan_targets(log) == ["packages/app", member]


def _nested_repo(tmp_path: Path) -> Path:
    """An umbrella over an umbrella: the root references `packages`, whose own
    tsconfig is a second umbrella over `app` and `lib`."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": [{"path": "packages"}]}),
        "packages/tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "app"}, {"path": "lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def test_delta_nested_umbrella_config_reindexes_every_member(tmp_path: Path) -> None:
    """A change to the config `discover` walked (the nested umbrella's
    `packages/tsconfig.json`) can add or remove members, so it counts as
    shared: it selects every member and converts the full member indexes."""
    repo = _nested_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/tsconfig.json").write_text(
        json.dumps(
            {
                "files": [],
                "compilerOptions": {"strict": True},
                "references": [{"path": "app"}, {"path": "lib"}],
            }
        )
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "drop lib")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--full" in convert_args
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args


def test_delta_root_config_rebuild_is_converted_as_a_full_pass(tmp_path: Path) -> None:
    """A root tsconfig change that retires a member reindexes and converts every
    member `discover` still finds, so the pass speaks for the whole tier: the
    converter marks it full, and the worker retires the retired member's rows."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "tsconfig.json").write_text(
        json.dumps({"files": [], "references": [{"path": "packages/app"}]})
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "drop lib")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    # `packages/lib` left the root's references, so discovery no longer names
    # it: the pass converts every member it does find, marked full, and the
    # worker retires the retired member's rows from the live set.
    assert _targets(_runs(log)) == ["packages/app"]
    assert "--full" in _convert_args(log)


def test_delta_member_config_rebuild_is_not_a_full_pass(tmp_path: Path) -> None:
    """One member's config reindexes that member alone: the pass says nothing
    about the others, so it must not be marked full."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/tsconfig.json").write_text(json.dumps({"include": ["src", "extra"]}))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "member config")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    assert "--full" not in _convert_args(log)


def test_delta_json_fixture_change_does_not_break_the_filter(tmp_path: Path) -> None:
    """A window touching a JSON array fixture (`[1, 2]` at BASE) and a
    member's TypeScript must select that member and convert: the filter
    reads every changed `.json` at BASE, and a fixture is not a config —
    it must be skipped, not raised on, or the pass dies before selecting
    anyone and the watermark never advances."""
    repo = _repo(tmp_path)
    fixture = repo / "fixtures"
    fixture.mkdir()
    (fixture / "rows.json").write_text("[1, 2]\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fixture")
    base = _git(repo, "rev-parse", "HEAD")
    (fixture / "rows.json").write_text("[1, 2, 3]\n")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fixture + ts")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    assert (tmp_path / "delta.json").is_file()


def test_delta_expanded_hub_config_only_rebuilds_every_member(tmp_path: Path) -> None:
    """The reviewer's layout end to end: the root references `app`,
    `app/hub/build.json` and `other`; the window changes only the hub's
    reference (`../../a` to `../../b`), swapping a member. The hub is no
    member and no tsconfig, so only the expanded-config set makes the
    window a config-only rebuild of the full set: `b` runs, `a`'s rows
    retire on the full pass."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "app"},
                    {"path": "app/hub/build.json"},
                    {"path": "other"},
                ],
            }
        ),
        "app/tsconfig.json": json.dumps({"include": ["src"]}),
        "app/src/a.ts": "export const a = 1;\n",
        "app/hub/build.json": json.dumps({"files": [], "references": [{"path": "../../a"}]}),
        "other/tsconfig.json": json.dumps({"include": ["src"]}),
        "other/src/c.ts": "export const c = 1;\n",
        "a/tsconfig.json": json.dumps({"include": ["src"]}),
        "a/src/b.ts": "export const b = 1;\n",
        "b/tsconfig.json": json.dumps({"include": ["src"]}),
        "b/src/d.ts": "export const d = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "app/hub/build.json").write_text(
        json.dumps({"files": [], "references": [{"path": "../../b"}]})
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "hub swaps member")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["app", "b", "other"]
    convert_args = _convert_args(log)
    assert "--full" in convert_args
    assert "--changed-files" not in convert_args


def test_delta_collapsed_top_level_hub_reindexes_every_member(tmp_path: Path) -> None:
    """The root references a hub directly; the window collapses the hub into
    a leaf, so discovery's members swap from `[a, b, other]` to `[hub, other]`
    by that one file. The filter reads the hub's config at BASE, sees an
    umbrella there, and keeps every member HEAD finds — a full pass retires
    `a`'s and `b`'s rows. Without the BASE read the pass would index `hub`
    alone and leave them live."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "hub"}, {"path": "other"}]}
        ),
        "hub/tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "../a"}, {"path": "../b"}]}
        ),
        "hub/src/h.ts": "export const h = 1;\n",
        "a/tsconfig.json": json.dumps({"include": ["src"]}),
        "a/src/a.ts": "export const a = 1;\n",
        "b/tsconfig.json": json.dumps({"include": ["src"]}),
        "b/src/b.ts": "export const b = 1;\n",
        "other/tsconfig.json": json.dumps({"include": ["src"]}),
        "other/src/c.ts": "export const c = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "hub/tsconfig.json").write_text(json.dumps({"include": ["src"]}))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "hub collapses")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["hub", "other"]
    convert_args = _convert_args(log)
    assert "--full" in convert_args
    assert "--changed-files" not in convert_args


def _hub_repo(tmp_path: Path) -> Path:
    """A root referencing a member, a hub inside that member, and a sibling:
    `packages/app/hub` is an umbrella whose references name members outside
    `app`."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/app"},
                    {"path": "packages/app/hub"},
                    {"path": "packages/other"},
                ],
            }
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/app/hub/tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "../../lib"}]}
        ),
        "packages/other/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/other/src/c.ts": "export const c = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
        "packages/extra/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/extra/src/d.ts": "export const d = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def test_delta_hub_inside_a_member_reindexes_every_member(tmp_path: Path) -> None:
    """The hub's reference swaps a member (discovery walked `[app, lib, other]`,
    then `[app, extra, other]`). The hub sits below the member `packages/app`,
    so a rule keyed on member scopes owns it for `app` alone and the window
    selects only `app`: `lib` stays live and `extra` is never indexed. The
    selector keeps the full set for any config but a member's own stop config,
    so every member `discover` still finds is reindexed as a full pass and the
    worker retires the departing member's rows."""
    repo = _hub_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/hub/tsconfig.json").write_text(
        json.dumps({"files": [], "references": [{"path": "../../extra"}]})
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "hub swaps member")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/extra", "packages/other"]
    convert_args = _convert_args(log)
    assert "--full" in convert_args
    assert "--changed-files" not in convert_args


def test_a_pass_that_cannot_read_the_compiler_stops_before_indexing(tmp_path: Path) -> None:
    """scip-typescript ships the compiler the harness reads project file lists
    with: without it there is no index, so the pass stops with a message."""
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(
        tmp_path, repo, "--full", head, {"SCIP_TS_NODE": str(tmp_path / "no-node")}
    )
    assert proc.returncode != 0
    assert "cannot read the TypeScript projects" in proc.stderr
    assert _runs(log) == []
