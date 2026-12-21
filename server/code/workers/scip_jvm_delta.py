"""JVM compiler-tier deltas per merge.

For a repository entry whose `scip_producer` is "jvm" (explicit, or inferred from its root
Maven, Gradle or sbt build files) this worker compares the branch head with
`scip_commit_jvm` and, when it moved, runs the repository's Maven, Gradle and sbt builds
as one repository job (`run_jvm_delta.sh` in job mode), converts the index to a delta
bounded to the JVM files the window touched (a first run indexes the whole tree) and
applies it in process. The build runs the repository's own plugins, so a self-registered
entry gets the tier only inside the sandbox. Linux only.

The tier's checkout is force-checked-out and cleaned before every build, so the worker
takes only a tree it created or one at an exact path Loom derives for the entry
(`tier_checkout.own_checkout`), and repacks only such a tree. Everything a pass writes
outside the checkout lives in the entry's directory under `code_scip_jvm_cache`, marked
as the tier's (`tier_caches`): the Maven repository, the Gradle user home, the wrappers'
distributions, sbt's directories and the coursier cache stay there across passes until a
full run empties the entry or the cache sweep removes it with the entry, and `work/` is
removed after every pass.

A pass builds only what the entry keeps: the target's paths its prefixes and denylist
take, listed in `work/kept.txt` for the harness (`JVM_KEPT`), which skips each root that
holds none of them. The list saves builds; the apply's own keep rules drop every row of
a refused path whatever was built.

A note says what the last pass that succeeded left out. Each pass that succeeds keeps in
`scip_commit_jvm_note` what its skips depend on outside the tree (the root rules of the
harness's `jvm_roots.py` and the build tools on the job's PATH), the watermark it moved
to and whether it left sources out. While it did, a pass with higher rules or a build
tool that one lacked clears the watermark and runs in full, whatever record stands since.
The key counts only at the watermark it names, and only while no note stands beside a key
that says nothing was left out. Otherwise a writer that keeps no key (an upload, an
earlier worker build) may have run the entry since, past sources it does not read, so the
next pass runs in full once too, and every JVM file reads as stale until that pass applies.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from server.code.app.index import gitrepo, tier_caches, tier_checkout, tier_health
from server.code.app.index.compiler_tier import (
    checkout_fetch_args,
    compiler_target,
    fetch_timeout_s,
    gc_tier_checkout,
    git,
    gone_documents,
    harness_failure,
    open_tier_delta,
    passthrough_env,
    refusal_held,
    resolve_checkout,
    run_harness,
    run_tier,
)
from server.code.app.index.denylist import denylist_for, takes_path
from server.code.app.index.entry_lock import EntryLockLost
from server.code.app.index.sandbox import tool_mounts
from server.code.domain.index.repos import checkout_for
from server.code.domain.index.state import written_at
from server.core.paths import SCIP_HARNESS_DIR
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from server.code.app.index.scip_delta import ScipApplyStats
    from server.code.domain.index.repos import RepoConfig
    from server.code.domain.index.state import IndexState
    from server.code.store.index import CodeRepo

logger = logging.getLogger("loom.workers.code_scip_jvm_delta")

_HARNESS = SCIP_HARNESS_DIR / "run_jvm_delta.sh"
PRODUCER = "jvm"
WATERMARK = "scip_commit_jvm"
# not a setting: the version run_jvm_delta.sh writes, which no other reader opens
JVM_DELTA_VERSIONS: tuple[int, ...] = (3,)
# not a setting: scip-java 0.13 and later run on Java 17 or newer
_JDK_MIN = 17
# not a setting: `java -version` of a JDK without a release file answers at once
_JAVA_VERSION_TIMEOUT_S = 30
# The JDK's version: release's JAVA_VERSION="21.0.13", or `java -version`'s
# `version "1.8.0_402"`, whose second number is the major of Java 8 and older.
_JAVA_VERSION = re.compile(r'(?:JAVA_VERSION=|version )"(\d+)(?:\.(\d+))?')

# not a setting: the note lines read in run_jvm_delta.sh's output, and the note each gives
NOTHING_BUILT = ">> jvm: no build root builds this tree: "
LEFT_OUT = ">> jvm: sources left out of the build: "
NOTES: tuple[tuple[str, str], ...] = (
    (NOTHING_BUILT, "jvm_not_built"),
    (LEFT_OUT, "jvm_partly_built"),
)
# not a setting: the line run_jvm_delta.sh prints for each build root it skips
ROOT_SKIPPED = ">> jvm root skipped: "
# The state key each pass that succeeds writes: what its skips depend on outside the
# tree, the watermark it moved to, and whether it left sources out.
NOTE_INPUTS = f"{WATERMARK}_note"
# The time of a watermark cleared beside no key that reads: the first second
# scip_stale_paths takes as a JVM watermark's, older than every fast-tier row, so no
# `.java`, `.kt` or `.scala` compiler row reads as current until a full pass moves it.
_VOUCHES_FOR_NONE = datetime(1970, 1, 1, 0, 0, 1)


@dataclass
class CodeScipJvmDeltaResult:
    repos_checked: int = 0
    deltas_applied: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # each build root a pass skipped, "<namespace>: <dir> (<tool>: <reason>)": not a skip
    # of the entry, whose note names the roots that own a source
    roots_skipped: list[str] = field(default_factory=list)


class _Tools(NamedTuple):
    scip_java: Path  # the resolved launcher
    java_home: Path  # the JDK _tools checked: the resolved java's bin/..
    path: str  # the job's PATH: <java_home>/bin, then the search path
    mounts: list[Path]  # read-only toolchain mounts
    build_tools: tuple[str, ...]  # the build tools the job sees: ("mvn",) or ("mvn", "sbt")


class _Inputs(NamedTuple):
    """The key as the last pass that succeeded wrote it."""

    rules: int  # its ROOT_RULES
    tools: frozenset[str]  # the build tools it found
    left_out: bool  # whether it left sources out


class JvmDirs(NamedTuple):
    """The entry's directory, what one pass writes beneath it in `work/`, and the
    dependency caches kept across passes."""

    entry: Path  # <code_scip_jvm_cache>/<org>/<namespace>
    work: Path  # entry/work: removed before and after each pass; the job's out_dir
    home: Path  # work/home
    m2: Path  # entry/m2: the Maven local repository
    m2_user: Path  # entry/m2-user: MAVEN_USER_HOME (the Maven wrapper's distributions)
    gradle: Path  # entry/gradle: GRADLE_USER_HOME (caches, wrapper distributions, JDKs)
    sbt: Path  # entry/sbt: JVM_SBT_DIR (sbt's boot, global and Ivy directories)
    coursier: Path  # entry/coursier: JVM_COURSIER (the cache sbt resolves into)

    def caches(self) -> list[Path]:
        """The cache directories outside work/, each a writable mount of the job's own:
        the entry directory, which holds the marker, never is."""
        return [self.m2, self.m2_user, self.gradle, self.sbt, self.coursier]


def runs_here() -> bool:
    """Whether this install's code_scip_jvm_delta worker can run: switched on, on Linux,
    the only host where it passes. The upload harness yields to it only then."""
    return settings.code_scip_jvm_delta_enabled and sys.platform == "linux"


async def run_pass() -> CodeScipJvmDeltaResult:
    # No gc_checkout: a current or skipped pass never asked own_checkout about the tree;
    # _run_repo repacks only a tree it took (_gc_after).
    return await run_tier(
        "code_scip_jvm_delta",
        PRODUCER,
        WATERMARK,
        CodeScipJvmDeltaResult(),
        _run_repo,
        runs_repo_code=True,
        extras=_extras,
    )


def _extras(result: CodeScipJvmDeltaResult) -> dict[str, int]:
    """What the pass outcome shows beside the common counts."""
    return {"roots_skipped": len(result.roots_skipped)}


def _bin_dirs() -> list[str]:
    """code_scip_jvm_bin_dir, and the directory of an absolute code_scip_java_path."""
    scip_java = Path(settings.code_scip_java_path)
    return [
        str(Path(d).absolute())
        for d in (
            settings.code_scip_jvm_bin_dir,
            str(scip_java.parent) if scip_java.is_absolute() else "",
        )
        if d
    ]


def _search_path() -> str:
    """The bin directories, then the server's PATH without its empty or relative entries,
    which would name the working directory here and the checkout inside the job."""
    server = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return os.pathsep.join([*_bin_dirs(), *(d for d in server if os.path.isabs(d))])


def _scip_java(search: str) -> tuple[Path | None, str]:
    """(the scip-java launcher, why it is missing): a bare name from `search` (the bin
    directories, then the server's PATH); a path as written, made absolute, which must be
    an executable file. compiler_tier.resolve_binary would look a bare name up on the
    server's PATH alone, and miss a launcher only in code_scip_jvm_bin_dir."""
    name = settings.code_scip_java_path
    if os.sep not in name:
        found = shutil.which(name, path=search)
        if found:
            return Path(found).absolute(), ""
        return None, "scip-java missing (scip-java on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"
    path = Path(name).absolute()
    if path.is_file() and os.access(path, os.X_OK):
        return path, ""
    return None, f"scip-java missing at {path}"


def _jdk_major(java_home: Path, java: str) -> int | None:
    """The JDK's major version from its release file, which every JDK 9 and later ships,
    else from `java -version`; None when neither names one."""
    try:
        text = (java_home / "release").read_text(errors="replace")
    except OSError:
        try:
            done = subprocess.run(
                [java, "-version"],
                capture_output=True,
                text=True,
                errors="replace",
                env={},
                timeout=_JAVA_VERSION_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        text = done.stderr
    found = _JAVA_VERSION.search(text)
    if found is None:
        return None
    major, minor = int(found[1]), found[2]
    return int(minor) if major == 1 and minor else major


def _tools() -> tuple[_Tools | None, str]:
    """The toolchain the build runs with, or why the tier skips (sync: it reads the JDK).
    The job's PATH starts with the checked JDK's bin, so every java and javac the build
    finds by name is that JDK's; Maven is required whatever the tree holds, and sbt joins
    the build tools when the search path has it and the job can mount both the directory
    it is found in and its home (one under HOME, var/ or the install root, which
    `tool_mounts` refuses, is not seen inside the sandbox): without it the harness skips
    each sbt root, and the pass after it is installed where the job sees it rebuilds every
    root."""
    if sys.platform != "linux":
        return None, "the JVM tier runs on Linux only"
    search = _search_path()
    scip_java, missing = _scip_java(search)
    if scip_java is None:
        return None, missing
    java = shutil.which("java", path=search)
    if java is None:
        return None, "java missing (a JDK 17 or newer on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"
    java_home = Path(java).resolve().parent.parent
    javac = java_home / "bin" / "javac"
    if not (javac.is_file() and os.access(javac, os.X_OK)):
        return None, f"no javac beside {java_home}/bin/java: the JVM tier needs a JDK, not a JRE"
    major = _jdk_major(java_home, java)
    if major is None:
        return None, f"no Java version readable at {java_home}"
    if major < _JDK_MIN:
        return None, f"{java_home} is Java {major}; scip-java 0.14.2 needs Java 17 or newer"
    path = f"{java_home / 'bin'}{os.pathsep}{search}"
    mvn = shutil.which("mvn", path=path)
    if mvn is None:
        return None, "mvn missing (Maven on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"
    tool_dirs = (
        *map(Path, _bin_dirs()),
        java_home,
        Path(mvn).resolve().parent.parent,
        scip_java.resolve().parent,
    )
    mounts = [m for d in tool_dirs for m in tool_mounts(d)]
    # the job looks sbt up by name on its PATH, and the launcher script finds its jar from
    # its own resolved path, sbt/bin/sbt: it counts as found only with both directories
    # mounted, so the note's key agrees with the harness's --missing
    build_tools: tuple[str, ...] = ("mvn",)
    sbt = shutil.which("sbt", path=path)
    if sbt is not None:
        home = tool_mounts(Path(sbt).resolve().parent.parent)
        found_in = tool_mounts(Path(sbt).parent)
        if home and found_in:
            mounts += [*home, *found_in]
            build_tools = ("mvn", "sbt")
    return _Tools(scip_java, java_home, path, list(dict.fromkeys(mounts)), build_tools), ""


def _resolve_paths(cfg: RepoConfig) -> tuple[Path, bool, _Tools | None, str]:
    """(checkout, whether it was fresh, tools, why the entry skips), none of which
    writes: freshness is read before resolve_checkout can initialize the tree."""
    checkout = Path(checkout_for(cfg, PRODUCER)).absolute()
    fresh = tier_checkout.fresh_checkout(checkout)
    root = settings.code_scip_jvm_cache
    if reason := tier_caches.unsafe_root(root, "code_scip_jvm_cache"):
        return checkout, fresh, None, f"code_scip_jvm_cache {root}: {reason}"
    tools, missing = _tools()
    return checkout, fresh, tools, missing


def _heap_mb() -> int:
    """code_scip_jvm_heap_mb, capped at three quarters of code_sandbox_memory_mb (each
    process's data memory), which leaves room for metaspace, code cache and stacks."""
    cap = settings.code_sandbox_memory_mb * 3 // 4
    if settings.code_scip_jvm_heap_mb <= cap:
        return settings.code_scip_jvm_heap_mb
    logger.info(
        "code_scip_jvm_delta: heap capped at %d MiB, three quarters of LOOM_CODE_SANDBOX_MEMORY_MB",
        cap,
    )
    return cap


async def _run_repo(repo: CodeRepo, cfg: RepoConfig, result: CodeScipJvmDeltaResult) -> bool | None:
    """One entry's pass. False: a note stands (written by this pass, or found by a pass
    that finds the tier current), and run_tier writes no ok record over it; None:
    run_tier records the pass."""
    state = await repo.all_state(cfg.org, cfg.namespace)
    reached_at = written_at(state.get("git_head"))  # before the target: the watermark's time
    target = await compiler_target(repo, cfg)
    # a git_head the first fast pass wrote after the read above has no time to date the
    # watermark by: the next pass reads both
    if not target or not reached_at:
        result.skipped.append(f"{cfg.namespace}: git_head not seeded")
        return None
    scip_commit = str((state.get(WATERMARK) or {}).get("value") or "")
    stored = _stored_inputs(state)
    if (
        bool(scip_commit)  # an empty watermark already runs in full: nothing to clear again
        and await asyncio.to_thread(_full_pass_due, stored)
    ):
        # a root the last pass did not build may build now, and no window reads an
        # unchanged root: whatever record stands now, a failure since the note included
        await _rebuild_every_root(repo, cfg, state, stored)
        scip_commit = ""
    elif target == scip_commit:
        # current: a note stands until a pass leaves nothing out
        return False if _note_stands(state) else None
    if await refusal_held(repo, cfg, WATERMARK, scip_commit, target, result, {}):
        return None
    checkout, fresh, tools, missing = await asyncio.to_thread(_resolve_paths, cfg)
    if tools is None:
        result.skipped.append(f"{cfg.namespace}: {missing}")
        return None
    # a tree the tier did not create is refused before Loom or git touches it, so before
    # _prepare_checkout, which shares the mirror's packs into its .git (kind permission)
    await asyncio.to_thread(tier_checkout.own_checkout, cfg, checkout, PRODUCER, fresh=fresh)
    _, bare, unusable = await asyncio.to_thread(resolve_checkout, cfg, PRODUCER)
    if unusable:
        result.skipped.append(f"{cfg.namespace}: {unusable}")
        return None
    await asyncio.to_thread(tier_checkout.mark_checkout, checkout, PRODUCER)
    async with _gc_after(cfg):
        fetch_s = fetch_timeout_s()  # one read for every git step
        await git(
            checkout, *checkout_fetch_args(bare, target), local_remote=bare, timeout_s=fetch_s
        )
        await tier_checkout.move_checkout(checkout, target, timeout_s=fetch_s)
        dirs = await asyncio.to_thread(prepare_jvm_dirs, cfg, full=not scip_commit)
        try:
            kept = dirs.work / "kept.txt"
            await _write_kept(cfg, bare, target, kept)
            out = await _run_harness(
                checkout, scip_commit or "--full", target, dirs, tools, cfg=cfg, kept=kept
            )
            _roots_skipped(out, cfg, result)
            stats = await _apply(repo, cfg, scip_commit, target, dirs.work / "delta.json")
        finally:
            await asyncio.to_thread(_after_pass, dirs, checkout, cfg)
        await _move_watermark(repo, cfg, target, reached_at)
        if stats is not None:
            result.deltas_applied += 1
            logger.info(
                "code_scip_jvm_delta: %s %s..%s applied %s",
                cfg.namespace,
                (scip_commit or "full")[:8],
                target[:8],
                stats.model_dump(),
            )
        note = _note(out)
        # first, so a note never stands without the inputs it was written under
        await _keep_inputs(repo, cfg, state, _note_inputs(tools, target, left_out=note is not None))
        if note:
            kind, text = note
            await tier_health.note_unavailable(
                repo, cfg.org, cfg.namespace, PRODUCER, text, kind=kind
            )
            return False  # the note stands for this pass: no ok record clears it
    return None


async def _apply(
    repo: CodeRepo, cfg: RepoConfig, scip_commit: str, target: str, path: Path
) -> ScipApplyStats | None:
    """The delta at `path` applied as the tier's; None when the harness wrote none."""
    try:
        delta = await open_tier_delta(
            repo, cfg, WATERMARK, scip_commit, target, path, {}, versions=JVM_DELTA_VERSIONS
        )
    except FileNotFoundError:
        # the harness writes no delta when the window holds no JVM change
        logger.info("code_scip_jvm_delta: %s no JVM changes in window", cfg.namespace)
        return None
    from server.code.app.index.scip_delta import apply_delta

    if not scip_commit:
        # a full run sees the whole tree: a JVM document it does not emit is gone
        delta.deleted_files = gone_documents(
            await repo.live_scip_paths(cfg.org, cfg.namespace), delta, PRODUCER
        )
    return await apply_delta(repo, cfg.org, cfg.namespace, delta, tier=PRODUCER)


@contextlib.asynccontextmanager
async def _gc_after(cfg: RepoConfig) -> AsyncIterator[None]:
    """The tier's checkout repacked when due (`gc_tier_checkout`) once the work in it
    ends, whether the pass applied, noted or failed, so the objects a build that keeps
    failing fetches are packed too. A cancelled or stopped pass (a BaseException) leaves
    the gc to the next one: no gc keeps a pass the supervisor cut running. A pass whose
    lease was lost (EntryLockLost) runs none either: the entry may be another host's."""
    try:
        yield
    except EntryLockLost:
        raise
    except Exception:
        await gc_tier_checkout(cfg, PRODUCER)
        raise
    await gc_tier_checkout(cfg, PRODUCER)


def prepare_jvm_dirs(cfg: RepoConfig, *, full: bool) -> JvmDirs:
    """The entry's directories for one pass (sync). <root>/<org> and the entry 0700, the
    entry marked tier=jvm; an existing entry whose marker does not name jvm is refused
    (kind permission), never emptied. A full run empties the accepted entry, its caches
    included, its marker kept, so it downloads again whatever earlier builds left.
    `work/` is made afresh, the caches are kept, and a link a job planted at any of
    these paths is unlinked, never followed."""
    entry = tier_caches.ensure_entry(settings.code_scip_jvm_cache, cfg, PRODUCER)
    if full:
        tier_caches.empty_entry(entry)
    work = tier_caches.fresh_dir(entry / "work")
    dirs = JvmDirs(
        entry,
        work,
        work / "home",
        entry / "m2",
        entry / "m2-user",
        entry / "gradle",
        entry / "sbt",
        entry / "coursier",
    )
    for d in (dirs.home, *dirs.caches()):
        tier_caches.ensure_dir(d)
    return dirs


def _after_pass(dirs: JvmDirs, checkout: Path, cfg: RepoConfig) -> None:
    """Both markers as the tier writes them, whatever the job did to them (a job without
    the sandbox can delete one or put a directory there); then nothing the pass wrote in
    work/ stays: the delta, the build's HOME and anything else the job left there. The
    caches stay for the next pass, and the build's output in the checkout until the next
    pass's clean."""
    tier_checkout.mark_checkout(checkout, PRODUCER)
    tier_caches.restore_marker(dirs.entry, PRODUCER, cfg)
    tier_caches.remove_tree(dirs.work)


async def _write_kept(cfg: RepoConfig, bare: Path, target: str, path: Path) -> None:
    """The target's paths the entry keeps by its path prefixes and denylist (the rule an
    upload's list follows), NUL-separated in byte order, for the harness's JVM_KEPT.
    Read from the mirror the checkout was just fetched from, which holds the target; a
    mirror that cannot list it raises GitError, before the job. A name that is not UTF-8
    reads with U+FFFD and matches no path the harness lists."""
    deny, prefixes = denylist_for(cfg), tuple(cfg.path_prefixes)
    names = await gitrepo.ls_tree(str(bare), target)
    kept = sorted(p.encode() for p in names if takes_path(prefixes, deny, p, declared=False))
    await asyncio.to_thread(path.write_bytes, b"".join(p + b"\0" for p in kept))


def _harness_env(
    dirs: JvmDirs, tools: _Tools, cfg: RepoConfig, kept: Path | None
) -> dict[str, str]:
    """The harness's environment. No writer token, entry token or LOOM_* setting: the
    build runs the repository's own code. HOME is the pass's own, never the server's,
    which a build would fill with ~/.m2 outside the sandbox. Without `kept` the harness
    keeps every source."""
    return {
        **passthrough_env(cfg),
        **gitrepo.git_config_env(),
        "PATH": tools.path,
        "PYTHON": sys.executable,  # converter needs the server's venv (protobuf runtime)
        "DELTA_OUT": str(dirs.work / "delta.json"),
        "JVM_JOB": "1",
        "JVM_OWN_HOME": "1",  # HOME is the pass's own: work/home, or the sandbox's scratch home
        "SCIP_JAVA": str(tools.scip_java),
        "MAVEN": "mvn",
        "JAVA_HOME": str(tools.java_home),
        "JVM_M2": str(dirs.m2),
        "MAVEN_USER_HOME": str(dirs.m2_user),
        "JVM_GRADLE_HOME": str(dirs.gradle),
        "JVM_SBT_DIR": str(dirs.sbt),
        "JVM_COURSIER": str(dirs.coursier),
        "JVM_HEAP_MB": str(_heap_mb()),
        "HOME": str(dirs.home),  # the sandbox replaces it with its scratch home
        "LANG": "C.UTF-8",
        **({"JVM_KEPT": str(kept)} if kept is not None else {}),
    }


async def _run_harness(
    checkout: Path,
    base: str,
    head: str,
    dirs: JvmDirs,
    tools: _Tools,
    *,
    cfg: RepoConfig,
    kept: Path | None = None,
) -> str:
    """`run_jvm_delta.sh` in job mode as one repository job: the builds run in the
    checkout, the delta goes to work/. Writable: the checkout, work/ and each cache
    directory, never the entry directory, which holds the marker. `kept`: the list
    `_write_kept` wrote; without it (the docker smoke) every source is kept. Returns the
    masked output, whose note lines _run_repo reads."""
    env = _harness_env(dirs, tools, cfg, kept)
    returncode, out, printed = await run_harness(
        _HARNESS,
        checkout,
        [base, head],
        env,
        out_dir=dirs.work,
        timeout_s=settings.code_scip_jvm_delta_timeout_seconds,
        writable=dirs.caches(),
        readonly=tools.mounts,
        network=True,
    )
    if returncode != 0:
        raise harness_failure(returncode, out, printed)
    return out


def _roots_skipped(out: str, cfg: RepoConfig, result: CodeScipJvmDeltaResult) -> None:
    """Each root the harness skipped, logged and counted on the pass."""
    for line in out.splitlines():
        if line.startswith(ROOT_SKIPPED):
            root = line.removeprefix(ROOT_SKIPPED)
            logger.info("code_scip_jvm_delta: %s root skipped: %s", cfg.namespace, root)
            result.roots_skipped.append(f"{cfg.namespace}: {root}")


def _note(out: str) -> tuple[str, str] | None:
    """(kind, entries) of the last note line the harness printed, None without one."""
    for line in reversed(out.splitlines()):
        for prefix, kind in NOTES:
            if line.startswith(prefix):
                return kind, line.removeprefix(prefix)
    return None


def _note_stands(state: IndexState) -> bool:
    """Whether the entry's tier_health:jvm record is one of the notes. A pass that finds
    the tier current then returns False, so run_tier writes no ok record over the note
    (record turns any record that is not ok into ok). Read from the state the pass
    already holds."""
    from server.code.domain.index import tier_health as health

    record = health.from_state(state).get(PRODUCER)
    kinds = {kind for _, kind in NOTES}
    return record is not None and record.state == "unavailable" and record.kind in kinds


@functools.cache
def _root_rules() -> int:
    """ROOT_RULES of the jvm_roots.py this worker's harness runs (standard library only),
    so the worker and the harness count the same rules."""
    spec = importlib.util.spec_from_file_location("_jvm_roots", SCIP_HARNESS_DIR / "jvm_roots.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"no jvm_roots.py in {SCIP_HARNESS_DIR}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return int(module.ROOT_RULES)


def _note_inputs(tools: _Tools, at: str, *, left_out: bool) -> str:
    """What a pass's skips depend on outside the tree: the root rules that decide which
    roots build and why one is skipped, and the build tools found on the job's PATH; the
    watermark `at` the pass moved to; and whether it left sources out (`left_out`): a key
    whose pass left none out rebuilds nothing."""
    rules, found = _root_rules(), sorted(tools.build_tools)
    return json.dumps({"rules": rules, "tools": found, "at": at, "left_out": left_out})


def _stored_inputs(state: IndexState) -> _Inputs | None:
    """The key the last pass that succeeded wrote; None when it is missing, empty or does
    not read, or when the state contradicts it: its `at` is not the set watermark, which
    a writer that keeps no key moved, or it says nothing was left out while a note stands,
    which its pass did not write."""
    try:
        stored = json.loads(str((state.get(NOTE_INPUTS) or {}).get("value") or ""))
        rules, tools = int(stored["rules"]), frozenset(map(str, stored["tools"]))
        at, left_out = stored["at"], stored["left_out"] is not False
    except (ValueError, TypeError, KeyError):
        return None
    if at != (state.get(WATERMARK) or {}).get("value") or (not left_out and _note_stands(state)):
        return None
    return _Inputs(rules, tools, left_out)


def _full_pass_due(stored: _Inputs | None) -> bool:
    """Whether a pass whose watermark is set clears it and runs in full (sync: _tools
    reads the toolchain). The key as `_stored_inputs` reads it decides, not the record
    standing now, which a pass that failed since the key's pass may have replaced:
    - a key whose pass left nothing out: never, and _tools is not read;
    - no key that reads (`stored` None): a writer that keeps no key, an upload or an
      earlier worker build, ran the entry since the key's pass, maybe past sources this
      pass reads, whatever the entry's roots. The full pass writes a key at its
      watermark, so this happens again only after such a writer runs the entry again;
    - a key whose pass left sources out: when this pass can build more, its root rules
      higher or a build tool that pass lacked. Higher stored rules never rebuild, so an
      older build that runs the entry during a roll leaves a newer build's key alone,
      and a lost tool can only build less.
    False when this host has no JVM toolchain (_tools gives none): a window then skips
    with the toolchain's reason, and a current pass keeps its record. The cache root is
    checked later, in _resolve_paths, after a rebuild has cleared the watermark."""
    if stored is not None and not stored.left_out:
        return False
    tools, _ = _tools()
    if tools is None:
        return False
    return (
        stored is None
        or _root_rules() > stored.rules
        or not stored.tools.issuperset(tools.build_tools)
    )


async def _rebuild_every_root(
    repo: CodeRepo, cfg: RepoConfig, state: IndexState, stored: _Inputs | None
) -> None:
    """scip_commit_jvm cleared, as a base-unknown exit clears it, so this pass and, if it
    fails, the next ones run in full and build every root. Beside a key that reads
    (`stored`), the watermark is at the commit that key's pass moved it to, and the row
    keeps its time: a JVM file the fast tier rewrote since still reads as stale. Beside
    none, a writer that keeps no key, and may have skipped sources, dated the row: it is
    dated _VOUCHES_FOR_NONE instead, so every JVM file reads as stale. Until a full pass
    moves the watermark the tier's card reads as before its first pass, with this detail."""
    at = _VOUCHES_FOR_NONE if stored is None else (state.get(WATERMARK) or {}).get("updated_at")
    await repo.set_state(cfg.org, cfg.namespace, WATERMARK, "", detail="note inputs changed", at=at)
    logger.info(
        "code_scip_jvm_delta: %s note inputs %s: %s cleared for a full run",
        cfg.namespace,
        (state.get(NOTE_INPUTS) or {}).get("value") or "none",
        WATERMARK,
    )


async def _keep_inputs(repo: CodeRepo, cfg: RepoConfig, state: IndexState, inputs: str) -> None:
    """The key written as `inputs` by a pass that succeeded, after it moved the watermark
    the key names, so the next pass does not read the move as one a writer that keeps no
    key made. No write when it holds `inputs` already: a full pass at that watermark."""
    if (state.get(NOTE_INPUTS) or {}).get("value") != inputs:
        await repo.set_state(cfg.org, cfg.namespace, NOTE_INPUTS, inputs)


async def _move_watermark(repo: CodeRepo, cfg: RepoConfig, target: str, reached_at: int) -> None:
    """scip_commit_jvm at `target`, dated when the fast tier reached git_head as this
    pass began: a fast-tier file rewritten for another commit since then reads as stale
    against it (scip_stale_paths). The one place a freshness model change edits."""
    from server.code.workers.scip_apply import watermark_time

    await repo.set_state(cfg.org, cfg.namespace, WATERMARK, target, at=watermark_time(reached_at))


__all__ = [
    "JVM_DELTA_VERSIONS",
    "PRODUCER",
    "WATERMARK",
    "CodeScipJvmDeltaResult",
    "run_pass",
    "runs_here",
]
