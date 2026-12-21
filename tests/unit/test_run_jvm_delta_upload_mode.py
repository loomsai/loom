"""run_jvm_delta.sh in upload mode indexes the namespace's git_head, not
wherever its checkout was left: it fetches git_head into the checkout's
repository (from the bare clone when readable, else the checkout's origin) and
builds a worktree of it, leaving the checkout as it was, stays quiet when the
watermark is already there, leaves alone an entry that names no jvm
producer, builds one index for the whole pass (the builds run as repository jobs
and never see the writer token), and fails the whole pass when a root's
build fails. Build roots decide what a pass builds and re-reads: a window builds each
Maven root that owns a changed source, once, in a directory of its own, scip-java for a
root with Java and plain Maven for one with Scala alone, and each sbt root that owns one
with sbt, skipped where sbt is not on the PATH; a tree no root builds has its
sources retired with the nothing-built line, and an upload of it fails. In job mode, the
in-server worker's, it builds in the checkout itself, which must be at head, with no
worktree and no build job, and gives every JVM a heap and a temporary directory. The
server-side reads are a stub `python` that answers the identity line; the build roots and
the build helper are the real ones, the helper on a host without the sandbox; scip-java
and mvn run as stubs."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import compiler_tier, repo_registry
from server.code.app.index.denylist import Denylist, denylist_for
from server.code.domain.index import repos as repo_entries
from server.code.store import index as store_index
from server.code.workers import scip_jvm_delta
from server.core import ch
from server.settings import settings
from tests.unit.code_fixtures import repo_config

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_jvm_delta.sh"

_FAKE_PYTHON = """#!/usr/bin/env bash
# the path-list filter, the build roots, the pom reader and the build helper are
# real; the converters and the identity query are stubbed
if [[ "$1" == *utf8_paths.py || "$1" == *jvm_roots.py || "$1" == "-c" ]]; then exec "__REAL_PYTHON__" "$@"; fi
if [[ "$1" == *jvm_build.py ]]; then
  # The real helper, in the directory the harness runs it from, on a host
  # without the sandbox: it starts the build as a plain child with its
  # allowlisted environment, or refuses it when the sandbox is required.
  log="$(dirname "$0")/../calls"
  echo "JVM BUILD JOB in $PWD" >>"$log"
  prev=""
  for arg in "$@"; do
    [[ "$arg" == "--" ]] && break
    [[ "$prev" == "--checkout" ]] && echo "JVM BUILD TREE $arg" >>"$log"
    [[ "$prev" == "--writable" ]] && echo "JVM BUILD WRITABLE $arg" >>"$log"
    prev=$arg
  done
  exec "__REAL_PYTHON__" -c '
import runpy, sys
sys.path.insert(0, "__LOOM_ROOT__")
from server.code.app.index import sandbox
sandbox._available = False
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
' "$@"
fi
if [[ "$1" == "-" ]]; then
  cat >/dev/null
  if [[ -n "${FAKE_IDENT_EXIT:-}" ]]; then echo "identity failed" >&2; exit "$FAKE_IDENT_EXIT"; fi
  # FAKE_IDENT holds the fields `|`-separated; the read gives each NUL-terminated
  IFS='|' read -ra fields <<<"$FAKE_IDENT"
  printf '%s\\0' "${fields[@]}"
  exit 0
fi
echo "py $(basename "$1") $*" >>"$(dirname "$0")/../calls"
prefix="" out="" paths_out="" semdir="" merge=()
declare -A excluded=()
while [[ $# -gt 0 ]]; do
  # the lists are NUL-separated: one logged line a path
  if [[ "$1" == "--changed-files" ]]; then tr '\\0' '\\n' <"$2" | sed 's/^/changed /' >>"$(dirname "$0")/../calls"; fi
  if [[ "$1" == "--deleted-files" ]]; then tr '\\0' '\\n' <"$2" | sed 's/^/deleted /' >>"$(dirname "$0")/../calls"; fi
  if [[ "$1" == --prefix=* ]]; then prefix=${1#--prefix=}; fi
  if [[ "$1" == "--merge-from" ]]; then merge+=("$2"); fi
  if [[ "$1" == "--semanticdb-dir" ]]; then semdir=$2; fi
  if [[ "$1" == "--exclude" ]]; then excluded["$2"]=1; fi
  if [[ "$1" == "--out" ]]; then out=$2; fi
  if [[ "$1" == "--paths-out" ]]; then paths_out=$2; fi
  shift
done
# An index here is its documents' paths, NUL-terminated: a converter writes the
# index it names, the merged ones' paths under its prefix, and lists them when
# asked. A semanticdb tree adds one document per Scala payload it does not
# exclude (the real converter keeps Scala documents only), at the source path
# the payload is named for.
if [[ -n "$out" ]]; then
  {
    for m in "${merge[@]}"; do
      while IFS= read -r -d '' doc; do printf '%s\\0' "${prefix:+$prefix/}$doc"; done <"$m"
    done
    if [[ -n "$semdir" ]]; then
      while IFS= read -r -d '' f; do
        [[ -n "${excluded["$PWD/${f#./}"]+set}" ]] && continue
        rel=${f#*META-INF/semanticdb/}
        printf '%s\\0' "${prefix:+$prefix/}${rel%.semanticdb}"
      done < <(find "$semdir" -name '*.scala.semanticdb' -print0)
    fi
  } >"$out"
  if [[ -n "$paths_out" ]]; then cp "$out" "$paths_out"; fi
fi
"""
_FAKE_PYTHON = _FAKE_PYTHON.replace("__REAL_PYTHON__", sys.executable).replace(
    "__LOOM_ROOT__", str(_SCRIPT.parents[2])
)

# What a root's Maven build leaves, scip-java's or a plain one: a .semanticdb payload
# for every Scala source under its module's target/, named for the source's
# module-relative path, as the semanticdb-scalac plugin would. A source belongs to the
# nearest module above it.
_SCALA_PAYLOADS = """while IFS= read -r pom; do
  mod=$(dirname "$pom")
  mkdir -p "$mod/target/classes/META-INF/semanticdb"
  while IFS= read -r src; do
    owner=$(dirname "$src")
    while [[ ! -e "$owner/pom.xml" ]]; do owner=$(dirname "$owner"); done
    [[ "$owner" == "$mod" ]] || continue
    payload="$mod/target/classes/META-INF/semanticdb/${src#"$mod"/}.semanticdb"
    mkdir -p "$(dirname "$payload")" && : >"$payload"
  done < <(find "$mod" -name '*.scala' -not -path '*/target/*')
done < <(find . -name pom.xml -not -path "*/target/*")
"""

# The index it writes holds a document for every Java source under the root's directory
# (the fake converter reads an index as its paths, NUL-terminated); its Maven build
# leaves the Scala payloads.
_FAKE_SCIP_JAVA = (
    """#!/usr/bin/env bash
echo "scip-java $*" >>"$(dirname "$0")/../calls"
echo "scip-java in $PWD" >>"$(dirname "$0")/../calls"
[[ -n "${LOOM_API_KEY:-}" ]] && echo "TOKEN LEAK scip-java" >>"$(dirname "$0")/../calls"
while [[ $# -gt 0 ]]; do
  [[ "$1" == "--output" ]] && find . -name '*.java' -not -path '*/target/*' -printf '%P\\0' >"$2"
  shift
done
"""
    + _SCALA_PAYLOADS
)

# A Scala-only root's plain Maven build.
_FAKE_MVN = (
    """#!/usr/bin/env bash
echo "mvn $*" >>"$(dirname "$0")/../calls"
echo "mvn in $PWD" >>"$(dirname "$0")/../calls"
[[ -n "${LOOM_API_KEY:-}" ]] && echo "TOKEN LEAK mvn" >>"$(dirname "$0")/../calls"
"""
    + _SCALA_PAYLOADS
)

# scip-java 0.14.2 over a Maven build: its index documents the Java files javac compiles,
# each in a `src/<set>/java/` directory of its module (the nearest pom above it) whose
# pom does not declare pom packaging; any other Java file, test data or a sample, has no
# document. With no document it writes an empty index when its argv holds
# --aggregate-allow-empty-index, and otherwise fails as scip-java does.
_JAVAC_SCIP_JAVA = """#!/usr/bin/env bash
echo "scip-java $*" >>"$(dirname "$0")/../calls"
echo "scip-java in $PWD" >>"$(dirname "$0")/../calls"
out="" empty="" prev=""
for arg in "$@"; do
  [[ "$prev" == "--output" ]] && out=$arg
  [[ "$arg" == "--aggregate-allow-empty-index" ]] && empty=1
  prev=$arg
done
docs=()
while IFS= read -r -d '' src; do
  mod=$(dirname "$src")
  while [[ "$mod" != "." && ! -e "$mod/pom.xml" ]]; do mod=$(dirname "$mod"); done
  grep -q '<packaging>pom</packaging>' "$mod/pom.xml" 2>/dev/null && continue
  rel=$src
  [[ "$mod" != "." ]] && rel=${src#"$mod"/}
  [[ "$rel" =~ ^src/[^/]+/java/ ]] && docs+=("$src")
done < <(find . -name '*.java' -not -path '*/target/*' -printf '%P\\0')
if ((${#docs[@]} == 0)) && [[ -z "$empty" ]]; then echo "No SCIP shards found" >&2; exit 1; fi
: >"$out"
for doc in "${docs[@]}"; do printf '%s\\0' "$doc" >>"$out"; done
"""


_POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.example</groupId>
  <artifactId>__ARTIFACT__</artifactId>
  <version>0.1.0</version>
</project>
"""


def _reactor_pom(artifact: str, *modules: str, packaging: str = "jar", extra: str = "") -> str:
    """A pom whose default reactor lists `modules`; `extra` goes inside `<project>`."""
    listed = "".join(f"<module>{m}</module>" for m in modules)
    return _POM.replace("__ARTIFACT__", artifact).replace(
        "</project>",
        f"  <packaging>{packaging}</packaging>\n  <modules>{listed}</modules>\n{extra}</project>",
    )


def _java_roots(*names: str) -> dict[str, str]:
    """A Maven root per name, each a jar with one Java source in `src/main/java`."""
    files = {}
    for name in names:
        files[f"{name}/pom.xml"] = _POM.replace("__ARTIFACT__", name)
        files[f"{name}/src/main/java/{name.title()}.java"] = f"class {name.title()} {{}}\n"
    return files


def _failing_in(
    fake: str, *dirs: str, rc: int = 1, output: str = "[ERROR] COMPILATION ERROR"
) -> str:
    """`fake`, which logs its run and then exits `rc` after printing `output` when it runs
    in a directory named one of `dirs`."""
    case = "|".join(f"*/{d}" for d in dirs)
    exit_line = f'case "$PWD" in {case}) echo "{output}"; exit {rc} ;; esac\n'
    log = 'echo "scip-java in $PWD" >>"$(dirname "$0")/../calls"\n'
    if log not in fake:
        log = 'echo "mvn in $PWD" >>"$(dirname "$0")/../calls"\n'
    return fake.replace(log, log + exit_line, 1)


def _reporting(fake: str, needle: str, word: str) -> str:
    """`fake`, which also logs `word` when its MAVEN_OPTS holds `needle`."""
    return fake.replace(
        "#!/usr/bin/env bash\n",
        f'#!/usr/bin/env bash\n[[ "$MAVEN_OPTS" == *"{needle}"* ]] && '
        f'echo "{word}" >>"$(dirname "$0")/../calls"\n',
        1,
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(work: Path, text: str, name: str) -> str:
    (work / "pom.xml").write_text(_POM)
    (work / name).write_text(text)
    _git(work, "add", "pom.xml", name)
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", text)
    return _git(work, "rev-parse", "HEAD")


def _commit_all(work: Path, message: str) -> str:
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)
    return _git(work, "rev-parse", "HEAD")


def _bins(
    tmp_path: Path,
    *,
    mvn: str = _FAKE_MVN,
    scip_java: str = _FAKE_SCIP_JAVA,
    python: str = _FAKE_PYTHON,
) -> Path:
    """The stub `python`, `scip-java` and `mvn` in `tmp_path/bin`, which log to
    `tmp_path/calls`."""
    bins = tmp_path / "bin"
    bins.mkdir(exist_ok=True)
    for name, body in (("python", python), ("scip-java", scip_java), ("mvn", mvn)):
        (bins / name).write_text(body)
        (bins / name).chmod(0o755)
    return bins


def _harness(
    bins: Path,
    *args: str,
    script: Path = _SCRIPT,
    cwd: Path | None = None,
    unset: tuple[str, ...] = (),
    merge: bool = False,
    **env: str,
) -> subprocess.CompletedProcess[str]:
    """The script with `args` and the stub bins in `bins`, in this process's
    environment less the names in `unset`, plus `env`; `merge` puts stderr on stdout, as
    the worker reads the harness."""
    full = {name: value for name, value in os.environ.items() if name not in unset}
    full |= {
        "PYTHON": str(bins / "python"),
        "SCIP_JAVA": str(bins / "scip-java"),
        "MAVEN": str(bins / "mvn"),
        **env,
    }
    stderr = subprocess.STDOUT if merge else subprocess.PIPE
    return subprocess.run(
        ["bash", str(script), *args],
        env=full,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=stderr,
        text=True,
    )


def _offline_pass(
    tmp_path: Path, work: Path, base: str, head: str, **env: str
) -> subprocess.CompletedProcess[str]:
    """An offline pass over `work` from `base` (or `--full`) to `head` with the stub
    bins under `tmp_path`, writing `tmp_path/delta.json`."""
    env = {"DELTA_OUT": str(tmp_path / "delta.json"), **env}
    return _harness(tmp_path / "bin", str(work), base, head, **env)


def _offline(tmp_path: Path, work: Path, base: str, head: str, **env: str) -> str:
    """An `_offline_pass` that succeeds; the stubs' call log."""
    done = _offline_pass(tmp_path, work, base, head, **env)
    assert done.returncode == 0, done.stderr
    return (tmp_path / "calls").read_text()


def _repos(tmp_path: Path, name: str, text: str, second_file: str = "") -> dict[str, object]:
    """A bare clone at c1 and a checkout cloned from it, plus the stub bins.
    `second_file`: the file the second commit touches instead of `name` (a
    docs-only window exercises the watermark's advance path)."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    c1 = _commit(work, text, name)
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(bare), str(checkout)], check=True)
    c2 = _commit(work, text.upper(), second_file or name)
    _git(work, "push", "-q", str(bare), "main")
    return {
        "c1": c1,
        "c2": c2,
        "bare": bare,
        "checkout": checkout,
        "bin": _bins(tmp_path),
        "calls": tmp_path / "calls",
    }


@pytest.fixture
def repos(tmp_path: Path) -> dict[str, object]:
    return _repos(tmp_path, "a.java", "class A {}\n")


@pytest.fixture
def scala_repos(tmp_path: Path) -> dict[str, object]:
    return _repos(tmp_path, "a.scala", "object A {}\n")


def _script(r: dict[str, object], *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    """The script with the stub bins, `extra` in its env, no ambient DELTA_OUT."""
    default = (str(r["checkout"]), "http://loom", "org", "code-x")
    return _harness(
        Path(str(r["bin"])),
        *(args or default),
        unset=("DELTA_OUT", "DELTA_OUT_DIR"),
        **{"LOOM_API_KEY": "k", **extra},
    )


# When the fast tier reached git_head, as the identity read gives it.
_REACHED_AT = 1_760_000_000
# The keep rules of an entry that keeps the whole tree.
_KEEP_ALL = json.dumps({"path_prefixes": [""]})


def _ident(
    wm: object,
    head: object,
    bare: object,
    tier: str = "jvm",
    keep: str = _KEEP_ALL,
    owner: str = "",
) -> str:
    """The identity read's fields as the stub `python` takes them: org, namespace,
    watermark, git_head, bare clone, tier, owner, indexed_at and the keep rules,
    `|`-separated, an empty field for one the state does not hold."""
    fields = ("org", "code-x", str(wm), str(head), str(bare), tier, owner, str(_REACHED_AT), keep)
    return "|".join(fields)


def _run(
    r: dict[str, object], *, wm: str, head: str, bare: str, tier: str = "jvm"
) -> tuple[str, str]:
    done = _script(r, FAKE_IDENT=_ident(wm, head, bare, tier))
    done.check_returncode()
    calls = Path(str(r["calls"]))
    return done.stdout, calls.read_text() if calls.exists() else ""


def test_an_upload_indexes_git_head_and_leaves_the_checkout_with_its_edits(repos) -> None:
    """The checkout sits at c1 with an uncommitted edit to a tracked file: the pass
    builds c2, the worktree's commit, and the checkout keeps its HEAD and its edit."""
    checkout = Path(str(repos["checkout"]))
    (checkout / "a.java").write_text("class A { int localEdit; }\n")
    bins = Path(str(repos["bin"]))
    (bins / "scip-java").write_text(
        _FAKE_SCIP_JAVA + 'sed "s/^/built /" a.java >>"$(dirname "$0")/../calls"\n'
    )
    out, calls = _run(repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]))
    assert "current" not in out
    assert _git(checkout, "rev-parse", "HEAD") == repos["c1"]
    assert (checkout / "a.java").read_text() == "class A { int localEdit; }\n"
    assert "built CLASS A {}" in calls  # c2's text, not c1's nor the edit
    assert f"--commit {repos['c2']}" in calls
    assert f"--base {repos['c1']}" in calls
    # the module prefix is baked into the pass index at merge time, not at
    # convert time
    assert "--prefix" in calls
    assert "changed a.java" in calls
    assert "scip-java index" in calls


def test_the_watermark_at_git_head_is_current_wherever_the_checkout_sits(repos) -> None:
    out, calls = _run(repos, wm=str(repos["c2"]), head=str(repos["c2"]), bare=str(repos["bare"]))
    assert f"jvm tier current at {repos['c2']}" in out
    assert calls == ""


def test_an_entry_naming_no_jvm_producer_gets_no_jvm_pass(repos) -> None:
    """An entry whose producers name no jvm tier, inferred or another tier's (the
    identity read gives an empty tier for both), is neither fetched into nor built."""
    out, calls = _run(
        repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]), tier=""
    )
    assert "names no jvm producer" in out
    assert calls == ""
    assert _git(Path(str(repos["checkout"])), "rev-parse", "HEAD") == repos["c1"]


def test_an_unseeded_git_head_indexes_nothing(repos) -> None:
    out, calls = _run(repos, wm="", head="", bare=str(repos["bare"]))
    assert "git_head not seeded" in out
    assert calls == ""


def test_scala_sources_run_the_build_and_the_semanticdb_converter(scala_repos) -> None:
    out, calls = _run(
        scala_repos,
        wm=str(scala_repos["c1"]),
        head=str(scala_repos["c2"]),
        bare=str(scala_repos["bare"]),
    )
    assert "mvn " in calls
    assert "semanticdb_to_scip.py" in calls
    assert "scip-java index" not in calls


def test_a_scala_pass_logs_no_line_per_payload_or_source(tmp_path: Path) -> None:
    """The payload scan, the conversion and the retirement print no line per
    directory, file or source: a pass over a module of many Scala sources, each
    with its payload, names none of them on either stream, so the output of a
    pass over a large tree is its failures and skips."""
    r = _repos(tmp_path, "a.scala", "object A {}\n")
    checkout = Path(str(r["checkout"]))
    (checkout / "src").mkdir()
    sources = [f"src/Source{i:02d}.scala" for i in range(12)]
    for name in sources:
        (checkout / name).write_text(f"object {Path(name).stem}\n")
    _git(checkout, "add", "src")
    _git(checkout, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "many")
    head = _git(checkout, "rev-parse", "HEAD")
    # one payload per source, named for its module-relative path as the plugin names it
    (Path(str(r["bin"])) / "mvn").write_text(
        "#!/usr/bin/env bash\n"
        'echo "mvn $*" >>"$(dirname "$0")/../calls"\n'
        "find . -name '*.scala' -not -path '*/target/*' | while IFS= read -r f; do\n"
        '  out="target/classes/META-INF/semanticdb/${f#./}.semanticdb"\n'
        '  mkdir -p "$(dirname "$out")" && : >"$out"\n'
        "done\n"
    )
    done = _script(r, FAKE_IDENT=_ident(r["c1"], head, r["bare"]))
    done.check_returncode()
    calls = Path(str(r["calls"])).read_text()
    assert "semanticdb_to_scip.py" in calls
    assert all(f"changed {name}" in calls for name in sources)  # every source was in the pass
    for name in ["a.scala", *sources]:
        assert Path(name).name not in done.stderr + done.stdout


def test_delta_out_mode_converts_without_uploading(repos) -> None:
    delta = Path(str(repos["calls"])).parent / "delta.json"
    done = _script(repos, str(repos["checkout"]), "--full", str(repos["c1"]), DELTA_OUT=str(delta))
    done.check_returncode()
    calls = Path(str(repos["calls"])).read_text()
    assert f"--dry-run {delta}" in calls  # one delta for the whole pass
    assert "--loom-url" not in calls
    assert "--path-prefix" not in calls  # module prefixes are baked into the index


def _ident_snippet() -> str:
    """The Python the script runs for the entry's identity, as written in it."""
    text = _SCRIPT.read_text()
    start = text.index('"$PYTHON" - <<PYEOF\n') + len('"$PYTHON" - <<PYEOF\n')
    return text[start : text.index("\nPYEOF", start)]


@pytest.fixture
def identity(monkeypatch):
    """`identity(entries, state)` gives the identity read `entries` as the configured
    repos and `state` as the store's rows, for `org`/`code-x`; it returns the store."""

    def install(entries, state=None, *, worker_here=False):
        repo = AsyncMock()
        repo.all_state.return_value = state or {}
        monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
        monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
        monkeypatch.setattr(repo_entries, "configured_repos", lambda: list(entries))
        monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
        # whether the in-process worker runs the tier on this host (on, on Linux)
        monkeypatch.setattr(scip_jvm_delta, "runs_here", lambda: worker_here)
        monkeypatch.setenv("ORG_ARG", "org")
        monkeypatch.setenv("NS_ARG", "code-x")
        return repo

    return install


@pytest.mark.parametrize(
    ("producer", "extras", "tier"),
    [
        ("", (), ""),
        ("", ("jvm",), "jvm"),
        ("jvm", (), "jvm"),
        ("jvm", ("python",), "jvm"),
        ("go", (), ""),
        ("typescript", (), ""),
        ("python", (), ""),
        ("python", ("jvm",), "jvm"),
        ("", ("python",), ""),  # an inferred primary with python extras names no jvm tier
        ("clang", (), ""),
    ],
)
def test_only_an_entry_naming_jvm_gets_the_jvm_pass(
    identity, capsys, producer, extras, tier
) -> None:
    """The identity read gives the jvm tier to an entry that names `jvm` as its
    producer or an extra one, whatever its other tiers are; an entry naming another
    producer, or none (no build file infers the jvm tier), gets an empty tier and no pass."""
    identity(
        [
            repo_config(
                org="org", namespace="code-x", scip_producer=producer, scip_extra_producers=extras
            )
        ]
    )

    exec(_ident_snippet(), {})

    assert capsys.readouterr().out.split("\0")[5] == tier


def test_the_identity_read_of_a_namespace_without_an_entry_gives_no_tier(identity, capsys) -> None:
    """A namespace no configured entry names reads as one without a jvm tier, so the
    script stops before it reads the keep rules it has none of."""
    identity([])

    exec(_ident_snippet(), {})

    assert capsys.readouterr().out.split("\0")[5:9] == ["", "", "0", "{}"]


def test_the_identity_read_gives_when_the_fast_tier_reached_git_head(identity, capsys) -> None:
    """The delta's indexed_at is git_head's write time on the clock of the server that
    wrote it, not the harness host's: the watermark's time then says which fast-tier
    rows the build saw."""
    reached = datetime(2026, 12, 1, 9, 30, 5)  # naive UTC, as ClickHouse returns it
    identity(
        [repo_config(org="org", namespace="code-x", scip_producer="jvm")],
        {
            "git_head": {"value": "b" * 40, "updated_at": reached},
            "scip_commit_jvm": {"value": "a" * 40, "updated_at": datetime(2026, 11, 30)},
        },
    )

    exec(_ident_snippet(), {})

    *fields, end = capsys.readouterr().out.split("\0")
    assert end == ""  # every field ends in a NUL
    org, ns, wm, head, _bare, tier, _owner, indexed_at, _keep = fields
    assert (org, ns, wm, head, tier) == ("org", "code-x", "a" * 40, "b" * 40, "jvm")
    assert int(indexed_at) == 1_796_117_405  # 2026-12-01T09:30:05Z


def test_the_identity_read_gives_the_rules_the_apply_keeps_paths_by(identity, capsys) -> None:
    """The last field is the entry's path prefixes and its path denylist as the apply
    builds it (`denylist_for`): the harness picks the roots to build by them."""
    cfg = repo_config(
        org="org",
        namespace="code-x",
        scip_producer="jvm",
        path_prefixes=("app/", "lib/"),
        exclude=("src/it/**",),
        include_contrib_paths=("contrib/x",),
    )
    identity([cfg])

    exec(_ident_snippet(), {})

    keep = json.loads(capsys.readouterr().out.split("\0")[8])
    assert keep.pop("path_prefixes") == ["app/", "lib/"]
    rules = Denylist(**{k: tuple(v) if isinstance(v, list) else v for k, v in keep.items()})
    assert rules == denylist_for(cfg)


def test_the_identity_read_keeps_a_field_holding_a_space_whole(identity, capsys) -> None:
    """Every field ends in a NUL: a bare clone under a directory name holding a space
    is one field, and the tier after it keeps its place."""
    identity(
        [
            repo_config(
                org="org", namespace="code-x", scip_producer="jvm", git_dir="/srv/bare clones/x.git"
            )
        ],
        {"git_head": {"value": "b" * 40, "updated_at": None}},
    )

    exec(_ident_snippet(), {})

    fields = capsys.readouterr().out.split("\0")
    assert fields[2:6] == ["", "b" * 40, "/srv/bare clones/x.git", "jvm"]


@pytest.mark.parametrize(
    ("worker_here", "producer", "extras", "owner"),
    [
        (True, "jvm", (), "worker"),
        (True, "python", ("jvm",), "worker"),  # a further tier the entry names
        (False, "jvm", (), ""),  # switched off, or off Linux: the worker skips every pass
    ],
)
def test_the_identity_read_names_the_worker_that_owns_the_tier(
    identity, capsys, worker_here, producer, extras, owner
) -> None:
    """The seventh field is `worker` when the in-process worker runs here and owns the
    entry's jvm tier, so the upload yields to it; empty otherwise."""
    identity(
        [
            repo_config(
                org="org", namespace="code-x", scip_producer=producer, scip_extra_producers=extras
            )
        ],
        worker_here=worker_here,
    )

    exec(_ident_snippet(), {})

    assert capsys.readouterr().out.split("\0")[5:7] == ["jvm", owner]


def test_the_identity_read_of_an_entry_naming_no_jvm_tier_names_no_owner(identity, capsys) -> None:
    """An entry whose producers name another tier gets neither the jvm tier nor an owner,
    whether the worker runs here or not."""
    identity([repo_config(org="org", namespace="code-x", scip_producer="python")], worker_here=True)

    exec(_ident_snippet(), {})

    assert capsys.readouterr().out.split("\0")[5:7] == ["", ""]


def test_upload_yields_to_the_worker(repos) -> None:
    """The identity read names the worker as the tier's owner: the upload exits 0 with
    the yield line last, fetches nothing and builds nothing."""
    done = _script(
        repos,
        FAKE_IDENT=_ident(repos["c1"], repos["c2"], repos["bare"], owner="worker"),
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == (
        ">> code-x: the code_scip_jvm_delta worker owns the jvm tier — skipping"
    )
    assert not Path(str(repos["calls"])).exists()
    checkout = Path(str(repos["checkout"]))
    seen = subprocess.run(
        ["git", "-C", str(checkout), "cat-file", "-e", f"{repos['c2']}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    assert seen.returncode != 0  # git_head was never fetched


def test_upload_runs_when_the_worker_does_not_own(repos) -> None:
    """An empty owner with the jvm tier: the upload fetches git_head and builds it."""
    out, calls = _run(repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]))
    assert "owns the jvm tier" not in out
    assert "scip-java index" in calls
    assert f"--commit {repos['c2']}" in calls


def test_an_upload_that_does_not_yield_keeps_the_entry_s_rules(tmp_path: Path) -> None:
    """The keep rules are the ninth field, after the owner: an entry indexing `app/`
    beside the roots `app` and `tools` builds `app` alone."""
    work, head = _tree(tmp_path, "rules-work", _java_roots("app", "tools"))
    r = {"checkout": work, "bin": _bins(tmp_path), "calls": "calls"}
    keep = json.dumps({"path_prefixes": ["app/"]})
    done = _script(r, FAKE_IDENT=_ident("", head, "", keep=keep))
    assert done.returncode == 0, done.stderr
    assert [line for line in done.stdout.splitlines() if line.startswith(">> jvm build:")] == [
        ">> jvm build: app (maven)"
    ]


def test_an_upload_fetches_from_a_bare_clone_whose_path_holds_a_space(repos, tmp_path) -> None:
    """An entry whose bare clone sits under a directory name holding a space is
    fetched from that clone and built, not read as an entry naming no jvm producer.
    The checkout's origin is gone, so only the clone can serve git_head."""
    spaced = tmp_path / "bare clones" / "repo.git"
    spaced.parent.mkdir()
    shutil.move(str(repos["bare"]), spaced)
    out, calls = _run(repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(spaced))
    assert "names no jvm producer" not in out
    assert "scip-java index" in calls
    assert f"--commit {repos['c2']}" in calls


def test_an_upload_carries_the_identity_read_s_time_as_indexed_at(repos) -> None:
    _out, calls = _run(repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]))
    assert f"--indexed-at {_REACHED_AT} " in calls


def test_the_identity_read_loads_the_repository_registry_before_listing_entries(
    monkeypatch, capsys
) -> None:
    """The script runs in a fresh process, which has not read the self-service
    registry: `configured_repos` refuses until it is read, so the snippet reads
    it first. The registry and `configured_repos` are the real ones; only the
    store is a stub."""
    repo = AsyncMock()
    repo.all_state.return_value = {}
    repo.registry_rows.return_value = [
        {
            "org": "org",
            "namespace": "code-x",
            "repo": "acme/x",
            "git_branch": "main",
            "active": 1,
            "row_kind": "page",
            "scip_producer": "jvm",
        }
    ]
    monkeypatch.setattr(store_index, "CodeRepo", lambda *a: repo)
    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    repo_registry.reset_for_tests()
    monkeypatch.setenv("ORG_ARG", "org")
    monkeypatch.setenv("NS_ARG", "code-x")

    try:
        exec(_ident_snippet(), {})
    finally:
        repo_registry.reset_for_tests()

    # the jvm tier comes from the registry row: with no entry the read gives an empty tier
    assert capsys.readouterr().out.split("\0")[5] == "jvm"


def test_an_entry_another_instance_indexes_stops_the_identity_read(identity) -> None:
    """This host holds no mirror and no checkout of an entry another Loom instance
    indexes: the identity read exits non-zero before the script reaches git."""
    repo = identity(
        [repo_config(org="org", namespace="code-x", scip_producer="jvm", indexer="external")]
    )

    with pytest.raises(SystemExit, match=r"^run_jvm_delta: .* is indexed by another Loom"):
        exec(_ident_snippet(), {})
    repo.all_state.assert_not_called()


def test_a_name_holding_a_newline_reaches_the_converter_whole(tmp_path: Path) -> None:
    """The path lists are NUL-separated end to end: a tracked source whose name holds
    a newline is one name in the converter's list, not two."""
    work = tmp_path / "w"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / "A.java").write_text("class A {}\n")
    (work / "odd\nname.java").write_text("class B {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    keep_list = _FAKE_PYTHON.replace(
        'echo "py $(basename "$1") $*"',
        'for a in "$@"; do [[ "$prev" == "--changed-files" ]] && cp "$a" "$(dirname "$0")/../changed.list"; prev=$a; done\n'
        'echo "py $(basename "$1") $*"',
    )
    _bins(tmp_path, python=keep_list)
    _offline(tmp_path, work, "--full", head)
    listed = (tmp_path / "changed.list").read_bytes()
    assert sorted(n for n in listed.split(b"\0") if n) == [b"A.java", b"odd\nname.java"]


def test_a_module_name_never_breaks_its_line(tmp_path: Path) -> None:
    """A module directory whose name holds a line break prints escaped on its skip line,
    as the roots step prints a name: the crafted name forges no nothing-built line, so
    the worker reads no note from a pass that built."""
    forged = f"x\n{scip_jvm_delta.NOTHING_BUILT}y"
    pom_packaging = _POM.replace("<version>", "<packaging>pom</packaging>\n  <version>")
    work, head = _tree(
        tmp_path,
        "module-name",
        {
            "pom.xml": _POM.replace("__ARTIFACT__", "root"),
            "A.java": "class A {}\n",
            f"{forged}/pom.xml": pom_packaging.replace("__ARTIFACT__", "doc"),
        },
    )
    _bins(tmp_path)
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 0, done.stderr
    assert f"skip x\\n{scip_jvm_delta.NOTHING_BUILT}y (pom packaging)" in done.stdout.splitlines()
    assert scip_jvm_delta._note(done.stdout + done.stderr) is None


def test_a_root_name_never_breaks_its_build_or_failure_line(tmp_path: Path) -> None:
    """A root directory whose name holds a line break prints escaped on its build line
    and on its failure line, as the roots step prints a name: the crafted name forges no
    nothing-built line, so the worker reads no note from the failed pass."""
    forged = f"x\n{scip_jvm_delta.NOTHING_BUILT}y"
    work, head = _tree(
        tmp_path,
        "root-name",
        {
            f"{forged}/pom.xml": _POM.replace("__ARTIFACT__", "a"),
            f"{forged}/src/main/java/A.java": "class A {}\n",
        },
    )
    _bins(tmp_path, scip_java=_failing_in(_FAKE_SCIP_JAVA, "*"))
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    shown = f"x\\n{scip_jvm_delta.NOTHING_BUILT}y"
    assert f">> jvm build: {shown} (maven)" in done.stdout.splitlines()
    assert done.stderr.splitlines()[-2] == (
        f">> jvm build failed: {shown}: [ERROR] COMPILATION ERROR"
    )
    assert scip_jvm_delta._note(done.stdout + done.stderr) is None


def test_a_failed_index_merge_names_its_root_as_its_build_line_does(tmp_path: Path) -> None:
    """A root whose index does not merge fails the pass on a line that names the root as
    its build line does, escaped, so the name forges no note line; the root built before
    it merged its index."""
    forged = f"x\n{scip_jvm_delta.NOTHING_BUILT}y"
    work, head = _tree(
        tmp_path,
        "merge-fails",
        {
            **_java_roots("a"),
            f"{forged}/pom.xml": _POM.replace("__ARTIFACT__", "b"),
            f"{forged}/src/main/java/B.java": "class B {}\n",
        },
    )
    log = 'echo "py $(basename "$1") $*" >>"$(dirname "$0")/../calls"\n'
    failing_merge = _FAKE_PYTHON.replace(
        log, log + '[[ " $* " == *" --prefix=x"* ]] && { echo "bad index"; exit 1; }\n', 1
    )
    assert failing_merge != _FAKE_PYTHON
    _bins(tmp_path, python=failing_merge)
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    shown = f"x\\n{scip_jvm_delta.NOTHING_BUILT}y"
    assert f"fail {shown}: index merge failed: bad index" in done.stderr.splitlines()
    assert " --prefix=a" in (tmp_path / "calls").read_text()
    assert scip_jvm_delta._note(done.stdout + done.stderr) is None


def test_a_name_starting_with_a_dash_reaches_each_command_as_a_value(tmp_path: Path) -> None:
    """A root directory named `-lib`, and a coordinate whose groupId starts with a dash,
    reach the root reader and the converters in the `--option=value` form, which no
    argument parser reads as an option: the root builds, and its Java and Scala
    documents land under its directory."""
    pom = _POM.replace("com.example", "-acme").replace("__ARTIFACT__", "lib")
    work, head = _tree(
        tmp_path,
        "dash-root",
        {
            "-lib/pom.xml": pom,
            "-lib/src/main/java/A.java": "class A {}\n",
            "-lib/src/main/scala/B.scala": "object B\n",
        },
    )
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head)
    assert [Path(d).name for d in _scip_java_dirs(calls)] == ["-lib"]
    assert sum(" --prefix=-lib " in f"{c} " for c in calls.splitlines()) == 2  # index, payloads
    assert " --package-name=-acme:lib --package-version=0.1.0 " in calls
    assert "deleted -lib/src/main/java/A.java" not in calls
    assert "deleted -lib/src/main/scala/B.scala" not in calls


def test_a_failed_root_named_with_a_dash_gets_its_fixed_line(tmp_path: Path) -> None:
    """The failure reader takes a root directory named `-lib` as the value of `--dir`,
    so the failed root still ends the output on its own fixed line."""
    work, head = _tree(
        tmp_path,
        "dash-failed",
        {
            "-lib/pom.xml": _POM.replace("__ARTIFACT__", "lib"),
            "-lib/src/main/java/A.java": "class A {}\n",
        },
    )
    _bins(tmp_path, scip_java=_failing_in(_FAKE_SCIP_JAVA, "*"))
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: -lib: [ERROR] COMPILATION ERROR",
        _CLOSING,
    ]


def test_a_failed_identity_read_stops_the_script_before_indexing(repos) -> None:
    """When the identity step exits non-zero (an unreadable registry, an
    unreachable ClickHouse), the script stops: no converter runs on an empty
    identity line."""
    done = _script(repos, FAKE_IDENT_EXIT="1")
    calls = Path(str(repos["calls"]))
    assert done.returncode != 0
    assert "identity failed" in done.stderr
    assert "converter" not in (calls.read_text() if calls.exists() else "")


def test_an_unreadable_registry_stops_the_identity_read(monkeypatch) -> None:
    """With the registry unreadable the snippet exits non-zero and names why,
    rather than guessing which entries are configured."""
    monkeypatch.setattr(ch, "get_client", lambda: AsyncMock())
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=False))

    with pytest.raises(SystemExit, match=r"^run_jvm_delta: .*could not be read; retry$"):
        exec(_ident_snippet(), {})


def _coord_snippet() -> str:
    """The coordinate reader the script runs per module, as written in it."""
    text = _SCRIPT.read_text()
    start = text.index("""coord=$("$PYTHON" -c '""") + len("""coord=$("$PYTHON" -c '""")
    return text[start : text.index("\n' ", start)]


@pytest.mark.parametrize(
    ("pom", "want"),
    [
        (
            "tests/fixtures/scip_jvm/reactor/java-mod/pom.xml.template",
            "com.example:java-mod 0.1.0 jar",
        ),
        ("tests/fixtures/scip_jvm/reactor/pom.xml.template", "com.example:reactor 0.1.0 pom"),
    ],
)
def test_the_coordinate_reader_reads_a_module_pom(monkeypatch, capsys, pom: str, want: str) -> None:
    """The snippet the script runs per module gives the coordinate the Scala
    symbols carry and the packaging that says whether the module compiles."""
    monkeypatch.setattr(sys, "argv", ["reader", str(Path(__file__).resolve().parents[2] / pom)])
    exec(_coord_snippet(), {})
    assert capsys.readouterr().out.strip() == want


def test_the_coordinate_reader_reads_a_pom_without_the_maven_namespace(
    monkeypatch, capsys, tmp_path
) -> None:
    """Maven reads a pom that declares no namespace, and so does the reader: an
    aggregator written that way is still pom packaging."""
    pom = tmp_path / "pom.xml"
    pom.write_text(
        "<project><groupId>g</groupId><artifactId>a</artifactId><version>1</version>"
        "<packaging>pom</packaging></project>"
    )
    monkeypatch.setattr(sys, "argv", ["reader", str(pom)])
    exec(_coord_snippet(), {})
    assert capsys.readouterr().out.strip() == "g:a 1 pom"


def test_the_coordinate_reader_falls_back_on_an_unreadable_pom(
    monkeypatch, capsys, tmp_path
) -> None:
    broken = tmp_path / "pom.xml"
    broken.write_text("<project")
    monkeypatch.setattr(sys, "argv", ["reader", str(broken)])
    exec(_coord_snippet(), {})
    assert capsys.readouterr().out.strip() == "jvm:index 0.0.0 jar"


@pytest.fixture
def docs_repos(tmp_path: Path) -> dict[str, object]:
    return _repos(tmp_path, "a.java", "class A {}\n", second_file="readme.txt")


def test_a_window_without_jvm_changes_advances_the_watermark_with_an_empty_delta(
    docs_repos,
) -> None:
    """No root builds (nothing JVM changed), and without a batch the watermark
    never reaches head — each pass would read the same window again. The pass
    uploads one empty delta, the mechanism the python tier uses."""
    r = docs_repos
    out, calls = _run(r, wm=str(r["c1"]), head=str(r["c2"]), bare=str(r["bare"]))
    assert "no jvm changes" in out
    assert "scip-java" not in calls  # nothing was indexed
    assert "--changed-files" in calls  # the empty delta carried the window
    assert "changed " not in calls


def test_a_window_without_jvm_changes_writes_no_delta_in_offline_mode(docs_repos) -> None:
    """Offline output reads no watermark and advances none: a window with no JVM
    change writes no delta at all."""
    r = docs_repos
    # offline output needs the head commit in the checkout, not the checkout at it
    _git(Path(str(r["checkout"])), "fetch", "-q", "origin")
    delta = Path(str(r["calls"])).parent / "delta.json"
    done = _script(r, str(r["checkout"]), str(r["c1"]), str(r["c2"]), DELTA_OUT=str(delta))
    done.check_returncode()
    assert not delta.exists()
    calls = Path(str(r["calls"]))
    assert not calls.exists() or calls.read_text() == ""


def test_failed_root_continues_and_lines_come_last(tmp_path: Path) -> None:
    """Root `a` fails and root `b` still builds after it, so one pass names every failed
    root. The pass then fails before any payload, pass index or delta: a partial upload
    would advance the watermark past the failed root. The failure's fixed line is followed
    by the closing line alone."""
    work, head = _tree(tmp_path, "two-roots", _java_roots("a", "b"))
    _bins(tmp_path, scip_java=_failing_in(_FAKE_SCIP_JAVA, "a"))
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: a: [ERROR] COMPILATION ERROR",
        "jvm harness: a build failed — nothing written, the window retries",
    ]
    assert ">> jvm build: a (maven)\n>> jvm build: b (maven)\n" in done.stdout
    calls = (tmp_path / "calls").read_text()
    assert [Path(d).name for d in _scip_java_dirs(calls)] == ["a", "b"]
    for later in ("--semanticdb-dir", "--paths-out", "scip_to_delta.py"):
        assert later not in calls
    assert not (tmp_path / "delta.json").exists()


def test_the_build_commands_never_see_the_writer_token(repos) -> None:
    """mvn and scip-java run the repository's own build code; the writer
    credential stays with the uploader."""
    _run(repos, wm=str(repos["c1"]), head=str(repos["c2"]), bare=str(repos["bare"]))
    calls = Path(str(repos["calls"])).read_text()
    assert "TOKEN LEAK" not in calls


def test_the_standard_nested_maven_layout_counts_and_prefixes(tmp_path: Path) -> None:
    """A root's sources live under src/main/java: the root's languages see them,
    so scip-java builds it, and the merge prefixes the document path with the
    root's directory."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "m2").mkdir()
    (work / "m2" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "m2"))
    (work / "m2" / "src" / "main" / "java").mkdir(parents=True)
    (work / "m2" / "src" / "main" / "java" / "A.java").write_text("class A {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head)
    assert "scip-java index" in calls  # the nested sources gave the root Java
    assert "--prefix=m2" in calls  # and merged under the root's directory
    assert "--changed-files" in calls  # the full run is bounded to tracked files


def test_every_conversion_writes_its_own_part_and_one_merge_reads_them(tmp_path: Path) -> None:
    """A root's scip-java output and each module's SemanticDB documents each go to a
    part of the pass index of their own, and one merge at the end reads every part in
    the order written: no conversion reads back the index the earlier ones built."""
    work = _payload_work(tmp_path, "parts-work", {"A.java": "class A {}\n"})
    (work / "lib").mkdir()
    (work / "lib" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "lib"))
    (work / "lib" / "B.scala").write_text("object B {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "lib")
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path)
    lines = [line.split() for line in _offline(tmp_path, work, "--full", head).splitlines()]
    runs = [args for args in lines if args[:2] == ["py", "semanticdb_to_scip.py"]]
    *conversions, merge = runs
    parts = [args[args.index("--out") + 1] for args in conversions]
    assert [Path(p).name for p in parts] == ["000001.scip", "000002.scip", "000003.scip"]
    assert all(
        "--merge-from" not in args or args.count("--merge-from") == 1 for args in conversions
    )
    assert [merge[i + 1] for i, a in enumerate(merge) if a == "--merge-from"] == parts
    assert Path(merge[merge.index("--out") + 1]).name == "index.scip"


def test_a_deletions_only_window_tombstones_without_rebuilding(tmp_path: Path) -> None:
    """Every JVM change in the window is a deletion: no document to read, so
    the pass emits the tombstones without building any root or running any
    producer."""
    r = _repos(tmp_path, "a.java", "class A {}\n", second_file="readme.txt")
    checkout = Path(str(r["checkout"]))
    _git(checkout, "rm", "-q", "a.java")
    _git(checkout, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "gone")
    head = _git(checkout, "rev-parse", "HEAD")
    out, calls = _run(r, wm=str(r["c1"]), head=head, bare=str(r["bare"]))
    assert "deletions only" in out
    assert "scip-java index" not in calls  # no rebuild
    assert "mvn " not in calls
    assert "scip_to_delta.py" in calls  # the tombstone delta was converted


@pytest.mark.parametrize("window", ["docs only", "deletions only"])
def test_a_window_that_builds_nothing_checks_nothing_out(tmp_path: Path, window: str) -> None:
    """A docs-only window ends in an empty delta and a deletions-only one in a
    tombstone delta, both read from the two commits: the pass registers no
    worktree of the head commit, so it never pays for a checkout it does not
    build in."""
    r = _repos(tmp_path, "a.java", "class A {}\n", second_file="readme.txt")
    head = str(r["c2"])
    if window == "deletions only":
        checkout = Path(str(r["checkout"]))
        _git(checkout, "rm", "-q", "a.java")
        _git(checkout, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "gone")
        head = _git(checkout, "rev-parse", "HEAD")
    wrap = tmp_path / "git-bin"
    wrap.mkdir()
    log = tmp_path / "git-worktree.log"
    (wrap / "git").write_text(
        "#!/usr/bin/env bash\n"
        f'[[ " $* " == *" worktree "* ]] && echo "git $*" >>"{log}"\n'
        f'exec "{shutil.which("git")}" "$@"\n'
    )
    (wrap / "git").chmod(0o755)
    done = _script(
        r,
        FAKE_IDENT=_ident(r["c1"], head, r["bare"]),
        PATH=f"{wrap}:{os.environ['PATH']}",
    )
    done.check_returncode()
    assert "scip_to_delta.py" in Path(str(r["calls"])).read_text()  # the delta was written
    assert not log.exists(), log.read_text()


@pytest.mark.parametrize("left", ["no payload", "a stale payload"])
def test_scala_only_root_failure(tmp_path: Path, left: str) -> None:
    """A Scala-only root's plain Maven build writes its payloads; when it fails, whatever
    it left in target/ (none, or a payload of a part of the build) is converted by no one:
    the pass fails with the root's fixed line, `./` for the repository root, and the
    watermark holds. A build that printed nothing gives the line no cause."""
    work, head = _tree(
        tmp_path,
        "scala-root",
        {"pom.xml": _POM.replace("__ARTIFACT__", "root"), "a.scala": "object A {}\n"},
    )
    broken = (
        _FAKE_MVN + "exit 1\n"
        if left == "a stale payload"
        else _FAKE_MVN.replace("while IFS=", "exit 1\nwhile IFS=", 1)
    )
    _bins(tmp_path, mvn=broken)
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    assert done.stderr.splitlines()[-2] == ">> jvm build failed: ./"
    calls = (tmp_path / "calls").read_text()
    assert "semanticdb_to_scip.py" not in calls and "scip_to_delta.py" not in calls
    assert not (tmp_path / "delta.json").exists()


def test_a_window_with_no_jvm_source_change_skips_the_rebuild(docs_repos) -> None:
    """A docs-only window rebuilds nothing: the pass emits an empty delta
    and advances the watermark — a full rebuild whose output the filter
    would discard is wasted work. A pom change is NOT this shape: it can
    change what the compiler emits from unchanged files and has its own
    test."""
    r = docs_repos
    work = Path(str(r["checkout"]))
    (work / "readme.txt").write_text("docs only\n")
    _git(work, "add", "readme.txt")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "docs")
    head = _git(work, "rev-parse", "HEAD")
    out, calls = _run(r, wm=str(r["c1"]), head=head, bare=str(r["bare"]))
    assert "no jvm changes" in out
    assert "mvn " not in calls  # no rebuild
    assert "scip_to_delta.py" in calls  # the empty delta advances the watermark


def _no_build_call(calls: Path) -> bool:
    text = calls.read_text() if calls.exists() else ""
    return "mvn " not in text and "scip-java" not in text


def test_jvm_sources_under_no_root_are_retired_with_the_nothing_built_line(
    tmp_path: Path,
) -> None:
    """A tree whose JVM sources lie under no build root (a Mill, Bazel or Ant build, or
    a Maven build whose last pom was deleted) builds nothing: the offline pass says so
    in the nothing-built line, retires every source and exits 0, so the worker records
    a note rather than a failure that would hold the watermark on every pass."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.scala").write_text("object A {}\n")
    head = _commit_all(work, "init")
    _bins(tmp_path)
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 0, done.stderr
    assert (
        ">> jvm: no build root builds this tree: 1 source in no build root (no pom.xml, "
        "Gradle or sbt build file above it; first: a.scala)\n"
    ) in done.stdout
    assert _no_build_call(tmp_path / "calls")
    assert "deleted a.scala" in (tmp_path / "calls").read_text()


def test_a_jvm_source_outside_every_module_is_retired(tmp_path: Path) -> None:
    """A module tree plus a JVM source under no pom: no build compiles it, so the
    pass retires its compiler rows as it does for any source no build documents,
    names it in the left-out line, and the module's own source keeps its document."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "mod").mkdir()
    (work / "mod" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "mod"))
    (work / "mod" / "a.java").write_text("class A {}\n")
    (work / "stray.scala").write_text("object S {}\n")
    head = _commit_all(work, "init")
    _bins(tmp_path)
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 0, done.stderr
    assert (
        ">> jvm: sources left out of the build: 1 source in no build root (no pom.xml, "
        "Gradle or sbt build file above it; first: stray.scala)\n"
    ) in done.stdout
    assert "no build root builds" not in done.stdout
    calls = (tmp_path / "calls").read_text()
    assert "deleted stray.scala" in calls
    assert "deleted mod/a.java" not in calls


def test_a_pom_only_change_reindexes_every_maven_root(tmp_path: Path) -> None:
    """Enabling the semanticdb plugin in a pom makes the unchanged Scala sources of its
    root indexable. A pom-only window must therefore emit the whole root's documents,
    not an empty delta that advances the watermark past sources whose rows never land.
    The sibling root `other` is re-read too: one of its modules can name `mod/pom.xml`
    as its parent by `<relativePath>`, which only its poms tell."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "mod").mkdir()
    (work / "mod" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "mod"))
    (work / "mod" / "a.scala").write_text("object A {}\n")
    (work / "mod" / "b.scala").write_text("object B {}\n")
    (work / "other").mkdir()
    (work / "other" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "other"))
    (work / "other" / "c.java").write_text("class C {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = _git(work, "rev-parse", "HEAD")
    (work / "mod" / "pom.xml").write_text(
        _POM.replace("__ARTIFACT__", "mod").replace("0.1.0", "0.2.0")
    )
    _git(work, "add", "mod/pom.xml")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pom")
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, base, head)
    changed = calls.split("changed ", 1)[1].splitlines() if "changed " in calls else []
    assert "mod/src/main/java" not in str(changed)  # paths are tracked as written
    assert any(c.endswith("a.scala") for c in changed), changed
    assert any(c.endswith("b.scala") for c in changed), changed
    assert "changed other/c.java" in calls
    assert "semanticdb_to_scip.py" in calls  # the root was actually rebuilt


def test_a_root_pom_only_change_reindexes_the_whole_tree(tmp_path: Path) -> None:
    """A single-module tree keeps its pom at the repository root, the build root
    `.`, which owns every source. A plugin declaration or compiler setting there
    affects every source, so the pom-only window must expand to all of them —
    skipping `.` is the common Maven layout being left unindexed."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / "a.scala").write_text("object A {}\n")
    (work / "b.java").write_text("class B {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = _git(work, "rev-parse", "HEAD")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root").replace("0.1.0", "0.2.0"))
    _git(work, "add", "pom.xml")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pom")
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, base, head)
    changed = calls.split("changed ", 1)[1].splitlines() if "changed " in calls else []
    assert any(c.endswith("a.scala") for c in changed), changed
    assert any(c.endswith("b.java") for c in changed), changed


def test_a_parent_module_does_not_convert_its_nested_modules_payloads(tmp_path: Path) -> None:
    """A parent with its own JVM sources and a child with SemanticDB must
    not convert the child's payloads under the parent's prefix: the chain
    map keeps the first (wrong) qualified name and cross-module edges bind
    to the parent-prefixed copy. The semanticdb walk excludes nested module
    trees, just as the source count does."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / "root.scala").write_text("object Root {}\n")
    (work / "child").mkdir()
    (work / "child" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "child"))
    (work / "child" / "child.scala").write_text("object Child {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head)
    # the root's conversion must never name the child's semanticdb tree
    root_conversions = [line for line in calls.splitlines() if "semanticdb_to_scip.py" in line]
    for line in root_conversions:
        assert "child/" not in line, line
    assert any("--prefix=child" in line for line in root_conversions)


def test_a_non_root_parent_does_not_convert_its_child_payloads(tmp_path: Path) -> None:
    """The semanticdb walk runs inside the module, so payload dirs are
    module-relative while DIRS is repository-relative. A non-root parent
    with its own sources must still exclude its child's payloads — the
    root-only comparison missed this and pinned the child's qualified names
    under the parent's prefix."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "parent").mkdir()
    (work / "parent" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "parent"))
    (work / "parent" / "root.scala").write_text("object Root {}\n")
    (work / "parent" / "child").mkdir()
    (work / "parent" / "child" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "child"))
    (work / "parent" / "child" / "child.scala").write_text("object Child {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head)
    for line in calls.splitlines():
        if "semanticdb_to_scip.py" in line and "--prefix=parent" in line:
            assert "--semanticdb-dir ./child/" not in line, line
    assert any("--prefix=parent/child" in line for line in calls.splitlines())


def _last_pom_deleted(tmp_path: Path) -> tuple[Path, str, str, str]:
    """`mod/pom.xml` and `mod/A.java` at the first commit, the pom deleted at the second,
    the source edited at the third."""
    work = tmp_path / "deletion-work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "mod").mkdir()
    (work / "mod" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "mod"))
    (work / "mod" / "A.java").write_text("class A {}\n")
    base = _commit_all(work, "init")
    (work / "mod" / "pom.xml").unlink()
    head = _commit_all(work, "pom gone")
    (work / "mod" / "A.java").write_text("class A { int n; }\n")
    return work, base, head, _commit_all(work, "edit A")


def test_a_tree_whose_last_pom_is_deleted_retires_its_sources_on_every_pass(
    tmp_path: Path,
) -> None:
    """The only pom is deleted while its source remains: the source lies under no root,
    so the deletion pass and a later window that changes the source each build nothing,
    print the nothing-built line, retire the source and exit 0."""
    work, base, head, later = _last_pom_deleted(tmp_path)
    _bins(tmp_path)
    for window in ((base, head), (head, later)):
        (tmp_path / "calls").unlink(missing_ok=True)
        done = _offline_pass(tmp_path, work, *window)
        assert done.returncode == 0, (window, done.stderr)
        assert (
            ">> jvm: no build root builds this tree: 1 source in no build root (no pom.xml, "
            "Gradle or sbt build file above it; first: mod/A.java)\n"
        ) in done.stdout
        assert _no_build_call(tmp_path / "calls"), window
        calls = (tmp_path / "calls").read_text()
        assert "deleted mod/A.java" in calls and "changed mod/A.java" not in calls


def test_an_upload_of_a_tree_no_root_builds_uploads_nothing(tmp_path: Path) -> None:
    """An upload has no note to record, and `entry-lock --tier` would record ok: the
    nothing-built line ends it with exit 1 before the window, with nothing uploaded and
    no worktree added, so the watermark holds."""
    work, base, head, _ = _last_pom_deleted(tmp_path)
    r = {"checkout": work, "bin": _bins(tmp_path), "calls": tmp_path / "calls"}
    done = _script(r, FAKE_IDENT=_ident(base, head, ""))
    assert done.returncode == 1
    assert ">> jvm: no build root builds this tree: " in done.stdout
    assert (
        "jvm harness: no build root builds this tree — nothing uploaded, the watermark holds"
        in done.stderr
    )
    assert not (tmp_path / "calls").exists()  # no build, no converter, no upload
    assert _git(work, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_the_build_commands_see_only_an_allowlisted_environment(tmp_path: Path) -> None:
    """mvn and scip-java run repository-controlled build code. A deployment
    credential in the uploader's environment (a synthetic ClickHouse password
    here) must not reach them — the writer token was not the only secret."""
    work = tmp_path / "env-work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / "A.java").write_text("class A {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    leaky_mvn = _FAKE_MVN.replace(
        'echo "mvn $*" >>"$(dirname "$0")/../calls"',
        'echo "mvn $*" >>"$(dirname "$0")/../calls"\n[[ -n "${CLICKHOUSE_PASSWORD:-}" ]] && echo "CREDENTIAL LEAK mvn" >>"$(dirname "$0")/../calls"',
    )
    leaky_java = _FAKE_SCIP_JAVA.replace(
        'echo "scip-java $*" >>"$(dirname "$0")/../calls"',
        'echo "scip-java $*" >>"$(dirname "$0")/../calls"\n[[ -n "${CLICKHOUSE_PASSWORD:-}" ]] && echo "CREDENTIAL LEAK scip-java" >>"$(dirname "$0")/../calls"',
    )
    _bins(tmp_path, scip_java=leaky_java, mvn=leaky_mvn)
    calls = _offline(
        tmp_path, work, "--full", head, CLICKHOUSE_PASSWORD="synthetic-deployment-secret"
    )
    assert "CREDENTIAL LEAK" not in calls


# What a build may see: jvm_build.py's allowlist, the pass's Gradle home and coursier
# cache it names (GRADLE_USER_HOME never an inherited one), and what bash sets in every
# process it starts.
_BUILD_ENV_NAMES = (
    {"PATH", "HOME", "JAVA_HOME", "MAVEN_OPTS", "LANG", "TMPDIR"}
    | {"GRADLE_USER_HOME", "COURSIER_CACHE"}
    | {
        name
        for proxy in ("http_proxy", "https_proxy", "no_proxy", "all_proxy")
        for name in (proxy, proxy.upper())
    }
)
_SHELL_NAMES = {"PWD", "OLDPWD", "SHLVL", "_"}


def test_an_upload_s_builds_see_no_variable_outside_the_allowlist(repos) -> None:
    """Upload mode holds the writer token and the deployment's own credentials (the
    ClickHouse password, a signing secret, a cloud key): mvn and scip-java run the
    repository's build code and see none of them, nor any other variable the
    allowlist does not name."""
    bins = Path(str(repos["bin"]))
    seen = bins.parent / "build-env"
    dump = f'env | cut -d= -f1 >>"{seen}"\n'
    for name, body in (("mvn", _FAKE_MVN), ("scip-java", _FAKE_SCIP_JAVA)):
        (bins / name).write_text(
            body.replace("#!/usr/bin/env bash\n", "#!/usr/bin/env bash\n" + dump)
        )
    r = repos
    done = _script(
        r,
        FAKE_IDENT=_ident(r["c1"], r["c2"], r["bare"]),
        LOOM_CH_PASSWORD="ch-secret",
        CLICKHOUSE_PASSWORD="ch-secret",
        LOOM_JWT_SECRET="jwt-secret",
        AWS_SECRET_ACCESS_KEY="cloud-secret",
        GITHUB_TOKEN="gh-secret",
    )
    done.check_returncode()
    names = set(seen.read_text().split())
    assert "scip-java index" in Path(str(r["calls"])).read_text()
    assert names - _BUILD_ENV_NAMES - _SHELL_NAMES == set()


def test_no_hook_of_the_checkout_runs_in_a_pass(tmp_path: Path) -> None:
    """The checkout's core.hooksPath names a tracked directory, as husky sets it, so
    its hooks are files of the indexed repository. A hook would run outside the
    build sandbox with the harness's whole environment, the ClickHouse password
    included: neither the upload's fetch nor the worktree an upload or an
    offline pass adds runs one."""
    marker = tmp_path / "hook-ran"
    work = tmp_path / "work"
    (work / ".hooks").mkdir(parents=True)
    _git(work, "init", "-q", "-b", "main")
    for hook in ("post-checkout", "reference-transaction"):
        (work / ".hooks" / hook).write_text(f'#!/usr/bin/env bash\nenv >>"{marker}.{hook}"\n')
        (work / ".hooks" / hook).chmod(0o755)
    _git(work, "add", ".hooks")
    c1 = _commit(work, "class A {}\n", "a.java")
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(bare), str(checkout)], check=True)
    _git(checkout, "config", "core.hooksPath", ".hooks")
    c2 = _commit(work, "class A { int b; }\n", "a.java")
    _git(work, "push", "-q", str(bare), "main")
    bins = _bins(tmp_path)
    upload = _harness(
        bins,
        str(checkout),
        "http://loom",
        "org",
        "code-x",
        unset=("DELTA_OUT", "DELTA_OUT_DIR"),
        LOOM_API_KEY="k",
        LOOM_CH_PASSWORD="ch-secret",
        FAKE_IDENT=_ident(c1, c2, bare),
    )
    assert upload.returncode == 0, upload.stderr
    assert "scip-java index" in (tmp_path / "calls").read_text()  # the pass built c2
    assert sorted(tmp_path.glob("hook-ran*")) == []
    _offline(tmp_path, checkout, c1, c2, LOOM_CH_PASSWORD="ch-secret")
    assert sorted(tmp_path.glob("hook-ran*")) == []


def test_a_deleted_parent_pom_does_not_retire_a_surviving_child_module(tmp_path: Path) -> None:
    """The root's pom is deleted, so no root holds the top any more and `child` is a
    root of its own. Every source under the deleted pom's directory is re-read: the
    child's live Java source is rebuilt from its new root, not retired. `Root.java`,
    which lies under no root now, is retired on the deletion pass, named in the
    left-out line, and retired again by a later window that changes it, which succeeds
    as the deletion pass did."""
    work = _payload_work(
        tmp_path,
        "parent-work",
        {
            "child/pom.xml": _POM.replace("__ARTIFACT__", "child"),
            "child/A.java": "class A {}\n",
            "Root.java": "class Root {}\n",
        },
    )
    base = _git(work, "rev-parse", "HEAD")
    (work / "pom.xml").unlink()
    head = _commit_all(work, "parent pom gone")
    _bins(tmp_path)
    done = _offline_pass(tmp_path, work, base, head)
    assert done.returncode == 0, done.stderr
    assert "sources left out of the build: 1 source in no build root" in done.stdout
    assert "first: Root.java)" in done.stdout
    text = (tmp_path / "calls").read_text()
    assert "changed child/A.java" in text  # the live child is rebuilt
    assert "deleted child/A.java" not in text
    assert "deleted Root.java" in text
    for name in ("Root.java", "child/A.java"):
        (work / name).write_text("class Edited {}\n")
    later = _commit_all(work, "edit both")
    (tmp_path / "calls").unlink()
    text = _offline(tmp_path, work, head, later)
    assert "deleted Root.java" in text
    assert "deleted child/A.java" not in text


def test_offline_builds_resolve_into_the_pass_cache_not_the_host(tmp_path: Path) -> None:
    """DELTA_OUT mode builds without the sandbox helper, but Maven must still resolve into
    the pass's own cache — a manual offline run must not write into the operator's
    ~/.m2."""
    work, head = _tree(
        tmp_path,
        "offline-work",
        {"pom.xml": _POM.replace("__ARTIFACT__", "root"), "A.java": "class A {}\n"},
    )
    _bins(tmp_path, scip_java=_reporting(_FAKE_SCIP_JAVA, "-Dmaven.repo.local=", "PASS CACHE"))
    assert "PASS CACHE" in _offline(tmp_path, work, "--full", head, MAVEN_OPTS="")


def test_jvm_flags_in_maven_opts_still_use_the_pass_cache(tmp_path: Path) -> None:
    """MAVEN_OPTS carrying only JVM flags is not a repository override: the
    pass-local repository must still be appended."""
    work, head = _tree(
        tmp_path,
        "jvm-opts-work",
        {"pom.xml": _POM.replace("__ARTIFACT__", "root"), "A.java": "class A {}\n"},
    )
    checking = _reporting(_FAKE_SCIP_JAVA, "-Dmaven.repo.local=", "PASS CACHE")
    _bins(tmp_path, scip_java=_reporting(checking, "-Xmx2g", "JVM FLAG KEPT"))
    text = _offline(tmp_path, work, "--full", head, MAVEN_OPTS="-Xmx2g")
    assert "PASS CACHE" in text and "JVM FLAG KEPT" in text


def test_the_sandbox_requirement_reaches_the_build_job(tmp_path: Path) -> None:
    """An operator's LOOM_CODE_SANDBOX_REQUIRED reaches jvm_build.py, which runs in
    the harness's environment and refuses the build when no sandbox can run here."""
    work = tmp_path / "sandbox-work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / "A.java").write_text("class A {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    done = _harness(
        _bins(tmp_path),
        str(work),
        "http://loom",
        "org",
        "code-x",
        LOOM_CODE_SANDBOX_REQUIRED="true",
        FAKE_IDENT=_ident("", head, ""),
        LOOM_API_KEY="k",
    )
    assert done.returncode != 0
    assert "sandbox" in done.stderr.lower()


def _delta_out_build(tmp_path: Path):
    work = tmp_path / "w"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / "A.java").write_text("class A {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path)
    return _offline(tmp_path, work, "--full", head)


def test_a_standalone_offline_run_still_sandboxes_its_build(tmp_path: Path) -> None:
    """DELTA_OUT without JVM_JOB is offline output: no worker runs the harness inside a
    repository job there (the worker sets JVM_JOB), so every build goes through
    jvm_build.py."""
    assert "JVM BUILD JOB" in _delta_out_build(tmp_path)


def test_a_sandbox_requirement_from_a_settings_file_reaches_the_build_job(tmp_path: Path) -> None:
    """An operator can require the sandbox through LOOM_SETTINGS_FILE rather
    than an exported variable. Clearing the environment must not silently
    drop that requirement and start a plain child."""
    settings_file = tmp_path / "loom.yaml"
    settings_file.write_text("version: 1\nsettings:\n  code_sandbox_required: true\n")
    work = tmp_path / "file-config-work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / "A.java").write_text("class A {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    done = _harness(
        _bins(tmp_path),
        str(work),
        "http://loom",
        "org",
        "code-x",
        unset=("LOOM_CODE_SANDBOX_REQUIRED",),
        LOOM_SETTINGS_FILE=str(settings_file),
        LOOM_ENV_FILE="",
        FAKE_IDENT=_ident("", head, ""),
        LOOM_API_KEY="k",
    )
    assert done.returncode != 0
    assert "sandbox" in done.stderr.lower()


def test_a_sandbox_requirement_in_the_loom_root_env_file_holds_from_any_directory(
    tmp_path: Path,
) -> None:
    """The deployment's settings are the Loom root's: the identity read loads its
    `.env` by running there, and so does the build helper. A harness started from
    another directory still refuses to build without the sandbox that `.env`
    requires."""
    root = tmp_path / "loom"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "scip_harness").symlink_to(_SCRIPT.parent)
    (root / ".env").write_text("LOOM_CODE_SANDBOX_REQUIRED=true\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    work = _payload_work(tmp_path, "root-env-work", {"A.java": "class A {}\n"})
    head = _git(work, "rev-parse", "HEAD")
    done = _harness(
        _bins(tmp_path),
        str(work),
        "--full",
        head,
        script=root / "scripts" / "scip_harness" / _SCRIPT.name,
        cwd=elsewhere,
        unset=("LOOM_ENV_FILE", "LOOM_SETTINGS_FILE", "LOOM_CODE_SANDBOX_REQUIRED"),
        DELTA_OUT=str(tmp_path / "delta.json"),
    )
    assert done.returncode != 0
    assert "LOOM_CODE_SANDBOX_REQUIRED is set" in done.stderr
    calls = (tmp_path / "calls").read_text()
    assert f"JVM BUILD JOB in {root}" in calls
    assert "mvn " not in calls and "scip-java index" not in calls


def test_a_build_can_write_none_of_the_pass_s_lists_or_its_index(tmp_path: Path) -> None:
    """A build runs the repository's code: besides the tree and the Maven cache it may
    write only a directory of its own, one per root build, under the pass's directory but
    never that directory itself, so neither the window's lists, the pass index nor another
    root's index is in its reach."""
    work, head = _tree(tmp_path, "w", _java_roots("lib", "svc"))
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head).splitlines()
    (tree,) = {line.removeprefix("JVM BUILD TREE ") for line in calls if "BUILD TREE" in line}
    pass_dir = Path(tree).parent
    writable = [
        Path(line.removeprefix("JVM BUILD WRITABLE ")) for line in calls if "WRITABLE" in line
    ]
    assert len(writable) == len(set(writable)) == 2  # one directory per root build
    for path in writable:
        assert path.parent == pass_dir
        for name in ("changed.txt", "deleted.txt", "kept.txt", "indexed.txt", "idx", "index.scip"):
            assert not (pass_dir / name).is_relative_to(path), path


def test_a_successful_build_does_not_publish_a_stale_payload(tmp_path: Path) -> None:
    """On a reused checkout, removing the semanticdb plugin leaves its old
    output on disk. A successful build that emits no fresh payload converts
    none of it, and the source's old rows are retired: the pass builds a
    worktree of the commit, which holds no earlier output, and leaves the
    checkout's own output where it is."""
    work = tmp_path / "stale-work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / "A.scala").write_text("object A {}\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(work, "rev-parse", "HEAD")
    stale = work / "target" / "classes" / "META-INF" / "semanticdb"
    stale.mkdir(parents=True)
    (stale / "A.scala.semanticdb").write_bytes(b"stale payload from the previous pass")
    # a successful root build that emits NO payload of its own
    quiet_mvn = """#!/usr/bin/env bash
echo "mvn $*" >>"$(dirname "$0")/../calls"
"""
    _bins(tmp_path, mvn=quiet_mvn)
    text = _offline(tmp_path, work, "--full", head)
    assert "semanticdb_to_scip.py" not in text  # no payload was found to convert
    assert "deleted A.scala" in text  # its old compiler rows are retired
    assert (stale / "A.scala.semanticdb").read_bytes() == b"stale payload from the previous pass"


def _payload_work(tmp_path: Path, name: str, scala_files: dict[str, str], pom: str = ""):
    """`scala_files` under a root pom, `pom` or one of its own with no modules, committed."""
    work = tmp_path / name
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(pom or _POM.replace("__ARTIFACT__", "parent"))
    for rel, text in scala_files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return work


def test_a_pass_deletes_nothing_in_the_checkout(tmp_path: Path) -> None:
    """A reused checkout holds tracked SemanticDB fixtures under target/ (enough of
    them that a tracked-file listing cut short by a reader that stops at the first
    line would read as "untracked") and an earlier build's output beside them. The
    pass deletes and writes neither: the build runs in a worktree of the commit,
    the tracked fixtures are excluded from the conversion file by file, the earlier
    output is never converted, and the source no fresh payload names is retired."""
    work = _payload_work(tmp_path, "clean-work", {"A.scala": "object A {}\n"})
    fixtures = work / "target" / "classes" / "META-INF" / "semanticdb" / "fixtures"
    fixtures.mkdir(parents=True)
    for n in range(3000):
        (
            fixtures / f"fixture-{n:05d}-with-a-long-name-to-fill-the-pipe.scala.semanticdb"
        ).write_bytes(b"tracked fixture")
    _git(work, "add", "-f", "target")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fixtures")
    stale = work / "target" / "classes" / "META-INF" / "semanticdb" / "A.scala.semanticdb"
    stale.write_bytes(b"stale output")
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path, mvn='#!/usr/bin/env bash\necho "mvn $*" >>"$(dirname "$0")/../calls"\n')
    text = _offline(tmp_path, work, "--full", head)
    assert _git(work, "status", "--porcelain", "--untracked-files=no") == ""
    assert len(list(fixtures.iterdir())) == 3000
    assert stale.read_bytes() == b"stale output"
    assert text.count("--exclude ") == 3000  # each tracked fixture, by its path in the tree
    assert "deleted A.scala" in text
    # the worktree is gone with the pass
    assert _git(work, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_a_parent_without_payload_does_not_retire_a_live_childs_scala(tmp_path: Path) -> None:
    work = _payload_work(
        tmp_path,
        "nested-work",
        {"Root.scala": "object Root {}\n", "child/A.scala": "object A {}\n"},
    )
    (work / "child" / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "child"))
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "child pom")
    head = _git(work, "rev-parse", "HEAD")
    # The child DOES emit a payload; only the parent has none. The parent
    # must retire Root.scala and leave the live child's sources alone.
    child_mvn = """#!/usr/bin/env bash
echo "mvn $*" >>"$(dirname "$0")/../calls"
mkdir -p child/target/classes/META-INF/semanticdb
: >child/target/classes/META-INF/semanticdb/A.scala.semanticdb
"""
    _bins(tmp_path, mvn=child_mvn)
    text = _offline(tmp_path, work, "--full", head)
    assert "deleted Root.scala" in text
    assert "deleted child/A.scala" not in text


def test_a_failed_settings_resolve_refuses_the_build(tmp_path: Path) -> None:
    """A settings file that cannot be resolved must not silently disable the
    sandbox requirement: no build runs and the pass fails."""
    work = _payload_work(tmp_path, "settings-work", {"A.java": "class A {}\n"})
    head = _git(work, "rev-parse", "HEAD")
    _bins(tmp_path)
    done = _offline_pass(
        tmp_path,
        work,
        "--full",
        head,
        LOOM_SETTINGS_FILE=str(tmp_path / "missing.yaml"),
        LOOM_ENV_FILE="",
    )
    assert done.returncode != 0
    assert "missing.yaml" in done.stderr
    calls = (tmp_path / "calls").read_text()
    assert "JVM BUILD JOB" in calls
    assert "mvn " not in calls and "scip-java index" not in calls


def test_partial_payload_coverage_retires_only_the_missing_sources(tmp_path: Path) -> None:
    """A module whose build emits documents for only some of its Scala
    sources must retire the rows of the missing ones, not keep them live."""
    work = _payload_work(
        tmp_path,
        "partial-work",
        {"a/A.scala": "object A {}\n", "a/B.scala": "object B {}\n"},
    )
    head = _git(work, "rev-parse", "HEAD")
    sem = """#!/usr/bin/env bash
echo "mvn $*" >>"$(dirname "$0")/../calls"
mkdir -p target/classes/META-INF/semanticdb/a
: >target/classes/META-INF/semanticdb/a/A.scala.semanticdb
"""
    _bins(tmp_path, mvn=sem)
    text = _offline(tmp_path, work, "--full", head)
    assert "deleted a/B.scala" in text
    assert "deleted a/A.scala" not in text


def test_a_child_module_without_payload_retires_its_own_sources(tmp_path: Path) -> None:
    """A child module is a prefix of its parent: the exclusion must not
    confuse that with nesting. A child whose plugin was removed has no
    payload, so its own stale sources are retired while a surviving sibling
    module is left alone."""
    work = _payload_work(
        tmp_path,
        "child-work",
        {
            "parent/pom.xml": _POM.replace("__ARTIFACT__", "parent"),
            "parent/Root.scala": "object Root {}\n",
            "parent/child/pom.xml": _POM.replace("__ARTIFACT__", "child"),
            "parent/child/A.scala": "object A {}\n",
        },
        pom=_reactor_pom("root", "parent", "parent/child", packaging="pom"),
    )
    head = _git(work, "rev-parse", "HEAD")
    # Only the parent emits a payload (for its own source); the child has none.
    parent_mvn = """#!/usr/bin/env bash
echo "mvn $*" >>"$(dirname "$0")/../calls"
mkdir -p parent/target/classes/META-INF/semanticdb
: >parent/target/classes/META-INF/semanticdb/Root.scala.semanticdb
"""
    _bins(tmp_path, mvn=parent_mvn)
    text = _offline(tmp_path, work, "--full", head)
    assert "deleted parent/child/A.scala" in text  # the payload-less child's stale rows retire
    assert "deleted parent/Root.scala" not in text  # the parent emitted a document


def test_a_tracked_payload_inside_target_is_not_converted(tmp_path: Path) -> None:
    """A tracked fixture that happens to live under target/ must not be
    converted as fresh output: the conversion excludes it by file, and the
    source's old row is retired instead."""
    work = _payload_work(tmp_path, "tracked-target-work", {"A.scala": "object A {}\n"})
    tracked = work / "target" / "classes" / "META-INF" / "semanticdb" / "A.scala.semanticdb"
    tracked.parent.mkdir(parents=True)
    tracked.write_bytes(b"a tracked fixture inside target/")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tracked payload")
    head = _git(work, "rev-parse", "HEAD")
    # a successful build that emits nothing
    quiet = """#!/usr/bin/env bash
echo "mvn $*" >>"$(dirname "$0")/../calls"
"""
    _bins(tmp_path, mvn=quiet)
    text = _offline(tmp_path, work, "--full", head)
    assert tracked.is_file(), "the tracked fixture was deleted"
    # the tracked file is excluded by file (not the whole directory)
    assert "/tree/target/classes/META-INF/semanticdb/A.scala.semanticdb" in text  # --exclude
    assert "deleted A.scala" in text  # the source's old row is retired


def test_fresh_output_beside_a_tracked_fixture_is_converted(tmp_path: Path) -> None:
    """A directory with a tracked fixture AND fresh output: the fresh payload
    converts, the tracked one is skipped by file, and the fresh source's row
    is not retired."""
    work = _payload_work(
        tmp_path,
        "mixed-work",
        {"A.scala": "object A {}\n", "B.scala": "object B {}\n"},
    )
    tracked = work / "target" / "classes" / "META-INF" / "semanticdb" / "B.scala.semanticdb"
    tracked.parent.mkdir(parents=True)
    tracked.write_bytes(b"a tracked fixture")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tracked fixture")
    # the build emits only A.scala beside the tracked fixture
    head = _git(work, "rev-parse", "HEAD")
    mvn = """#!/usr/bin/env bash
echo "mvn $*" >>"$(dirname "$0")/../calls"
mkdir -p target/classes/META-INF/semanticdb
: >target/classes/META-INF/semanticdb/A.scala.semanticdb
"""
    _bins(tmp_path, mvn=mvn)
    text = _offline(tmp_path, work, "--full", head)
    assert "semanticdb_to_scip.py" in text  # the fresh payload converts
    assert "--exclude" in text  # the tracked fixture is excluded by file
    assert "deleted A.scala" not in text  # the fresh source keeps its row
    assert "deleted B.scala" in text  # the tracked-only source's old row is retired


def test_a_deleted_child_pom_under_a_surviving_parent_retires_the_child_s_sources(
    tmp_path: Path,
) -> None:
    """`a/b/pom.xml` is deleted, and the root's reactor drops it, while `a`, a jar module,
    survives. The deleted pom is a build file of the root `.`, so every source of the
    root is re-read. `a`'s build compiles `a/src/main/java`, not its former child's
    sources, so the child's source is retired rather than left with the rows `b` wrote;
    `a`'s own source is rebuilt."""
    work = _payload_work(
        tmp_path,
        "child-gone",
        {
            "a/pom.xml": _POM.replace("__ARTIFACT__", "a"),
            "a/src/main/java/P.java": "class P {}\n",
            "a/b/pom.xml": _POM.replace("__ARTIFACT__", "b"),
            "a/b/src/main/java/X.java": "class X {}\n",
        },
        pom=_reactor_pom("root", "a", "a/b", packaging="pom"),
    )
    base = _git(work, "rev-parse", "HEAD")
    (work / "a" / "b" / "pom.xml").unlink()
    (work / "pom.xml").write_text(_reactor_pom("root", "a", packaging="pom"))
    (work / "a" / "src" / "main" / "java" / "P.java").write_text("class P { int n; }\n")
    head = _commit_all(work, "child pom gone")
    _bins(tmp_path, scip_java=_JAVAC_SCIP_JAVA)
    calls = _offline(tmp_path, work, base, head)
    assert "scip-java index" in calls
    assert "deleted a/b/src/main/java/X.java" in calls
    assert "changed a/src/main/java/P.java" in calls
    assert "deleted a/src/main/java/P.java" not in calls


@pytest.mark.parametrize("run", ["window", "full"])
def test_a_changed_java_source_the_pass_index_lacks_is_retired(tmp_path: Path, run: str) -> None:
    """A Java source of the pass's change list that no root's index documents (a
    pom's compiler excludes, a source directory Maven no longer reads) is retired, in
    a window and in a full run alike; a source the index documents is not."""
    work = _payload_work(
        tmp_path,
        "uncompiled",
        {"src/main/java/A.java": "class A {}\n", "legacy/Old.java": "class Old {}\n"},
    )
    base = _git(work, "rev-parse", "HEAD")
    for name in ("src/main/java/A.java", "legacy/Old.java"):
        (work / name).write_text("class Edited {}\n")
    head = _commit_all(work, "edit both")
    _bins(tmp_path, scip_java=_JAVAC_SCIP_JAVA)
    calls = _offline(tmp_path, work, base if run == "window" else "--full", head)
    assert "changed legacy/Old.java" in calls
    assert "deleted legacy/Old.java" in calls
    assert "changed src/main/java/A.java" in calls
    assert "deleted src/main/java/A.java" not in calls


def test_a_changed_scala_source_beside_java_payloads_only_is_retired(tmp_path: Path) -> None:
    """A mixed module whose pom no longer declares the Scala plugin, while
    semanticdb-javac still writes Java payloads under its target/: the build
    leaves only `*.java.semanticdb` there. A changed Scala source that no
    document covers is retired by the same rule as a Java source; the Java
    source scip-java documents is not."""
    work = _payload_work(
        tmp_path,
        "mixed-module",
        {"src/main/java/A.java": "class A {}\n", "src/main/scala/S.scala": "object S {}\n"},
    )
    base = _git(work, "rev-parse", "HEAD")
    (work / "src" / "main" / "scala" / "S.scala").write_text("object S { val n = 1 }\n")
    head = _commit_all(work, "edit S")
    java_payloads = (
        _JAVAC_SCIP_JAVA
        + "mkdir -p target/classes/META-INF/semanticdb/src/main/java\n"
        + ": >target/classes/META-INF/semanticdb/src/main/java/A.java.semanticdb\n"
    )
    _bins(tmp_path, scip_java=java_payloads)
    calls = _offline(tmp_path, work, base, head)
    assert "--semanticdb-dir ./target/classes/META-INF/semanticdb" in calls
    assert "changed src/main/scala/S.scala" in calls
    assert "deleted src/main/scala/S.scala" in calls
    assert "deleted src/main/java/A.java" not in calls


@pytest.mark.parametrize(
    ("deleted_poms", "survivor", "retired"),
    [
        # `a/y` sits under the first deleted pom; `x` sorts after it
        (("a/pom.xml", "x/pom.xml"), "a/y", ("a/src/main/java/A.java", "x/src/main/java/X.java")),
        # the root pom and one that sorts after it
        (("pom.xml", "web/pom.xml"), "core", ("web/src/main/java/W.java",)),
    ],
)
def test_two_deleted_poms_leave_a_surviving_module_s_unchanged_source_live(
    tmp_path: Path, deleted_poms: tuple[str, ...], survivor: str, retired: tuple[str, ...]
) -> None:
    """Whichever deleted pom the window lists last, a module that still has its
    pom keeps its unchanged source: it is rebuilt, not retired. Under a surviving
    root `.`, whose reactor lists the survivor, the deleted poms are its build files, so
    every source of the root is re-read; with the root's own pom deleted, every source
    under it is re-read and `core` builds as a root of its own. The sources no surviving
    module claims are retired, on the deletion pass and again by a later window that
    changes them, which succeeds as the deletion pass did."""
    files = {
        f"{survivor}/pom.xml": _POM.replace("__ARTIFACT__", "survivor"),
        f"{survivor}/src/main/java/B.java": "class B {}\n",
    }
    for pom in deleted_poms:
        if pom != "pom.xml":
            files[pom] = _POM.replace("__ARTIFACT__", pom.split("/")[0])
    files.update({path: "class R {}\n" for path in retired})
    work = _payload_work(
        tmp_path, "two-poms-gone", files, pom=_reactor_pom("parent", survivor, packaging="pom")
    )
    base = _git(work, "rev-parse", "HEAD")
    for pom in deleted_poms:
        (work / pom).unlink()
    head = _commit_all(work, "two poms gone")
    _bins(tmp_path, scip_java=_JAVAC_SCIP_JAVA)
    calls = _offline(tmp_path, work, base, head)
    assert f"changed {survivor}/src/main/java/B.java" in calls
    assert f"deleted {survivor}/src/main/java/B.java" not in calls
    for path in retired:
        assert f"deleted {path}" in calls
    for path in (f"{survivor}/src/main/java/B.java", *retired):
        (work / path).write_text("class Edited {}\n")
    later = _commit_all(work, "edit every source")
    (tmp_path / "calls").unlink()
    calls = _offline(tmp_path, work, head, later)
    assert f"deleted {survivor}/src/main/java/B.java" not in calls
    for path in retired:
        assert f"deleted {path}" in calls


@pytest.mark.parametrize("later_pass", ["window", "full"])
def test_a_source_a_deleted_pom_leaves_under_a_reactor_root_is_retired_on_every_pass(
    tmp_path: Path, later_pass: str
) -> None:
    """`mod/pom.xml` is deleted, and the reactor root that survives drops it from its
    modules. The root is pom packaging, so javac compiles nothing of its own: `mod`'s
    source, which no module builds now, gets no document in the root's index and is
    retired by the deletion pass and by every later pass, a window or a full run; `core`'s
    keeps its document. Each pass builds the root once."""
    work = _payload_work(
        tmp_path,
        "reactor",
        {
            "core/pom.xml": _POM.replace("__ARTIFACT__", "core"),
            "core/src/main/java/C.java": "class C {}\n",
            "mod/pom.xml": _POM.replace("__ARTIFACT__", "mod"),
            "mod/src/main/java/A.java": "class A {}\n",
        },
        pom=_reactor_pom("reactor", "core", "mod", packaging="pom"),
    )
    base = _git(work, "rev-parse", "HEAD")
    (work / "mod" / "pom.xml").unlink()
    (work / "pom.xml").write_text(_reactor_pom("reactor", "core", packaging="pom"))
    head = _commit_all(work, "mod pom gone")
    _bins(tmp_path, scip_java=_JAVAC_SCIP_JAVA)
    calls = _offline(tmp_path, work, base, head)
    assert calls.count("scip-java index") == 1
    assert "deleted mod/src/main/java/A.java" in calls
    assert "deleted core/src/main/java/C.java" not in calls
    for path in ("mod/src/main/java/A.java", "core/src/main/java/C.java"):
        (work / path).write_text("class Edited {}\n")
    later = _commit_all(work, "edit both")
    (tmp_path / "calls").unlink()
    calls = _offline(tmp_path, work, head if later_pass == "window" else "--full", later)
    assert calls.count("scip-java index") == 1
    assert "deleted mod/src/main/java/A.java" in calls
    assert "deleted core/src/main/java/C.java" not in calls


def test_scip_java_s_own_payloads_stay_out_of_the_payload_scan(tmp_path: Path) -> None:
    """scip-java writes its Java SemanticDB payloads to `--targetroot`, by default
    the module's `target/semanticdb-targetroot`. The pass sends them to the build's
    own writable directory, outside the tree, so no conversion reads them."""
    work = _payload_work(tmp_path, "targetroot", {"src/main/java/A.java": "class A {}\n"})
    head = _git(work, "rev-parse", "HEAD")
    targetroot_java = """#!/usr/bin/env bash
echo "scip-java $*" >>"$(dirname "$0")/../calls"
root=target/semanticdb-targetroot
while [[ $# -gt 0 ]]; do
  [[ "$1" == "--targetroot" ]] && root=$2
  [[ "$1" == "--output" ]] && find src/main/java -name '*.java' -print0 >"$2"
  shift
done
echo "TARGETROOT $root" >>"$(dirname "$0")/../calls"
mkdir -p "$root/META-INF/semanticdb/src/main/java"
: >"$root/META-INF/semanticdb/src/main/java/A.java.semanticdb"
"""
    quiet_mvn = '#!/usr/bin/env bash\necho "mvn $*" >>"$(dirname "$0")/../calls"\n'
    _bins(tmp_path, mvn=quiet_mvn, scip_java=targetroot_java)
    calls = _offline(tmp_path, work, "--full", head)
    assert "--semanticdb-dir" not in calls
    targetroot = calls.split("TARGETROOT ", 1)[1].splitlines()[0]
    writable = [
        line.split(" ", 3)[3] for line in calls.splitlines() if "JVM BUILD WRITABLE" in line
    ]
    tree = calls.split("JVM BUILD TREE ", 1)[1].splitlines()[0]
    assert not targetroot.startswith(tree + "/")
    assert any(targetroot.startswith(w + "/") for w in writable)
    assert "deleted src/main/java/A.java" not in calls


def test_a_changed_parent_pom_beside_its_child_re_emits_the_child_s_sources(
    tmp_path: Path,
) -> None:
    """`app/pom.xml` names `parent/pom.xml` by `<relativePath>`, so a change to the
    parent (the Scala plugin removed) reaches `app`'s unchanged sources from outside
    its directory. Both sit under the root `.`, so the parent is a build file of that
    root and every source of the root joins the change list: the Scala source no
    build documents any more is retired, and the Java source scip-java documents is
    re-emitted."""
    work = _payload_work(
        tmp_path,
        "sibling-parent",
        {
            "parent/pom.xml": _POM.replace("__ARTIFACT__", "parent"),
            "app/pom.xml": _POM.replace("__ARTIFACT__", "app"),
            "app/src/main/java/A.java": "class A {}\n",
            "app/src/main/scala/S.scala": "object S {}\n",
        },
        pom=_reactor_pom("root", "app", packaging="pom"),
    )
    base = _git(work, "rev-parse", "HEAD")
    (work / "parent" / "pom.xml").write_text(
        _POM.replace("__ARTIFACT__", "parent").replace("0.1.0", "0.2.0")
    )
    head = _commit_all(work, "parent pom drops the plugin")
    _bins(tmp_path, scip_java=_JAVAC_SCIP_JAVA)
    calls = _offline(tmp_path, work, base, head)
    assert "changed app/src/main/scala/S.scala" in calls
    assert "deleted app/src/main/scala/S.scala" in calls
    assert "changed app/src/main/java/A.java" in calls
    assert "deleted app/src/main/java/A.java" not in calls


# Two private-use characters, U+E000 and U+E001, that en_US.UTF-8 collates equal, so
# `sort -u` in that locale keeps one name of the two.
_SAME_IN_EN_US = ("\ue000", "\ue001")


def test_names_a_locale_collates_equal_both_reach_the_converter(tmp_path: Path) -> None:
    """In en_US.UTF-8 two distinct names can compare equal, and `sort -u` keeps one.
    A change to the root pom puts every source of the root in the change list and the
    window deletes two sources: each list keeps both names of a pair, so every source
    is re-emitted or retired, whatever locale the harness runs in."""
    locale = {"LC_ALL": "en_US.UTF-8"}
    pair = "".join(f"{c}\0" for c in _SAME_IN_EN_US).encode()
    kept = subprocess.run(["sort", "-zu"], input=pair, capture_output=True, env=locale)
    if kept.stdout.count(b"\0") != 1:
        pytest.skip("no installed locale here collates the two names equal")
    work = _payload_work(
        tmp_path,
        "collate-work",
        {f"{stem}{c}.java": "class A {}\n" for stem in ("X", "Y") for c in _SAME_IN_EN_US},
    )
    base = _git(work, "rev-parse", "HEAD")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "renamed"))
    for c in _SAME_IN_EN_US:
        (work / f"Y{c}.java").unlink()
    head = _commit_all(work, "pom change, two deletions")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, base, head, **locale)
    for c in _SAME_IN_EN_US:
        assert f"changed X{c}.java" in calls
        assert f"deleted Y{c}.java" in calls


def test_an_upload_builds_no_root_the_entry_keeps_none_of(tmp_path: Path) -> None:
    """`vendor/lib` (the built-in denylist) and `tools` (outside the entry's prefixes)
    hold sources the apply refuses, and their builds would fail: neither gets a build
    line or a build, and the upload builds `app` and uploads its documents, so the pass
    stays green. `src/it/fixture` (an `exclude` glob, an IT fixture whose pom Maven
    cannot resolve) has a `src` segment, so its pom is no root; its refused source is no
    source of the pass, so no note line names it."""
    work, head = _tree(
        tmp_path,
        "keep-work",
        {
            **_java_roots("app", "tools"),
            "vendor/lib/pom.xml": _POM.replace("__ARTIFACT__", "lib"),
            "vendor/lib/src/main/java/V.java": "class V {}\n",
            "src/it/fixture/pom.xml": _POM.replace("__ARTIFACT__", "${artifactId}"),
            "src/it/fixture/src/main/java/F.java": "class F {}\n",
        },
    )
    refused_fail = _failing_in(_FAKE_SCIP_JAVA, "lib", "tools", "fixture")
    r = {"checkout": work, "bin": _bins(tmp_path, scip_java=refused_fail), "calls": "calls"}
    keep = json.dumps(
        {"path_prefixes": ["app/", "vendor/", "src/"], "builtin": True, "patterns": ["src/it/**"]}
    )
    done = _script(r, FAKE_IDENT=_ident("", head, "", keep=keep))
    assert done.returncode == 0, done.stderr
    assert ">> jvm build: app (maven)\n" in done.stdout
    assert ">> jvm build: vendor/lib" not in done.stdout
    assert ">> jvm build: tools" not in done.stdout
    assert "src/it/fixture" not in done.stdout
    assert ">> jvm:" not in done.stdout  # no note line
    calls = (tmp_path / "calls").read_text()
    assert [Path(d).name for d in _scip_java_dirs(calls)] == ["app"]
    assert "--prefix=app" in calls


def _tree(tmp_path: Path, name: str, files: dict[str, str]) -> tuple[Path, str]:
    """A repository holding `files` alone, committed, and its commit."""
    work = tmp_path / name
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    for rel, text in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text)
    return work, _commit_all(work, "init")


def test_a_refused_root_is_in_no_note(tmp_path: Path) -> None:
    """An entry indexing `app/` only, beside a Gradle root `tools` with a source and no
    wrapper: the root gets its skip line, as every skipped root does, but the entry keeps
    none of its sources, so no note line names it and the pass reads as fully built."""
    work, head = _tree(
        tmp_path,
        "refused-root",
        {
            "app/pom.xml": _POM.replace("__ARTIFACT__", "app"),
            "app/src/main/java/A.java": "class A {}\n",
            "tools/settings.gradle": "rootProject.name = 'tools'\n",
            "tools/src/main/java/T.java": "class T {}\n",
        },
    )
    r = {"checkout": work, "bin": _bins(tmp_path), "calls": "calls"}
    done = _script(r, FAKE_IDENT=_ident("", head, "", keep=json.dumps({"path_prefixes": ["app/"]})))
    assert done.returncode == 0, done.stderr
    assert (
        ">> jvm root skipped: tools (gradle: no gradlew wrapper; Gradle is not installed for the tier)\n"
        in done.stdout
    )
    assert ">> jvm:" not in done.stdout
    calls = (tmp_path / "calls").read_text()
    assert calls.count("scip-java index") == 1
    assert "tools/src/main/java/T.java" not in calls  # in no change list, not retired


def test_roots_known_before_a_tree(tmp_path: Path) -> None:
    """The roots are read from the commit: an upload whose window holds no JVM change
    prints them (a Gradle root without its wrapper beside a Maven one, and the left-out
    line naming it) and adds no worktree."""
    work, base = _tree(
        tmp_path,
        "roots-work",
        {
            "svc/pom.xml": _POM.replace("__ARTIFACT__", "svc"),
            "svc/A.java": "class A {}\n",
            "g/build.gradle": "plugins { id 'java' }\n",
            "g/G.java": "class G {}\n",
        },
    )
    (work / "readme.txt").write_text("docs\n")
    head = _commit_all(work, "docs")
    r = {"checkout": work, "bin": _bins(tmp_path), "calls": tmp_path / "calls"}
    done = _script(r, FAKE_IDENT=_ident(base, head, ""))
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith(
        ">> jvm root skipped: g (gradle: no gradlew wrapper; Gradle is not installed for the tier)\n"
        ">> jvm: sources left out of the build: g (gradle: no gradlew wrapper; Gradle is not installed for the tier)\n"
        ">> no jvm changes in "
    ), done.stdout
    assert _git(work, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_an_upload_s_list_holds_every_tracked_path_the_entry_keeps(tmp_path: Path) -> None:
    """An entry indexing `app/` only: the upload's list holds every tracked path under it,
    a pom and a file no build reads included, NUL-terminated in byte order, and no path
    of `tools`. The stub converter copies the list as it reads it."""
    work, head = _tree(
        tmp_path,
        "list-work",
        {"app/README.md": "app\n", **_java_roots("app", "tools")},
    )
    copies_list = _FAKE_PYTHON.replace(
        'echo "py ', 'cp "$TMPDIR/kept.txt" "$(dirname "$0")/../kept.seen"\necho "py ', 1
    )
    r = {"checkout": work, "bin": _bins(tmp_path, python=copies_list), "calls": "calls"}
    done = _script(r, FAKE_IDENT=_ident("", head, "", keep=json.dumps({"path_prefixes": ["app/"]})))
    assert done.returncode == 0, done.stderr
    seen = (tmp_path / "kept.seen").read_bytes()
    assert seen == b"app/README.md\0app/pom.xml\0app/src/main/java/App.java\0"


# ---- JVM_KEPT: the list the DELTA_OUT modes build from ---------------------------------


def _app_and_tools(tmp_path: Path) -> tuple[Path, str]:
    """Two Maven roots, `app` and `tools`, each with one Java source, at one commit."""
    return _tree(tmp_path, "app-and-tools", _java_roots("app", "tools"))


def _kept(tmp_path: Path, *paths: str) -> str:
    """A JVM_KEPT file listing `paths`, NUL-separated, in the order given."""
    kept = tmp_path / "kept.txt"
    kept.write_bytes(b"".join(p.encode() + b"\0" for p in paths))
    return str(kept)


def _scip_java_dirs(calls: str) -> list[str]:
    """The directory of each scip-java run, as the scip-java stubs log it."""
    prefix = "scip-java in "
    return [line.removeprefix(prefix) for line in calls.splitlines() if line.startswith(prefix)]


def test_offline_without_a_list_builds_every_root(tmp_path: Path) -> None:
    work, head = _app_and_tools(tmp_path)
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head)
    assert [Path(d).name for d in _scip_java_dirs(calls)] == ["app", "tools"]


def test_an_offline_run_with_a_kept_list_retires_nothing_outside_it(tmp_path: Path) -> None:
    """JVM_KEPT is how an offline run builds part of a tree: a root that holds no listed
    source is not built and gets no build line, and its sources, which the pass index
    then lacks, are no sources of this run, so none is retired."""
    work, head = _tree(
        tmp_path,
        "partial",
        {
            "a/pom.xml": _POM.replace("__ARTIFACT__", "a"),
            "a/A.java": "class A {}\n",
            "b/pom.xml": _POM.replace("__ARTIFACT__", "b"),
            "b/B.java": "class B {}\n",
        },
    )
    _bins(tmp_path)
    done = _offline_pass(
        tmp_path, work, "--full", head, JVM_KEPT=_kept(tmp_path, "a/A.java", "a/pom.xml")
    )
    assert done.returncode == 0, done.stderr
    assert ">> jvm build: b" not in done.stdout
    calls = (tmp_path / "calls").read_text()
    assert [Path(d).name for d in _scip_java_dirs(calls)] == ["a"]
    assert "deleted b/B.java" not in calls


@pytest.mark.parametrize("named", ["missing", "directory"])
def test_jvm_kept_naming_no_file_exits_2(tmp_path: Path, named: str) -> None:
    work, head = _app_and_tools(tmp_path)
    _bins(tmp_path)
    kept = tmp_path / "none"
    if named == "directory":
        kept.mkdir()
    done = _job_pass(tmp_path, work, head, JVM_KEPT=str(kept))
    assert done.returncode == 2
    assert "JVM_KEPT names no readable file" in done.stderr
    assert not (tmp_path / "calls").exists()  # nothing built


# ---- job mode: the in-server worker's, inside one repository job ------------------------

# What a build sees, one line a run: `opts|<dir>|<MAVEN_OPTS>|<SCIP_JAVA_OPTS>`.
_OPTS_LINE = 'echo "opts|$PWD|$MAVEN_OPTS|${SCIP_JAVA_OPTS:-}" >>"$(dirname "$0")/../calls"\n'
_RECORDING_SCIP_JAVA = _FAKE_SCIP_JAVA.replace(
    "#!/usr/bin/env bash\n", "#!/usr/bin/env bash\n" + _OPTS_LINE, 1
)
# The variables a job-mode run takes from its caller and no other: the test's own
# environment must not decide what the build sees.
_JOB_UNSET = (
    *("DELTA_OUT", "MAVEN_OPTS", "JVM_HEAP_MB", "JVM_M2", "JVM_OWN_HOME", "HTTPS_PROXY"),
    *("JVM_GRADLE_HOME", "GRADLE_USER_HOME", "GRADLE_OPTS"),
)


def _job_tree(tmp_path: Path, name: str = "A.java", text: str = "class A {}\n") -> tuple[Path, str]:
    """A one-module Maven tree at a commit, checked out at it."""
    work = tmp_path / "job-checkout"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "pom.xml").write_text(_POM.replace("__ARTIFACT__", "root"))
    (work / name).write_text(text)
    return work, _commit_all(work, "init")


def _job_pass(
    tmp_path: Path, work: Path, head: str, base: str = "--full", **env: str
) -> subprocess.CompletedProcess[str]:
    env = {
        "JVM_JOB": "1",
        "DELTA_OUT": str(tmp_path / "out" / "delta.json"),
        "HOME": str(tmp_path / "home"),
        **env,
    }
    (tmp_path / "out").mkdir(exist_ok=True)
    return _harness(tmp_path / "bin", str(work), base, head, unset=_JOB_UNSET, **env)


def _calls(tmp_path: Path) -> list[str]:
    return (tmp_path / "calls").read_text().splitlines()


def _opts(tmp_path: Path) -> list[tuple[str, list[str], list[str]]]:
    """Each recorded build's directory, MAVEN_OPTS and SCIP_JAVA_OPTS, as the recording
    stubs log them, in build order."""
    out = []
    for line in _calls(tmp_path):
        if line.startswith("opts|"):
            _, where, maven, scip = line.split("|")
            out.append((where, maven.split(), scip.split()))
    return out


def test_job_mode_needs_delta_out(repos) -> None:
    done = _harness(
        Path(str(repos["bin"])),
        str(repos["checkout"]),
        "http://loom",
        unset=_JOB_UNSET,
        JVM_JOB="1",
        LOOM_API_KEY="k",
    )
    assert done.returncode == 2
    assert "JVM_JOB runs inside a repository job" in done.stderr
    assert not Path(str(repos["calls"])).exists()  # nothing read, fetched or built


def test_job_mode_builds_in_the_checkout(tmp_path: Path) -> None:
    work, head = _job_tree(tmp_path)
    _bins(tmp_path, scip_java=_RECORDING_SCIP_JAVA)
    done = _job_pass(tmp_path, work, head)
    assert done.returncode == 0, done.stderr
    where = [line.removeprefix("scip-java in ") for line in _calls(tmp_path) if " in /" in line]
    assert [Path(w).resolve() for w in where] == [work.resolve()]
    assert _git(work, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_job_mode_refuses_checkout_not_at_head(tmp_path: Path) -> None:
    work, first = _job_tree(tmp_path)
    (work / "B.java").write_text("class B {}\n")
    second = _commit_all(work, "second")
    _git(work, "checkout", "-q", first)
    _bins(tmp_path)
    done = _job_pass(tmp_path, work, second)
    assert done.returncode == 2
    assert f"the checkout is at {first}, not {second}" in done.stderr
    calls = tmp_path / "calls"
    assert not calls.exists() or "scip-java" not in calls.read_text()


def test_job_mode_runs_no_build_job(tmp_path: Path) -> None:
    """Job mode is already the worker's repository job: a nested build job could not
    start there (the job's seccomp filter refuses a new user namespace)."""
    work, head = _job_tree(tmp_path)
    failing_helper = _FAKE_PYTHON.replace(
        'if [[ "$1" == *jvm_build.py ]]; then',
        'if [[ "$1" == *jvm_build.py ]]; then\n'
        '  echo "JVM BUILD JOB" >>"$(dirname "$0")/../calls"; exit 1',
    )
    _bins(tmp_path, python=failing_helper)
    done = _job_pass(tmp_path, work, head)
    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text()
    assert "JVM BUILD JOB" not in calls
    assert "scip-java index" in calls and " install" not in calls


@pytest.mark.parametrize(("heap", "want"), [("2048", "2048"), ("", "4096")])
def test_job_mode_jvm_options(tmp_path: Path, heap: str, want: str) -> None:
    work, head = _job_tree(tmp_path)
    _bins(tmp_path, scip_java=_RECORDING_SCIP_JAVA)
    m2 = tmp_path / "entry-m2"
    env = {"JVM_M2": str(m2), "MAVEN_OPTS": "-Xmx64g -Dinherited=1"}
    if heap:
        env["JVM_HEAP_MB"] = heap
    done = _job_pass(tmp_path, work, head, **env)
    assert done.returncode == 0, done.stderr
    [(_, maven, scip)] = _opts(tmp_path)
    tmp = [o.removeprefix("-Djava.io.tmpdir=") for o in maven if o.startswith("-Djava.io.tmpdir=")]
    assert len(tmp) == 1 and tmp[0].endswith("/jtmp")
    # inside the root build's own directory under the pass's work directory, beside the delta
    assert Path(tmp[0]).parent.parent.parent == tmp_path / "out"
    assert maven == [
        f"-Xmx{want}m",
        f"-Djava.io.tmpdir={tmp[0]}",
        f"-Dmaven.repo.local={m2}",
        f"-Dmaven.compiler.maxmem={want}m",
        f"-Duser.home={tmp_path / 'home'}",
    ]
    assert scip == [f"-Xmx{want}m", f"-Djava.io.tmpdir={tmp[0]}"]
    assert m2.is_dir()


def test_job_mode_relay_settings(tmp_path: Path) -> None:
    work, head = _job_tree(tmp_path)
    _bins(tmp_path)
    done = _job_pass(tmp_path, work, head, JVM_OWN_HOME="1", HTTPS_PROXY="http://127.0.0.1:3128")
    assert done.returncode == 0, done.stderr
    root = ET.parse(tmp_path / "home" / ".m2" / "settings.xml").getroot()
    proxies = sorted(
        (p.findtext("protocol"), p.findtext("host"), p.findtext("port")) for p in root.iter("proxy")
    )
    assert proxies == [("http", "127.0.0.1", "3128"), ("https", "127.0.0.1", "3128")]


def test_job_mode_writes_delta_version_3(tmp_path: Path) -> None:
    """The real converter on a Scala tree no payload documents: its source retires."""
    work, head = _job_tree(tmp_path, "a.scala", "object A {}\n")
    real_converter = _FAKE_PYTHON.replace(
        'if [[ "$1" == *utf8_paths.py || "$1" == *jvm_roots.py || "$1" == "-c" ]]',
        'if [[ "$1" == *utf8_paths.py || "$1" == *jvm_roots.py || "$1" == *scip_to_delta.py || "$1" == "-c" ]]',
    )
    _bins(
        tmp_path,
        python=real_converter,
        mvn='#!/usr/bin/env bash\necho "mvn $*" >>"$(dirname "$0")/../calls"\n',
    )
    done = _job_pass(tmp_path, work, head)
    assert done.returncode == 0, done.stderr
    delta = json.loads((tmp_path / "out" / "delta.json").read_text())
    assert delta["delta_version"] == 3
    assert delta["commit"] == head


def test_job_mode_builds_no_root_the_list_lacks(tmp_path: Path) -> None:
    """The worker's list names `app`'s paths alone, not in byte order: `tools` holds no
    listed source, so it gets no build line and no build."""
    work, head = _app_and_tools(tmp_path)
    _bins(tmp_path)
    kept = _kept(tmp_path, "app/src/main/java/App.java", "app/pom.xml")
    done = _job_pass(tmp_path, work, head, JVM_KEPT=kept)
    assert done.returncode == 0, done.stderr
    assert ">> jvm build: tools" not in done.stdout
    calls = (tmp_path / "calls").read_text()
    assert [Path(d).resolve() for d in _scip_java_dirs(calls)] == [(work / "app").resolve()]


# ---- one build per Maven root the pass touches ------------------------------------------

_CLOSING = "jvm harness: a build failed — nothing written, the window retries"
_NO_DEFAULT_REACTOR = "no Java or Scala source in its default reactor"


def _maven_skips() -> list[str]:
    """The harness's MAVEN_SKIPS array, as bash reads it."""
    text = _SCRIPT.read_text()
    start = text.index("MAVEN_SKIPS=(")
    block = text[start : text.index(")", start) + 1]
    out = subprocess.run(
        ["bash", "-c", block + '\nprintf "%s\\0" "${MAVEN_SKIPS[@]}"'],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return out.split("\0")[:-1]


_GOALS = ["--batch-mode", "--no-transfer-progress", "-U", "package", "-DskipTests"]


def _runs(calls: str, tool: str) -> list[list[str]]:
    """The argv of each `tool` run (`scip-java`, `mvn`), as the stubs log it."""
    return [
        line.split()[1:]
        for line in calls.splitlines()
        if line.startswith(f"{tool} ") and not line.startswith(f"{tool} in ")
    ]


def _langs(tmp_path: Path, work: Path, head: str, root: str) -> str:
    """What jvm_roots.py `langs` prints for the maven root at `root`."""
    paths = tmp_path / "langs-paths.txt"
    paths.write_bytes(
        subprocess.run(
            ["git", "-C", str(work), "ls-tree", "-r", "-z", "--name-only", head],
            check=True,
            capture_output=True,
        ).stdout
    )
    done = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT.parent / "jvm_roots.py"),
            "langs",
            "--repo",
            str(work),
            "--commit",
            head,
            "--paths",
            str(paths),
            "--root",
            root,
        ],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _reactor_tree(tmp_path: Path) -> tuple[Path, str]:
    """One Maven root whose pom-packaged reactor lists three Java modules."""
    files = {"pom.xml": _reactor_pom("root", "a", "b", "c", packaging="pom")}
    for name in ("a", "b", "c"):
        files[f"{name}/pom.xml"] = _POM.replace("__ARTIFACT__", name)
        files[f"{name}/src/main/java/{name.upper()}.java"] = f"class {name.upper()} {{}}\n"
    return _tree(tmp_path, "reactor", files)


def _svc_and_lib(tmp_path: Path, **more: str) -> tuple[Path, str]:
    """Maven roots `lib` and `svc`, each a jar with Java sources, at one commit."""
    files = {
        "lib/pom.xml": _POM.replace("__ARTIFACT__", "lib"),
        "lib/src/main/java/com/acme/lib/Util.java": "package com.acme.lib;\nclass Util {}\n",
        "svc/pom.xml": _POM.replace("__ARTIFACT__", "svc"),
        "svc/src/main/java/com/acme/svc/Api.java": "package com.acme.svc;\nclass Api {}\n",
        "svc/src/main/java/com/acme/svc/Old.java": "package com.acme.svc;\nclass Old {}\n",
        **more,
    }
    return _tree(tmp_path, "svc-and-lib", files)


def test_one_scip_java_run_per_maven_root(tmp_path: Path) -> None:
    """A reactor of three modules builds once: scip-java drives Maven's `package` over the
    whole default reactor, with the targetroot and the index in the build's own directory
    under the pass's, an empty index allowed, and every skip property; code generators
    (antrun, exec) still run."""
    work, head = _reactor_tree(tmp_path)
    _bins(tmp_path)
    [args] = _runs(_offline(tmp_path, work, "--full", head), "scip-java")
    rw = Path(args[3]).parent
    assert rw.parent.parent == tmp_path  # the build's directory, under the pass's
    assert args[:8] == [
        "index",
        "--build-tool=Maven",
        "--targetroot",
        str(rw / "tr"),
        "--output",
        str(rw / "idx.scip"),
        "--aggregate-allow-empty-index",
        "--",
    ]
    assert args[8:] == [*_GOALS, *_maven_skips()]
    for skip in ("-Dassembly.skipAssembly=true", "-Djib.skip=true"):
        assert skip in args
    assert "-Dspring-boot.repackage.skip=true" in args
    assert not any(a.startswith(("-Dmaven.antrun.skip", "-Dexec.skip")) for a in args)


def test_no_root_install(tmp_path: Path) -> None:
    work, head = _reactor_tree(tmp_path)
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head)
    assert _runs(calls, "mvn") == []
    assert not any("install" in args for args in _runs(calls, "scip-java"))


def test_window_builds_only_touched_roots(tmp_path: Path) -> None:
    work, base = _svc_and_lib(tmp_path)
    (work / "svc/src/main/java/com/acme/svc/Api.java").write_text("class Api { int n; }\n")
    head = _commit_all(work, "edit Api")
    _bins(tmp_path)
    done = _offline_pass(tmp_path, work, base, head)
    assert done.returncode == 0, done.stderr
    assert ">> jvm build: svc (maven)\n" in done.stdout
    assert ">> jvm build: lib" not in done.stdout
    assert [Path(d).name for d in _scip_java_dirs((tmp_path / "calls").read_text())] == ["svc"]


def test_build_file_change_builds_its_root_only(tmp_path: Path) -> None:
    """A root's own `.mvn/` file re-reads that root alone; a changed pom re-reads every
    Maven root (test_a_pom_only_change_reindexes_every_maven_root)."""
    work, base = _svc_and_lib(tmp_path, **{"lib/.mvn/maven.config": "-B\n"})
    (work / "lib/.mvn/maven.config").write_text("-B -e\n")
    head = _commit_all(work, "lib maven config")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, base, head)
    assert [Path(d).name for d in _scip_java_dirs(calls)] == ["lib"]


def test_deletions_only_builds_nothing(tmp_path: Path) -> None:
    work, base = _svc_and_lib(tmp_path)
    (work / "svc/src/main/java/com/acme/svc/Old.java").unlink()
    head = _commit_all(work, "drop Old")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, base, head)
    assert _runs(calls, "scip-java") == [] and _runs(calls, "mvn") == []
    assert "deleted svc/src/main/java/com/acme/svc/Old.java" in calls


def test_full_run_builds_every_root_with_sources(tmp_path: Path) -> None:
    work, head = _svc_and_lib(tmp_path, **{"empty/pom.xml": _POM.replace("__ARTIFACT__", "e")})
    _bins(tmp_path)
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 0, done.stderr
    assert ">> jvm build: empty" not in done.stdout
    assert [Path(d).name for d in _scip_java_dirs((tmp_path / "calls").read_text())] == [
        "lib",
        "svc",
    ]


def test_scala_only_root_runs_plain_maven(tmp_path: Path) -> None:
    """A root whose default reactor holds Scala and no Java runs Maven's goals itself:
    scip-java would add no document, and the build writes the SemanticDB payloads."""
    work, head = _tree(
        tmp_path,
        "scala-only",
        {"pom.xml": _POM.replace("__ARTIFACT__", "s"), "src/main/scala/S.scala": "object S\n"},
    )
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head)
    assert _runs(calls, "scip-java") == []
    assert _runs(calls, "mvn") == [[*_GOALS, *_maven_skips()]]
    where = [line.removeprefix("mvn in ") for line in calls.splitlines() if "mvn in " in line]
    assert [Path(w).name for w in where] == ["tree"]  # the root, at the top of the worktree
    assert "--semanticdb-dir ./target/classes/META-INF/semanticdb" in calls
    assert "deleted src/main/scala/S.scala" not in calls


def test_scala_only_root_uses_its_wrapper(tmp_path: Path) -> None:
    """The same root with an executable `mvnw` builds with it, as scip-java would."""
    calls = tmp_path / "calls"
    wrapper = f'#!/usr/bin/env bash\necho "mvnw $*" >>"{calls}"\n' + _SCALA_PAYLOADS
    work, _ = _tree(
        tmp_path,
        "wrapped",
        {
            "pom.xml": _POM.replace("__ARTIFACT__", "s"),
            "src/main/scala/S.scala": "object S\n",
            "mvnw": wrapper,
        },
    )
    (work / "mvnw").chmod(0o755)
    head = _commit_all(work, "an executable wrapper")
    _bins(tmp_path)
    text = _offline(tmp_path, work, "--full", head)
    assert _runs(text, "mvnw") == [[*_GOALS, *_maven_skips()]]
    assert _runs(text, "mvn") == [] and _runs(text, "scip-java") == []
    assert "deleted src/main/scala/S.scala" not in text


def test_scala_reactor_with_resource_java_runs_plain_maven(tmp_path: Path) -> None:
    """A Java file under `src/<set>/resources/` is copied, never compiled: a reactor of
    Scala beside one runs plain Maven, and the resource, which no build documents, is
    retired."""
    plugin = (
        "<build><plugins><plugin><groupId>net.alchim31.maven</groupId>"
        "<artifactId>scala-maven-plugin</artifactId></plugin></plugins></build>\n"
    )
    work, head = _tree(
        tmp_path,
        "scala-reactor",
        {
            "pom.xml": _reactor_pom("root", "core", packaging="pom"),
            "core/pom.xml": _POM.replace("</project>", plugin + "</project>"),
            "core/src/main/scala/example/User.scala": "package example\nclass User\n",
            "core/src/test/resources/Fixture.java": "class Fixture {}\n",
        },
    )
    assert _langs(tmp_path, work, head, ".") == "scala\n"
    _bins(tmp_path)
    calls = _offline(tmp_path, work, "--full", head)
    assert _runs(calls, "scip-java") == []
    assert len(_runs(calls, "mvn")) == 1
    assert "deleted core/src/main/scala/example/User.scala" not in calls
    assert "deleted core/src/test/resources/Fixture.java" in calls


def test_no_compiled_java_is_an_empty_index(tmp_path: Path) -> None:
    """scip-java writes an index with no document when javac compiled no Java, which the
    harness's --aggregate-allow-empty-index allows: the root builds, its Scala documents
    land, and the Java file no build documents is retired. Without the flag scip-java
    fails the root."""
    # a pom-packaged root listing the Scala module `core`, beside `docs/Example.java`,
    # which the root owns and no javac compiles
    work, head = _tree(
        tmp_path,
        "no-compiled-java",
        {
            "pom.xml": _reactor_pom("root", "core", packaging="pom"),
            "core/pom.xml": _POM.replace("__ARTIFACT__", "core"),
            "core/src/main/scala/C.scala": "object C\n",
            "docs/Example.java": "class Example {}\n",
        },
    )
    assert _langs(tmp_path, work, head, ".") == "java scala\n"
    _bins(tmp_path, scip_java=_JAVAC_SCIP_JAVA + _SCALA_PAYLOADS)
    calls = _offline(tmp_path, work, "--full", head)
    [args] = _runs(calls, "scip-java")
    assert "--aggregate-allow-empty-index" in args
    assert "deleted core/src/main/scala/C.scala" not in calls
    assert "deleted docs/Example.java" in calls
    # the same pass with a harness that drops the flag fails the root
    copy = tmp_path / "loom" / "scripts" / "scip_harness"
    shutil.copytree(_SCRIPT.parent, copy, ignore=shutil.ignore_patterns("__pycache__"))
    script = copy / _SCRIPT.name
    text = script.read_text()
    assert text.count(" --aggregate-allow-empty-index") == 1
    script.write_text(text.replace(" --aggregate-allow-empty-index", ""))
    done = _harness(
        tmp_path / "bin",
        str(work),
        "--full",
        head,
        script=script,
        DELTA_OUT=str(tmp_path / "flagless.json"),
    )
    assert done.returncode == 1
    assert "No SCIP shards found" in done.stderr
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: ./: No SCIP shards found",
        _CLOSING,
    ]


def _java_root(tmp_path: Path) -> tuple[Path, str]:
    return _tree(
        tmp_path,
        "java-root",
        {"pom.xml": _POM.replace("__ARTIFACT__", "r"), "src/main/java/A.java": "class A {}\n"},
    )


def _failed(tmp_path: Path, scip_java: str) -> subprocess.CompletedProcess[str]:
    """A full offline pass over `_java_root` with `scip_java`, which fails."""
    work, head = _java_root(tmp_path)
    _bins(tmp_path, scip_java=scip_java)
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1, done.stdout
    assert not (tmp_path / "delta.json").exists()
    return done


_LOGS = 'echo "scip-java $*" >>"$(dirname "$0")/../calls"\n'


def test_scip_java_failure_is_a_build_failure(tmp_path: Path) -> None:
    fake = f'#!/usr/bin/env bash\n{_LOGS}echo "[ERROR] COMPILATION ERROR : A.java"\nexit 1\n'
    done = _failed(tmp_path, fake)
    assert "[ERROR] COMPILATION ERROR : A.java" in done.stderr  # the log's tail
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: ./: [ERROR] COMPILATION ERROR : A.java",
        _CLOSING,
    ]


def test_a_log_ending_mid_line_never_joins_the_fixed_line(tmp_path: Path) -> None:
    """A build whose output ends without a line break (a JVM killed mid-line, a job's raw
    output) has its tail end on one before the fixed line: a marker the build printed
    stays a line of its log, and the record reads the fixed line's kind."""
    forged = ">> jvm dependencies unavailable: x"
    done = _failed(tmp_path, f"#!/usr/bin/env bash\n{_LOGS}printf '%s' '{forged}'\nexit 1\n")
    assert done.stderr.splitlines()[-3:] == [
        forged,
        f">> jvm build failed: ./: {forged}",
        _CLOSING,
    ]
    from server.code.domain.index import tier_health

    tail = (done.stdout + done.stderr)[-compiler_tier.HARNESS_TAIL_CHARS :]
    assert tier_health.classify(tail) == "jvm_build"


def test_no_index_guard(tmp_path: Path) -> None:
    done = _failed(tmp_path, f"#!/usr/bin/env bash\n{_LOGS}")
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: ./ (scip-java wrote no index)",
        _CLOSING,
    ]


def test_a_linked_index_is_not_read(tmp_path: Path) -> None:
    """The index is taken out of the build's directory only as a regular file: a link
    the build planted there, to an index elsewhere, is no index."""
    fake = (
        f"#!/usr/bin/env bash\n{_LOGS}"
        'elsewhere="$(dirname "$0")/../elsewhere.scip"\n'
        "printf 'src/main/java/A.java\\0' >\"$elsewhere\"\n"
        'while [[ $# -gt 0 ]]; do [[ "$1" == "--output" ]] && ln -s "$elsewhere" "$2"; shift; done\n'
    )
    done = _failed(tmp_path, fake)
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: ./ (scip-java wrote no index)",
        _CLOSING,
    ]
    assert "--merge-from" not in (tmp_path / "calls").read_text()


def _builds(tmp_path: Path) -> list[tuple[list[str], list[str], list[str]]]:
    """Each recorded scip-java run's argv, MAVEN_OPTS and SCIP_JAVA_OPTS, in build
    order: the recording stub logs its options line just before its argv."""
    out, opts = [], None
    for line in _calls(tmp_path):
        if line.startswith("opts|"):
            _, _, maven, scip = line.split("|")
            opts = (maven.split(), scip.split())
        elif line.startswith("scip-java index ") and opts is not None:
            out.append((line.split()[1:], *opts))
            opts = None
    return out


def test_each_root_build_gets_its_own_tmpdir(tmp_path: Path) -> None:
    """In job mode every JVM of a root's build takes its temporary directory from the
    build's own directory, the targetroot's parent, which no other root's build shares."""
    work, head = _tree(tmp_path, "two-roots", _java_roots("a", "b"))
    _bins(tmp_path, scip_java=_RECORDING_SCIP_JAVA)
    done = _job_pass(tmp_path, work, head, JVM_HEAP_MB="2048")
    assert done.returncode == 0, done.stderr
    builds = _builds(tmp_path)
    assert len(builds) == 2
    dirs = []
    for args, maven, scip in builds:
        rw = Path(args[args.index("--targetroot") + 1]).parent
        assert f"-Djava.io.tmpdir={rw}/jtmp" in maven
        assert scip == ["-Xmx2048m", f"-Djava.io.tmpdir={rw}/jtmp"]
        dirs.append(rw)
    assert dirs[0] != dirs[1]


def test_root_with_neither_language_is_skipped(tmp_path: Path) -> None:
    """A root whose pom lists `extra` only under `<profiles>`: its default reactor holds
    no Java or Scala, so no build of it would write a document. It is skipped, and the
    window's change to `extra`'s source retires that source's rows."""
    profile = "<profiles><profile><id>x</id><modules><module>extra</module></modules></profile></profiles>\n"
    work, base = _tree(
        tmp_path,
        "profile-only",
        {
            "pom.xml": _reactor_pom("root", packaging="pom", extra=profile),
            "extra/pom.xml": _POM.replace("__ARTIFACT__", "extra"),
            "extra/src/main/java/E.java": "class E {}\n",
        },
    )
    (work / "extra/src/main/java/E.java").write_text("class E { int n; }\n")
    head = _commit_all(work, "edit E")
    _bins(tmp_path)
    done = _offline_pass(tmp_path, work, base, head)
    assert done.returncode == 0, done.stderr
    assert f">> jvm root skipped: ./ (maven: {_NO_DEFAULT_REACTOR})\n" in done.stdout
    assert f">> jvm: no build root builds this tree: ./ (maven: {_NO_DEFAULT_REACTOR})\n" in (
        done.stdout
    )
    calls = (tmp_path / "calls").read_text()
    assert _runs(calls, "scip-java") == [] and _runs(calls, "mvn") == []
    assert "deleted extra/src/main/java/E.java" in calls


def test_repository_heap_in_jvm_config_wins(tmp_path: Path) -> None:
    """The mvn launcher puts the `jvm.config` of the nearest `.mvn/` at or above the
    directory it builds in before MAVEN_OPTS, so a root whose nearest one sets -Xmx gets a
    MAVEN_OPTS without the tier's, which would otherwise win; the rest of the tier's
    options stay. `a` has its own; `n/m`, with no `.mvn/` of its own, reads the tree's top
    one. A nearer `.mvn/` without a jvm.config (`c`), a jvm.config without -Xmx (`b`), and
    one reached through a link, the `.mvn/` (`d`) or the file (`e`), keep the tier's heap."""
    work, _ = _tree(
        tmp_path,
        "heaps",
        {
            **_java_roots("a", "b", "c", "d", "e"),
            "n/m/pom.xml": _POM.replace("__ARTIFACT__", "m"),
            "n/m/src/main/java/M.java": "class M {}\n",
            ".mvn/jvm.config": "-Xmx8g\n",
            "a/.mvn/jvm.config": "-Xms512m -Xmx8g\n",
            "b/.mvn/jvm.config": "-Xms512m\n",
            "c/.mvn/maven.config": "--batch-mode\n",
            "heap/jvm.config": "-Xmx8g\n",
        },
    )
    (work / "d/.mvn").symlink_to("../heap")
    (work / "e/.mvn").mkdir()
    (work / "e/.mvn/jvm.config").symlink_to("../../heap/jvm.config")
    head = _commit_all(work, "linked jvm.config")
    _bins(tmp_path, scip_java=_RECORDING_SCIP_JAVA)
    done = _job_pass(tmp_path, work, head, JVM_HEAP_MB="2048")
    assert done.returncode == 0, done.stderr
    maven = {Path(where).name: opts for where, opts, _ in _opts(tmp_path)}
    assert sorted(maven) == ["a", "b", "c", "d", "e", "m"]
    for own in ("a", "m"):
        assert not any(o.startswith("-Xmx") for o in maven[own]), own
        assert "-Dmaven.compiler.maxmem=2048m" in maven[own]
        assert any(o.startswith("-Djava.io.tmpdir=") for o in maven[own])
    for tier in ("b", "c", "d", "e"):
        assert maven[tier][0] == "-Xmx2048m", tier


def test_profile_module_java_retired_beside_a_built_module(tmp_path: Path) -> None:
    """The root builds for `core`, which its default reactor lists; `extra`, which only a
    profile adds, compiles in no build, so its changed source, which the index lacks, is
    retired while `core`'s stays."""
    profile = "<profiles><profile><id>x</id><modules><module>extra</module></modules></profile></profiles>\n"
    work, base = _tree(
        tmp_path,
        "profile-beside",
        {
            "pom.xml": _reactor_pom("root", "core", packaging="pom", extra=profile),
            "core/pom.xml": _POM.replace("__ARTIFACT__", "core"),
            "core/src/main/java/A.java": "class A {}\n",
            "extra/pom.xml": _POM.replace("__ARTIFACT__", "extra"),
            "extra/src/main/java/E.java": "class E {}\n",
        },
    )
    (work / "core/src/main/java/A.java").write_text("class A { int n; }\n")
    (work / "extra/src/main/java/E.java").write_text("class E { int n; }\n")
    head = _commit_all(work, "edit both")
    core_only = _FAKE_SCIP_JAVA.replace(
        "find . -name '*.java' -not -path '*/target/*' -printf '%P\\0'",
        "find core -name '*.java' -printf '%p\\0'",
    )
    assert core_only != _FAKE_SCIP_JAVA
    _bins(tmp_path, scip_java=core_only)
    calls = _offline(tmp_path, work, base, head)
    assert "deleted extra/src/main/java/E.java" in calls
    assert "deleted core/src/main/java/A.java" not in calls


def test_retirement_matches_suffixes_case_insensitively(tmp_path: Path) -> None:
    """`A.SCALA` is a source, as jvm_roots reads suffixes; the pass index has no document
    for it, so its rows retire, and `B.scala`'s, which the index has, stay."""
    work, base = _tree(
        tmp_path,
        "suffixes",
        {
            "svc/pom.xml": _POM.replace("__ARTIFACT__", "svc"),
            "svc/src/main/scala/A.SCALA": "object A\n",
            "svc/src/main/scala/B.scala": "object B\n",
        },
    )
    (work / "svc/src/main/scala/A.SCALA").write_text("object A { val n = 1 }\n")
    (work / "svc/src/main/scala/B.scala").write_text("object B { val n = 1 }\n")
    head = _commit_all(work, "edit both")
    _bins(tmp_path)
    calls = _offline(tmp_path, work, base, head)
    assert "deleted svc/src/main/scala/A.SCALA" in calls
    assert "deleted svc/src/main/scala/B.scala" not in calls


def test_sixty_modules_keep_the_marker_in_the_tail(tmp_path: Path) -> None:
    """However long a reactor's log, the root's fixed line and the compile failure above
    it stay inside the output tail the worker classifies."""
    error = (
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.11.0"
        ":compile (default-compile) on project mod-60: Compilation failure"
    )
    fake = (
        f"#!/usr/bin/env bash\n{_LOGS}"
        "for n in $(seq 1 60); do\n"
        '  echo "[INFO] Building mod-$n 1.0 [$n/60]"\n'
        '  echo "[INFO] --- maven-resources-plugin:3.3.1:resources (default-resources) @ mod-$n ---"\n'
        '  echo "[INFO] Copying 0 resources"\n'
        '  echo "[INFO] --- maven-compiler-plugin:3.11.0:compile (default-compile) @ mod-$n ---"\n'
        '  echo "[INFO] Compiling 12 source files with javac [debug target 17] to target/classes"\n'
        "done\n"
        f'echo "{error}"\n'
        "exit 1\n"
    )
    work, head = _java_root(tmp_path)
    bins = _bins(tmp_path, scip_java=fake)
    done = _harness(bins, str(work), "--full", head, merge=True, DELTA_OUT=str(tmp_path / "d.json"))
    assert done.returncode == 1
    assert "[INFO] Building mod-1 1.0 [1/60]" not in done.stdout  # the log's head is cut
    tail = done.stdout[-compiler_tier.HARNESS_TAIL_CHARS :]
    assert ">> jvm build failed: ./" in tail
    assert error in tail


def test_nothing_after_the_last_fixed_line_but_the_closing_line(tmp_path: Path) -> None:
    work, head = _tree(tmp_path, "three-roots", _java_roots("a", "b", "c"))
    _bins(tmp_path, scip_java=_failing_in(_FAKE_SCIP_JAVA, "a", "c"))
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    lines = done.stderr.splitlines()
    fixed = [i for i, line in enumerate(lines) if line.startswith(">> jvm build failed:")]
    assert [lines[i] for i in fixed] == [
        ">> jvm build failed: a: [ERROR] COMPILATION ERROR",
        ">> jvm build failed: c: [ERROR] COMPILATION ERROR",
    ]
    assert lines[fixed[-1] + 1 :] == [_CLOSING]


def test_exit_152_line(tmp_path: Path) -> None:
    done = _failed(tmp_path, f"#!/usr/bin/env bash\n{_LOGS}exit 152\n")
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: ./ (exit 152: a process used its CPU time limit, "
        "LOOM_CODE_SANDBOX_CPU_SECONDS)",
        _CLOSING,
    ]


def test_exit_137_line(tmp_path: Path) -> None:
    done = _failed(tmp_path, f"#!/usr/bin/env bash\n{_LOGS}exit 137\n")
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: ./ (exit 137: killed, often out of memory; "
        "LOOM_CODE_SCIP_JVM_HEAP_MB, LOOM_CODE_SANDBOX_MEMORY_MB)",
        _CLOSING,
    ]


def test_scala_payloads_only_from_built_roots(tmp_path: Path) -> None:
    """A window that touches `svc` converts `svc`'s payloads alone: a payload an earlier
    build left in `lib`'s target/ is no output of this pass."""
    work, base = _tree(
        tmp_path,
        "payload-roots",
        {
            "lib/pom.xml": _POM.replace("__ARTIFACT__", "lib"),
            "lib/src/main/scala/L.scala": "object L\n",
            "svc/pom.xml": _POM.replace("__ARTIFACT__", "svc"),
            "svc/src/main/scala/S.scala": "object S\n",
        },
    )
    (work / "svc/src/main/scala/S.scala").write_text("object S { val n = 1 }\n")
    head = _commit_all(work, "edit S")
    left = work / "lib/target/classes/META-INF/semanticdb/src/main/scala/L.scala.semanticdb"
    left.parent.mkdir(parents=True)
    left.write_bytes(b"an earlier build's payload")
    _bins(tmp_path)
    done = _job_pass(tmp_path, work, head, base)
    assert done.returncode == 0, done.stderr
    assert ">> jvm build: svc (maven)\n" in done.stdout
    assert ">> jvm build: lib" not in done.stdout
    calls = (tmp_path / "calls").read_text()
    converts = [line for line in calls.splitlines() if "--semanticdb-dir" in line]
    assert len(converts) == 1 and "--prefix=svc" in converts[0]
    assert "deleted svc/src/main/scala/S.scala" not in calls


# ---- a failed root's fixed line, its log and an offline rerun ---------------------------

_DEPENDENCY_FAILURE = (
    "[ERROR] Failed to execute goal on project x: Could not resolve dependencies for project "
    "com.example:x:jar:0.1.0: Could not transfer artifact org.example:lib:jar:2.0 from/to "
    "central (https://repo.maven.apache.org/maven2): Connection refused"
)


def test_fixed_lines_build_before_dependency(tmp_path: Path) -> None:
    """The roots whose build failed come first and those that could not download after
    them, each in build order: the last fixed line, which the record's kind and error
    line read, is a download's when any root's is, and only the closing line follows."""
    work, head = _tree(tmp_path, "three-roots", _java_roots("a", "b", "c"))
    fake = _failing_in(_FAKE_SCIP_JAVA, "a", "c", output=_DEPENDENCY_FAILURE)
    _bins(tmp_path, scip_java=_failing_in(fake, "b"))
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    lines = done.stderr.splitlines()
    fixed = [line for line in lines if line.startswith(">> jvm ")]
    assert fixed == [
        ">> jvm build failed: b: [ERROR] COMPILATION ERROR",
        f">> jvm dependencies unavailable: a: {_DEPENDENCY_FAILURE}",
        f">> jvm dependencies unavailable: c: {_DEPENDENCY_FAILURE}",
    ]
    assert lines[-2:] == [fixed[-1], _CLOSING]
    # each fixed line follows its own log's tail
    assert lines[lines.index(fixed[0]) - 1] == "[ERROR] COMPILATION ERROR"
    assert lines[lines.index(fixed[1]) - 1] == _DEPENDENCY_FAILURE
    tail = (done.stdout + done.stderr)[-compiler_tier.HARNESS_TAIL_CHARS :]
    from server.code.domain.index import tier_health

    assert tier_health.classify(tail) == "jvm_dependency"


_SIBLING_FAILURE = (
    "[ERROR] Failed to execute goal on project svc: Could not resolve dependencies for project "
    "com.acme:svc:jar:1.0: Could not find artifact com.acme:core:jar:1.0-SNAPSHOT in central"
)


@pytest.mark.parametrize("kept", [False, True])
def test_a_missing_artifact_a_tracked_pom_declares_is_a_sibling_line(
    tmp_path: Path, kept: bool
) -> None:
    """An artifact Maven could not find that a pom of the commit declares is the
    repository's own, built outside the failed root's default build: a build line that
    names it, never a dependency line. The poms are read from the commit, and a kept list
    that leaves out the declaring root's sources still keeps its pom."""
    core_pom = _POM.replace("com.example", "com.acme").replace("__ARTIFACT__", "core")
    files = {
        "core/pom.xml": core_pom,
        "core/src/main/java/Core.java": "class Core {}\n",
        "svc/pom.xml": _POM.replace("__ARTIFACT__", "svc"),
        "svc/src/main/java/Svc.java": "class Svc {}\n",
    }
    work, head = _tree(tmp_path, "sibling", files)
    _bins(tmp_path, scip_java=_failing_in(_FAKE_SCIP_JAVA, "svc", output=_SIBLING_FAILURE))
    env = {"JVM_KEPT": _kept(tmp_path, "svc/pom.xml", "svc/src/main/java/Svc.java")}
    done = _offline_pass(tmp_path, work, "--full", head, **(env if kept else {}))
    assert done.returncode == 1
    assert done.stderr.splitlines()[-2:] == [
        ">> jvm build failed: svc (com.acme:core is built in this repository, not by this "
        f"root's default build): {_SIBLING_FAILURE}",
        _CLOSING,
    ]


def test_failure_line_printed(tmp_path: Path) -> None:
    """The fixed line carries the line of the root's whole log that says why, with the
    tree's path dropped: it names the file as the repository does, never the host's
    checkout."""
    fake = (
        f"#!/usr/bin/env bash\n{_LOGS}"
        'for n in $(seq 1 200); do echo "[INFO] step $n"; done\n'
        "cat <<EOF\n"
        "[INFO] BUILD FAILURE\n"
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.13.0"
        ":compile (default-compile) on project r: Compilation failure\n"
        "[ERROR] $PWD/src/main/java/A.java:[12,9] cannot find symbol\n"
        "[ERROR]   symbol:   class Foo\n"
        "[ERROR] -> [Help 1]\n"
        "[ERROR]\n"
        "[ERROR] Re-run Maven using the -X switch to enable full debug logging.\n"
        "EOF\n"
        "exit 1\n"
    )
    done = _failed(tmp_path, fake)
    line = ">> jvm build failed: ./: [ERROR] src/main/java/A.java:[12,9] cannot find symbol"
    assert done.stderr.splitlines()[-2:] == [line, _CLOSING]
    assert f"{tmp_path}" in done.stderr  # the log's own tail names the tree


def test_jvm_log_dir_keeps_the_logs(tmp_path: Path) -> None:
    """JVM_LOG_DIR keeps each root's whole log once the run ends and its work directory is
    gone; without it nothing is kept, and job mode never keeps one."""
    work, head = _tree(tmp_path, "nested", _java_roots("a/b"))
    noisy = _FAKE_SCIP_JAVA.replace(
        "#!/usr/bin/env bash\n",
        '#!/usr/bin/env bash\nfor n in $(seq 1 500); do echo "[INFO] line $n"; done\n',
        1,
    )
    _bins(tmp_path, scip_java=_failing_in(noisy, "b"))
    logs = tmp_path / "logs" / "deeper"
    done = _offline_pass(tmp_path, work, "--full", head, JVM_LOG_DIR=str(logs))
    assert done.returncode == 1
    assert [p.name for p in logs.iterdir()] == ["build-1-a_b.log"]
    kept = (logs / "build-1-a_b.log").read_text().splitlines()
    assert kept[0] == "[INFO] line 1" and kept[-1] == "[ERROR] COMPILATION ERROR"
    assert len(kept) == 501
    assert not list(tmp_path.glob("tmp.*"))  # WORK is gone
    shutil.rmtree(tmp_path / "logs")
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    assert not list(tmp_path.rglob("build-*.log"))
    job = _job_pass(tmp_path, work, head, JVM_LOG_DIR=str(logs))
    assert job.returncode == 1
    assert not (tmp_path / "logs").exists()


def test_offline_rerun_gets_the_workers_jvm_options(tmp_path: Path) -> None:
    """An offline run given JVM_HEAP_MB builds as the worker's job does: the build's JVMs,
    through the build helper, take that heap and a temporary directory inside the one
    directory the build may write, in place of an inherited MAVEN_OPTS. Without it the
    inherited options hold and scip-java gets none."""
    work, head = _java_root(tmp_path)
    _bins(tmp_path, scip_java=_RECORDING_SCIP_JAVA)
    unset = ("SCIP_JAVA_OPTS", "JVM_TMP", "JVM_HEAP_MB")
    done = _harness(
        tmp_path / "bin",
        str(work),
        "--full",
        head,
        unset=unset,
        DELTA_OUT=str(tmp_path / "delta.json"),
        JVM_HEAP_MB="2048",
        MAVEN_OPTS="-Xmx512m",
    )
    assert done.returncode == 0, done.stderr
    calls = _calls(tmp_path)
    [rw] = [Path(c.removeprefix("JVM BUILD WRITABLE ")) for c in calls if "WRITABLE" in c]
    [(_, maven, scip)] = _opts(tmp_path)
    assert maven[0] == "-Xmx2048m" and "-Xmx512m" not in maven
    assert "-Dmaven.compiler.maxmem=2048m" in maven
    assert f"-Djava.io.tmpdir={rw}/jtmp" in maven
    assert scip == ["-Xmx2048m", f"-Djava.io.tmpdir={rw}/jtmp"]
    (tmp_path / "calls").unlink()
    done = _harness(
        tmp_path / "bin",
        str(work),
        "--full",
        head,
        unset=unset,
        DELTA_OUT=str(tmp_path / "delta.json"),
        MAVEN_OPTS="-Xmx512m",
    )
    assert done.returncode == 0, done.stderr
    [(_, maven, scip)] = _opts(tmp_path)
    assert maven[0] == "-Xmx512m" and any(o.startswith("-Dmaven.repo.local=") for o in maven)
    assert scip == []


# ---- Gradle roots -------------------------------------------------------------------------

# scip-java over a Gradle build: it logs whether the wrapper can run, the Gradle user home
# and the gradle.properties there, and indexes every Java and Kotlin source under the
# root's directory.
_GRADLE_SCIP_JAVA = """#!/usr/bin/env bash
echo "scip-java $*" >>"$(dirname "$0")/../calls"
echo "scip-java in $PWD" >>"$(dirname "$0")/../calls"
log="$(dirname "$0")/../calls"
[[ -x gradlew ]] && echo "gradlew runs" >>"$log"
echo "gradle home|${GRADLE_USER_HOME:-}" >>"$log"
if [[ -f "${GRADLE_USER_HOME:-/none}/gradle.properties" ]]; then
  sed 's/^/props|/' "$GRADLE_USER_HOME/gradle.properties" >>"$log"
fi
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--output" ]]; then
    find . \\( -name '*.java' -o -name '*.kt' \\) -not -path '*/build/*' -printf '%P\\0' >"$2"
  fi
  shift
done
"""

_WRAPPER_PROPERTIES = (
    "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.14.3-bin.zip\n"
)


def _gradle_files(d: str = ".") -> dict[str, str]:
    """A Gradle root at `d` with its wrapper (committed without its executable bit), a
    Kotlin and a Java source."""
    top = "" if d == "." else d + "/"
    return {
        f"{top}settings.gradle.kts": 'rootProject.name = "g"\ninclude("app")\n',
        f"{top}app/build.gradle.kts": 'plugins { kotlin("jvm") version "2.1.21"; java }\n',
        f"{top}app/src/main/kotlin/com/acme/Item.kt": "package com.acme\nclass Item\n",
        f"{top}app/src/main/java/com/acme/Legacy.java": "package com.acme;\nclass Legacy {}\n",
        f"{top}gradlew": "#!/bin/sh\n",
        f"{top}gradle/wrapper/gradle-wrapper.properties": _WRAPPER_PROPERTIES,
    }


def _props(tmp_path: Path) -> list[str]:
    """The gradle.properties the build saw, line by line."""
    return [c.removeprefix("props|") for c in _calls(tmp_path) if c.startswith("props|")]


def _jtmp(props: list[str]) -> str:
    [line] = [p for p in props if p.startswith("org.gradle.jvmargs=")]
    [tmp] = [o for o in line.split() if o.startswith("-Djava.io.tmpdir=")]
    return tmp.removeprefix("-Djava.io.tmpdir=")


def test_a_gradle_root_runs_scip_java_over_its_wrapper(tmp_path: Path) -> None:
    """A Gradle root beside a Maven one: scip-java runs the root's wrapper, made
    executable, and its index merges under the root's directory, so the Kotlin and Java
    sources keep their documents and none retires. Outside the sandbox the build sees
    the pass's own Gradle user home, and nothing writes gradle.properties into it."""
    work, head = _tree(tmp_path, "gradle-work", {**_gradle_files("g"), **_java_roots("svc")})
    _bins(tmp_path, scip_java=_GRADLE_SCIP_JAVA)
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 0, done.stderr
    assert ">> jvm build: g (gradle)" in done.stdout
    assert ">> jvm:" not in done.stdout
    calls = (tmp_path / "calls").read_text()
    [gradle] = [line for line in calls.splitlines() if "--build-tool=Gradle" in line]
    args = gradle.split()
    assert args[1:3] == ["index", "--build-tool=Gradle"]
    tr, out = args[args.index("--targetroot") + 1], args[args.index("--output") + 1]
    assert Path(tr).name == "tr" and Path(out).name == "idx.scip"
    assert Path(tr).parent == Path(out).parent
    assert "gradlew runs" in calls
    assert "--prefix=g" in calls and "--prefix=svc" in calls
    # every build of the pass, the Maven root's too, sees the one Gradle user home
    [home] = {
        c.removeprefix("gradle home|") for c in _calls(tmp_path) if c.startswith("gradle home|")
    }
    assert Path(home).name == "gradle" and Path(home).parent.parent == tmp_path
    assert _props(tmp_path) == []
    assert [c for c in _calls(tmp_path) if c.startswith("deleted ")] == []
    changed = {c.removeprefix("changed ") for c in _calls(tmp_path) if c.startswith("changed ")}
    assert {
        "g/app/src/main/kotlin/com/acme/Item.kt",
        "g/app/src/main/java/com/acme/Legacy.java",
    } <= changed


def test_a_failed_gradle_root_gets_its_fixed_line(tmp_path: Path) -> None:
    work, head = _tree(tmp_path, "gradle-fail", _gradle_files("g"))
    toolchain = (
        "Cannot find a Java installation on your machine (Linux 6.1.0 x86_64) matching: "
        "{languageVersion=17}. Toolchain download repositories have not been configured."
    )
    _bins(tmp_path, scip_java=_failing_in(_GRADLE_SCIP_JAVA, "g", output=toolchain))
    done = _offline_pass(tmp_path, work, "--full", head)
    assert done.returncode == 1
    assert done.stderr.splitlines()[-2:] == [
        f">> jvm build failed: g (the build asks for a JDK the tier does not have): {toolchain}",
        _CLOSING,
    ]


def test_gradle_properties_with_the_relay(tmp_path: Path) -> None:
    """In the job, jvm_env.sh writes the entry's Gradle user home's gradle.properties:
    no daemon, Kotlin in process, the tier's heap with user.home and the build's
    temporary directory, and the relay."""
    work, head = _tree(tmp_path, "gradle-relay", _gradle_files())
    _bins(tmp_path, scip_java=_GRADLE_SCIP_JAVA)
    gradle = tmp_path / "entry-gradle"
    done = _job_pass(
        tmp_path, work, head, JVM_GRADLE_HOME=str(gradle), HTTPS_PROXY="http://127.0.0.1:3128"
    )
    assert done.returncode == 0, done.stderr
    props = _props(tmp_path)
    tmp = _jtmp(props)
    assert tmp.endswith("/jtmp")
    home = tmp_path / "home"
    assert props == [
        "org.gradle.daemon=false",
        "kotlin.compiler.execution.strategy=in-process",
        f"org.gradle.jvmargs=-Xmx4096m -Duser.home={home} -Djava.io.tmpdir={tmp}",
        "systemProp.http.proxyHost=127.0.0.1",
        "systemProp.http.proxyPort=3128",
        "systemProp.https.proxyHost=127.0.0.1",
        "systemProp.https.proxyPort=3128",
    ]
    assert f"gradle home|{gradle}" in _calls(tmp_path)


def test_gradle_properties_without_a_proxy(tmp_path: Path) -> None:
    """No relay, no systemProp line: a file an earlier run wrote with the relay and
    another heap is written again."""
    work, head = _tree(tmp_path, "gradle-direct", _gradle_files())
    _bins(tmp_path, scip_java=_GRADLE_SCIP_JAVA)
    gradle = tmp_path / "entry-gradle"
    gradle.mkdir()
    (gradle / "gradle.properties").write_text(
        "org.gradle.jvmargs=-Xmx64g\nsystemProp.https.proxyHost=127.0.0.1\n"
    )
    done = _job_pass(tmp_path, work, head, JVM_GRADLE_HOME=str(gradle), JVM_HEAP_MB="2048")
    assert done.returncode == 0, done.stderr
    props = _props(tmp_path)
    assert props == [
        "org.gradle.daemon=false",
        "kotlin.compiler.execution.strategy=in-process",
        f"org.gradle.jvmargs=-Xmx2048m -Duser.home={tmp_path / 'home'} "
        f"-Djava.io.tmpdir={_jtmp(props)}",
    ]
    assert (gradle / "gradle.properties").read_text().splitlines() == props


def test_gradle_jvmargs_keep_the_repositorys_heap(tmp_path: Path) -> None:
    """The root's own org.gradle.jvmargs, continued over two lines, starts the user
    home's: its heap holds, and the tier adds none."""
    files = {
        **_gradle_files(),
        "gradle.properties": "org.gradle.caching=true\norg.gradle.jvmargs=-Xmx6g \\\n  -XX:+UseParallelGC\n",
    }
    work, head = _tree(tmp_path, "gradle-heap", files)
    _bins(tmp_path, scip_java=_GRADLE_SCIP_JAVA)
    done = _job_pass(tmp_path, work, head, JVM_GRADLE_HOME=str(tmp_path / "entry-gradle"))
    assert done.returncode == 0, done.stderr
    props = _props(tmp_path)
    assert props[2] == (
        f"org.gradle.jvmargs=-Xmx6g -XX:+UseParallelGC -Duser.home={tmp_path / 'home'} "
        f"-Djava.io.tmpdir={_jtmp(props)}"
    )


@pytest.mark.parametrize("mode", ["upload", "job"])
def test_gradle_user_home_is_never_inherited(tmp_path: Path, mode: str) -> None:
    """An operator's GRADLE_USER_HOME in the harness's environment is neither used nor
    written: the build sees the pass's own."""
    work, head = _tree(tmp_path, "gradle-home", _gradle_files())
    _bins(tmp_path, scip_java=_GRADLE_SCIP_JAVA)
    operator = tmp_path / "operator"
    if mode == "upload":
        r = {"checkout": work, "bin": tmp_path / "bin", "calls": tmp_path / "calls"}
        done = _script(r, FAKE_IDENT=_ident("", head, ""), GRADLE_USER_HOME=str(operator))
    else:
        done = _job_pass(tmp_path, work, head, GRADLE_USER_HOME=str(operator))
    assert done.returncode == 0, done.stderr
    [home] = [
        c.removeprefix("gradle home|") for c in _calls(tmp_path) if c.startswith("gradle home|")
    ]
    assert Path(home).name == "gradle" and not Path(home).is_relative_to(operator)
    assert not operator.exists()


# ---- sbt roots ----------------------------------------------------------------------------

# sbt over one root: logs where it runs, each argument on a line of its own and the
# coursier cache it sees, then leaves a payload for each Scala source of the root, named
# from the root as sbt's SemanticDB names it, under the target/ of its project (the
# directory above its src/, the root's own for a top-level src/), and one for a
# meta-build source under project/target/, named from project/.
_FAKE_SBT = """#!/usr/bin/env bash
log="$(dirname "$0")/../calls"
echo "sbt in $PWD" >>"$log"
printf 'sbt-arg %s\\n' "$@" >>"$log"
echo "sbt COURSIER_CACHE=${COURSIER_CACHE:-}" >>"$log"
[[ -n "${LOOM_API_KEY:-}" ]] && echo "TOKEN LEAK sbt" >>"$log"
while IFS= read -r -d '' src; do
  if [[ "$src" == project/* ]]; then
    payload="project/target/scala-2.12/sbt-1.0/meta/META-INF/semanticdb/${src#project/}.semanticdb"
  elif [[ "$src" == */src/* ]]; then
    payload="${src%%/src/*}/target/scala-2.13/meta/META-INF/semanticdb/$src.semanticdb"
  else
    payload="target/scala-2.13/meta/META-INF/semanticdb/$src.semanticdb"
  fi
  mkdir -p "$(dirname "$payload")" && : >"$payload"
done < <(find . -name '*.scala' -not -path '*/target/*' -printf '%P\\0')
"""

_SBT_MISSING = "sbt is not installed for the tier; LOOM_CODE_SCIP_JVM_BIN_DIR"


def _with_sbt(tmp_path: Path, sbt: str = _FAKE_SBT) -> str:
    """The stub bins with `sbt` among them; the PATH that finds it first."""
    bins = _bins(tmp_path)
    (bins / "sbt").write_text(sbt)
    (bins / "sbt").chmod(0o755)
    return f"{bins}{os.pathsep}{os.environ['PATH']}"


def _path_without_sbt(tmp_path: Path) -> str:
    """This process's PATH with no `sbt` on it: a directory holding one is replaced by a
    directory of links to everything else in it, so the harness finds every other tool."""
    dirs = []
    for n, d in enumerate(os.environ["PATH"].split(os.pathsep)):
        if not d or shutil.which("sbt", path=d) is None:
            dirs.append(d)
            continue
        farm = tmp_path / f"path-{n}"
        farm.mkdir()
        for entry in Path(d).iterdir():
            if entry.name != "sbt":
                (farm / entry.name).symlink_to(entry)
        dirs.append(str(farm))
    return os.pathsep.join(dirs)


def _sbt_args(calls: str) -> list[str]:
    return [
        line.removeprefix("sbt-arg ") for line in calls.splitlines() if line.startswith("sbt-arg ")
    ]


@pytest.mark.parametrize(
    ("directory", "token"),
    [
        ("my dir", "my%20dir"),
        (".", "."),
        ("a/b-c_d.e~f", "a/b-c_d.e~f"),
        ("x,y", "x%2Cy"),
        ("café", "caf%C3%A9"),
    ],
)
def test_pkg_token(directory: str, token: str) -> None:
    """An sbt project's directory as its SCIP package's last part: a byte outside
    [A-Za-z0-9._~/-] percent-encoded, so no space splits the symbol's fields."""
    script = f'source <(sed -n "/^pkg_token() {{/,/^}}/p" "{_SCRIPT}"); pkg_token "$1"'
    done = subprocess.run(
        ["bash", "-c", script, "pkg_token", directory], capture_output=True, text=True, check=True
    )
    assert done.stdout == f"{token}\n"


def _sbt_tree(tmp_path: Path, name: str, root: str = "my dir") -> tuple[Path, str]:
    """An sbt root at `root` with a Scala source and a meta-build source, beside a Maven
    root `app` with a Java one."""
    return _tree(
        tmp_path,
        name,
        {
            f"{root}/build.sbt": 'scalaVersion := "2.13.16"\n',
            f"{root}/project/build.properties": "sbt.version=1.10.11\n",
            f"{root}/project/Deps.scala": "object Deps\n",
            f"{root}/src/main/scala/example/User.scala": "package example\nclass User\n",
            **_java_roots("app"),
        },
    )


def test_an_sbt_root_builds_with_semanticdb_and_converts_its_payloads(tmp_path: Path) -> None:
    """sbt runs `Test/compile` in the root's directory with SemanticDB on, its directories
    under JVM_SBT_DIR and the coursier cache JVM_COURSIER names in COURSIER_CACHE; each
    payload directory under the root's target/ converts into the root's package,
    `sbt/<dir>` percent-encoded at version 0, under the root's prefix. The meta-build's
    payloads convert into nothing, so its source retires, and the Maven root beside it
    builds as before."""
    work, head = _sbt_tree(tmp_path, "sbt-work")
    path = _with_sbt(tmp_path)
    sbt_dir, cache = tmp_path / "sbt-dir", tmp_path / "coursier"
    calls = _offline(
        tmp_path,
        work,
        "--full",
        head,
        PATH=path,
        JVM_SBT_DIR=str(sbt_dir),
        JVM_COURSIER=str(cache),
    )
    [where] = [
        line.removeprefix("sbt in ") for line in calls.splitlines() if line.startswith("sbt in ")
    ]
    assert where.endswith("/my dir")
    assert _sbt_args(calls) == [
        "-batch",
        "-no-colors",
        "-Dsbt.semanticdb=true",
        "-Dsbt.server.autostart=false",
        "-Dsbt.server.forcestart=true",
        f"-Dsbt.boot.directory={sbt_dir}/boot",
        f"-Dsbt.global.base={sbt_dir}/global",
        f"-Dsbt.ivy.home={sbt_dir}/ivy2",
        'set Global / semanticdbVersion := "4.15.2"',
        "Test/compile",
    ]
    assert f"sbt COURSIER_CACHE={cache}" in calls
    assert "TOKEN LEAK" not in calls
    [conversion] = [
        line
        for line in calls.splitlines()
        if "semanticdb_to_scip.py" in line and "--package-name=sbt/" in line
    ]
    assert "--package-name=sbt/my%20dir --package-version=0" in conversion
    assert "--prefix=my dir" in conversion
    assert "--semanticdb-dir ./target/scala-2.13/meta/META-INF/semanticdb" in conversion
    assert "changed my dir/src/main/scala/example/User.scala" in calls
    assert "deleted my dir/src/main/scala/example/User.scala" not in calls
    assert "deleted my dir/project/Deps.scala" in calls  # the meta-build documents nothing
    assert "scip-java index" in calls  # the Maven root beside it


@pytest.mark.parametrize(
    ("root", "package"), [(".", "sbt/"), ("my dir", "sbt/my%20dir/")], ids=["top", "subdir"]
)
def test_each_sbt_project_converts_under_its_own_package(
    tmp_path: Path, root: str, package: str
) -> None:
    """Each project of an sbt build writes its payloads under its own target/, and each
    converts under the package of its directory joined to the root's, `.` for the root's
    own target/, as each Maven module converts under its own coordinate: two projects
    that define one name keep a symbol each, and the names depend on directories alone."""
    top = "" if root == "." else f"{root}/"
    work, head = _tree(
        tmp_path,
        "sbt-projects",
        {
            f"{top}build.sbt": "lazy val a = project\nlazy val b = project\n",
            f"{top}a/src/main/scala/app/Main.scala": "package app\nobject Main\n",
            f"{top}b/src/main/scala/app/Main.scala": "package app\nobject Main\n",
            f"{top}src/main/scala/Root.scala": "object Root\n",
        },
    )
    calls = _offline(tmp_path, work, "--full", head, PATH=_with_sbt(tmp_path))
    conversions = sorted(
        (found[1], found[2])
        for line in calls.splitlines()
        if (found := re.search(r"--semanticdb-dir (\S+) --package-name=(\S+) ", line))
    )
    payload = "target/scala-2.13/meta/META-INF/semanticdb"
    assert conversions == [
        (f"./a/{payload}", f"{package}a"),
        (f"./b/{payload}", f"{package}b"),
        (f"./{payload}", "sbt/." if root == "." else package.rstrip("/")),
    ]


def test_an_sbt_root_takes_the_pass_s_directories_by_default(tmp_path: Path) -> None:
    """Without JVM_SBT_DIR and JVM_COURSIER each is a directory of its own in the pass's
    temporary directory, and an inherited COURSIER_CACHE, an operator's own cache, is never
    used, so the build gets no write access to it. The repository root's package is
    `sbt/.`, and the Java under it, a Maven root no longer, gets no document from sbt and
    retires."""
    work, head = _sbt_tree(tmp_path, "sbt-defaults", root=".")
    path = _with_sbt(tmp_path)
    operator = tmp_path / "operator"
    calls = _offline(tmp_path, work, "--full", head, PATH=path, COURSIER_CACHE=str(operator))
    args = _sbt_args(calls)
    [boot] = [a.removeprefix("-Dsbt.boot.directory=") for a in args if "boot.directory" in a]
    assert boot.endswith("/sbt/boot")
    [cache] = [
        line.split("=", 1)[1] for line in calls.splitlines() if "sbt COURSIER_CACHE=" in line
    ]
    assert Path(cache).name == "coursier" and Path(cache).parent == Path(boot).parent.parent
    assert not operator.exists()
    [conversion] = [line for line in calls.splitlines() if "--package-name=sbt/" in line]
    assert "--package-name=sbt/. --package-version=0" in conversion
    assert conversion.endswith(" --prefix=")
    assert "deleted app/src/main/java/App.java" in calls.splitlines()


def test_without_sbt_an_sbt_root_is_skipped_and_a_maven_root_builds(tmp_path: Path) -> None:
    """With no sbt on the job's PATH the harness passes `--missing sbt`: the sbt root is
    skipped with the operator's remedy and named in the note, sbt never runs, and the
    Maven root builds."""
    work, head = _sbt_tree(tmp_path, "sbt-missing")
    _bins(tmp_path)
    done = _offline_pass(tmp_path, work, "--full", head, PATH=_path_without_sbt(tmp_path))
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert f">> jvm root skipped: my dir (sbt: {_SBT_MISSING})" in lines
    assert f">> jvm: sources left out of the build: my dir (sbt: {_SBT_MISSING})" in lines
    calls = (tmp_path / "calls").read_text()
    assert "sbt in " not in calls and "sbt-arg" not in calls
    assert "scip-java index" in calls
    assert "deleted my dir/src/main/scala/example/User.scala" in calls


def test_a_failed_sbt_build_fails_the_pass_with_its_why(tmp_path: Path) -> None:
    """sbt's unresolved line for the plugin the tier asks for is the tenant's build
    failure, with the why the fix reads; nothing is converted."""
    failing = _FAKE_SBT.replace(
        'echo "sbt in $PWD" >>"$log"\n',
        'echo "sbt in $PWD" >>"$log"\n'
        'echo "[error] sbt.librarymanagement.ResolveException: unresolved dependency: '
        'org.scalameta#semanticdb-scalac_2.13.99;4.15.2: not found"; exit 1\n',
        1,
    )
    work, head = _sbt_tree(tmp_path, "sbt-fails")
    done = _offline_pass(tmp_path, work, "--full", head, PATH=_with_sbt(tmp_path, failing))
    assert done.returncode == 1
    assert (
        ">> jvm build failed: my dir (semanticdb-scalac has no release for this Scala version): "
        in done.stderr
    )
    assert "--package-name=sbt/" not in (tmp_path / "calls").read_text()
