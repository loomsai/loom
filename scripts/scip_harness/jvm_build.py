#!/usr/bin/env python3
"""Run one JVM build command as a repository job.

The JVM harness executes the repository's own Maven build plugins, Gradle builds and
sbt builds, so the build is a repository job: `run_job` puts it inside the sandbox when
the host has one, and refuses it when `LOOM_CODE_SANDBOX_REQUIRED` is set and
the host does not. The tree the pass builds is mounted writable (a root's build
writes each module's target/); its `.git` and each `--readonly` path
(the repository a worktree's `.git` names) are mounted read-only.

The harness runs this helper from the Loom root in its own environment, so the
settings `run_job` reads resolve as the server's do (the `.env` there,
`LOOM_SETTINGS_FILE`). The build itself sees only `build_env`'s allowlist of that
environment: no writer token, no deployment credential. In the sandbox the command
runs behind `jvm_env.sh`, which gives the JVM tools the relay. The job's output, its
last MiB (the sandbox's `_TAIL_BYTES`), is printed: on stdout when the command passes,
on stderr when it does not. A job that runs past `--timeout` is stopped, and one line
naming the limit is printed in place of its output.

The Maven repository (`--m2`), the Gradle user home (`--gradle-home`), sbt's directories
(`--sbt-dir`) and the coursier cache (`--coursier`) are shared by every build of the pass
and writable to each.

    jvm_build.py --cwd DIR --checkout DIR [--readonly DIR] --writable DIR
        --m2 DIR --gradle-home DIR --sbt-dir DIR --coursier DIR --timeout SECONDS
        -- <command> [args...]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

# The harness runs this file by path, so the server package is not on the default
# path. The helper lives in scripts/scip_harness/.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# What a JVM build sees of the harness's environment.
_PASSED = (
    "PATH",
    "HOME",
    "JAVA_HOME",
    "MAVEN_OPTS",
    # jvm_opts's per-build JVM options in a run given JVM_HEAP_MB: scip-java's own JVM
    # options (SCIP_JAVA_OPTS), and the heap and temporary directory every JVM of the
    # build gets (JVM_HEAP_MB, JVM_TMP)
    "SCIP_JAVA_OPTS",
    "JVM_TMP",
    "JVM_HEAP_MB",
    # the org.gradle.jvmargs of the root's own gradle.properties, which jvm_env.sh keeps
    # in the Gradle user home's file
    "JVM_GRADLE_JVMARGS",
    "LANG",
    "TMPDIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
)

# Inside the sandbox the job's one route out is its relay, named by HTTPS_PROXY, and
# the command runs behind the step that wires it into each JVM tool.
_JVM_ENV = Path(__file__).resolve().with_name("jvm_env.sh")


def build_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The allowlisted part of `environ` a build runs with."""
    return {name: environ[name] for name in _PASSED if environ.get(name)}


def in_sandbox(argv: list[str]) -> list[str]:
    """`argv` behind `jvm_env.sh`, which gives the JVM tools the sandbox's relay. Outside
    the sandbox the build runs as given: HOME is then the operator's own."""
    return ["bash", str(_JVM_ENV), *argv]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cwd", required=True, help="the module directory the build runs in")
    ap.add_argument("--checkout", required=True, help="the tree the pass builds, mounted writable")
    ap.add_argument(
        "--readonly",
        action="append",
        default=[],
        help="a path the build reads and never writes (the repository of a worktree)",
    )
    ap.add_argument(
        "--writable",
        action="append",
        default=[],
        help="another writable path (the build's own temp dir)",
    )
    ap.add_argument("--m2", required=True, help="the Maven local repository, shared by every build")
    ap.add_argument(
        "--gradle-home",
        required=True,
        help="the Gradle user home, shared by every build: never an inherited GRADLE_USER_HOME",
    )
    ap.add_argument(
        "--sbt-dir",
        required=True,
        help="sbt's boot, global and Ivy directories, shared by every build",
    )
    ap.add_argument(
        "--coursier", required=True, help="the coursier cache sbt resolves into (COURSIER_CACHE)"
    )
    ap.add_argument("--timeout", type=float, default=7200.0)
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    argv = list(args.command)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("jvm_build.py: no build command", file=sys.stderr)
        return 2

    # Imported after the path insert above, which a module-level import would precede.
    from server.code.app.index.sandbox import run_job, sandbox_available
    from server.settings import settings

    sandboxed = sandbox_available()
    if settings.code_sandbox_required and not sandboxed:
        print(
            "jvm_build.py: LOOM_CODE_SANDBOX_REQUIRED is set and the repository-job "
            "sandbox cannot run here — the build is refused",
            file=sys.stderr,
        )
        return 2

    cwd, checkout = Path(args.cwd), Path(args.checkout)
    writable = [checkout, *(Path(p) for p in args.writable)]
    # the harness directory, where the job reads jvm_env.sh
    readonly = [checkout / ".git", *(Path(p) for p in args.readonly), _JVM_ENV.parent]
    env = build_env(os.environ)
    # Gradle's caches, wrapper distributions and the gradle.properties jvm_env.sh writes
    env["GRADLE_USER_HOME"] = args.gradle_home
    writable.append(Path(args.gradle_home))
    if sandboxed:
        # the sandbox's scratch home is the job's own, so jvm_env.sh may write there
        env["JVM_OWN_HOME"] = "1"
    # sbt's directories, named on its command line, and coursier's cache, which coursier
    # reads from COURSIER_CACHE, are the pass's, as the Maven repository is
    env["COURSIER_CACHE"] = args.coursier
    writable += [Path(args.sbt_dir), Path(args.coursier)]
    # Every build in the pass resolves its dependencies into one local
    # repository. An operator's -Dmaven.repo.local in MAVEN_OPTS wins, and that
    # path must be mounted too, or the sandbox hides it from Maven.
    opts = env.get("MAVEN_OPTS", "")
    if "maven.repo.local" not in opts:
        env["MAVEN_OPTS"] = (opts + f" -Dmaven.repo.local={args.m2}").strip()
        writable.append(Path(args.m2))
    else:
        match = re.search(r"-Dmaven\.repo\.local=(\S+)", opts)
        if match:
            cache = Path(match.group(1))
            # bwrap binds host paths as they are; a first-time operator cache
            # must exist before the job starts (Maven would create it later).
            cache.mkdir(parents=True, exist_ok=True)
            writable.append(cache)
    # The refusal above is the only one: `sandbox_available` keeps its answer, so
    # `run_job` starts the job and never raises SandboxRequiredError here.
    try:
        result = asyncio.run(
            run_job(
                in_sandbox(argv) if sandboxed else argv,
                env=env,
                timeout_s=args.timeout,
                writable=writable,
                readonly=readonly,
                cwd=cwd,
                merge_stderr=True,
                network=True,
            )
        )
    except TimeoutError:
        # run_job killed the job and kept none of its output: this line is the log's
        # last, which `failure` reads as the cause, so the record names the limit
        print(
            f"jvm_build.py: the build ran past JVM_BUILD_TIMEOUT ({args.timeout:g} s) "
            "and was stopped",
            file=sys.stderr,
        )
        return 1
    # The job's output, its last MiB (the sandbox's `_TAIL_BYTES`), is the build's log,
    # which the harness keeps per root and reads a failed build's cause from
    # (`jvm_roots.py failure`), as in job mode: no line of this helper's own comes after
    # it, where the cause is read. merge_stderr=True puts the merged stream on stdout;
    # both are written, so the compiler diagnostic reaches the log either way.
    out = sys.stdout if result.returncode == 0 else sys.stderr
    out.flush()
    out.buffer.write(result.stdout)
    out.buffer.write(result.stderr)
    out.flush()
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
