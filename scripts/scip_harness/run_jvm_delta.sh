#!/usr/bin/env bash
# JVM compiler-tier pass: one index for the whole checkout, one delta, one
# batch. The tree's build roots (jvm_roots.py: the top-most directories holding a
# pom.xml, a Gradle or an sbt root file) decide what builds: a window builds each
# root that builds and owns a changed source, a full run each root that owns one, once,
# whole, in a directory of its own. A Maven root whose default reactor holds Java runs
# scip-java over its Maven build (`package`, the package-phase plugins skipped); one
# with Scala alone runs the same goals without it. A Gradle root runs scip-java over
# its own wrapper, which compiles its Java and Kotlin. An sbt root runs `Test/compile`
# with SemanticDB on. The root's index, and the semanticdb-scalac documents its builds
# wrote, merge into the pass index, the directory prefixed onto every document path,
# so the delta's paths are repository-relative like the parser tier's. Every build
# runs in a worktree of the indexed commit under the pass's temp dir, never in the
# checkout, except in job mode, where the checkout is the tier's own.
#
# One batch means the watermark advances only when the whole window applied —
# a partial application cannot strand an un-indexed module behind an advanced
# watermark — and any producer failure fails the pass before anything uploads
# (the python tier's model), so the next pass retries the whole window.
#
#   upload mode   run_jvm_delta.sh <checkout> <loom_url> [org] [namespace]
#   DELTA_OUT     DELTA_OUT=/path/delta.json run_jvm_delta.sh <checkout> <base|--full> <head>
#                 offline output: index, convert, write the JSON delta; no
#                 upload, no watermark read.
#   job mode      JVM_JOB=1 DELTA_OUT=/path/delta.json run_jvm_delta.sh <checkout> <base|--full> <head>
#                 the in-server worker's mode, inside one repository job: the
#                 builds run directly in <checkout>, which the worker moved to
#                 <head> and cleaned; no worktree, no build-job helper.
#
# An upload yields to the in-process worker: where the install whose settings it
# reads runs the code_scip_jvm_delta worker for the entry (switched on, on Linux,
# and the worker owns the entry), it prints `>> <namespace>: the code_scip_jvm_delta
# worker owns the jvm tier — skipping` and exits 0 before it fetches anything.
#
# The build commands (mvn, scip-java, gradlew, sbt) run the repository's own
# build code: they never see LOOM_API_KEY — the writer credential stays with the
# uploader. A window with no JVM change uploads one empty delta (the
# watermark still advances); a module's missing semanticdb payloads (no
# plugin declared) are a skip line, Java-only indexing. A tree no build root
# builds prints `>> jvm: no build root builds this tree: …`: the DELTA_OUT modes
# retire its sources and exit 0, and an upload exits 1 before the window.
#
# Every path list is NUL-separated (`git_paths`), so a name holding a
# newline or a tab is carried whole.
#
# Env: LOOM_API_KEY (writer; upload mode), SCIP_JAVA (the scip-java command:
#      a launcher on PATH or the release jar's), MAVEN (mvn), PYTHON (venv
#      python), JVM_KEPT (the DELTA_OUT modes: a file of the tracked paths to
#      build, NUL-separated; a source not on it is no source of the run, so a
#      root owning none of them is neither built nor named in a note line and the
#      run retires nothing outside them; without it every source is kept; an
#      upload computes the list from the entry's prefixes and denylist),
#      JVM_BUILD_TIMEOUT (outside job mode: the seconds each Maven, Gradle,
#      scip-java or sbt job may run, default 7200; in job mode the caller's job
#      timeout bounds the builds), JVM_JOB (job mode), JVM_M2 (the Maven local
#      repository; in an upload or offline run without JVM_HEAP_MB, an
#      operator's -Dmaven.repo.local in MAVEN_OPTS wins), JVM_GRADLE_HOME (the
#      Gradle user home; an inherited GRADLE_USER_HOME is never used, since
#      jvm_env.sh writes its gradle.properties), JVM_SBT_DIR (sbt's boot, global
#      and Ivy directories) and JVM_COURSIER (the coursier cache sbt resolves
#      into, which the builds see as COURSIER_CACHE; an inherited COURSIER_CACHE
#      is never used), each by default one in the pass's temp dir. In job mode
#      the builds see this script's environment, so these reach them too:
#      MAVEN_USER_HOME (the Maven wrapper's distributions), JVM_HEAP_MB (the heap
#      of every JVM the build starts, default 4096), JVM_OWN_HOME (HOME belongs
#      to this pass, so jvm_env.sh may write the relay settings there).
#      JVM_HEAP_MB in an upload or offline run gives every JVM that heap and a
#      temporary directory in its build's own directory (sbt's only inside the
#      sandbox, where jvm_env.sh builds SBT_OPTS), as job mode does, replacing an
#      inherited MAVEN_OPTS: a run by hand builds within the worker's limits.
#      JVM_LOG_DIR (upload and offline modes): each root's log, the last MiB of
#      its build's output, is copied there as build-<n>-<root, / as _>.log when
#      the run ends.
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# Every git command that writes in the checkout's repository: no repack inside
# a fetch, as the workers do, and no hook. A relative core.hooksPath (husky's
# .husky) names a tracked file of the indexed repository, and lefthook or
# pre-commit hooks run commands from its tracked config: a hook runs outside
# the build sandbox with this script's whole environment.
CHECKOUT_GIT=(-c gc.auto=0 -c maintenance.auto=false -c core.hooksPath=/dev/null)

CHECKOUT=$(absolute_dir "${1:?checkout path}")
# The DELTA_OUT modes write no indexed_at: in job mode the worker dates
# scip_commit_jvm from when git_head was written as its pass began, and reads the
# file at version 3; an upload without indexed_at still fails before any row.
INDEXED_AT=0
SCIP_JAVA=${SCIP_JAVA:-scip-java}
MAVEN=${MAVEN:-mvn}
JVM_JOB=${JVM_JOB:-}
if [[ -n "$JVM_JOB" && -z "${DELTA_OUT:-}" ]]; then
  echo "jvm harness: JVM_JOB runs inside a repository job and writes DELTA_OUT; it never uploads" >&2
  exit 2
fi

if [[ -n "${DELTA_OUT:-}" ]]; then
  BASE=${2:?base sha or --full}
  [[ "$BASE" == "--full" ]] && BASE=""
  HEAD_SHA=${3:?head sha}
  LOOM_BASE_URL=""
  ORG=""
  NS=""
  # KEPT_FILE: the tracked paths the pass builds, NUL-separated in byte order, as
  # `comm` reads them; empty, every source is kept. Sorted here, so a list written
  # by hand need not be.
  KEPT_FILE=""
  if [[ -n "${JVM_KEPT:-}" ]]; then
    if [[ ! -f "$JVM_KEPT" || ! -r "$JVM_KEPT" ]]; then
      echo "jvm harness: JVM_KEPT names no readable file" >&2
      exit 2
    fi
    KEPT_FILE=$WORK/kept.txt
    LC_ALL=C sort -zu "$JVM_KEPT" >"$KEPT_FILE"
  fi
else
  LOOM_BASE_URL=${2:?loom url}
  # Optional: address one configured repo entry (multi-repo). Defaults to the
  # scalar LOOM_CODE_ORG / LOOM_CODE_NAMESPACE.
  ORG_ARG=${3:-}
  NS_ARG=${4:-}
  # watermark read needs the server package + .env — run from the loom root,
  # NOT the checkout (a cwd of the indexed repo can import neither).
  # One read: org, namespace, watermark (org/namespace MUST reach the
  # converter — a namespace-scoped writer token 403s on a body without
  # them; the transport then checks GLOBAL roles), the fast tier's git_head
  # (the commit this pass indexes — the checkout's own HEAD says nothing
  # about it), the entry's bare clone, whether the entry names `jvm` as its
  # producer or an extra one (an entry that does not gets no pass), whether the
  # in-process worker owns the entry (it then runs the tier, and this script
  # yields), and when the fast tier reached git_head, on the clock of
  # the server process that wrote the fast tier's rows (the one that also
  # stamps code_files.created_at). That time is the delta's indexed_at, which
  # the apply writes as the watermark's time: a file the fast tier rewrites
  # for a later commit while the build runs reads as stale against it. Last,
  # the entry's keep rules as JSON: its path prefixes and the path denylist
  # the apply refuses rows by (`denylist_for`), which pick the modules to
  # build. Each field ends in a NUL, so a name or path holding a space stays
  # one field and an empty field keeps its place. An entry another Loom
  # instance indexes ends the read with a non-zero exit, and with it the
  # script: this host fetches nothing for it.
  (
    cd "$LOOM_ROOT" && ORG_ARG="$ORG_ARG" NS_ARG="$NS_ARG" "$PYTHON" - <<PYEOF
import asyncio, dataclasses, json, os
from server.core.ch import get_client
from server.settings import settings
async def m():
    c = get_client(); await c.connect()
    from server.code.store.index import CodeRepo
    from server.code.domain.index.repos import (
        INDEXED_ELSEWHERE,
        configured_repos,
        externally_indexed,
    )
    from server.code.app.index.denylist import denylist_for
    from server.code.app.index.producer_inference import worker_owns
    from server.code.app.index.repo_registry import read_registry_or_exit
    from server.code.workers.scip_jvm_delta import runs_here
    await read_registry_or_exit("run_jvm_delta")
    repo = CodeRepo()
    org = os.environ.get("ORG_ARG") or settings.code_org
    ns = os.environ.get("NS_ARG") or settings.code_namespace
    cfg = next((r for r in configured_repos() if r.org == org and r.namespace == ns), None)
    if externally_indexed(cfg):
        # this host holds no mirror and no checkout of it: stop before the script
        # reaches git, whatever head the entry's state still names
        raise SystemExit(
            f"run_jvm_delta: {cfg.label} {INDEXED_ELSEWHERE}: run it on that instance"
        )
    from server.code.domain.index.state import written_at
    state = await repo.all_state(org, ns)
    wm = (state.get("scip_commit_jvm") or {}).get("value")
    head = (state.get("git_head") or {}).get("value")
    indexed_at = written_at(state.get("git_head")) if head else 0
    bare = os.path.abspath(cfg.git_dir or settings.code_git_dir) if cfg else ""
    producer = cfg.scip_producer if cfg else ""
    extras = tuple(cfg.scip_extra_producers) if cfg else ()
    # only an explicit jvm opt-in, whatever the primary tier is: an upload never infers
    # the tier, though the worker does from a root pom.xml, Gradle file or build.sbt
    tier = "jvm" if producer == "jvm" or "jvm" in extras else ""
    keep = {}
    if cfg:
        keep = {"path_prefixes": list(cfg.path_prefixes), **dataclasses.asdict(denylist_for(cfg))}
    # the in-process code_scip_jvm_delta worker runs this tier for the entry: this script
    # yields. Off Linux the worker skips every pass, so an upload there never yields.
    owner = "worker" if cfg and runs_here() and await worker_owns(repo, cfg, "jvm") else ""
    fields = (org, ns, wm or "", head or "", bare, tier, owner, indexed_at, json.dumps(keep))
    print(*fields, sep="\0", end="\0")
    await c.disconnect()
asyncio.run(m())
PYEOF
  ) >"$WORK/identity"
  mapfile -d '' -t IDENT <"$WORK/identity"
  ORG=${IDENT[0]} NS=${IDENT[1]} BASE=${IDENT[2]} HEAD_SHA=${IDENT[3]}
  BARE=${IDENT[4]} TIER=${IDENT[5]} OWNER=${IDENT[6]} INDEXED_AT=${IDENT[7]} KEEP=${IDENT[8]}
  if [[ "$OWNER" == "worker" ]]; then
    echo ">> $NS: the code_scip_jvm_delta worker owns the jvm tier — skipping"
    exit 0
  fi
  if [[ "$TIER" != "jvm" ]]; then
    echo ">> $NS: the entry names no jvm producer — no jvm tier"
    exit 0
  fi
  if [[ -z "$HEAD_SHA" ]]; then
    echo ">> $NS: git_head not seeded — nothing to index yet"
    exit 0
  fi
  if [[ "$BASE" == "$HEAD_SHA" ]]; then
    echo ">> jvm tier current at $HEAD_SHA — nothing to do"
    exit 0
  fi
  # Fetch git_head into the checkout's repository, where the pass's worktree
  # takes it from; the checkout itself is never moved. The bare clone is the
  # fetch source the workers use; when this host user cannot read it (it
  # belongs to the server's uid), the checkout's own origin serves the same
  # commits.
  if ! git -C "$CHECKOUT" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
    SOURCE=origin
    if [[ -n "$BARE" ]] && git -C "$BARE" rev-parse --git-dir >/dev/null 2>&1; then
      SOURCE=$BARE
    fi
    # a remote that refuses a bare-SHA want still serves it through its branches
    env -u LOOM_API_KEY git -C "$CHECKOUT" "${CHECKOUT_GIT[@]}" fetch --quiet --recurse-submodules=no "$SOURCE" "$HEAD_SHA" \
      || env -u LOOM_API_KEY git -C "$CHECKOUT" "${CHECKOUT_GIT[@]}" fetch --quiet --recurse-submodules=no "$SOURCE"
  fi
fi
command -v "$SCIP_JAVA" >/dev/null || {
  echo "scip-java not found (SCIP_JAVA=$SCIP_JAVA)" >&2
  exit 2
}

# Every build in the pass resolves its dependencies into one local repository; a
# root's `package` resolves its reactor siblings in the reactor, so no build installs
# an artifact of the repository there.
M2="${JVM_M2:-$WORK/m2}"
mkdir -p "$M2"
# Every Gradle build's caches, wrapper distributions and gradle.properties, which
# jvm_env.sh writes on every build: a directory the pass owns, never an inherited
# GRADLE_USER_HOME, so an operator's own Gradle home is never written.
export GRADLE_USER_HOME="${JVM_GRADLE_HOME:-$WORK/gradle}"
mkdir -p "$GRADLE_USER_HOME"
# sbt's boot, global and Ivy directories, and the coursier cache it resolves into: each
# a directory of its own, writable to the builds as the Maven repository is. An inherited
# COURSIER_CACHE is never used, so a build never writes an operator's own cache.
JVM_SBT_DIR="${JVM_SBT_DIR:-$WORK/sbt}"
export COURSIER_CACHE="${JVM_COURSIER:-$WORK/coursier}"
mkdir -p "$JVM_SBT_DIR" "$COURSIER_CACHE"

# jvm_opts <tmp>: every JVM of the next build gets a heap and <tmp> as its temporary
# directory (JVM_TMP): JVMs read neither TMPDIR nor the job's memory; maxmem reaches the
# javac Maven forks. It replaces an inherited MAVEN_OPTS, and jvm_env.sh adds user.home
# and the relay after it. The tier's -Xmx is MAVEN_OPTS's first word, which a root whose
# nearest .mvn/jvm.config sets its own heap drops.
jvm_opts() {
  local heap=${JVM_HEAP_MB:-4096}
  export JVM_TMP=$1
  mkdir -p "$JVM_TMP"
  export MAVEN_OPTS="-Xmx${heap}m -Djava.io.tmpdir=$JVM_TMP -Dmaven.repo.local=$M2 -Dmaven.compiler.maxmem=${heap}m"
  export SCIP_JAVA_OPTS="-Xmx${heap}m -Djava.io.tmpdir=$JVM_TMP"
}

# run_build <cwd> <work> <command...>: one repository-controlled build step
# (mvn, scip-java, gradlew, sbt). Job mode is already a repository job, the
# worker's: the step runs there directly, behind jvm_env.sh. Any other mode makes
# it a repository job of its own (jvm_build.py), which honours
# LOOM_CODE_SANDBOX_REQUIRED itself, since nothing runs the harness inside one. It
# runs from the Loom root in this script's environment, so the deployment's
# settings resolve as the identity read's do; the build sees only the helper's
# allowlist of that environment. Inside the sandbox only the tree, <work>, the
# Maven cache, the Gradle user home and sbt's directories are writable to it, so
# the pass's lists and index stay out of its reach. A host without the sandbox,
# and without LOOM_CODE_SANDBOX_REQUIRED, runs it as a plain child process of this
# user.
run_build() {
  local cwd=$1 work=$2
  shift 2
  if [[ -n "$JVM_JOB" ]]; then
    (cd "$cwd" && bash "$HARNESS_DIR/jvm_env.sh" "$@")
    return
  fi
  (cd "$LOOM_ROOT" && "$PYTHON" "$HARNESS_DIR/jvm_build.py" \
    --cwd "$cwd" --checkout "$TREE" --readonly "$GIT_COMMON" --writable "$work" \
    --m2 "$M2" --gradle-home "$GRADLE_USER_HOME" --sbt-dir "$JVM_SBT_DIR" \
    --coursier "$COURSIER_CACHE" --timeout "${JVM_BUILD_TIMEOUT:-7200}" -- "$@")
}

# jvm_roots <command> <args...>: a jvm_roots.py command that reads the commit (roots,
# langs), over every tracked path and the kept list.
jvm_roots() {
  local command=$1
  shift
  "$PYTHON" "$HARNESS_DIR/jvm_roots.py" "$command" --repo "$CHECKOUT" --commit "$HEAD_SHA" \
    --paths "$WORK/tracked_all.txt" "${KEPT_ARGS[@]}" "$@"
}

# shown_lines <list> <array>: into <array>, each directory of a NUL-separated list as
# its lines print it, in the list's order: ./ for the root, and each character that is
# not printable escaped, as the roots step prints a name, so no name breaks its line
# or forges a note line.
shown_lines() {
  "$PYTHON" "$HARNESS_DIR/jvm_roots.py" shown --list "$1" >"$1.shown"
  mapfile -t "$2" <"$1.shown"
}

# a window's base must be a commit here, or the window reads empty
if [[ -n "$BASE" && "$BASE" != "--full" ]]; then
  require_base "$BASE" "$CHECKOUT"
fi

if ! git -C "$CHECKOUT" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
  echo "jvm harness: commit $HEAD_SHA is not in $CHECKOUT" >&2
  exit 2
fi

# Every path of HEAD_SHA, as git_paths lists them, read from the commit before any
# worktree exists: a diff from the empty tree lists what ls-files would.
EMPTY_TREE=$(git -C "$CHECKOUT" hash-object -t tree /dev/null)
git_paths -C "$CHECKOUT" diff --name-only -z --no-renames --end-of-options \
  "$EMPTY_TREE" "$HEAD_SHA" -- >"$WORK/tracked_all.txt"

# An upload builds only what the entry keeps: the apply drops every row of a path
# outside the entry's prefixes or refused by its denylist (an `exclude` glob, or
# `vendor/` with LOOM_CODE_INGEST_DENYLIST_BUILTIN on), so building such a module
# is wasted, and its failure (an IT fixture's pom) would fail every pass. The list
# holds every tracked path of the commit the entry keeps.
if [[ -z "${DELTA_OUT:-}" ]]; then
  KEPT_FILE=$WORK/kept.txt
  (cd "$LOOM_ROOT" && KEEP="$KEEP" "$PYTHON" -c '
import json, os, sys
from server.code.app.index.denylist import Denylist, takes_path
rules = json.loads(os.environ["KEEP"])
prefixes = tuple(rules.pop("path_prefixes"))
deny = Denylist(**{k: tuple(v) if isinstance(v, list) else v for k, v in rules.items()})
for name in sys.stdin.buffer.read().split(b"\0")[:-1]:
    if takes_path(prefixes, deny, name.decode("utf-8", "surrogateescape"), declared=False):
        sys.stdout.buffer.write(name + b"\0")
' <"$WORK/tracked_all.txt") | LC_ALL=C sort -z >"$KEPT_FILE"
fi
# every jvm_roots.py call that reads the paths reads the kept list too: a source
# not on it is no source of the pass (no list: every source is kept)
KEPT_ARGS=()
if [[ -n "$KEPT_FILE" ]]; then KEPT_ARGS=(--kept "$KEPT_FILE"); fi

# The build roots, from the commit, before any tree exists: one line per skipped
# root, then at most one note line, which the worker records. A tree in which no
# root that builds owns a source is retired in the DELTA_OUT modes; an upload has
# no note to record (entry-lock --tier would record ok), so it fails and the
# watermark holds. Every build finds its tool on this PATH: without sbt there, each
# sbt root is skipped with that reason and named in the note, never built, since a
# build would fail as the tenant's. Maven is the tier's requirement.
MISSING_ARGS=()
if ! command -v sbt >/dev/null; then MISSING_ARGS=(--missing sbt); fi
jvm_roots roots --out "$WORK/roots.bin" "${MISSING_ARGS[@]}" | tee "$WORK/roots.out"
NOTHING_BUILT=0
if grep -q '^>> jvm: no build root builds this tree: ' "$WORK/roots.out"; then NOTHING_BUILT=1; fi
if ((NOTHING_BUILT)) && [[ -z "${DELTA_OUT:-}" ]]; then
  echo "jvm harness: no build root builds this tree — nothing uploaded, the watermark holds" >&2
  exit 1
fi

# The sources the retirement rule reads from the change list: the window's suffixes,
# matched case-insensitively as jvm_roots.is_source matches them (grep -zEi).
JVM_SOURCE_RE='\.(java|kt|scala)$'
# The window's sources: a changed or deleted build file re-reads every source of
# its root, and a pom every source of every Maven root that builds, since a
# module of any root can name it as its parent (a pom can change what the
# compiler emits from UNCHANGED sources: declaring or removing the semanticdb
# plugin, compiler excludes); a source no root that builds owns, or that its
# root's build does not index (Kotlin under Maven, Scala under Gradle), moves to
# the deletions, which retire its rows without a build. A window with no JVM
# change at all: no root would build, and without a batch the watermark never
# reaches head — each pass would read the same window again. An upload carries
# one empty delta (the python tier's mechanism), whose apply moves the
# watermark. The DELTA_OUT modes write none: an offline run advances nothing,
# and in job mode the worker moves scip_commit_jvm itself. The window and its
# exits read the two commits alone: a pass that builds nothing checks nothing
# out.
if [[ -n "$BASE" ]]; then
  (cd "$CHECKOUT" && window_files "$WORK" "$BASE" "$HEAD_SHA")
  "$PYTHON" "$HARNESS_DIR/jvm_roots.py" expand --roots "$WORK/roots.bin" \
    --paths "$WORK/tracked_all.txt" "${KEPT_ARGS[@]}" --changed "$WORK/changed.txt" --deleted "$WORK/deleted.txt"
  if [[ ! -s "$WORK/changed.txt" && ! -s "$WORK/deleted.txt" ]]; then
    echo ">> no jvm changes in $BASE..$HEAD_SHA — advancing watermark via empty delta"
    if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi
    : >"$WORK/index.scip"
    convert_delta --indexed-at "$INDEXED_AT" --index "$WORK/index.scip" --commit "$HEAD_SHA" --base "$BASE" \
      --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt" --producer scip-jvm
    exit 0
  fi
  CHANGE_LIST=$WORK/changed.txt
  # no source to read, only deletions: they tombstone without a build
  if [[ ! -s "$WORK/changed.txt" ]]; then
    echo ">> deletions only in $BASE..$HEAD_SHA — tombstones, no rebuild"
    : >"$WORK/index.scip"
    convert_delta --indexed-at "$INDEXED_AT" --index "$WORK/index.scip" --commit "$HEAD_SHA" --base "$BASE" \
      --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt" --producer scip-jvm
    exit 0
  fi
else
  echo ">> no scip_commit_jvm watermark — full jvm backfill"
  # a full run emits only the tracked JVM files: scip-java also indexes what
  # javac compiles out of untracked derived sources (target/generated-sources),
  # and those rows would land and never be re-emitted or tombstoned
  "$PYTHON" "$HARNESS_DIR/jvm_roots.py" sources --paths "$WORK/tracked_all.txt" "${KEPT_ARGS[@]}" \
    --out "$WORK/tracked.txt"
  : >"$WORK/deleted.txt" # the retirement rule adds to it
  # every tracked source is the change list, so the retirement rule after the
  # merge still retires one no build documents (a module without the plugin, a
  # source under a skipped root or under none)
  CHANGE_LIST=$WORK/tracked.txt
fi

# Every source compiles from scratch, so each payload a scan finds is this pass's
# output: a reused checkout's target/ keeps the payloads of an earlier build, which
# a build that emits none for a file (the plugin removed, an incremental compile
# that skipped it) would leave behind to be published at this commit. In job mode
# the tree is the tier's own checkout, which the worker moved to HEAD_SHA and
# cleaned before the job; the job cannot write its .git, so the harness only reads
# git there. Any other mode builds a worktree of HEAD_SHA under WORK, never the
# checkout itself, which keeps its tracked files, its local edits and its build
# output: the harness deletes nothing in it.
if [[ -n "$JVM_JOB" ]]; then
  TREE=$CHECKOUT
  at=$(git -C "$TREE" rev-parse HEAD)
  if [[ "$at" != "$HEAD_SHA" ]]; then
    echo "jvm harness: the checkout is at $at, not $HEAD_SHA" >&2
    exit 2
  fi
else
  TREE="$WORK/tree"
  env -u LOOM_API_KEY git -C "$CHECKOUT" "${CHECKOUT_GIT[@]}" worktree add --quiet --detach "$TREE" "$HEAD_SHA"
  on_exit "git -C $(printf '%q' "$CHECKOUT") $(printf '%q ' "${CHECKOUT_GIT[@]}")worktree remove --force $(printf '%q' "$TREE") >/dev/null 2>&1"
  # The worktree's metadata lives in the checkout's repository: a build reads it
  # (a plugin that records the commit) and never writes it.
  GIT_COMMON=$(cd "$CHECKOUT" && cd "$(git rev-parse --git-common-dir)" && pwd)
fi

INDEX="$WORK/index.scip"
FAIL=""
# Each conversion writes its own part of the pass index, and one merge at the
# end reads every part once: a path a later part holds wins.
PARTS="$WORK/index.d"
mkdir -p "$PARTS"
PART_N=0
# new_part: the next part's path, into PART.
new_part() {
  PART_N=$((PART_N + 1))
  PART=$(printf '%s/%06d.scip' "$PARTS" "$PART_N")
}

# Maven's goals skip what indexing does not need: reports, signing and checks, and the
# package-phase plugins that need Docker, a Node download or a long run, each through
# its plugin's documented skip property (one no plugin of the build reads changes
# nothing). Code generators (antrun, exec) run: they often write sources a compile
# needs.
MAVEN_SKIPS=(
  -Dmaven.javadoc.skip=true -Dmaven.source.skip=true -Dgpg.skip=true -Denforcer.skip=true
  -Dcheckstyle.skip=true -Dspotbugs.skip=true -Dpmd.skip=true -Dcpd.skip=true -Djacoco.skip=true
  -Drat.skip=true -Dlicense.skip=true -Dspotless.check.skip=true -Dspotless.apply.skip=true
  -Danimal.sniffer.skip=true -Djapicmp.skip=true -Drevapi.skip=true -Dmaven.site.skip=true
  -Ddocker.skip=true -Ddockerfile.skip=true -Djib.skip=true
  -Dspring-boot.repackage.skip=true -Dspring-boot.build-image.skip=true -Dspring-boot.aot.skip=true
  -Dassembly.skipAssembly=true
  -Dskip.installnodenpm=true -Dskip.installyarn=true -Dskip.installnodepnpm=true
  -Dskip.npm=true -Dskip.yarn=true -Dskip.pnpm=true
  -Dquarkus.build.skip=true -Dquarkus.native.enabled=false)

FAILED_DIRS=() FAILED_RCS=() FAILED_LOGS=() FAILED_WHY=()
# record_failure <dir> <rc> <log> [why]: a failed root, printed once every root has built
record_failure() {
  FAILED_DIRS+=("$1") FAILED_RCS+=("$2") FAILED_LOGS+=("$3") FAILED_WHY+=("${4:-}")
}

# print_failures: for each failed root, the end of its log, then its one fixed line, which
# `jvm_roots.py failure` writes from the root's exit, its recorded why or its whole log:
# a download that failed or a build that did, the root, why, and the log's line that says
# it, with the tree's path dropped. The roots whose build failed come first and those that
# could not download after them, each in build order, so the last fixed line has the kind
# the worker reads from the tail. Only the closing line follows it, and a fixed line is at
# most 450 characters, so the last one stays inside the end of the output a record keeps,
# however many roots and modules built. A log tail ends on a line break before the fixed
# line, so no output of a build that ended mid-line joins that line or changes its kind.
print_failures() {
  local i marker log
  local -a lines=()
  for i in "${!FAILED_DIRS[@]}"; do
    lines[i]=$(jvm_roots failure --log "${FAILED_LOGS[i]}" --dir="${FAILED_DIRS[i]}" \
      --tree "$TREE" --rc "${FAILED_RCS[i]}" --why="${FAILED_WHY[i]}")
  done
  for marker in ">> jvm build failed: " ">> jvm dependencies unavailable: "; do
    for i in "${!lines[@]}"; do
      if [[ "${lines[i]}" == "$marker"* ]]; then
        log=${FAILED_LOGS[i]}
        tail -n 40 "$log" >&2
        # wc -l counts 0 when the last byte is not a line break
        if [[ -s "$log" ]] && (($(tail -c 1 "$log" | wc -l) == 0)); then echo >&2; fi
        echo "${lines[i]}" >&2
      fi
    done
  done
}

# build_root_maven <dir> <n> <shown>: one build of a Maven root's whole default reactor,
# the n-th of the pass, whose lines name it `shown`, the escaped name its build line
# prints. With Java, scip-java drives it and writes the root's index, which merges into
# the pass index under the root's directory; with Scala alone the same Maven goals run
# without it and write the SemanticDB payloads (roots skips a root with neither). A
# failure is recorded, never fatal here: the next root still builds.
build_root_maven() {
  local dir=$1 n=$2 shown=$3 log="$WORK/build-$2.log" rc=0 mvn=$MAVEN opts rw langs
  local base cfg
  if [[ -f "$TREE/$dir/mvnw" && -x "$TREE/$dir/mvnw" ]]; then mvn=./mvnw; fi # as scip-java picks
  # The build's only writable directory beside the tree and the caches, under WORK
  # (TMPDIR): in upload and offline modes, where each build is a sandboxed job of its
  # own, the pass's lists and other roots' indexes stay out of its reach. A RETURN trap
  # stays set once the function returns, where `rw` is unset: it clears itself.
  rw=$(mktemp -d)
  trap 'rm -rf "$rw"; trap - RETURN' RETURN
  # the worker's heap and a temporary directory in this build's own directory: in job
  # mode, and in any mode that names a heap, so an offline rerun builds as the worker does
  if [[ -n "$JVM_JOB" || -n "${JVM_HEAP_MB:-}" ]]; then jvm_opts "$rw/jtmp"; fi
  opts=${MAVEN_OPTS:-}
  # The repository's own heap holds: the mvn launcher reads jvm.config in the nearest
  # .mvn/ at or above the directory it builds in and puts it before MAVEN_OPTS, so the
  # tier's -Xmx, MAVEN_OPTS's first word, would win. The walk stops at the tree's top,
  # and the file is read only as a regular file of the tree, never through a link.
  base=$dir
  while [[ "$base" != "." && ! -d "$TREE/$base/.mvn" ]]; do
    if [[ "$base" == */* ]]; then base=${base%/*}; else base=.; fi
  done
  cfg="$TREE/$base/.mvn/jvm.config"
  if [[ -f "$cfg" && ! -L "$cfg" && ! -L "$TREE/$base/.mvn" ]] \
    && grep -qE '(^|[[:space:]])-Xmx' "$cfg"; then
    opts=${opts#-Xmx* }
  fi
  # -U: the worker's local repository outlives the pass, and without it Maven reuses a
  # miss or a snapshot it cached there until the repository's update interval passes (a
  # day by default); a release it downloaded stays cached either way
  local goals=(--batch-mode --no-transfer-progress -U package -DskipTests "${MAVEN_SKIPS[@]}")
  langs=$(jvm_roots langs --root="$dir")
  if [[ " $langs " != *" java "* ]]; then
    # Scala and no Java outside resources: the build writes the payloads, and
    # scip-java would add no document
    MAVEN_OPTS=$opts run_build "$TREE/$dir" "$rw" "$mvn" "${goals[@]}" >"$log" 2>&1 || rc=$?
    if ((rc != 0)); then record_failure "$dir" "$rc" "$log"; fi
    return 0
  fi
  # An empty index is a success: Java no javac compiled (pom packaging, test data) is
  # retired by the indexed.txt rule instead of failing the root. The targetroot sits
  # outside the tree, where no module's `clean` reaches it and the payload scan never
  # reads it.
  MAVEN_OPTS=$opts run_build "$TREE/$dir" "$rw" "$SCIP_JAVA" index --build-tool=Maven \
    --targetroot "$rw/tr" --output "$rw/idx.scip" --aggregate-allow-empty-index \
    -- "${goals[@]}" >"$log" 2>&1 || rc=$?
  take_index "$dir" "$n" "$shown" "$rw" "$rc" "$log"
}

# take_index <dir> <n> <shown> <rw> <rc> <log>: the index a root's scip-java build wrote
# into its own directory <rw>, merged into the pass index under the root's directory; a
# build that exited <rc> other than 0, or wrote no index, is recorded as failed.
take_index() {
  local dir=$1 n=$2 shown=$3 rw=$4 rc=$5 log=$6 prefix=$1
  [[ "$dir" == "." ]] && prefix=""
  if ((rc != 0)); then
    record_failure "$dir" "$rc" "$log"
  elif [[ -f "$rw/idx.scip" && ! -L "$rw/idx.scip" ]]; then
    # taken out of the build's directory as a regular file, never through a link it planted
    mkdir -p "$WORK/idx"
    cp -- "$rw/idx.scip" "$WORK/idx/$n.scip"
    new_part
    "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" --sourceroot "$TREE" --out "$PART" \
      --merge-from "$WORK/idx/$n.scip" --prefix="$prefix" >"$WORK/merge-$n.log" 2>&1 \
      || {
        echo "fail $shown: index merge failed: $(tail -1 "$WORK/merge-$n.log")" >&2
        FAIL=1
      }
  else
    record_failure "$dir" 0 "$log" "scip-java wrote no index"
  fi
}

# build_root_gradle <dir> <n> <shown>: one build of a Gradle root through its own
# wrapper, the n-th of the pass, whose lines name it `shown`: scip-java runs the
# wrapper's build with its compiler plugin on every Java and Kotlin compile, and writes
# the root's index, which merges into the pass index under the root's directory. The
# build JVM keeps the root's own org.gradle.jvmargs (jvm_env.sh). A failure is
# recorded, never fatal here: the next root still builds.
build_root_gradle() {
  local dir=$1 n=$2 shown=$3 log="$WORK/build-$2.log" rc=0 rw JVM_GRADLE_JVMARGS
  # scip-java runs ./gradlew, whose executable bit a commit may lack; never through a link
  if [[ -f "$TREE/$dir/gradlew" && ! -L "$TREE/$dir/gradlew" ]]; then
    chmod u+x "$TREE/$dir/gradlew"
  fi
  # the build's own directory and its RETURN trap, as build_root_maven's
  rw=$(mktemp -d)
  trap 'rm -rf "$rw"; trap - RETURN' RETURN
  if [[ -n "$JVM_JOB" || -n "${JVM_HEAP_MB:-}" ]]; then jvm_opts "$rw/jtmp"; fi
  # read from the commit: an earlier build may have changed the tree
  JVM_GRADLE_JVMARGS=$("$PYTHON" "$HARNESS_DIR/jvm_roots.py" gradle-jvmargs \
    --repo "$CHECKOUT" --commit "$HEAD_SHA" --dir="$dir")
  export JVM_GRADLE_JVMARGS
  run_build "$TREE/$dir" "$rw" "$SCIP_JAVA" index --build-tool=Gradle \
    --targetroot "$rw/tr" --output "$rw/idx.scip" >"$log" 2>&1 || rc=$?
  take_index "$dir" "$n" "$shown" "$rw" "$rc" "$log"
}

# convert_payloads <dir> <shown> <package> <version> <semdir...>: each SemanticDB payload
# directory, relative to <dir>, into a part of the pass index under <dir>, its symbols in
# the SCIP package <package> at <version>; its lines name it <shown>. A tracked payload
# file is repository data, not this build's output, and is left out: a directory can
# hold one beside fresh output. A conversion that fails prints its fail line and sets
# FAIL (nothing uploads; the next pass retries the whole window), and the rest do not run.
convert_payloads() {
  local dir=$1 shown=$2 pkg=$3 ver=$4 prefix=$1 semdir tracked
  local -a excludes
  shift 4
  [[ "$dir" == "." ]] && prefix=""
  for semdir in "$@"; do
    excludes=()
    while IFS= read -r -d '' tracked; do
      excludes+=(--exclude "$TREE/$tracked")
    done < <(git_paths -C "$TREE" ls-files -z -- "$dir/${semdir#./}/")
    new_part
    if ! (cd "$TREE/$dir" && "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" \
      --sourceroot "$TREE" --semanticdb-dir "$semdir" \
      --package-name="$pkg" --package-version="$ver" \
      --out "$PART" --prefix="$prefix" "${excludes[@]}" >"$WORK/converter.log" 2>&1); then
      echo "fail $shown: semanticdb conversion failed: $(tail -1 "$WORK/converter.log")" >&2
      FAIL=1
      return 0
    fi
  done
}

# pkg_token <dir>: an sbt project's directory as the last part of its SCIP package
# name, each byte outside [A-Za-z0-9._~/-] percent-encoded (`my dir` → `my%20dir`),
# `.` for the repository root. A SCIP symbol splits its fields at spaces, so a space
# there would shift the version into the descriptor and misname every symbol of the
# project.
pkg_token() {
  local LC_ALL=C s=$1 out="" c i
  for ((i = 0; i < ${#s}; i++)); do
    c=${s:i:1}
    if [[ "$c" != [A-Za-z0-9._~/-] ]]; then printf -v c '%%%02X' "'$c"; fi
    out+=$c
  done
  printf '%s\n' "$out"
}

# build_root_sbt <dir> <n> <shown>: one sbt build of a root, `Test/compile` of every
# project it aggregates with SemanticDB on, the n-th of the pass, whose lines name it
# `shown`. Its payloads land under each project's target/ directory; each payload
# directory outside the root's project/ (the meta-build, whose documents are named from
# there) converts into the pass index under the root's directory, since sbt's source
# root is the root. Its symbols take the SCIP package of the project directory that
# wrote it, `sbt/` and the project's directory joined to the root's, as a Maven module's
# take its coordinate, so two projects that define one name keep a symbol each. The
# package depends on directories alone, so a symbol keeps its name from pass to pass. A
# failure is recorded, never fatal here.
build_root_sbt() {
  local dir=$1 n=$2 shown=$3 log="$WORK/build-$2.log" rc=0 rw semdir project
  local -a semdirs projects mine
  # not a setting: sbt 1.13.2's own default; a build that sets semanticdbVersion keeps it
  local semanticdb_scalac=4.15.2
  # The build's only writable directory beside the tree and the caches, as a Maven
  # root's: sbt writes no index, so it holds only JVM_TMP.
  rw=$(mktemp -d)
  trap 'rm -rf "$rw"; trap - RETURN' RETURN
  if [[ -n "$JVM_JOB" || -n "${JVM_HEAP_MB:-}" ]]; then jvm_opts "$rw/jtmp"; fi
  # sbt names its boot server socket under java.io.tmpdir (jvm_env.sh), a path that can
  # pass a socket name's limit (107 bytes on Linux, 103 on macOS). sbt stops there unless
  # forcestart runs it without the socket, which only a client attaching at boot uses.
  run_build "$TREE/$dir" "$rw" sbt -batch -no-colors \
    -Dsbt.semanticdb=true -Dsbt.server.autostart=false -Dsbt.server.forcestart=true \
    -Dsbt.boot.directory="$JVM_SBT_DIR/boot" -Dsbt.global.base="$JVM_SBT_DIR/global" \
    -Dsbt.ivy.home="$JVM_SBT_DIR/ivy2" \
    "set Global / semanticdbVersion := \"$semanticdb_scalac\"" Test/compile >"$log" 2>&1 || rc=$?
  if ((rc != 0)); then
    record_failure "$dir" "$rc" "$log"
    return 0
  fi
  # read whole before any conversion runs, so none reads the list from its stdin
  mapfile -d '' -t semdirs < <(cd "$TREE/$dir" && find . -type d -path '*META-INF/semanticdb' -print0 \
    | LC_ALL=C sort -z | grep -zE '(^|/)target/' | grep -zvE '^\./project/')
  if ((${#semdirs[@]} == 0)); then echo "skip $shown: no semanticdb payloads"; fi
  # the project directories that wrote them: a payload's path before its last target/
  mapfile -d '' -t projects < <(for semdir in "${semdirs[@]}"; do
    printf '%s\0' "${semdir%/target/*}"
  done | LC_ALL=C sort -zu)
  for project in "${projects[@]}"; do
    mine=()
    for semdir in "${semdirs[@]}"; do
      if [[ "${semdir%/target/*}" == "$project" ]]; then mine+=("$semdir"); fi
    done
    project=${project#./} # `.` for the root's own target/
    if [[ "$dir" != "." && "$project" == "." ]]; then
      project=$dir
    elif [[ "$dir" != "." ]]; then
      project=$dir/$project
    fi
    convert_payloads "$dir" "$shown" "sbt/$(pkg_token "$project")" 0 "${mine[@]}"
    if [[ -n "$FAIL" ]]; then return 0; fi
  done
}

# A window builds the roots that own a changed source, a full run every root that owns
# one, each once and whole (no -pl: which modules a reactor holds only Maven knows). The
# list is read before the first build, so no build reads it from its stdin. A failed
# root does not stop the next one, so a pass names every failed root; it then fails
# before the modules' payloads convert and the pass index merges.
"$PYTHON" "$HARNESS_DIR/jvm_roots.py" touched --roots "$WORK/roots.bin" \
  --list "$CHANGE_LIST" --out "$WORK/built.bin"
# built.bin holds tool\0dir\0 records: BUILT alternates a root's tool and its directory;
# BUILT_SHOWN and the build number run once per root.
mapfile -d '' -t BUILT <"$WORK/built.bin"
for ((i = 1; i < ${#BUILT[@]}; i += 2)); do printf '%s\0' "${BUILT[i]}"; done >"$WORK/built_dirs.bin"
# keep_logs: each root's log, the last MiB of its build's output, into JVM_LOG_DIR as
# build-<n>-<root, / as _>.log, when the run ends and before WORK goes: how an operator
# reads a failed build's log, by rerunning the pass by hand. Upload and offline modes
# only; the worker never sets it.
keep_logs() {
  local i n
  mkdir -p "$JVM_LOG_DIR"
  for ((i = 1; i < ${#BUILT[@]}; i += 2)); do
    n=$((i / 2 + 1))
    if [[ -f "$WORK/build-$n.log" ]]; then
      cp -- "$WORK/build-$n.log" "$JVM_LOG_DIR/build-$n-${BUILT[i]//\//_}.log"
    fi
  done
}
if [[ -n "${JVM_LOG_DIR:-}" && -z "$JVM_JOB" ]]; then on_exit keep_logs; fi
shown_lines "$WORK/built_dirs.bin" BUILT_SHOWN
for ((i = 0; i < ${#BUILT[@]}; i += 2)); do
  echo ">> jvm build: ${BUILT_SHOWN[i / 2]} (${BUILT[i]})"
  "build_root_${BUILT[i]}" "${BUILT[i + 1]}" $((i / 2 + 1)) "${BUILT_SHOWN[i / 2]}"
done
if ((${#FAILED_DIRS[@]} > 0)); then
  print_failures
  echo "jvm harness: a build failed — nothing written, the window retries" >&2
  exit 1
fi

# The pom.xml directories under the roots that built are their modules. A module
# deleted with its last source is not in this list — its files ride the window's
# deletions, and the pass delta tombstones them.
"$PYTHON" "$HARNESS_DIR/jvm_roots.py" modules --roots "$WORK/roots.bin" \
  --paths "$WORK/tracked_all.txt" "${KEPT_ARGS[@]}" --only "$WORK/built.bin" --out "$WORK/modules.txt"
mapfile -d '' -t DIRS <"$WORK/modules.txt"
shown_lines "$WORK/modules.txt" SHOWN

# module_sources <dir>: the module's own Java and Scala sources, NUL-separated: its
# subtree minus the subtrees of the modules nested under it (for the root,
# every other module's). A parent never converts or counts a child's files, whose
# documents merge under the child's own prefix.
module_sources() {
  local dir=$1 other specs
  specs=("$dir/*.java" "$dir/*.scala")
  [[ "$dir" == "." ]] && specs=("*.java" "*.scala")
  for other in "${DIRS[@]}"; do
    [[ "$other" == "$dir" || "$other" == "." ]] && continue
    if [[ "$dir" == "." || "$other" == "$dir/"* ]]; then
      specs+=(":!:$other/")
    fi
  done
  git_paths -C "$TREE" ls-files -z -- "${specs[@]}"
}

# scala_payloads <dir> <shown>: one module's semanticdb-scalac documents, which its
# root's build wrote under the module's target/, into the pass index; its lines name
# it <shown>. A conversion failure fails the pass (nothing uploads; the next pass
# retries the whole window) — a partial upload would advance the watermark past an
# un-indexed module.
scala_payloads() {
  local dir=$1 shown=$2 coord pkg ver packaging
  # the module's maven coordinate (the Scala symbols carry it) and packaging; no
  # single quote inside: the snippet is shell-single-quoted
  coord=$("$PYTHON" -c '
import sys, xml.etree.ElementTree as ET
try:
    root = ET.parse(sys.argv[1]).getroot()
    g = root.findtext("{*}groupId") or root.findtext("{*}parent/{*}groupId") or ""
    a = root.findtext("{*}artifactId") or ""
    v = root.findtext("{*}version") or root.findtext("{*}parent/{*}version") or "0.0.0"
    print((g or "jvm") + ":" + (a or "index"), v, root.findtext("{*}packaging") or "jar")
except Exception:  # a malformed pom must not kill the module: the fallback stands
    print("jvm:index", "0.0.0", "jar")
' "$TREE/$dir/pom.xml" 2>/dev/null || true)
  [[ -n "$coord" ]] || coord="jvm:index 0.0.0 jar"
  read -r pkg ver packaging <<<"$coord"
  # Maven compiles nothing for pom packaging (a reactor's root, a parent): the
  # module has no sources of its own, so one a deleted child pom left in its
  # tree is built by no module and the retirement rule retires it.
  if [[ "$packaging" == "pom" ]]; then
    echo "skip $shown (pom packaging)"
    return 0
  fi
  module_sources "$dir" | LC_ALL=C sort -z >"$WORK/module_sources.txt"
  local n_java n_scala
  n_java=$(grep -zc '\.java$' "$WORK/module_sources.txt" || true)
  n_scala=$(grep -zc '\.scala$' "$WORK/module_sources.txt" || true)
  if ((n_java == 0 && n_scala == 0)); then
    echo "skip $shown (no JVM sources)"
    return 0
  fi
  # The Scala documents join the root's scip-java ones in the pass index (scip-java
  # emits .java, the converter .scala: a path never comes from both). No payloads
  # where no pom declares the plugin: Java-only, a skip line.
  local semdir
  local -a semdirs=()
  while IFS= read -r -d '' semdir; do
    semdirs+=("$semdir")
  done < <(
    # Only a build's own target/ output is a payload. A tracked fixture
    # under META-INF/semanticdb is repository data, not compiler output.
    cd "$TREE/$dir" && find . -type d -path '*META-INF/semanticdb' -print0 | LC_ALL=C sort -z \
      | grep -zE '(^|/)target/' \
      | while IFS= read -r -d '' cand; do
        skip=0
        # `find` starts in $TREE/$dir, so $cand is relative to that
        # module; DIRS entries are repository-relative. A child module's
        # directory relative to this module is the DIRS entry with the
        # current module's prefix removed.
        for other in "${DIRS[@]}"; do
          [[ "$other" == "$dir" || "$other" == "." ]] && continue
          local_rel=$other
          if [[ "$dir" != "." && "$other" == "$dir/"* ]]; then
            local_rel=${other#"$dir"/}
          elif [[ "$dir" != "." ]]; then
            continue # a sibling is outside this module's tree
          fi
          if [[ "$cand" == "./$local_rel/"* ]]; then
            skip=1
            break
          fi
        done
        if ((skip == 0)); then printf '%s\0' "$cand"; fi
      done
  )
  convert_payloads "$dir" "$shown" "$pkg" "$ver" "${semdirs[@]}"
  if ((n_scala > 0 && ${#semdirs[@]} == 0)); then
    echo "skip $shown: no semanticdb payloads (is the plugin declared? Java-only)"
  fi
}

for i in "${!DIRS[@]}"; do
  scala_payloads "${DIRS[i]}" "${SHOWN[i]}"
done
if [[ -n "$FAIL" ]]; then
  echo "jvm harness: a module's producer failed — nothing uploaded, the window retries" >&2
  exit 1
fi
PART_FILES=("$PARTS"/*.scip)
if [[ -e "${PART_FILES[0]}" ]]; then
  MERGE_ARGS=()
  for part in "${PART_FILES[@]}"; do MERGE_ARGS+=(--merge-from "$part"); done
  if ! "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" --sourceroot "$TREE" --out "$INDEX" \
    --paths-out "$WORK/indexed.txt" "${MERGE_ARGS[@]}" >"$WORK/merge.log" 2>&1; then
    echo "jvm harness: the pass index merge failed: $(tail -1 "$WORK/merge.log")" >&2
    exit 1
  fi
else
  : >"$INDEX"
  : >"$WORK/indexed.txt"
fi

# The one retirement rule: a Java, Kotlin or Scala source of the pass's change
# list that the pass index holds no document for retires, whatever kept it out
# (its pom deleted, a source outside every module, a source under a skipped
# root or under none, compiler <excludes>, a moved source directory, a module
# without the SemanticDB plugin, Java no javac compiled such as a pom-packaging
# module's or test data, a source no source set includes, a module only a profile
# adds): its earlier compiler rows would otherwise read as current. The apply
# tombstones only the compiler tier's rows of a deleted path; the fast tier's stay.
# A failed root never gets here: the pass exited above. The change list holds only
# the sources the pass keeps, so a kept list bounds what it retires.
LC_ALL=C comm -z -23 <(grep -zEi "$JVM_SOURCE_RE" "$CHANGE_LIST" | LC_ALL=C sort -zu) \
  <(LC_ALL=C sort -zu "$WORK/indexed.txt") >>"$WORK/deleted.txt"
LC_ALL=C sort -zu "$WORK/deleted.txt" -o "$WORK/deleted.txt"

# upload mode addresses the entry the watermark was read for (ORG / NS)
convert_delta --indexed-at "$INDEXED_AT" --index "$INDEX" --commit "$HEAD_SHA" ${BASE:+--base "$BASE"} \
  --changed-files "$CHANGE_LIST" --deleted-files "$WORK/deleted.txt" \
  --source-root "$TREE" --producer scip-jvm
