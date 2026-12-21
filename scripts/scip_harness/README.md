# SCIP harness — compiler-tier deltas for the loom code plane

Produces the `tier='scip'` (compiler-exact) symbols and call edges by
running [scip-clang](https://github.com/sourcegraph/scip-clang) over the
**changed translation units** of one commit range, converting the protobuf
index to loom's versioned JSON delta, and uploading it chunked through
`POST /v1/code.scip_ingest`. The `code_scip_apply` worker assembles and
applies complete batches idempotently.

Run it per merge or nightly. The C/C++ harness configures CMake (compile
database only) when `build/compile_commands.json` or `build/CMakeCache.txt` is
missing, or the cache was made in another directory or names a compiler other
than the one it picks (`CC` and `CXX`, or else the first of `clang-22`,
`clang-21`, `clang-18` and `clang` on `PATH`), and reconfigures on the existing
`build/` cache before a full index and for a window that adds a translation
unit or edits a `CMakeLists.txt` or `.cmake` file; a configure that fails fails
the run. A CI job that builds with clang can reuse its build tree only when it
configured this checkout's own `build/` directory with the compiler the harness
picks.

## Contract

Every tier runs the same five steps; only the first is language-specific.

| Step    | What                                                                                                         | Where                                                                                                                         |
| ------- | ------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------- |
| window  | `<base>..<head>` of the source checkout: changed files, and deleted ones (a rename's old path included)      | `lib.sh` `window_files`                                                                                                       |
| index   | the tier's indexer writes one SCIP file; a window of only deletions skips it (an empty index)                | `run_delta.sh` (scip-clang), `run_python_delta.sh`, `run_typescript_delta.sh`, `run_go_monorepo_delta.sh`, `run_jvm_delta.sh` |
| convert | SCIP file to loom's JSON delta, documents sorted by path                                                     | `scip_to_delta.py`                                                                                                            |
| deliver | `DELTA_OUT=<file>` (`DELTA_OUT_DIR` for Go) writes the delta; otherwise it is uploaded to `code.scip_ingest` | `lib.sh` `convert_delta`                                                                                                      |
| apply   | the worker (or `code_scip_apply` for an upload) applies the delta and advances the tier's watermark          | `server/code/workers/scip_*.py`, `server/code/app/index/scip_delta.py`                                                        |

The in-server workers call the scripts by path with
`<checkout> <base|--full> <head>` and `DELTA_OUT` (`DELTA_OUT_DIR` for Go) set. Exit
0 with no delta file means the window has nothing for the tier. Exit 3
(`EXIT_BASE_NOT_FOUND` in `lib.sh`) means base not found: the caller should
rerun as a full index; no delta is written. Any other exit is a failed run. The converter prints one `delta: N files, …` summary
line, then `wrote <file> (sha …)`.

A document the converter cannot parse or convert (a string that is not UTF-8,
say) is skipped: it is named once on stderr (`scip_to_delta: warning: skipped
document …`) and counted in the summary line. It is listed in the delta's
`skipped_files` when it is one of the files the delta converts (a window's
own, or any in a full run). The rest of the index converts. The constructor
scan reads every document, so after it skips one, a converted file with a factory
call (`std::make_shared<T>`) is skipped too: the skipped document may declare
`T`'s only constructor, and without it the call would have no edge. The ancestor
scan reads every document too, and the converter keeps only the bases of a symbol that
no other of its bases reaches. After that scan skips a document, a converted file with
an edge from a symbol left with several such bases is skipped: the skipped document may
show that one of them reaches another. A document whose path is not UTF-8 is
dropped instead, with the warning a window list gives such a name
(`scip_to_delta: warning: skipping a path that is not UTF-8: …`): no tier holds a
row under that name, so it is neither listed nor marked stale. A
document whose records end before its own name can be read fails any run, and in
a run over every document (no `--changed-files`) so does a failed document with
no path field, since the server would read its file as gone. The server
keeps that file's compiler rows and marks them stale until a later delta converts
it. A delta that lists skipped files is `delta_version` 2, which a server that
applies version 1 only refuses. With
`SCIP_STOP_ON_FAILED_DOCUMENT=1` (the server sets it from
`LOOM_CODE_SCIP_STOP_ON_FAILED_DOCUMENT`) `convert_delta` passes
`--stop-on-failed-document`, and such a document fails the run. An index whose
records cannot be read to the end fails the run either way.

`run_typescript_delta.sh` treats a member whose scip-typescript exits with an
error the same way: the other members' parts are merged, and the files the
failed member owns go to the converter as `--failed-files`, NUL-separated so a
name holding a tab or a newline arrives as the one path it is. Those in the
delta are warned about, counted and listed in `skipped_files`; a converted
file that refers to a constant defined in one of them is skipped too. The
pass fails instead with `SCIP_STOP_ON_FAILED_DOCUMENT=1`, when a member is
killed by a signal (exit above 128: a heap abort, a SIGKILL), or when every
member failed.

## Requirements

- a ClickHouse checkout that `cmake -G Ninja` can configure (the harness
  only configures — no build)
- `scip-clang` release binary on PATH (or `SCIP_CLANG=/path`); budget
  ~2–4 GB RAM per parallel job
- `git`, `python3` with `pip install 'protobuf>=7.35.1' httpx`
  (harness-only deps — deliberately NOT loom server deps)
- a loom WRITER token for the code namespace in `LOOM_API_KEY`

## Per-merge delta

```bash
LOOM_API_KEY=... scripts/scip_harness/run_delta.sh \
    ~/ClickHouse <base_sha> <head_sha> https://loom.example
```

Changed-TU selection: changed `.cpp` files, plus every TU that includes a
changed header (`git grep` for its file name, capped at `MAX_TUS=200` — above the cap it
degrades to the changed `.cpp` only and the skipped header fan-out heals on
the next `--full` run). The delta carries the window's files and every TU
selected, so an includer of a changed header gets its edges refreshed.

## Full backfill (the scip base index)

```bash
LOOM_API_KEY=... scripts/scip_harness/run_delta.sh ~/ClickHouse --full "" https://loom.example
```

Hours on a 16-core/64 GB box; uploads in ≤8 MB parts; `code_scip_apply`
drains them at its own pace. Progress: `loom code stats` or
`POST /v1/code.scip_status {"batch_id": ...}`.

## Constructor calls through factories

`std::make_shared<T>(...)` / `std::make_unique<T>(...)` call `T`'s
constructor inside the library template, so scip-clang records only a type
reference at the template argument. The converter reads the source line
under that reference (`--source-root`, default: the index's `project_root`,
i.e. the checkout the harness ran in) and emits a `calls` edge to each known
constructor overload of `T`. A `--full` run that skipped no document claims the `ctor_calls`
feature in the delta; the server records it in `code_index_state` and `code.callers`
stops labelling a constructor's empty answer `ctor_edges_absent` for that
namespace. Every full C++ conversion (`--full`, or no `--changed-files`) also carries
the `full` feature, so a full run that makes no claim, uploaded or applied by a worker,
withdraws the recorded one, and the label stays until a full run with source skips no
document: the document its constructor scan skipped may lie outside the files it
converts, where no stale mark names it. The next answer reads the withdrawal; a new
claim reaches answers within the hour each server process caches its absence.
While a C++ (`clang` tier) file is marked stale (a run skipped its document),
`code.callers` gives the label back, since that file may hold the only factory call;
once a delta converts the file, the label lifts if the last full run made the claim.
Per-merge deltas emit the edges for their files but make no namespace-wide claim — run
`--full` once to make it.

## Go

`run_go_monorepo_delta.sh` runs [scip-go](https://github.com/scip-code/scip-go)
once per `go.mod` directory (or the `MODULES_FILE` list a merge touched, NUL-separated
so a module directory ending in a newline survives) and converts each through the same
`scip_to_delta.py`. scip-go's symbols
(`scip-go gomod <module> <version> <pkg>/<Name>#|().`) parse through the
generic descriptor grammar, no scheme branch: `<module>/<pkg>::<Name>`
functions, `class` structs, `calls` / `inherits` / `overrides` edges. The
parser tier (lang_go) folds with them by path, bare name and line.

A single-module repository is the case of one `go.mod` at the root: that
module's directory is `.`, its path prefix is empty, and in `DELTA_OUT_DIR`
mode its delta is written to `.json`. A module below the root is converted
with `--path-prefix <dir>`, so the delta's paths are repository-relative like
the parser tier's and the two tiers fold.

```bash
go install github.com/scip-code/scip-go/cmd/scip-go@v0.2.7   # the image's version; the module moved from sourcegraph/
DELTA_OUT_DIR=/tmp/deltas JOBS=4 scripts/scip_harness/run_go_monorepo_delta.sh <checkout> --full $(git -C <checkout> rev-parse HEAD)
LOOM_API_KEY=<writer> JOBS=4 scripts/scip_harness/run_go_monorepo_delta.sh <checkout> http://127.0.0.1:7777 <org> <namespace>
```

With a base commit instead of `--full` each module's delta carries only the
Go files the window changed or deleted, and a module the window did not touch
is skipped: the shape the in-server `code_scip_go_delta` worker runs per merge
(settings `code_scip_go_*`). `JOBS` runs modules in parallel; a module whose
`go mod download` fails is skipped and logged; generated documents are dropped
by default (`EXCLUDE_GENERATED=0` keeps them).

Measured on sqlc (116 packages, 3,447 Go files): 2 min, a 12 MB index,
7,457 symbols and 11,538 edges. On a 238-module monorepo, a
425-file module: 5,461 symbols, 37,909 edges, 5 min. The apply worker
applies batches for REGISTERED namespaces only; a bench namespace registered
by `LOOM_CODE_REPOS_JSON` for the CLI runs the pass once from the worktree.

## Conversion only (no upload)

```bash
python3 scripts/scip_harness/scip_to_delta.py \
    --index index.scip --commit $sha --dry-run delta.json
```

## Failure model

- missing parts → batch stays `pending` (parts TTL 7 days); re-upload the
  same batch_id idempotently
- apply failure → batch `failed` with the error; `loom code scip-retry <batch_id>`
  after fixing the cause
- the fast (tree-sitter) tier keeps serving throughout — scip rows only
  ever _upgrade_ answers
- text that is not UTF-8 in a document (documentation, a display name;
  scip-typescript can write it, and python-protobuf refuses it) is read with
  each such byte as `?`, and the converter names the document once on
  stderr; a symbol that is not UTF-8 skips its document, and a path that is
  not UTF-8 drops it (above)

## Getting scip-clang

On linux-x86_64, use the v0.4.0 release binary and check it against its
published digest:

```bash
curl -fsSL -o var/bin/scip-clang \
  https://github.com/sourcegraph/scip-clang/releases/download/v0.4.0/scip-clang-x86_64-linux
echo "06fd18c576f979a726c651594644ec4a35db4f471f2160b3f72eb89fa6001784  var/bin/scip-clang" | sha256sum -c -
chmod +x var/bin/scip-clang
```

## Building scip-clang on linux-arm64

Upstream publishes no linux-arm64 binary (sourcegraph/scip-clang#542); on
aarch64 hosts build from source — verified on
scip-clang 0.4.0, ~6 min on 32 cores:

```bash
sudo apt-get install -y g++ zlib1g-dev libzstd-dev   # bazel bootstraps the rest
git clone --branch v0.4.0 https://github.com/sourcegraph/scip-clang && cd scip-clang
git rev-parse HEAD   # 1860adf8deab7870fed2199eadc190e3965a92ff
bazel build //indexer:scip-clang --config=release
cp bazel-bin/indexer/scip-clang <loom checkout>/var/bin/scip-clang
```

ClickHouse checkout prerequisites for a full index: clang 22
(apt.llvm.org), then a configure-only cmake for compile_commands.json:
`cmake -DCOMPILER_CACHE=disabled -DENABLE_RUST=0 ...` (no build needed).

## TypeScript

`run_typescript_delta.sh <checkout> <loom_url> [org] [namespace]` runs
[scip-typescript](https://github.com/sourcegraph/scip-typescript) over a
workspace (`--pnpm-workspaces` / `--yarn-workspaces` inferred), converts
the index with the same `scip_to_delta.py` (the `scip-typescript` scheme
is detected from the first symbol) and uploads under producer
`scip-typescript`; the watermark is `scip_commit_ts`.

What the converter makes of a scip-typescript symbol
(`scip-typescript npm @langfuse/shared 1.0.0 src/server/repositories/`scores.ts`/getScoreById.`):

- the package name maps to its workspace directory through the checkout's
  `package.json` files (`--source-root`), so the qualified name is the
  tree-sitter tier's module-scoped name
  (`packages.shared.src.server.repositories.scores::getScoreById`) and
  reads merge the tiers by qualified name;
- `Name#` is a class / interface / type alias / enum (the keyword on the
  definition's line decides), `f().` a function or method, `x.` a
  const — or a function when its definition has a body span (a const-bound
  arrow); `Class#`<constructor>`().` is `Class::constructor`; parameters,
  type parameters, object-type members (`x0:`), externals and locals are
  skipped;
- a reference to a function is a `calls` edge from the innermost enclosing
  definition (spans only — never the nearest-preceding fallback scip-clang
  needs); a reference to a type is a `uses_type` edge; `is_implementation`
  relationships are `inherits` (types, interfaces included) / `overrides`
  (methods);
- a reference to a `x.` term whose definition the index does not hold (a delta
  that indexed one member, the term in another) is read as a function only
  by the store: the converter lists the edge in the file's `held_edges`, apart
  from `edges`, and the apply moves it into `edges` when the target's stored
  compiler-tier row is a function and drops it otherwise
  (`edges_dropped_unresolved`), so a one-member delta writes the `calls` edges a
  full pass writes into the arrow consts of the members it did not index. A
  server that does not know `held_edges` ignores the list and writes none of
  them.

Projects: a root `tsconfig.json` that only references other projects, or that
reaches its sources through `include` over member configs, is indexed as its
members, one process each. `tsconfig_files.mjs` reads every tsconfig with the
TypeScript compiler `scip-typescript` ships, so a project is a config's compiler
file list, never a glob read here; a pass that cannot run that compiler stops
with a message, because there is no index without it. A delta selects members by
`select_projects_for_delta`: the member whose directory holds a changed path, every
member for a shared config or lockfile, and in addition the member whose file
list holds a changed source that lies in no member's directory. The merge keeps
a document from the member whose file list holds it.

Requirements: node 22 or 24, `npm i -g @sourcegraph/scip-typescript@0.4.0`, the
checkout `install`ed (`pnpm install --frozen-lockfile --ignore-scripts` is
enough), and `pnpm` on PATH for a pnpm workspace, `yarn` for any other
`workspaces` root (`yarn-modern`, from `scripts/install-code-toolchains.sh`,
instead when its `yarn.lock` is a modern lockfile). The first `yarn-modern` on
PATH must be found through an absolute PATH entry: the harness runs inside the
checkout, where a relative entry would find a file the repository committed.
**An unbuilt monorepo loses every cross-package reference**: a package's
`exports` table points at its `dist/`, which does not exist, so
`import { f } from "@langfuse/shared"` resolves to nothing. Run
`scip_ts_paths.py <checkout>` first — it derives `compilerOptions.paths` from
the workspace packages' `exports` (dist → src) into each consumer's
`tsconfig.json` (backups beside them; `--restore` puts them back) — or build the
packages. Measured on langfuse: 4,603 files, ~4 min, a 384 MB index.

## JVM (Java, Kotlin and Scala)

`run_jvm_delta.sh` builds ONE index over the whole checkout and uploads
ONE delta under producer `scip-jvm`; the watermark is `scip_commit_jvm`, and
it advances only when the whole window's batch applied — a partial
application cannot strand an un-indexed module. The tree's build roots (below)
decide what builds: a window builds each Maven, Gradle or sbt root that owns a
changed source its build indexes, a full run each root that owns a source, each once
and whole, on a `>> jvm build: <dir> (<tool>)` line. A Maven root builds its default
reactor, the poms its own pom reaches through `<modules>` and Maven 4's
`<subprojects>`, never through a profile, and never one module of it with `-pl`. A
root with Java runs scip-java over Maven's `package`:

```bash
scip-java index --build-tool=Maven --targetroot <rw>/tr --output <rw>/idx.scip \
  --aggregate-allow-empty-index \
  -- --batch-mode --no-transfer-progress -U package -DskipTests <MAVEN_SKIPS>
```

Its index documents the Java of every module in the reactor, relative to the root,
and goes to a part of the pass index of its own through
`semanticdb_to_scip.py --merge-from --prefix <dir>`, the root's directory prefixed
onto every document path. A root with Scala and no Java runs `./mvnw` (when it is
executable) or `mvn` with the arguments after `--`, since scip-java would add no
document; the SemanticDB payloads that a root's build writes into its modules'
`target/` are converted after every root has built. A root's languages leave out
Java under `src/<set>/resources/`, which Maven copies and never compiles, and a root
whose default reactor holds neither language (Java only in modules a profile adds or
no `<modules>` lists) is skipped with
`no Java or Scala source in its default reactor`, with
`; Kotlin under Maven is not indexed` after it when the root owns a Kotlin source.
scip-java reads no Kotlin under Maven, so the note line names the Kotlin sources of each
Maven root that builds. One `--merge-from` run over every
part builds the pass index at the end. `MAVEN_SKIPS` turns off reports, signing,
checks and the package-phase plugins that need Docker, a Node download or a long
run, each through its plugin's documented skip property; code generators (antrun,
exec) run, since they often write sources a compile needs. `package` resolves
reactor siblings in the reactor, so no build installs an artifact. mvn, scip-java
and the git checkout never see `LOOM_API_KEY` — the writer credential stays with the
uploader.

A Gradle root builds through its own wrapper, Gradle 8.5 or newer, on a
`>> jvm build: <dir> (gradle)` line: the harness sets `gradlew` to u+x when it is a
regular file and runs, in the root's directory,

```bash
scip-java index --build-tool=Gradle --targetroot <rw>/tr --output <rw>/idx.scip
```

whose index, Java and Kotlin relative to the root, merges under the root's directory as
a Maven root's does. `jvm_roots.py` skips a Gradle root with no tracked `gradlew`, with a
wrapper whose `distributionUrl` names no Gradle or one older than 8.5, with an Android
plugin in a build script or settings file outside a `src` directory or in the version
catalog, or with no Java or Kotlin source outside `src/<set>/resources/`, `buildSrc/`
and the builds its settings file names in `includeBuild` (Scala under Gradle is not
indexed, and scip-java fails a build that wrote class files and no index). A change under
`buildSrc/`, `gradle/` or an included build, to a build script, a `gradle.properties` or
`gradlew`, re-reads the root. Every
Gradle build shares the pass's Gradle user home, `JVM_GRADLE_HOME` when it is set
(default: a directory under the pass's temporary directory; the worker sets it to the
entry's `gradle/`); an inherited `GRADLE_USER_HOME` is never used. Before each build,
`jvm_env.sh` writes that home's `gradle.properties`, which Gradle reads before the
repository's: `org.gradle.daemon=false`, `kotlin.compiler.execution.strategy=in-process`,
`org.gradle.jvmargs` (the root's own value, which `jvm_roots.py gradle-jvmargs` reads
from the commit's `gradle.properties`, then `-Xmx<JVM_HEAP_MB>m` when that value sets no
`-Xmx`, `-Duser.home` and `-Djava.io.tmpdir`) and, with the sandbox's relay, its
`systemProp.http(s).proxyHost` and `proxyPort`. `GRADLE_OPTS` carries the relay,
`user.home` and `java.io.tmpdir` for the client JVM, which downloads the wrapper's
distribution. An upload or offline run without the sandbox runs no `jvm_env.sh` and writes
no `gradle.properties`; the worker's repository job runs it either way.

Each root build gets a directory of its own, `<rw>` (`mktemp -d` under the pass's
temporary directory), which holds its targetroot, its index and, in job mode, its
JVMs' temporary files, and which is removed when the build ends. In upload and
`DELTA_OUT` modes, where each build is a sandboxed job of its own, `<rw>` is the
only directory it writes besides the worktree and the Maven cache, so no build
reaches the pass's lists, its parts or another root's index. The harness takes the
index out of `<rw>` only as a regular file, never through a link: a link, or no
index after scip-java exited 0, fails the root with `(scip-java wrote no index)`. In
job mode the whole pass is one repository job, and the sandbox around the pass is
the boundary.

In upload and `DELTA_OUT` modes every build runs in a worktree of the indexed
commit under the pass's temp directory (`git worktree add --detach`), removed
when the pass ends. Each
source compiles from scratch there, so every payload a scan finds is this
pass's output; a reused checkout's `target/` would keep payloads an earlier
build wrote, which a build that emits none for a file (the plugin removed, an
incremental compile that skipped it) would leave to be published. The
checkout's working tree is neither written nor cleaned: its tracked files, local
edits and build output stay as they are. Its repository is written: an upload
fetches the indexed commit into it, and the worktree is registered there (under
`.git/worktrees/`, left behind if the pass is killed), so a checkout this user
cannot write fails. Those git commands run with hooks off
(`core.hooksPath=/dev/null`): a relative `core.hooksPath`, as husky sets it,
names a tracked file, and a hook would run outside the sandbox with the
harness's whole environment. A window that needs no build (no JVM change, or deletions
only) is read from the two commits and adds no worktree. A `DELTA_OUT` run needs `<head>` in the checkout. The worktree
holds no submodule content, whatever the checkout has initialized: a build that
reads a submodule fails, and nothing uploads.

The Scala route rides the same build: wherever a pom declares the
[semanticdb-scalac](https://scalameta.org/docs/semanticdb/guide.html)
compiler plugin, the build emits `.semanticdb` files under
`target/*/META-INF/semanticdb`, and `semanticdb_to_scip.py` folds those
documents into the pass index (scip-java emits the `.java`
documents, the converter the `.scala` ones; a path never comes from both).
A pom without the plugin is simply Java-only. Declaring it takes a
`provided`-scope dependency on `org.scalameta:semanticdb-scalac_<scala>`,
a copy of the plugin jar into `target` (the maven-dependency-plugin), and
scalac args
`-Yrangepos -P:semanticdb:sourceroot:${project.basedir} -Xplugin-require:semanticdb -Xplugin:<the jar>` — the sourceroot is the MODULE's own root, so the emitted document paths are module-relative and merge under the module's directory, which the merge's `--prefix` applies exactly once, while scip-java's documents are relative to the root and merge under the root's;
`tests/fixtures/scip_jvm/` in this repository wires all of it (its poms are
named `pom.xml.template` so a test fixture is not mistaken for a build
manifest by repository-wide scans; copy the tree and name them `pom.xml`
before a real-tool run). `tests/fixtures/scip_jvm/gradle/` is a Gradle build of Java and
Kotlin, its `settings.gradle.kts.template` and `build.gradle.kts.template` named the same
way; it carries no wrapper, which `scripts/gates/docker_jvm_smoke.py` writes from the
distribution it downloads and checks.

An sbt root (a `build.sbt` with no root file above it) builds with sbt, on a
`>> jvm build: <dir> (sbt)` line, in its directory, when the pass's change list holds
one of its Scala sources outside its `project/` and resources, the only sources its
build documents:

```bash
sbt -batch -no-colors -Dsbt.semanticdb=true -Dsbt.server.autostart=false \
  -Dsbt.server.forcestart=true -Dsbt.boot.directory=$JVM_SBT_DIR/boot \
  -Dsbt.global.base=$JVM_SBT_DIR/global -Dsbt.ivy.home=$JVM_SBT_DIR/ivy2 \
  'set Global / semanticdbVersion := "4.15.2"' Test/compile
```

`JVM_SBT_DIR` and `JVM_COURSIER` (the coursier cache, which the build sees as
`COURSIER_CACHE`) default to directories of their own in the pass's temporary
directory; `jvm_build.py` mounts each writable (`--sbt-dir`, `--coursier`). An inherited
`COURSIER_CACHE` is never used, so a build never writes an operator's own cache. In job
mode, and inside the sandbox in the other modes, `jvm_env.sh` gives sbt's JVM its heap,
`java.io.tmpdir`, `user.home` and the relay in `SBT_OPTS`, and unsets `XDG_RUNTIME_DIR`,
so sbt's boot server socket goes under that `java.io.tmpdir`, which the job writes;
`-Dsbt.server.forcestart=true` runs the build without the socket where its path is too
long for a socket's name. A build that sets `semanticdbVersion` keeps it. Every
`META-INF/semanticdb` directory under a `target/` of the root, outside its `project/`
(the meta-build), converts with `--prefix <dir>`, since sbt's source root is the root,
and `--package-name sbt/<project> --package-version 0`, where `<project>` is the
directory of the sbt project that wrote it (the payload's path before its last
`target/`) joined to the root's directory, the root's directory alone for its own
`target/` (`.` at the repository root), percent-encoded (`pkg_token`): `a/target/…`
under the root `svc` converts as `sbt/svc/a`. Each project has its own
package, as each Maven module has its coordinate, so two projects that define one name
keep a symbol each; the name depends on directories alone, so it holds from pass to
pass. The root's `project/build.properties` decides whether it builds: sbt 1.9.0 to
1.x, or none pinned; sbt 2, an older sbt (a pre-release of 1.9.0 among them) or an
unreadable pin skips it with its reason, and so does owning no Scala source outside its
`project/` and resources (a Java project built with sbt, or Scala only in the
meta-build). Without `sbt` on the harness's `PATH` the harness passes `--missing sbt` to
`jvm_roots.py roots`, and every sbt root is skipped with
`sbt is not installed for the tier; LOOM_CODE_SCIP_JVM_BIN_DIR`. A Scala document's
qualified name is its path's dotted scope (`root.` before an undotted one) and the
descriptor chain joined by `.`, without the `<File>$package` object Scala 3 wraps
top-level definitions in, as the fast tier's Scala lane names it;
`tests/fixtures/scip_jvm/sbt2` and `sbt3` are a Scala 2 and a Scala 3 build.

What the converter makes of a maven symbol — scip-java's
`scip-java maven maven/<group>/<artifact> <version> example/App#main().`
(older releases spell the scheme `semanticdb`; the package is `jdk` for a JDK
symbol and `.` for one outside any artifact) and the Scala converter's
`scip maven <group>:<artifact> <version>` spelling, one branch for all of them:

- the qualified name is the fast tier's Java lane spelling: the document's
  path dotted with the extension dropped, then the type/member chain
  (`java-mod/src/main/java/example/App.java`'s `main` is
  `java-mod.src.main.java.example.App::App.main`), so the tiers fold by
  qualified name;
- a Kotlin document's names are the fast tier's Kotlin lane spelling: the
  path's `dotted_scope` (`root.` in front of an undotted scope, as for Scala),
  then the chain joined with `::`
  (`app/src/main/kotlin/com/acme/Item.kt`'s `price` is
  `app.src.main.kotlin.com.acme.Item::Item::price`). The facade of the
  file's top-level functions, by the name kotlinc gives the file (`main.kt`'s
  `MainKt`), is dropped (`…Util::helper`), and so is
  a `Companion` after a type, so a companion's members read as their class's
  (`…Item::Item::of`); the companion's own class, object and constructor name
  nothing the fast tier names and get no row. A `.java` document keeps Java's
  spelling whatever its classes are named;
- a kind comes from the index's own `SymbolInformation` table (an interface
  stays `interface`; a Scala object is a `class`, the honest neighbour),
  else the descriptor's shape; `f().` is a function, `Name#` a class, `x.` a
  field; parameters, type parameters, package chains, locals and JDK
  targets are skipped;
- the signature is the descriptor chain on the row and the edge endpoints
  alike — never the module's coordinate or version, so a pom bump keeps every
  symbol id and its edges; a definition resolves through an exact
  symbol-string map (its own module's scope — two modules defining one chain,
  a split package or a duplicated name, keep their own rows), and a reference
  whose spelling differs from its target's (a Scala reference to a Java
  definition, a call into another sbt project, which carries the caller's
  package) falls back to the chain map, which holds a chain only when every
  definition of it gives one qualified name: a call from a third project to
  a name the `js` and `jvm` twins of a cross-built module both define binds
  no edge. A full symbol that two files define (a Kotlin top-level
  `private val` that each file of a package declares, which scip-java names
  under the package, or one name in two subprojects of a Gradle build without
  a `group`) is in neither map: it gets no row and no edge in any file;
- a reference to a function is a `calls` edge from the nearest preceding
  callable by line and column only inside that callable's body as the source
  bounds it (the Scala converter writes no enclosing range, and scip-java's
  typed enclosing ranges are not read: spans bind a call by line alone, so two
  methods on one line would share a call): the body ends at
  a `;` or `}` after the definition on its line, and at the first later
  non-blank line indented no deeper than the definition's line (a closing
  `}`, the next statement of a class or object body, a `static {` block).
  A definition after a `{`, `}` or `;` on its line, as in
  `object Main { def helper() = 1`, has the rest of that line as its body:
  the line's indentation is the enclosing block's. The fallback emits no
  edge in any of these cases:
  - another definition lies between the callable and the reference (a
    field initializer);
  - the callable shares its position with another definition (an implicit
    constructor at its class's name);
  - the converter has no source for the document;
  - the document carries enclosing ranges and the reference lies outside
    every span;
  - the document holds a line end other than LF and CRLF that Python's
    `splitlines` or a producer honours, so its line numbers can differ from
    the producer's: a lone CR, which scalameta before 4.9 does not count; FF
    and SU, which Scala 3 counts; VT, U+001C to U+001E, U+0085, U+2028,
    U+2029;
  - the document holds any other C0 control but tab (NUL from a UTF-16 or
    UTF-32 source, ESC from an ISO-2022-JP one: encodings that do not read
    an ASCII line one character a byte);
  - the callable's definition line holds a character other than ASCII. The
    producer counts that line's columns in UTF-16 units of the text its
    compiler decoded in the declared encoding (`project.build.sourceEncoding`
    or a plugin's `-encoding`), which need not be the UTF-8 the converter
    reads; only an ASCII line reads the same in every ASCII-compatible
    encoding.

  Every doubt loses the edge rather than guessing one; targets the pass
  index defines nowhere (the JDK, a dependency) emit no edge. Two common
  layouts lose every such edge: Allman braces put a method's `{` on its own
  line at the method's indent, and scalafmt's default dangling `)` puts a
  multi-line signature's `): T = {` at the def's indent, so in both the next
  line ends the body before any statement.

scip-java writes each occurrence's range in SCIP's typed form
(`single_line_range` or `multi_line_range`), which the converter reads as the
range in a document whose first occurrence has no untyped range.

```bash
# scip-java: the image's /opt/loom-jvm/bin/scip-java (on a host,
# scripts/install-jvm-toolchain.sh installs it), or SCIP_JAVA=<command>
DELTA_OUT=/tmp/delta.json SCIP_JAVA=scip-java MAVEN=mvn \
  scripts/scip_harness/run_jvm_delta.sh <checkout> --full $(git -C <checkout> rev-parse HEAD)
LOOM_API_KEY=<writer> scripts/scip_harness/run_jvm_delta.sh <checkout> http://127.0.0.1:7777 <org> <namespace>
```

An upload applies only when the `code_scip_apply` worker runs — enable it
(`code_scip_apply_enabled`, off by default), or the harness uploads its
batches, waits out the status poll and exits nonzero with nothing applied.

The `code_scip_jvm_delta` worker, on by default, runs the JVM harness in job
mode (below). An upload yields to it: when the worker of the install whose
settings the harness reads runs the entry (switched on, on Linux, and the worker
owns the entry: it names `jvm`, or names no producer and has a `pom.xml`, a Gradle
settings or build script, or a `build.sbt` at the root), the harness prints
`>> <namespace>: the code_scip_jvm_delta worker owns the jvm tier — skipping` as
its last line and exits 0 before it fetches or builds anything, and
`loom code entry-lock --tier jvm` records nothing for that run, so the worker's
record stands; it does the same for `run_python_delta.sh`'s line. To upload for a
deployment whose worker is off, run the harness from an install whose settings say
so (`LOOM_CODE_SCIP_JVM_DELTA_ENABLED=false`). In upload and `DELTA_OUT` modes every build goes through `jvm_build.py` as a repository job, which the harness runs from the
Loom root so the deployment's settings (its `.env`, `LOOM_SETTINGS_FILE`) apply
wherever the harness was started, and an operator's
`LOOM_CODE_SANDBOX_REQUIRED` is honoured. The build sees only an allowlist of the
harness's environment (`PATH`, `HOME`, `JAVA_HOME`, `MAVEN_OPTS`, `SCIP_JAVA_OPTS`,
`JVM_TMP`, `JVM_HEAP_MB`, `JVM_GRADLE_JVMARGS`, `LANG`, `TMPDIR` and the proxy
variables) and `GRADLE_USER_HOME` and `COURSIER_CACHE`, the pass's Gradle user home and
coursier cache, and the last MiB of its output (the job's output tail) is the root's
log. Inside the sandbox it may write only the worktree, its own temporary directory,
the Maven cache, the Gradle user home and sbt's directories, never the pass's lists or
index, and its one route out is the job's relay, which the command reaches behind
`jvm_env.sh`. Maven reads no proxy variable, so `jvm_env.sh`
writes the relay into a `settings.xml` of the job's own `HOME` and points
`user.home` there; the JVM's own downloads (the Maven wrapper's downloader) read
the `http(s).proxyHost` and `http(s).proxyPort` properties it adds to
`MAVEN_OPTS`. It wires only the sandbox relay's form, `http://127.0.0.1:<port>`:
any other `HTTPS_PROXY` (an operator's proxy, with or without credentials or a
port) is not wired into Maven, and it prints one line saying so. It writes into
`HOME` only when `JVM_OWN_HOME=1`, which `jvm_build.py` sets for a sandboxed job
alone, so a build run without the sandbox never writes into the operator's home.
Maven there reaches public repositories through
the relay alone (Maven Central, unless a pom names another) and never reads the
operator's `~/.m2/settings.xml`, so a build that resolves through a private
mirror or a repository that needs credentials fails, and nothing uploads. A
host without the sandbox, where `LOOM_CODE_SANDBOX_REQUIRED` is not set, runs
the build as a plain child process of the harness's user, which sees only that
allowlist. `JVM_BUILD_TIMEOUT` is the seconds each Maven, Gradle, scip-java or sbt
job may run (default 7200); a job past it is stopped, and its root's log is one line
that names the limit. Every Maven build resolves its dependencies into `JVM_M2` when
it is set (default: a directory under the pass's temporary directory), except that in
these modes without `JVM_HEAP_MB` an operator's `-Dmaven.repo.local` in `MAVEN_OPTS`
wins. The worker sets `JVM_M2` to the entry's `m2/`, which it keeps across passes.
Maven runs with `-U`, so a build looks again for a dependency an earlier pass of the
entry did not find and for a newer snapshot instead of reusing what Maven cached there.
With `JVM_HEAP_MB` set, an upload or `DELTA_OUT` run gives every JVM that heap and a
temporary directory inside its root build's own directory (sbt's only inside the
sandbox, where `jvm_env.sh` builds `SBT_OPTS`), as job mode does (below), so a rerun by
hand builds within the worker's limits. In these modes each root's log
is the last MiB of its build's output; `JVM_LOG_DIR` keeps each there as
`build-<n>-<root, with / as _>.log` when the run ends. Job mode ignores it.

Job mode (`JVM_JOB=1`, which needs `DELTA_OUT`; without it the harness exits 2)
is the worker's: it runs the whole harness as one repository job, and every build
runs directly inside that job behind `jvm_env.sh`, with no build-job helper, no
nested sandbox and no worktree, so the worker's job timeout bounds the builds and
`JVM_BUILD_TIMEOUT` does not apply. The
tree is the tier's own checkout, which the worker moves to `<head>` with a forced
checkout and `git clean -ffdxq` before the job; the harness exits 2 when the
checkout is at another commit, and only reads git there, since the job cannot
write its `.git`. Every JVM gets `-Xmx<JVM_HEAP_MB>m` (default 4096) and a
`java.io.tmpdir` inside its root build's own directory: JVMs read neither `TMPDIR`
nor the job's memory limit. Maven gets
both through `MAVEN_OPTS`, with `-Dmaven.compiler.maxmem` for the javac it
forks, and scip-java through `SCIP_JAVA_OPTS`; an inherited `MAVEN_OPTS` is
replaced. A root whose nearest `.mvn/jvm.config` sets `-Xmx` keeps the repository's
heap: the mvn launcher reads the `jvm.config` of the nearest `.mvn/` at or above the
directory it builds in and puts it before `MAVEN_OPTS`, where the tier's `-Xmx`, its
first word, would win, so the harness leaves that word out of the root's build and
keeps the rest. The harness walks no higher than the tree's top, and reads the file
only when neither it nor its `.mvn/` is a link. A Gradle root keeps its own heap the
same way, through the `org.gradle.jvmargs` of its `gradle.properties`. sbt's launcher
puts the root's `.jvmopts`, and the `-J` options of its `.sbtopts`, before `SBT_OPTS`, so
`jvm_env.sh` leaves the tier's `-Xmx` out of `SBT_OPTS` where either sets one. The builds see the job's
environment, so `JVM_OWN_HOME=1` belongs only in a job whose `HOME` is the pass's
own.

`scip_to_delta.py` writes `delta_version` 3 for
any JVM producer (`scip-jvm`, `scip-java`, `jvm`), whoever runs it: a server
that applies versions 1 and 2 only refuses the batch instead of applying it as
the C++ tier's. A JVM upload names `--indexed-at`, the Unix second on the
server's clock when the fast tier reached `--commit` (its `git_head` state
row's time), which the converter refuses to upload without and the server
fails a batch without before any row: dated at the apply instead, the
watermark would read a file the fast tier rewrote while the build ran as
current against the build's rows. The harness reads it from ClickHouse with
the watermark. An uploader with only a token, such as a CI job that runs
`scip_to_delta.py --producer scip-java`, reads it from `code.repos`: the
entry's `indexed_at` is the `git_head` row's time (`YYYY-MM-DD HH:MM:SS`,
UTC), converted to Unix seconds. That time dates only the commit `git_head`
names, so the upload's `--commit` is that commit. The converter reads the
source of every document to bound its call edges, under `--source-root`, else
the index's `project_root`: the directory at `--commit` that the index's
document paths are relative to. For one module's scip-java index converted
with `--path-prefix`, that is the module directory; for an index
`semanticdb_to_scip.py --prefix` merged, the repository checkout. A document
whose source the root does not hold carries no call edges, and the converter
prints one warning with their count and the root it read.
The path lists are NUL-separated, as every harness's are (`git_paths`).

A root whose build fails (scip-java or Maven nonzero, or no index) does not stop the
next root, so a pass names every failed root; the pass then fails BEFORE any payload
conversion, merge or upload — nothing advances, the next pass retries the whole
window, and a payload a failed build left is converted by no one. The output ends
with each failed root's last 40 log lines and its fixed line, which
`jvm_roots.py failure` writes from the root's exit, its recorded why or its whole
log: `>> jvm build failed: <dir>[ (<why>)][: <cause>]`, or
`>> jvm dependencies unavailable: <dir>: <cause>` for a root that could not download
a dependency or plugin. The why is
`exit 152: a process used its CPU time limit, LOOM_CODE_SANDBOX_CPU_SECONDS`,
`exit 137: killed, often out of memory; LOOM_CODE_SCIP_JVM_HEAP_MB, LOOM_CODE_SANDBOX_MEMORY_MB`,
`scip-java wrote no index`, or the words a log line gives (a thread, the heap, a JVM's
reserve, a JDK the tier does not have, a killed JVM, semanticdb-scalac with no release,
an artifact a tracked pom of the commit declares); the cause is the log line that says
why, by each tool's rule (Maven's summary through `Compilation failure` to the
compiler's first error, Gradle's first compiler error or the line under
`What went wrong`, sbt's last error run, else the last line), with the tree's path
dropped, cut from its start so the line is at most 450 characters. The build lines
come first and the dependency lines after them, each in build order, so the last line
has the kind the worker records. Only the closing line,
`jvm harness: a build failed — nothing written, the window retries`, follows the
last of them, so it stays inside the output tail the worker classifies, and inside
the 600 characters its record keeps, however many roots and modules built. A merge
failure fails the pass too. A module without semanticdb payloads after a successful
build simply indexes Java-only (the plugin is not declared). A window of deletions
only emits the tombstones without a rebuild; a window with no JVM change at all
uploads one empty delta so the watermark still advances. A window that changes or
deletes a build file carries every source of its root, and a pom every source of every
Maven root that builds (_Build roots_ below).
A full backfill emits only the tracked JVM files — scip-java also indexes what javac
compiles out of untracked derived sources, and those rows would never be re-emitted
or tombstoned. Each `pom.xml` directory under a Maven root that built, outside a
directory named `src`, is a module whose payloads the scan reads; a module of `pom`
packaging (a reactor's root, a parent) compiles nothing, so it claims no source.
Java that no javac compiles (a `pom`-packaging module, test data, a sample) gets no
document: scip-java writes an index with fewer documents or none, which
`--aggregate-allow-empty-index` allows, the root passes, and the retirement rule
retires that Java. A pass builds only a root the entry keeps a source of: one whose
sources all lie outside the entry's `path_prefixes` or are refused by its path
denylist (`exclude` globs, and the built-in `vendor/` and `build/` rules when
`LOOM_CODE_INGEST_DENYLIST_BUILTIN` is on) gets no build and no line, since the
apply drops every row of those paths. The rule reads one list of the tracked paths
the entry keeps, NUL-separated: an upload takes it over every tracked path at the
head, the worker writes it from its mirror and passes it as `JVM_KEPT`, and an
offline run reads `JVM_KEPT` when it is set and keeps every source when it is not.
The harness sorts the list it is given, so a list written by hand need not be in
byte order; a `JVM_KEPT` that names no readable file exits 2 before any build. The
list decides which roots a pass builds and what it retires, not what a build
compiles: a kept root's build reads the whole tree and compiles its whole default
reactor, refused modules included, so a refused module that fails there (an IT
fixture's pom Maven cannot resolve) fails the root and the pass. Such a module
belongs outside the root pom's `<modules>`.
One rule retires compiler rows: a Java, Kotlin or Scala source of the pass's change list
(every tracked source in a full run; the suffix in any case) that the pass index
holds no document for (its pom deleted, a source outside every module, a source
under a skipped root or under none, compiler excludes, a moved source directory, a
module without the SemanticDB plugin, Java no javac compiled, a source no source set
includes, a module the default reactor does not list) is retired: the delta lists it
as deleted, which tombstones its compiler rows and leaves the fast tier's. With a
kept list, only a listed source is retired: one the list leaves out is in no change
list. A source a deleted pom left outside every module is retired by every pass
whose change list holds it.
scip-java writes its own Java payloads to `--targetroot` in the root build's own
directory, so the payload scan of a module's `target/` reads only what the Scala
plugin (or a declared `semanticdb-javac`) wrote there.
To rebuild part of a tree offline, list the tracked paths of the part and pass
the list as `JVM_KEPT`:

```bash
git -C <checkout> ls-files -z -- <dir> >kept.txt
JVM_KEPT=kept.txt DELTA_OUT=/tmp/delta.json \
  scripts/scip_harness/run_jvm_delta.sh <checkout> --full $(git -C <checkout> rev-parse HEAD)
```

The run builds only a root holding a listed source, whole, and retires nothing
outside the list.

**Build roots.** `jvm_roots.py` reads the indexed commit through git, before any
tree exists, and finds the tree's build roots: each directory that holds a
`pom.xml`, a `settings.gradle(.kts)` or `build.gradle(.kts)`, or a `build.sbt`, with
no such file in any directory above it. A directory with a path segment named `src`
is never a root, so a test project or a sample kept as data is never built. A
directory holding root files of several tools takes the first of Maven, Gradle and
sbt as its tool, whether that one builds or is skipped, and the other tool's file
gets a line such as `>> jvm root skipped: ./ (gradle: maven takes this directory)`.
A Maven root builds unless its default reactor holds no Java or Scala source, a
Gradle root unless one of its skips above holds, and an sbt root unless its sbt is not
supported or not installed, or it holds no Scala outside its `project/` (above). Each
skipped root gets a line of its own, `>> jvm root skipped: <dir> (<tool>: <reason>)`,
with `./` for the repository root: the reason is
`no Java or Scala source in its default reactor` for such a Maven root, and the skip's
own words for a Gradle or sbt root (such as
`no gradlew wrapper; Gradle is not installed for the tier`). A source belongs to
the deepest root above it, or to none, and nothing nested under a root builds on its
own: a `pom.xml` below a Maven root builds only as a module of the root's default
reactor, a Gradle build below a Gradle root only as the root's build reaches it, and a
build below a skipped root, Maven poms included, is skipped with it. Only the sources the entry keeps count (`JVM_KEPT`, or an upload's
list): a source the list lacks belongs to no root, re-reads none and counts in no
note line, so a root whose sources the entry's prefixes or denylist refuse is not
built and is named in no note line. Build files count whether kept or not, so a
refused `pom.xml` still decides which directory is the root.

A window re-reads by root. A changed or deleted build file of a Maven root (a `mvnw`
or file under a `.mvn/` directory below it: a root builds in its own directory,
where Maven finds the nearest `.mvn/` and scip-java the root's `mvnw`), of a Gradle
root (a `*.gradle` or `*.gradle.kts` script or `gradle.properties` below it, its
`gradlew`, or a file under its `gradle/`, its `buildSrc/` or a build its settings file
includes) or of an sbt root (a `.sbt` file below it, or a file directly in its
`project/`) puts every source of that root in the change list, so each document is re-emitted and the
retirement rule retires a source no build documents any more. So does a changed or
deleted root file of any tool in the root's own directory, which can change the
root's tool (a `pom.xml` deleted beside a `build.gradle`) or make it the root of
sources another root built (a `settings.gradle` added above a Maven root): the
sources of a root that is now skipped retire. A deleted root file that no root at
the head holds took its build away: every source under its directory is re-read, so
a root below it builds its own sources from the new top, and a source no building
root owns is retired. A changed or deleted `pom.xml` anywhere puts every source of
every Maven root that builds in the change list, since a module of any root can name
it as its parent by `<relativePath>`; so does a `mvnw` or `.mvn/` file outside every
root, which the launcher finds by walking up from the directory it builds in. Which
builds read such a file shows only in their poms, and the roots step reads none. A
changed source under a skipped root or under no root moves to the deletions, and so
does one its root's build does not index: Kotlin under Maven, Scala under Gradle, Java
and the meta-build's Scala under sbt, a source under `src/<set>/resources/`, and
Gradle's build logic. A window that changes only such sources builds no root.

After its skip lines the roots step prints at most one note line, naming what no
build covers:
`>> jvm: no build root builds this tree: <entries>` when no root that builds owns a
source, and `>> jvm: sources left out of the build: <entries>` when one does and
other sources are left out. The entries are each skipped root that owns a source,
`<dir> (<tool>: <reason>)` in directory order (the first five, then
`and <N> more roots`), then the sources under no root as one entry:
`<N> sources in no build root (no pom.xml, Gradle or sbt build file above them; first: <path>)`,
then, for each Maven root that builds and owns Kotlin sources, in directory order,
`<N> Kotlin sources under the Maven root <dir>; Kotlin under Maven is not indexed`
(the first five, then `and <N> more Maven roots with Kotlin`, or
`<N> Maven roots with Kotlin, which Maven does not index` when the bound leaves none
named). Each directory and path keeps its last 60 characters behind `…`, and fewer
Kotlin entries, then fewer roots, are named when the entries would pass 550
characters, so the worker's record, which keeps 600, holds the whole line.
Those sources are retired. A directory or path on the roots step's lines, a root's
directory on its build and failure lines, and a module's directory on its skip and
fail lines print each character that is not printable as its escape (`\n`), so no
name breaks its line. A tree with no Java, Kotlin or Scala source prints neither note line,
and neither does one whose every source a root that builds owns. In the `DELTA_OUT`
modes a tree no root builds converts its retirements and exits 0, and the worker
records the nothing-built line as the entry's `jvm_not_built` note. An upload exits
1 on that line before reading the window, so nothing uploads and the watermark
holds: an upload has no note to record, and its health record would read ok. The
worker records the left-out line as the entry's `jvm_partly_built` note.

A 431-file Scala module converts its 293,714 occurrences in about 3 s. The
pass needs a JDK 17+ (scip-java 0.14's class files), `mvn` for a Maven root (a
Gradle root runs its own wrapper), and the protobuf runtime the converter already
needs. The image carries JDK 21, Maven and
scip-java at pinned versions under `/opt/loom-jvm`;
`scripts/install-jvm-toolchain.sh` installs the same into a prefix on a Linux host
(`docs/operations/code-index-operations.md`, "JVM toolchain").
