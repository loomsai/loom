#!/usr/bin/env bash
# TypeScript compiler-tier pass: scip-typescript over
# a checkout with its dependencies installed, converted by scip_to_delta.py
# into loom's JSON delta.
#
# Two modes, like run_delta.sh:
#   upload mode   run_typescript_delta.sh <checkout> <loom_url> [org] [namespace]
#                 reads the scip_commit_ts watermark from loom, indexes, and
#                 uploads through code.scip_ingest (producer scip-typescript)
#   DELTA_OUT     DELTA_OUT=/path/delta.json run_typescript_delta.sh <checkout> <base|--full> <head>
#                 the in-server worker's mode: index, convert, write the JSON
#                 delta; no upload, no watermark read. Exits 0 with no file
#                 when no TypeScript file changed and no shared config or
#                 lockfile selected members to reindex.
#
# scip-typescript has no per-file mode, so a named or discovered project is
# indexed as a whole. A delta still bounds the converted output with
# --changed-files, and only the projects that contain those files are indexed
# unless a shared config or lockfile changed.
#
# Env: LOOM_API_KEY (writer; upload mode), SCIP_TYPESCRIPT (bin; `npm i -g
#      @sourcegraph/scip-typescript@0.4.0`, node 22 or 24), PYTHON (venv python),
#      WORKSPACES (--pnpm-workspaces | --yarn-workspaces | ''; inferred),
#      SCIP_TS_PATHS (1 = run scip_ts_paths.py first — needed on an UNBUILT
#      monorepo whose packages export from dist/; default 1), NODE_HEAP_MB,
#      SCIP_TS_PROJECTS (space-separated directories, for a tree whose root is
#      not one project: a directory with a tsconfig.json is indexed through it;
#      one without gets an untracked tsconfig.scip.json that reads its JavaScript,
#      and a package.json stub when it has none, so its symbols are named
#      relative to it instead of to the filesystem root. Both are removed on exit.)
# The checkout needs node_modules (`pnpm install --frozen-lockfile --ignore-scripts` is
# enough), and `pnpm` on PATH for a pnpm workspace, `yarn` for any other `workspaces` root,
# and `yarn-modern` (scripts/install-code-toolchains.sh) instead when its `yarn.lock` is a
# modern lockfile. The first `yarn-modern` on PATH must be found through an absolute PATH
# entry: the harness runs inside the checkout, where a relative entry finds committed files.
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CHECKOUT=$(absolute_dir "${1:?checkout path}")
SCIP_TYPESCRIPT=${SCIP_TYPESCRIPT:-scip-typescript}
NODE_HEAP_MB=${NODE_HEAP_MB:-8192}
SCIP_TS_PATHS=${SCIP_TS_PATHS:-1}
TS_GLOBS=('*.ts' '*.tsx' '*.mts' '*.cts' '*.js' '*.jsx' '*.mjs' '*.cjs')

PROJECTS=()
if [[ -n "${SCIP_TS_PROJECTS:-}" ]]; then
  read -r -a PROJECTS <<<"$SCIP_TS_PROJECTS"
  WORKSPACES=""   # every target below has a tsconfig; inference would write one into the tree
  SCIP_TS_PATHS=0 # the dist-export rewrite is for an unbuilt workspace, not named projects
else
  # The compiler reads the projects (scip-typescript ships it): a pass that cannot
  # read it stops here with that message, `set -e` and no member list to fall back on.
  "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" discover --tree "$WORK/tree.json" "$CHECKOUT" \
    >"$WORK/discovered"
  if [[ -s "$WORK/discovered" ]]; then
    # umbrella root tsconfig: index member projects instead of loading the root.
    # One NUL-terminated path per record (a member directory may contain a space, a tab
    # or a newline, and none of them is a record break). SCIP_TS_PATHS stays as
    # configured: the rewrite lands in the config each member is indexed through, and in
    # an unbuilt workspace it resolves imports between members.
    mapfile -t -d '' PROJECTS <"$WORK/discovered"
    WORKSPACES=""
  fi
fi
# Ownership uses the full discovered set even when a delta indexes a subset,
# so a root-level tsconfig cannot keep documents a more specific member owns.
ALL_PROJECTS=("${PROJECTS[@]}")

if [[ -z "${WORKSPACES+x}" ]]; then
  if [[ -f "$CHECKOUT/pnpm-workspace.yaml" ]]; then
    WORKSPACES=--pnpm-workspaces
  elif grep -q '"workspaces"' "$CHECKOUT/package.json" 2>/dev/null; then
    WORKSPACES=--yarn-workspaces
  elif [[ ! -f "$CHECKOUT/tsconfig.json" ]]; then
    WORKSPACES=--infer-tsconfig
  else WORKSPACES=""; fi
fi

if [[ -n "${DELTA_OUT:-}" ]]; then
  BASE=${2:?base sha or --full}
  HEAD_SHA=${3:?head sha}
  ORG=""
  NS=""
  LOOM_BASE_URL=""
else
  LOOM_BASE_URL=${2:?loom url}
  ORG_ARG=${3:-}
  NS_ARG=${4:-}
  HEAD_SHA=$(git -C "$CHECKOUT" rev-parse HEAD)
  # one read: org, namespace, watermark — from the loom root, never the checkout
  IDENT=$(
    cd "$LOOM_ROOT" && ORG_ARG="$ORG_ARG" NS_ARG="$NS_ARG" "$PYTHON" - <<PYEOF
import asyncio, os
from server.core.ch import get_client
from server.settings import settings
async def m():
    c = get_client(); await c.connect()
    from server.code.store.index import CodeRepo
    org = os.environ.get("ORG_ARG") or settings.code_org
    ns = os.environ.get("NS_ARG") or settings.code_namespace
    wm = await CodeRepo().get_state(org, ns, "scip_commit_ts")
    print(org, ns, wm)
    await c.disconnect()
asyncio.run(m())
PYEOF
  )
  read -r ORG NS BASE <<<"$IDENT"
  BASE=${BASE:---full}
  if [[ "$BASE" == "$HEAD_SHA" ]]; then
    echo ">> typescript tier current at $HEAD_SHA — nothing to do"
    exit 0
  fi
fi

# indexed_no_file <run> <status>: whether run <run> is confirmed empty, as
# scip-typescript 0.4.0 reports a process whose projects matched no input file:
# exit 1, no output, that report on stdout and nothing on stderr. A process that
# throws while indexing prints the same report, then its stack on stderr. A
# project whose tsconfig fails to load (an unknown option, an unresolvable
# extends) prints its diagnostics on stdout before the same report, so stdout
# must hold nothing else: that project has files the index would lose.
indexed_no_file() {
  local part="$WORK/index.part.$1"
  [[ "$2" == 1 && ! -e "$part.scip" && ! -s "$part.err" ]] \
    && grep -q '^[[:space:]]*error: no files got indexed\.' "$part.log" \
    && ! grep -qvE '^[[:space:]]*(error: no files got indexed\..*)?$' "$part.log"
}

# paths_rewrite [tsconfig...]: scip_ts_paths.py over the given configs, or
# over every workspace package's tsconfig.json when none is given; the same
# files are restored on exit.
paths_rewrite() {
  local args=("$CHECKOUT") cfg
  for cfg in "$@"; do args+=(--config "$cfg"); done
  "$PYTHON" "$HARNESS_DIR/scip_ts_paths.py" "${args[@]}" >&2
  # shellcheck disable=SC2016 # $PYTHON and $HARNESS_DIR expand when the exit hook runs
  on_exit '"$PYTHON" "$HARNESS_DIR/scip_ts_paths.py" '"$(printf '%q ' "${args[@]}")"'--restore >/dev/null 2>&1'
}

# plan_field VAR WHAT: the next NUL-terminated field of the plan, read from this
# function's stdin. The plan's fields are paths, so nothing splits on whitespace: a
# member directory may hold a space, a tab or a newline. A plan cut mid-record is not a
# plan to index against, so it stops the pass instead of indexing a truncated target.
plan_field() {
  IFS= read -r -d '' "$1" || {
    echo ">> plan ends inside $2" >&2
    exit 1
  }
}

# index_workspace: scip-typescript over the checkout into $WORK/index.scip.
# Everything it writes into the tree (the tsconfig paths, a named project's
# tsconfig.scip.json and package.json stub) is undone on exit.
index_workspace() {
  local targets=() configs=() proj tracked
  for proj in "${PROJECTS[@]}"; do
    proj=${proj%/}
    # An umbrella reference may name a tsconfig file (e.g. tsconfig.build.json).
    if [[ -f "$proj" ]]; then
      targets+=("$proj")
      configs+=("$proj")
      continue
    fi
    [[ -d "$proj" ]] || {
      echo ">> project $proj is not in the tree — skipped" >&2
      continue
    }
    # A directory with no file tracked here or in a submodule has nothing the commit
    # holds to index; untracked files, such as a stub a killed pass left behind, can
    # keep it on disk.
    # The assignment stops the pass under set -e when git cannot read the checkout.
    tracked=$(git ls-files --recurse-submodules -- "$proj")
    if [[ -z "$tracked" ]]; then
      echo ">> project $proj has no tracked file — skipped" >&2
      continue
    fi
    if [[ -f "$proj/tsconfig.json" ]]; then
      targets+=("$proj")
      configs+=("$proj/tsconfig.json")
      continue
    fi
    on_exit "rm -f $(printf %q "$proj/tsconfig.scip.json")"
    cat >"$proj/tsconfig.scip.json" <<'JSONEOF'
{"compilerOptions": {"allowJs": true, "checkJs": false, "noEmit": true, "target": "es2022",
  "module": "nodenext", "moduleResolution": "nodenext", "skipLibCheck": true},
 "include": ["**/*.ts", "**/*.tsx", "**/*.mts", "**/*.cts", "**/*.js", "**/*.jsx", "**/*.mjs", "**/*.cjs"],
 "exclude": ["node_modules"]}
JSONEOF
    if [[ ! -f "$proj/package.json" ]]; then
      on_exit "rm -f $(printf %q "$proj/package.json")"
      printf '{"name": "scip-%s", "version": "0.0.0", "private": true}\n' "${proj//\//-}" >"$proj/package.json"
    fi
    targets+=("$proj/tsconfig.scip.json")
    configs+=("$proj/tsconfig.scip.json")
  done
  if [[ "$SCIP_TS_PATHS" == "1" ]]; then
    # A member list rewrites exactly the configs the indexer is given.
    if [[ ${#ALL_PROJECTS[@]} -eq 0 ]]; then
      paths_rewrite
    elif [[ ${#configs[@]} -gt 0 ]]; then
      paths_rewrite "${configs[@]}"
    fi
  fi
  local ws=() yarn_env=() modern_yarn lock
  [[ -n "$WORKSPACES" ]] && ws=("$WORKSPACES")
  # scip-typescript lists a yarn workspace by running `yarn`, and neither Yarn may run the
  # repository's own Yarn binary. Yarn classic refuses a tree pinning a modern Yarn, so a
  # modern lockfile is listed with the shipped `yarn-modern`, under an rc name taken from
  # WORK's random suffix, which the repository cannot commit.
  if [[ "$WORKSPACES" == --yarn-workspaces ]]; then
    yarn_env+=(YARN_IGNORE_PATH=1)
    # A regular yarn.lock that holds `__metadata:`; a link is listed as classic.
    lock="$CHECKOUT/yarn.lock"
    if [[ -f "$lock" && ! -L "$lock" ]] && grep -qF '__metadata:' "$lock"; then
      # Absolute: the link lives in WORK, and a relative entry resolves in the checkout.
      if ! modern_yarn=$(command -v yarn-modern) || [[ "$modern_yarn" != /* ]]; then
        echo ">> no yarn-modern on PATH, or the first one is not at an absolute path;" \
          "install it with sh scripts/install-code-toolchains.sh and put the absolute" \
          "path of \$LOOM_CODE_TOOLCHAIN_PREFIX/bin (by default var/code-toolchains/bin" \
          "in the Loom checkout) on PATH" >&2
        exit 1
      fi
      mkdir -p "$WORK/modern-yarn"
      ln -sf "$modern_yarn" "$WORK/modern-yarn/yarn"
      yarn_env+=(PATH="$WORK/modern-yarn:$PATH" YARN_RC_FILENAME=".loom-indexer-${WORK##*/}.yml")
      yarn_env+=(YARN_ENABLE_TELEMETRY=0)
    fi
  fi
  if [[ ${#targets[@]} -eq 0 ]]; then
    # No member list: a regular root tsconfig (or a pnpm/yarn workspace)
    # is indexed by invoking scip-typescript on the checkout with only the
    # workspace flags. A member list whose members were all skipped, or a
    # delta that selected none (only TypeScript files no member owns changed), still
    # writes an empty index: the root pass is what the list exists to avoid.
    if [[ ${#ALL_PROJECTS[@]} -eq 0 ]]; then
      (
        # A subshell, not `env`: env would read a binary path holding `=` as a variable.
        [[ ${#yarn_env[@]} -eq 0 ]] || export "${yarn_env[@]}"
        NODE_OPTIONS="--max-old-space-size=$NODE_HEAP_MB" \
          "$SCIP_TYPESCRIPT" index "${ws[@]}" --output "$WORK/index.scip" >&2
      )
    else
      : >"$WORK/index.scip"
    fi
    return
  fi
  # One indexer process per project: scip-typescript shares its source-file
  # cache across every target of a process, so one process over the umbrella
  # keeps the heap growth of the root pass. It also indexes each referenced
  # project inside the process of every member that reaches it; the plan runs
  # each project of the closures once instead, a project with references
  # through a generated config without them, and gives the merge each run once
  # per member whose process would have indexed it, in that order. A project
  # whose documents the merge would drop for every such member does not run.
  #
  # A member whose indexer fails leaves the others: the files it would have given
  # the merge go to the converter as failed, so the server keeps their rows and
  # marks them stale. A member whose tsconfig references a sibling is no
  # exception: its run drops that reference into a generated config, so it reads
  # no sibling's document and the sibling's delta does not need its output. A
  # shared project of the closures — one no member owns, or one more than one
  # member's merge reads — is not one member's to lose, so its failure fails the
  # pass. With SCIP_STOP_ON_FAILED_DOCUMENT=1, a member killed by a signal, or a
  # pass whose every member failed, the pass fails too.
  local kind run own excl arg i runs=() owns=() exclusive=() emitters=() parts=() merge_args=() known_args=() t rc
  local -a pair_run=() pair_member=() failed_runs=() run_ok=()
  for t in "${ALL_PROJECTS[@]}"; do
    known_args+=(--known-project "$t")
  done
  # The plan is a file of NUL-terminated fields, read here field by field: a member
  # directory is a path, and a tab in it is a byte of the name. A tab-separated plan cut
  # `packages/li<TAB>b` at the tab, the indexer ran `packages/li`, and the delta left
  # without a skip record for the member whose rows the worker then retired.
  "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" plan "$CHECKOUT" --tree "$WORK/tree.json" \
    "${known_args[@]}" -- "${targets[@]}" >"$WORK/plan" || exit $?
  while IFS= read -r -d '' kind; do
    case "$kind" in
      config)
        plan_field run "a config record"
        on_exit "rm -f $(printf %q "$run")"
        ;;
      index)
        plan_field run "an index record"
        plan_field arg "an index record"
        plan_field own "an index record"
        plan_field excl "an index record"
        runs[run]=$arg
        owns[run]=$own
        exclusive[run]=$excl
        ;;
      emitter)
        # The project that actually emitted a run's documents, when a merge
        # pair follows another member's reference walk into it.
        plan_field run "an emitter record"
        plan_field arg "an emitter record"
        emitters[run]=$arg
        ;;
      merge)
        # One merge input per (run, member) pair: the merge keeps the documents
        # that member's own process would have indexed from that run.
        plan_field run "a merge record"
        plan_field arg "a merge record"
        pair_run+=("$run")
        pair_member+=("$arg")
        ;;
      *)
        echo ">> unknown plan record: $kind" >&2
        exit 1
        ;;
    esac
  done <"$WORK/plan"
  for run in "${!runs[@]}"; do
    rc=0
    NODE_OPTIONS="--max-old-space-size=$NODE_HEAP_MB" \
      "$SCIP_TYPESCRIPT" index "${ws[@]}" "${runs[run]}" --output "$WORK/index.part.$run.scip" \
      >"$WORK/index.part.$run.log" 2>"$WORK/index.part.$run.err" || rc=$?
    cat "$WORK/index.part.$run.log" "$WORK/index.part.$run.err" >&2
    if [[ $rc -eq 0 ]]; then
      run_ok[run]=1
      continue
    fi
    # A referenced project that matches no file was harmless inside a member's
    # process; alone it is an empty part, which the merge reads as empty. Which
    # members use the run says nothing about this: a member's own run that drops
    # its references can be empty the same way.
    if [[ "${owns[run]}" == 0 ]] && indexed_no_file "$run" "$rc"; then
      echo ">> ${runs[run]} indexed no file — read as empty" >&2
      run_ok[run]=1
      continue
    fi
    # A project no member owns, or one more than one member's merge reads: its
    # documents are another member's input too, so its failure is not one
    # member's to lose.
    if [[ "${exclusive[run]}" == 0 ]]; then
      echo ">> scip-typescript failed on ${runs[run]} (exit $rc)" >&2
      exit "$rc"
    fi
    echo ">> ${runs[run]} failed (exit $rc)" >&2
    # Above 128 the indexer was killed by a signal (a V8 heap abort is 134, a
    # SIGKILL 137), not stopped by its sources: the pass fails, so the watermark
    # stays and the next pass retries the run. scip-typescript's own errors
    # (a tsconfig it cannot load, no file indexed) and an uncaught exception exit 1.
    [[ $rc -gt 128 ]] && exit "$rc"
    [[ "${SCIP_STOP_ON_FAILED_DOCUMENT:-0}" == "1" ]] && exit "$rc"
    failed_runs+=("$run")
  done
  # A member survives when one run its merge reads from succeeded. The partial
  # output of a failed run is not merged, so a killed process cannot write rows.
  # A yes/no question is asked of a boolean: a member directory is a path, and a
  # path flattened into a string and parsed back cannot answer it for every name.
  local any_survived=0
  for i in "${!pair_run[@]}"; do
    if [[ "${run_ok[${pair_run[i]}]:-0}" == 1 ]]; then
      any_survived=1
      break
    fi
  done
  if [[ $any_survived == 0 ]]; then
    echo ">> every member failed — no delta" >&2
    exit 1
  fi
  for i in "${!pair_run[@]}"; do
    case " ${failed_runs[*]} " in
      *" ${pair_run[i]} "*) continue ;;
    esac
    merge_args+=(--project "${pair_member[i]}")
    merge_args+=(--emitter "${emitters[${pair_run[i]}]:-${pair_member[i]}}")
    parts+=("$WORK/index.part.${pair_run[i]}.scip")
  done
  if [[ ${#failed_runs[@]} -gt 0 ]]; then
    # Every file a failed run's members own: the converter lists only the delta's
    # own as skipped (`DeltaStream.tail`) and needs the rest to know which
    # references lost their definition.
    # `-z`: a name holding a tab or a newline is C-quoted on a line list, and a
    # quoted line names no path, so the file would lose its skip record. NUL-separated,
    # the raw bytes reach the merge, which writes the failed list back NUL-separated
    # for the converter.
    git_paths ls-files -z -- "${TS_GLOBS[@]}" >"$WORK/candidates.txt"
    # Keyed by the whole member: a newline-separated string cannot tell a member from
    # a line of another member's name.
    local -A failed_members=()
    for i in "${!pair_run[@]}"; do
      case " ${failed_runs[*]} " in
        *" ${pair_run[i]} "*) ;;
        *) continue ;;
      esac
      [[ -n "${failed_members["${pair_member[i]}"]:-}" ]] && continue
      failed_members["${pair_member[i]}"]=1
      merge_args+=(--failed-project "${pair_member[i]}")
    done
    merge_args+=(--paths "$WORK/candidates.txt" --failed-paths "$WORK/failed.txt")
    CONVERT_ARGS+=(--failed-files "$WORK/failed.txt")
  fi
  # Always merge so a member's run that followed project references also
  # drops documents it does not own.
  "$PYTHON" "$HARNESS_DIR/scip_merge_indexes.py" --output "$WORK/index.scip" \
    --checkout "$CHECKOUT" --tree "$WORK/tree.json" \
    "${merge_args[@]}" "${known_args[@]}" "${parts[@]}"
}

cd "$CHECKOUT"
CONVERT_ARGS=(--index "$WORK/index.scip" --commit "$HEAD_SHA")
CONFIG_ONLY_REBUILD=0
if [[ "$BASE" != "--full" ]]; then
  require_base "$BASE"
  window_files "$WORK" "$BASE" "$HEAD_SHA" "${TS_GLOBS[@]}"
  if [[ ${#PROJECTS[@]} -gt 0 ]]; then
    # The convert window is TypeScript-only; the project filter also needs
    # shared configs and lockfiles so a mixed window falls back to every member.
    mkdir -p "$WORK/project-window"
    window_files "$WORK/project-window" "$BASE" "$HEAD_SHA"
    filter_args=()
    [[ -s "$WORK/project-window/changed.txt" ]] && filter_args+=(--changed-file-list "$WORK/project-window/changed.txt")
    [[ -s "$WORK/project-window/deleted.txt" ]] && filter_args+=(--deleted-file-list "$WORK/project-window/deleted.txt")
    "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" filter "${filter_args[@]}" \
      --base-rev "$BASE" --checkout "$CHECKOUT" --tree "$WORK/tree.json" \
      -- "${PROJECTS[@]}" >"$WORK/filtered"
    if [[ -s "$WORK/filtered" ]]; then
      mapfile -t -d '' PROJECTS <"$WORK/filtered"
    else
      # An empty filter is a real empty selection (e.g. an unowned
      # package.json or TypeScript file). Do not keep the full member set.
      PROJECTS=()
    fi
    # A package manifest, lockfile, or tsconfig in a selected member (or a
    # shared root config) can change resolution. So can an explicit member's
    # own config whatever it is named: the selector rebuilds that member for
    # it, and a config-only window must convert what it reindexed. Convert
    # the full selected indexes; keep TypeScript deletions so removed files
    # still drop out of the compiler rows. An unowned config does not rebuild
    # anyone.
    if [[ ${#PROJECTS[@]} -gt 0 ]] \
      && "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" has-config "${filter_args[@]}" \
        --checkout "$CHECKOUT" --tree "$WORK/tree.json" -- "${PROJECTS[@]}"; then
      CONFIG_ONLY_REBUILD=1
    fi
  fi
  if [[ ! -s "$WORK/changed.txt" && ! -s "$WORK/deleted.txt" && "$CONFIG_ONLY_REBUILD" != "1" ]]; then
    echo ">> no TypeScript changes in $BASE..$HEAD_SHA"
    if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi # the worker advances the watermark itself
    echo ">> advancing watermark via empty delta"
  fi
  if [[ "$CONFIG_ONLY_REBUILD" == "1" ]]; then
    if [[ -s "$WORK/changed.txt" || -s "$WORK/deleted.txt" ]]; then
      echo ">> mixed window with a config change — converting full member indexes"
    else
      echo ">> config-only window — reindexing selected members"
    fi
    CONVERT_ARGS+=(--base "$BASE")
    if [[ ${#PROJECTS[@]} -eq ${#ALL_PROJECTS[@]} ]]; then
      # Every discovered member was reindexed and converted, so the pass sees
      # the whole tier: the converter marks the delta full and the worker
      # retires documents a removed member no longer emits (a failed member's
      # files are listed as skipped, so its own rows stay).
      CONVERT_ARGS+=(--full)
    fi
    if [[ -s "$WORK/deleted.txt" ]]; then
      CONVERT_ARGS+=(--deleted-files "$WORK/deleted.txt")
    fi
  else
    CONVERT_ARGS+=(--base "$BASE" --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt")
  fi
else
  echo ">> no scip_commit_ts watermark — full TypeScript backfill"
  CONVERT_ARGS+=(--full)
fi

if [[ "$BASE" != "--full" && ! -s "$WORK/changed.txt" && "$CONFIG_ONLY_REBUILD" != "1" ]]; then
  # nothing to read from an index: a zero-byte file is an empty Index, and
  # the delta carries only the window's deletions
  : >"$WORK/index.scip"
else
  index_workspace
fi

# upload mode addresses the entry the watermark was read for (ORG / NS)
convert_delta "${CONVERT_ARGS[@]}" --source-root "$CHECKOUT" --producer scip-typescript
