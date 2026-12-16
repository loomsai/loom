#!/usr/bin/env bash
# Compiler-tier delta for the loom code plane: scip-clang over the changed
# translation units of one commit range, converted + uploaded as a JSON delta.
#
# Usage:
#   run_delta.sh <checkout> <base_sha> <head_sha> <loom_url>
#   run_delta.sh <checkout> --full "" <loom_url>          # full-index backfill
#
# Env: DELTA_OUT (write the JSON delta there instead of uploading; the
# worker's mode), LOOM_API_KEY (WRITER token, upload mode), SCIP_CLANG (binary
# path, default scip-clang on PATH), PYTHON (converter python), MAX_TUS
# (default 200), JOBS (default nproc/2), CC and CXX (compilers, default the
# first of clang-22, clang-21, clang-18 and clang on PATH).
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CHECKOUT=$(absolute_dir "${1:?checkout path}")
BASE=${2:?base sha or --full}
HEAD_SHA=${3:-}
LOOM_BASE_URL=${4:?loom url}
SCIP_CLANG=${SCIP_CLANG:-scip-clang}
MAX_TUS=${MAX_TUS:-200}
JOBS=${JOBS:-$(($(nproc) / 2 > 0 ? $(nproc) / 2 : 1))}

cd "$CHECKOUT"
HEAD_SHA=${HEAD_SHA:-$(git rev-parse HEAD)}

# cmake_configure <cmake args...>: a configure that fails fails the run, with
# CMake's last lines, its first error (last, so a cut record keeps it) and one
# line the tier-health record classifies as `cmake`.
cmake_configure() {
  if ! cmake "$@" >"$WORK/cmake.log" 2>&1; then
    tail -n 20 "$WORK/cmake.log"
    grep -m1 -A2 "CMake Error" "$WORK/cmake.log" || true
    configure_failed
  fi
}

# configure_failed: the line the tier-health record classifies as `cmake`, then exit.
configure_failed() {
  echo ">> cmake configure failed" >&2
  exit 1
}

# ClickHouse's CMake refuses GCC ("Compiler GNU is not supported"), so pin clang
# explicitly, newest first: a project's CMake may refuse an older clang.
CC_BIN=${CC:-$(command -v clang-22 || command -v clang-21 || command -v clang-18 || command -v clang || true)}
CXX_BIN=${CXX:-$(command -v clang++-22 || command -v clang++-21 || command -v clang++-18 || command -v clang++ || true)}
if [[ -z "$CC_BIN" || -z "$CXX_BIN" ]]; then
  echo "no clang on PATH ($PATH)"
  configure_failed
fi

# cache_unusable: the cache was made in another directory (CMake refuses it), or
# names a C or C++ compiler other than the one picked above (one the host no
# longer has, or an older clang once a newer one is installed).
cache_unusable() {
  local dir
  dir=$(sed -n 's/^CMAKE_CACHEFILE_DIR:INTERNAL=//p' build/CMakeCache.txt)
  if [[ -n "$dir" && "$(realpath -m "$dir")" != "$(realpath -m build)" ]]; then
    return 0
  fi
  [[ "$(resolved "$(cached_compiler C)")" == "$(resolved "$CC_BIN")" ]] || return 0
  [[ "$(resolved "$(cached_compiler CXX)")" == "$(resolved "$CXX_BIN")" ]] || return 0
  return 1
}

# cached_compiler C|CXX: the compiler the cache names.
cached_compiler() {
  sed -n "s/^CMAKE_$1_COMPILER:[A-Z]*=//p" build/CMakeCache.txt | head -n 1
}

# resolved <tool>: its path with symlinks followed, so clang++-21 and
# /usr/lib/llvm-21/bin/clang++ compare equal; empty for a tool the host lacks.
resolved() {
  local path
  path=$(command -v "$1") || return 0
  realpath -m "$path"
}

# 1. compile_commands.json — cmake configure only (no build). Without its cache,
# or with a cache made elsewhere or naming another compiler, the compile
# database cannot be reconfigured: start clean.
CONFIGURED=
if [[ ! -f build/compile_commands.json || ! -f build/CMakeCache.txt ]] || cache_unusable; then
  echo ">> cmake configure (compile_commands.json) with $CXX_BIN…"
  # CMake refuses to switch compilers on an existing cache ("You have changed
  # variables that require your cache to be deleted"), so start clean. The compile
  # database goes too: a failed configure still writes a cache, and the next run
  # must configure again rather than index the old database.
  rm -rf build/CMakeCache.txt build/CMakeFiles build/compile_commands.json
  cmake_configure -B build -S . -G Ninja -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    -DCMAKE_BUILD_TYPE=RelWithDebInfo \
    -DCMAKE_C_COMPILER="$CC_BIN" -DCMAKE_CXX_COMPILER="$CXX_BIN" \
    -DCOMPILER_CACHE=disabled -DENABLE_RUST=0
  # ^ the two gates a fresh checkout hits: cmake/ccache.cmake errors without ccache/sccache, and
  #   corrosion wants a Rust toolchain the indexer host does not have.
  CONFIGURED=1
fi

# reconfigure: the compile database lists only the TUs of the tree it was
# configured on, so a file added since then has no entry and is never indexed.
# CMake reruns on the existing cache, which keeps its compiler and options.
reconfigure() {
  if [[ -z "$CONFIGURED" ]]; then
    echo ">> cmake reconfigure (compile_commands.json): $1"
    cmake_configure -B build -S .
  fi
}

# 2. changed TU set: changed .cpp plus TUs including changed headers.
if [[ "$BASE" == "--full" ]]; then
  reconfigure "full index"
  echo ">> full-index mode: whole compile_commands.json"
  cp build/compile_commands.json "$WORK/compdb.json"
  git_paths ls-files -z 'src/*' 'base/*' 'programs/*' >"$WORK/changed.txt"
  : >"$WORK/deleted.txt"
else
  require_base "$BASE"
  window_files "$WORK" "$BASE" "$HEAD_SHA"
  # a window that adds a translation unit or edits the build changes what the
  # compile database must list
  git_paths diff --name-only -z --no-renames --diff-filter=A --end-of-options "$BASE" "$HEAD_SHA" \
    >"$WORK/added.txt"
  if grep -qzE '\.(cpp|cc|cxx)$' "$WORK/added.txt" \
    || grep -qzE '(^|/)CMakeLists\.txt$|\.cmake$' "$WORK/changed.txt" "$WORK/deleted.txt"; then
    reconfigure "the window adds a translation unit or edits the build"
  fi

  grep -zE '\.(cpp|cc|cxx)$' "$WORK/changed.txt" >"$WORK/tus.txt" || true
  # headers: every TU that includes them (text search on the checkout)
  # `|| true`: a window with no header changes is normal — under
  # pipefail a matchless grep otherwise kills the whole harness with a silent
  # "exit 1" whenever a merge window touches only .cpp files.
  { grep -zE '\.(h|hpp|inl|ipp)$' "$WORK/changed.txt" || true; } \
    | while IFS= read -r -d '' hdr; do
      base_hdr=$(basename "$hdr")
      git_paths grep -lz -F -e "$base_hdr" -- 'src/*.cpp' 'programs/*.cpp' 'base/*.cpp' || true
    done | sort -zu >>"$WORK/tus.txt"
  sort -zu "$WORK/tus.txt" -o "$WORK/tus.txt"

  N_TUS=$(path_count "$WORK/tus.txt")
  if ((N_TUS > MAX_TUS)); then
    echo ">> $N_TUS TUs exceed cap $MAX_TUS — degrading to changed .cpp only" >&2
    { grep -zE '\.(cpp|cc|cxx)$' "$WORK/changed.txt" || true; } | sort -zu >"$WORK/tus.txt"
    echo ">> skipped header-driven TUs are healed by the next --full run" >&2
  fi
  if [[ ! -s "$WORK/tus.txt" && ! -s "$WORK/deleted.txt" ]]; then
    echo ">> no C++ TUs changed — nothing to index"
    exit 0
  fi
  echo ">> $(path_count "$WORK/tus.txt") TUs to index"
  # the delta carries the window's files and every TU re-read for them: an
  # includer of a changed header gets its edges refreshed too
  sort -zu "$WORK/changed.txt" "$WORK/tus.txt" -o "$WORK/changed.txt"
  # compile_commands.json carries ABSOLUTE paths; git paths are relative —
  # match on suffix (an exact match gave an empty compdb, and scip-clang
  # crashes on a <4-byte input file).
  N_COMPDB=$(
    "$PYTHON" - "$WORK/tus.txt" build/compile_commands.json "$WORK/compdb.json" <<'PYEOF'
import json, os, sys
# the lists are NUL-separated and a name need not be UTF-8: compare the bytes
want = tuple(b"/" + name for name in open(sys.argv[1], "rb").read().split(b"\0") if name)
with open(sys.argv[2]) as fh:
    keep = [e for e in json.load(fh) if want and os.fsencode(e["file"]).endswith(want)]
with open(sys.argv[3], "w") as fh:
    json.dump(keep, fh)
print(len(keep))
PYEOF
  )
  if ((N_COMPDB == 0)) && [[ ! -s "$WORK/deleted.txt" ]]; then
    echo ">> changed TUs not present in compile_commands.json — nothing to index"
    exit 0
  fi
  echo ">> $N_COMPDB TUs matched in compdb"
fi

# 3. scip-clang; a window whose TUs are all gone (deletions only) indexes
# nothing, and a zero-byte file is an empty Index: the delta carries the
# deletions alone
if [[ "$BASE" != "--full" ]] && ((N_COMPDB == 0)); then
  : >"$WORK/index.scip"
else
  echo ">> scip-clang (-j $JOBS)…"
  "$SCIP_CLANG" --compdb-path "$WORK/compdb.json" \
    --index-output-path "$WORK/index.scip" -j "$JOBS"
fi

# 4. convert: DELTA_OUT set = write the local JSON the in-server worker
# applies; else upload to loom over HTTP (CI / operator mode).
ARGS=(--index "$WORK/index.scip" --commit "$HEAD_SHA")
if [[ "$BASE" == "--full" ]]; then
  ARGS+=(--full)
else
  ARGS+=(--base "$BASE")
fi
ARGS+=(--changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt")
if [[ -n "${DELTA_OUT:-}" ]]; then
  echo ">> converting to ${DELTA_OUT}…"
  convert_delta "${ARGS[@]}"
else
  echo ">> converting + uploading…"
  convert_delta "${ARGS[@]}" --producer "scip_harness@$(hostname -s)"
fi
