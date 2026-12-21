"""The JVM compiler tier in the production image, under the container options the
operations page documents (the shipped seccomp and AppArmor profiles, a network): the
worker's own steps on each fixture (Maven reactors, a Gradle build of Java and Kotlin,
an sbt build of Scala 2 and one of Scala 3), with no ClickHouse. A full pass through
the worker's harness call, the worker's checkout-and-clean to the next commit, then a
one-file window, each read back from its delta and checked for the roots it built. The
full pass must leave the entry's dependency caches filled, and the window, which reuses
them, must take less time than the full pass. The Gradle fixture gets its wrapper from
the smoke, which downloads the distribution and checks its published SHA-256. It prints
one `jvm-smoke` line per pass and the checkout's time apart, and on the first failed
check prints `FAIL <fixture> <full|window>: <message>` and exits 1.

    python scripts/gates/docker_jvm_smoke.py --fixtures DIR [--only NAME]

The line's fields: `wall_s` around the harness call alone; `cpu_s` the container's CPU
time over the pass and `cgroup_peak_mb` its memory peak so far, both from cgroup v2 (-1
without it); `cache_mb` what the entry directory holds after the pass, its kept
dependency caches; `documents` the delta's files; `roots` the directories the harness
names as built. CPU and memory are read from the container's cgroup because
`getrusage(RUSAGE_CHILDREN)` does not count a sandboxed job's processes, which the
smoke's process never reaps.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from server.code.app.index import tier_checkout
from server.code.app.index.delta_file import DeltaFile, open_delta
from server.code.app.index.sandbox import sandbox_available
from server.code.domain.index.repos import RepoConfig
from server.code.workers import scip_jvm_delta as w
from server.settings import settings

ROOT = Path("/tmp/jvm-smoke")
# How long each git step may take, the checkout's move included.
GIT_TIMEOUT_S = 300
# A fixed identity: the image has no git config to commit with.
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "jvm-smoke",
    "GIT_AUTHOR_EMAIL": "jvm-smoke@example.invalid",
    "GIT_COMMITTER_NAME": "jvm-smoke",
    "GIT_COMMITTER_EMAIL": "jvm-smoke@example.invalid",
}
# Where Gradle publishes its distributions, each with its SHA-256 beside it.
_GRADLE_DIST = "https://services.gradle.org/distributions/gradle-{version}-bin.zip"
# How long the distribution's download and `gradle wrapper` may take.
GRADLE_TIMEOUT_S = 600
# The method the window adds before the edited class's closing brace, by language; a
# Scala file with no brace (Scala 3 top-level definitions) takes it at its end.
_EXTRA = '    public String extra() {\n        return "extra";\n    }\n'
_SCALA_EXTRA = '  def extra: String = "extra"\n'
_SCALA_TOP_EXTRA = 'def extra: String = "extra"\n'
_BUILT = re.compile(r"^>> jvm build: (.+) \([^()]*\)$", re.MULTILINE)
_CGROUP = Path("/sys/fs/cgroup")
_MIB = 1 << 20


@dataclass(frozen=True)
class Fixture:
    full: dict[str, tuple[str, ...]]  # a path the full pass's delta holds: names there
    edit: str  # the source file the window edits
    extra: str  # the qualified name the edit adds
    roots: tuple[str, str]  # what `roots=` reads after the full pass and after the window
    retired: tuple[str, ...] = ()  # paths in the full pass's deleted_files
    gradle: str = ""  # the Gradle version of the wrapper the smoke writes into the fixture


FIXTURES = {
    "reactor": Fixture(
        full={
            "java-mod/src/main/java/example/Greeter.java": (
                "java-mod.src.main.java.example.Greeter::Greeter.greet",
            ),
            "scala-mod/src/main/scala/example/User.scala": (
                "scala-mod.src.main.scala.example.User::User.greet",
            ),
        },
        edit="java-mod/src/main/java/example/Greeter.java",
        extra="java-mod.src.main.java.example.Greeter::Greeter.extra",
        # one build of the whole reactor, from the root
        roots=("./", "./"),
    ),
    # Four roots: `lib` builds only with its assembly execution skipped, `doc` (pom
    # packaging) only with an empty index allowed, and `scl` (Scala alone) through the
    # plain Maven build; the window builds `svc` alone.
    "two-roots": Fixture(
        full={
            "svc/src/main/java/com/acme/svc/Api.java": (
                "svc.src.main.java.com.acme.svc.Api::Api.name",
            ),
            "lib/src/main/java/com/acme/lib/Util.java": (
                "lib.src.main.java.com.acme.lib.Util::Util.join",
            ),
            "scl/src/main/scala/com/acme/scl/Tag.scala": (
                "scl.src.main.scala.com.acme.scl.Tag::Tag.label",
            ),
        },
        edit="svc/src/main/java/com/acme/svc/Api.java",
        extra="svc.src.main.java.com.acme.svc.Api::Api.extra",
        roots=("doc,lib,scl,svc", "svc"),
        retired=("doc/examples/Example.java",),
    ),
    # A Gradle build of Java and Kotlin through its own wrapper: the Kotlin names fold
    # with the fast tier's, a companion's members under the class.
    "gradle": Fixture(
        full={
            "app/src/main/kotlin/com/acme/Item.kt": (
                "app.src.main.kotlin.com.acme.Item::Item::price",
                "app.src.main.kotlin.com.acme.Item::Item::of",
                "app.src.main.kotlin.com.acme.Item::Item::Item",
            ),
            "app/src/main/kotlin/com/acme/Util.kt": ("app.src.main.kotlin.com.acme.Util::helper",),
            "app/src/main/java/com/acme/Legacy.java": (
                "app.src.main.java.com.acme.Legacy::Legacy.cost",
            ),
        },
        edit="app/src/main/java/com/acme/Legacy.java",
        extra="app.src.main.java.com.acme.Legacy::Legacy.extra",
        roots=("./", "./"),
        gradle="8.14.3",
    ),
    # sbt 1.10.11 over Scala 2.13: a class and a package object
    "sbt2": Fixture(
        full={
            "src/main/scala/example/User.scala": ("src.main.scala.example.User::User.greet",),
            "src/main/scala/com/acme/billing/package.scala": (
                "src.main.scala.com.acme.billing.package::package.toPence",
            ),
        },
        edit="src/main/scala/example/User.scala",
        extra="src.main.scala.example.User::User.extra",
        roots=("./", "./"),
    ),
    # sbt 1.11.7 over Scala 3.3: a top-level definition, named without its `$package`
    "sbt3": Fixture(
        full={"src/main/scala/example/Util.scala": ("src.main.scala.example.Util::helper",)},
        edit="src/main/scala/example/Util.scala",
        extra="src.main.scala.example.Util::extra",
        roots=("./", "./"),
    ),
}


class Failed(Exception):
    """A failed check, printed as its message."""


@dataclass
class _Run:
    fixture: str
    stage: str = "full"


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="The JVM tier's docker smoke.")
    parser.add_argument("--fixtures", type=Path, required=True, help="the fixtures' directory")
    parser.add_argument("--only", choices=sorted(FIXTURES), help="run this fixture alone")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    if not sandbox_available():
        print("FAIL sandbox: no repository-job sandbox in this container", flush=True)
        return 1
    if not settings.code_sandbox_required:
        print("FAIL sandbox: LOOM_CODE_SANDBOX_REQUIRED is not true", flush=True)
        return 1
    for name in [args.only] if args.only else sorted(FIXTURES):
        run = _Run(name)
        try:
            asyncio.run(_smoke(run, FIXTURES[name], args.fixtures / name))
        except Exception as e:  # noqa: BLE001 — any failure is the gate's FAIL line
            print(f"FAIL {name} {run.stage}: {str(e) or type(e).__name__}", flush=True)
            return 1
    return 0


async def _smoke(run: _Run, fx: Fixture, source: Path) -> None:
    tools, missing = await asyncio.to_thread(w._tools)
    if tools is None:
        raise Failed(f"no JVM toolchain: {missing}")
    upstream, src, head1 = await asyncio.to_thread(
        _repository, source, ROOT / run.fixture, fx.gradle, tools.java_home
    )
    cfg = RepoConfig(
        org="smoke",
        namespace=f"jvm-{run.fixture}",
        repo="",
        git_dir="",
        git_remote="",
        git_branch="",
        path_prefixes=(),
        github_token="",
        source="registry",
    )
    settings.code_scip_jvm_cache = str(ROOT / "cache")
    full = await _pass(run, cfg, src, "--full", head1, tools, fx.roots[0])
    for path, names in fx.full.items():
        for name in names:
            if name not in full.files.get(path, set()):
                raise Failed(f"{name} not in the delta at {path}")
    for path in fx.retired:
        if path not in full.retired:
            raise Failed(f"{path} not in the delta's deleted_files")
    if full.cache_mb <= 0:
        raise Failed("the full pass left no dependency cache in the entry (cache_mb=0)")

    run.stage = "window"
    head2 = await asyncio.to_thread(_edit, upstream, fx.edit)
    await asyncio.to_thread(_git, src, "fetch", "-q", str(upstream), "main")
    start = time.monotonic()
    await tier_checkout.move_checkout(src, head2, timeout_s=GIT_TIMEOUT_S)
    checkout_s = time.monotonic() - start
    if left := await asyncio.to_thread(_git, src, "status", "--porcelain", "--ignored"):
        raise Failed(f"the checkout is not clean after move_checkout:\n{left}")
    print(f"jvm-smoke {run.fixture} checkout checkout_s={checkout_s:.1f}", flush=True)
    window = await _pass(run, cfg, src, head1, head2, tools, fx.roots[1])
    if set(window.files) != {fx.edit}:
        raise Failed(f"the window's delta holds {sorted(window.files)}, not {fx.edit} alone")
    if fx.extra not in window.files[fx.edit]:
        raise Failed(f"{fx.extra} not in the window's delta")
    if window.wall_s >= full.wall_s:
        raise Failed(
            f"the window took {window.wall_s:.1f} s, not less than the full pass's "
            f"{full.wall_s:.1f} s: it did not build from the kept cache"
        )


class _Passed(NamedTuple):
    files: dict[str, set[str]]  # each document's qualified names
    retired: set[str]  # the delta's deleted paths
    wall_s: float  # around the harness call
    cache_mb: int  # what the entry holds after the pass


async def _pass(
    run: _Run, cfg: RepoConfig, src: Path, base: str, head: str, tools: w._Tools, roots: str
) -> _Passed:
    """One pass as the worker runs it, without a kept list: the entry's directories,
    the harness, the delta read back, then the worker's cleanup. Prints the pass's
    line, fails when the harness built other roots than `roots`, and returns what the
    delta holds, the harness's time and the entry's size."""
    dirs = await asyncio.to_thread(w.prepare_jvm_dirs, cfg, full=base == "--full")
    try:
        cpu_before, start = _cgroup_cpu_s(), time.monotonic()
        out = await w._run_harness(src, base, head, dirs, tools, cfg=cfg)
        wall_s, cpu_after = time.monotonic() - start, _cgroup_cpu_s()
        delta = await asyncio.to_thread(
            open_delta, dirs.work / "delta.json", versions=w.JVM_DELTA_VERSIONS
        )
        files, retired = await asyncio.to_thread(_names, delta)
    finally:
        await asyncio.to_thread(w._after_pass, dirs, src, cfg)
    cpu = "-1" if cpu_before is None or cpu_after is None else f"{cpu_after - cpu_before:.1f}"
    built = ",".join(_BUILT.findall(out))
    cache_mb = await asyncio.to_thread(_size_mb, dirs.entry)
    fields = {
        "wall_s": f"{wall_s:.1f}",
        "cpu_s": cpu,
        "cgroup_peak_mb": _cgroup_peak_mb(),
        "cache_mb": cache_mb,
        "documents": len(delta.paths),
        "roots": built,
    }
    line = " ".join(f"{k}={v}" for k, v in fields.items())
    print(f"jvm-smoke {run.fixture} {run.stage} {line}", flush=True)
    if built != roots:
        raise Failed(f"the pass built {built or 'no root'}, not {roots}")
    return _Passed(files, retired, wall_s, cache_mb)


def _repository(source: Path, base: Path, gradle: str, java_home: Path) -> tuple[Path, Path, str]:
    """The fixture committed once in `base/upstream`, each `*.template` under its own
    name and with a wrapper for Gradle `gradle` when it names one, and cloned into
    `base/src`, the tier's checkout. Returns the commit."""
    if not source.is_dir():
        raise Failed(f"no fixture directory {source}")
    shutil.rmtree(base, ignore_errors=True)
    upstream, src = base / "upstream", base / "src"
    # copyfile: the copies are the smoke's own to edit, whatever the source's modes
    shutil.copytree(source, upstream, copy_function=shutil.copyfile)
    for template in sorted(upstream.rglob("*.template")):
        template.rename(template.with_name(template.name.removesuffix(".template")))
    if gradle:
        _gradle_wrapper(upstream, base / "gradle-wrapper", gradle, java_home)
    _git(upstream, "init", "-q", "-b", "main")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-q", "-m", "one")
    _git(base, "clone", "-q", str(upstream), str(src))
    return upstream, src, _git(upstream, "rev-parse", "HEAD")


def _gradle_wrapper(upstream: Path, work: Path, version: str, java_home: Path) -> None:
    """A wrapper for Gradle `version` written into `upstream`: the distribution
    downloaded into `work` and checked against the SHA-256 published beside it, then its
    `gradle wrapper` run in an empty project of its own, so nothing of the fixture's
    build runs outside the sandbox. The wrapper's script is committed without its
    executable bit, which the harness sets."""
    url = _GRADLE_DIST.format(version=version)
    work.mkdir(parents=True)
    archive = work / "gradle.zip"
    with urllib.request.urlopen(url, timeout=GRADLE_TIMEOUT_S) as got, archive.open("wb") as f:
        shutil.copyfileobj(got, f)
    with urllib.request.urlopen(f"{url}.sha256", timeout=GRADLE_TIMEOUT_S) as got:
        want = got.read().decode().strip()
    with archive.open("rb") as f:
        if (digest := hashlib.file_digest(f, "sha256").hexdigest()) != want:
            raise Failed(f"{url} has SHA-256 {digest}, not the published {want}")
    with zipfile.ZipFile(archive) as dist:
        dist.extractall(work)
    launcher = work / f"gradle-{version}" / "bin" / "gradle"
    launcher.chmod(0o755)  # a zip keeps no file mode
    project = work / "project"
    project.mkdir()
    (project / "settings.gradle").write_text("")
    env = {
        "PATH": f"{java_home / 'bin'}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
        "JAVA_HOME": str(java_home),
        "GRADLE_USER_HOME": str(work / "home"),
    }
    wrapper = [str(launcher), "--no-daemon", "--quiet", "wrapper", "--gradle-version", version]
    wrapper += ["--distribution-type", "bin", "--gradle-distribution-sha256-sum", want]
    done = subprocess.run(
        wrapper, cwd=project, env=env, capture_output=True, text=True, timeout=GRADLE_TIMEOUT_S
    )
    if done.returncode != 0:
        raise Failed(f"gradle wrapper exited {done.returncode}: {done.stderr.strip()[-2000:]}")
    for rel in (
        "gradlew",
        "gradle/wrapper/gradle-wrapper.jar",
        "gradle/wrapper/gradle-wrapper.properties",
    ):
        (upstream / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(project / rel, upstream / rel)


def _edit(upstream: Path, path: str) -> str:
    """`extra` added to the class in `path`, or at the end of a Scala file without one,
    committed; returns the commit."""
    file = upstream / path
    text = file.read_text(encoding="utf-8")
    end = text.rfind("}")
    if end < 0:
        text += _SCALA_TOP_EXTRA
    else:
        method = _SCALA_EXTRA if path.endswith(".scala") else _EXTRA
        text = text[:end] + method + text[end:]
    file.write_text(text, encoding="utf-8")
    _git(upstream, "commit", "-q", "-am", "two")
    return _git(upstream, "rev-parse", "HEAD")


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env={**os.environ, **_GIT_ENV},
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_S,
        check=False,
    )
    if done.returncode != 0:
        raise Failed(f"git {args[0]} exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout.strip()


def _names(delta: DeltaFile) -> tuple[dict[str, set[str]], set[str]]:
    files: dict[str, set[str]] = {}
    retired: set[str] = set()
    for batch in delta.rounds(100, lambda _: True):
        for f in batch:
            if f.deleted:
                retired.add(f.path)
            else:
                files[f.path] = {s.qualified_name for s in f.symbols}
    return files, retired


def _cgroup_cpu_s() -> float | None:
    """The container's CPU time so far (cgroup v2 `cpu.stat`), None without it."""
    try:
        stat = dict(line.split() for line in (_CGROUP / "cpu.stat").read_text().splitlines())
        return int(stat["usage_usec"]) / 1e6
    except (OSError, ValueError, KeyError):
        return None


def _cgroup_peak_mb() -> int:
    try:
        return int((_CGROUP / "memory.peak").read_text()) // _MIB
    except (OSError, ValueError):
        return -1


def _size_mb(entry: Path) -> int:
    """The bytes the entry's files take on disk, in whole MiB: 0 for the marker alone,
    which `du -sm` would round up to 1."""
    used = 0
    for top, _, names in os.walk(entry):
        for name in names:
            used += os.lstat(os.path.join(top, name)).st_blocks * 512
    return used // _MIB


if __name__ == "__main__":
    sys.exit(main())
