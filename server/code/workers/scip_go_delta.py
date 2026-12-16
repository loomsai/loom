"""Per-merge compiler-tier freshness for Go.

`code_scip_delta` keeps the C++ compiler tier current, `code_scip_ts_delta`
 the TypeScript one. This worker is the Go row: for every
repository entry whose `scip_producer` is "go" it compares `git_head` with
`scip_commit_go`, moves the configured checkout to `git_head` (fetching from
the LOCAL bare clone code_ingest already advanced — never the network),
works out which Go modules the window touched (the nearest `go.mod` above
every changed `.go` / `go.mod` / `go.sum`; the first run with no watermark
is every module), runs `run_go_monorepo_delta.sh` in DELTA_OUT_DIR mode over
those modules only (scip-go per module, repository-relative paths, generated
documents dropped) and applies each module's
JSON delta in-process through the same validated apply path the upload ops
use.

scip-go indexes a module whole (a type-checked build), so a window that
touched three of hundreds of modules costs three module builds, not the tree; the
module cache under `code_scip_go_modcache` makes the second build of a
module cheap. A module whose `go mod download` fails (a `replace` onto a
path the checkout lacks) is skipped by the runner and named in the pass
outcome, never fatal to the pass; it fails the tier's health record (kind `module`)
until a run builds again. One that fails only for a dependency this host cannot
fetch (a private repository) is noted instead (state `unavailable`), not failed.
The watermark moves on without either. A module that failed is kept under
`scip_commit_go_retry` with the base of the window it failed in, and every later
pass runs it again from that base until it builds, whether or not the branch moved;
a module noted `unavailable` runs again when a window changes it, or with a module
that failed or was held beside it. A module failure that no retry key names clears the
watermark, so every module runs until a run gets as far as naming the modules that
failed. Each refused delta holds the run it came from (a retry's base, or the window's),
and a pass runs the runs that are not held. A held module is still owed. Every pass
writes the record its own modules give, whatever record it finds (`_record_pass`): a
module that failed to build in it (kind `module`), else a held run (`file_refused`,
whose fix names the cap to raise), else a module it could not fetch (`unavailable`),
else ok. The record names the held and unreachable modules of the pass beside its
kind's own. A pass of one run held whole writes the hold's record the same way. A
`module` record beside a hold keeps the refusal's own line.

House rule: the SERVER never parses protobuf — scip-go and the
conversion run in subprocesses; the worker consumes the JSON deltas.
The worker is enabled by default; entries on a host without the Go toolchain
or scip-go skip cleanly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from server.code.app.index import tier_caches
from server.code.app.index.compiler_tier import (
    BaseUnknown,
    TierDegraded,
    checkout_fetch_args,
    compiler_target,
    fetch_timeout_s,
    git,
    harness_failure,
    open_tier_delta,
    passthrough_env,
    refusal_held,
    resolve_checkout,
    run_harness,
    run_tier,
)
from server.code.app.index.gitrepo import (
    UNQUOTED_PATHS,
    auth_env,
    communicate_or_kill,
    git_config_env,
    nul_fields,
)
from server.code.app.index.output_mask import Unmasked
from server.code.app.index.sandbox import tool_mounts
from server.code.app.index.tier_health import error_text, note_unavailable
from server.code.domain.index.tier_health import (
    REFUSAL_HELD,
)
from server.core.datetimes import utc_now
from server.core.paths import SCIP_HARNESS_DIR
from server.settings import settings

if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig
    from server.code.domain.index.tier_health import TierHealth
    from server.code.store.index import CodeRepo

logger = logging.getLogger("loom.workers.code_scip_go_delta")

_HARNESS = SCIP_HARNESS_DIR / "run_go_monorepo_delta.sh"
PRODUCER = "go"
WATERMARK = "scip_commit_go"
# module dir -> the base of the window it failed in ("" for a full run), as JSON
RETRY = f"{WATERMARK}_retry"
_MODULE_FILES = ("go.mod", "go.sum")


@dataclass
class CodeScipGoDeltaResult:
    repos_checked: int = 0
    deltas_applied: int = 0
    modules_indexed: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # modules the runner could not build (`go mod download` / scip-go failed)
    modules_skipped: list[str] = field(default_factory=list)


async def run_pass() -> CodeScipGoDeltaResult:
    return await run_tier(
        "code_scip_go_delta",
        PRODUCER,
        WATERMARK,
        CodeScipGoDeltaResult(),
        _run_repo,
        gc_checkout=True,
        extras=lambda r: {
            "modules_indexed": r.modules_indexed,
            "modules_skipped": r.modules_skipped[:5],
        },
    )


def _resolve_paths(cfg: RepoConfig) -> tuple[Path, Path, str | None]:
    """(checkout, bare clone, missing), in a thread. The module cache root and the
    toolchain are checked here too: the pass skips, never errors, where
    tier_caches.unsafe_root refuses the root, and on a host without `go` or scip-go."""
    checkout, bare, missing = resolve_checkout(cfg, PRODUCER)
    if missing:
        return checkout, bare, missing
    root = settings.code_scip_go_modcache
    if reason := tier_caches.unsafe_root(root, "code_scip_go_modcache"):
        return checkout, bare, f"code_scip_go_modcache {root}: {reason}"
    if not _which("go", settings.code_scip_go_bin_dir):
        return checkout, bare, "go toolchain not found (code_scip_go_bin_dir)"
    if not _which(settings.code_scip_go_path, settings.code_scip_go_bin_dir):
        return checkout, bare, f"scip-go not found at {settings.code_scip_go_path}"
    return checkout, bare, None


def _which(name: str, extra_dir: str) -> bool:
    p = Path(name)
    if p.is_absolute():
        return p.exists()
    dirs = ([extra_dir] if extra_dir else []) + os.environ.get("PATH", "").split(os.pathsep)
    return any((Path(d) / name).exists() for d in dirs if d)


def modules_for_window(changed: list[str], module_dirs: list[str]) -> list[str]:
    """The module directories a window's changed paths fall under: the
    nearest `go.mod` directory above each path (the module index rule), '.'
    for the root module; pure, sorted, deduplicated."""
    dirs = sorted({d.strip("/") for d in module_dirs}, key=len, reverse=True)
    out: set[str] = set()
    for path in changed:
        base = path.rsplit(".", 1)[-1]
        if not (path.endswith(".go") or posixpath.basename(path) in _MODULE_FILES) and base != "go":
            continue
        for d in dirs:
            if d == "" or path.startswith(d + "/"):
                out.add(d or ".")
                break
    return sorted(out)


async def _module_dirs(checkout: Path) -> list[str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *UNQUOTED_PATHS,
        "-C",
        str(checkout),
        "ls-files",
        "-z",
        "--",
        "go.mod",
        "**/go.mod",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=auth_env(),
    )
    out, _err = await communicate_or_kill(proc, timeout_s=settings.code_git_timeout_s)
    return sorted({posixpath.dirname(p) for p in nul_fields(out.decode("utf-8", "replace"))})


async def _changed_paths(checkout: Path, base: str, head: str) -> list[str]:
    """Paths changed in `base..head`. A base the checkout cannot resolve is
    `BaseUnknown` (the next run indexes in full); any other git failure
    raises, so an empty answer never advances the watermark past a window."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *UNQUOTED_PATHS,
        "-C",
        str(checkout),
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--end-of-options",
        base,
        head,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=auth_env(),
    )
    out, _err = await communicate_or_kill(proc, timeout_s=settings.code_git_fetch_timeout_s)
    if proc.returncode != 0:
        if not await _has_commit(checkout, base):
            raise BaseUnknown(f"base commit {base[:12]} not in {checkout}")
        raise RuntimeError(f"git diff {base[:12]}..{head[:12]} exit {proc.returncode}")
    return nul_fields(out.decode("utf-8", "replace"))


async def _has_commit(checkout: Path, sha: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(checkout),
        "cat-file",
        "-e",
        f"{sha}^{{commit}}",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env=auth_env(),
    )
    await communicate_or_kill(proc, timeout_s=settings.code_git_timeout_s)
    return proc.returncode == 0


async def _kept_when_nothing_built(repo: CodeRepo, cfg: RepoConfig) -> bool:
    """Whether a pass that builds nothing leaves the tier's record as it is: it holds a
    module that would not build (kind `module`) or a module whose dependency cannot be
    fetched (`unavailable`). Any other record such a pass clears."""
    record = await _tier_record(repo, cfg)
    if record is None:
        return False
    return record.state == "unavailable" or (record.failing and record.kind == "module")


async def _tier_record(repo: CodeRepo, cfg: RepoConfig) -> TierHealth | None:
    from server.code.domain.index import tier_health

    raw = await repo.get_state(cfg.org, cfg.namespace, tier_health.state_key(PRODUCER))
    return tier_health.parse(PRODUCER, raw or "")


async def _unnamed_module_failure(repo: CodeRepo, cfg: RepoConfig) -> bool:
    """Whether the tier fails on a module that no retry key names: the record of a
    build that did not keep its failed modules."""
    record = await _tier_record(repo, cfg)
    return record is not None and record.failing and record.kind == "module"


async def _retry(repo: CodeRepo, cfg: RepoConfig) -> dict[str, str]:
    """The modules an earlier pass could not build: module dir -> the base of the
    window it failed in ("" for a full run)."""
    raw = await repo.get_state(cfg.org, cfg.namespace, RETRY)
    try:
        owed = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in owed.items()} if isinstance(owed, dict) else {}


async def _known_retry(
    repo: CodeRepo, cfg: RepoConfig, checkout: Path, retry: dict[str, str]
) -> dict[str, str]:
    """The stored retry map without the keys that are no `go.mod` dir of the checkout.
    A build that ran beside this one can have stored a name such as `../x`, and every
    retry pass would select it again. The map is rewritten without them; the log
    counts them and does not name them."""
    known = {d or "." for d in await _module_dirs(checkout)}
    kept = {m: base for m, base in retry.items() if m in known}
    if dropped := len(retry) - len(kept):
        logger.warning(
            "code_scip_go_delta: %s: %d stored retry keys are not modules of the checkout; dropped",
            cfg.namespace,
            dropped,
        )
        value = json.dumps(kept, sort_keys=True) if kept else ""
        await repo.set_state(cfg.org, cfg.namespace, RETRY, value)
    return kept


async def _run_repo(repo: CodeRepo, cfg: RepoConfig, result: CodeScipGoDeltaResult) -> bool:
    """False when `run_tier` must keep the tier's record: the pass built nothing while a
    module failure or an `unavailable` note stands, it just noted one, or a held run's
    record reads as it should (`_record_pass`; a pass held whole writes it too). True
    otherwise."""
    target = await compiler_target(repo, cfg)
    if not target:
        result.skipped.append(f"{cfg.namespace}: git_head not seeded")
        return False
    scip_commit = await repo.get_state(cfg.org, cfg.namespace, WATERMARK) or ""
    retry = await _retry(repo, cfg)
    if not retry and await _unnamed_module_failure(repo, cfg):
        # A module failure kept from before failed modules were retried names no module:
        # every module runs again, whether or not the branch has moved. The watermark is
        # cleared first, so a run that stops before it names a module runs in full again.
        if scip_commit:
            await repo.set_state(cfg.org, cfg.namespace, WATERMARK, "", detail="module failure")
        scip_commit = ""
    elif target == scip_commit and not retry:
        return not await _kept_when_nothing_built(repo, cfg)  # compiler tier is current
    shape = _delta_shape(cfg)
    # A pass of one run is held whole; one with retries holds each run apart (`_build`).
    if (not scip_commit or not retry) and await refusal_held(
        repo, cfg, WATERMARK, scip_commit, target, result, shape
    ):
        # Held whole: the pass writes the hold's record, as a held run does (`_record_pass`).
        run = f"{scip_commit[:12]}..{target[:12]}" if scip_commit else "full run"
        return await _record_pass(repo, cfg, [], [], [f"{run}: delta refused; {REFUSAL_HELD}"])
    checkout, bare, missing = await asyncio.to_thread(_resolve_paths, cfg)
    if missing:
        result.skipped.append(f"{cfg.namespace}: {missing}")
        return False
    fetch_s = fetch_timeout_s()  # one read for both steps
    await git(
        checkout,
        *checkout_fetch_args(bare, target),
        local_remote=bare,
        timeout_s=fetch_s,
    )
    await git(
        checkout,
        "checkout",
        "--force",
        target,
        timeout_s=fetch_s,
    )
    retry = await _known_retry(repo, cfg, checkout, retry)

    # base -> the modules to run from it; [] is every module. A module still to retry
    # runs from the base it failed at, which covers any later window that touched it.
    runs: dict[str, list[str]] = {}
    if not scip_commit:
        runs[""] = []  # first run: the runner walks every go.mod
    else:
        for module, base in retry.items():
            runs.setdefault(base, []).append(module)
        if target != scip_commit:
            changed = await _changed_paths(checkout, scip_commit, target)
            touched = modules_for_window(changed, await _module_dirs(checkout))
            if window := [m for m in touched if m not in retry]:
                runs.setdefault(scip_commit, []).extend(window)
        if not runs:
            logger.info("code_scip_go_delta: %s no Go change in window", cfg.namespace)
            await repo.set_state(cfg.org, cfg.namespace, WATERMARK, target)
            return not await _kept_when_nothing_built(repo, cfg)

    broken, unreachable, held, still_failing, applied = await _build(
        repo, cfg, checkout, runs, target, shape, result
    )
    result.modules_skipped.extend(f"{cfg.namespace}: {line}" for line in broken + unreachable)
    # Before the watermark: a pass stopped in between runs the window again.
    if still_failing or retry:
        value = json.dumps(still_failing, sort_keys=True) if still_failing else ""
        await repo.set_state(cfg.org, cfg.namespace, RETRY, value)
    await repo.set_state(cfg.org, cfg.namespace, WATERMARK, target)
    result.deltas_applied += 1
    logger.info(
        "code_scip_go_delta: %s %s..%s: %d module deltas",
        cfg.namespace,
        (scip_commit or "full")[:8],
        target[:8],
        applied,
    )
    return await _record_pass(repo, cfg, broken, unreachable, held)


async def _record_pass(
    repo: CodeRepo, cfg: RepoConfig, broken: list[str], unreachable: list[str], held: list[str]
) -> bool:
    """Write the record this pass's modules give, whatever record it finds, and return
    whether `run_tier` writes ok. First a module that failed to build in this pass: kind
    `module`, whose cause only this pass's output names; once it builds, the next pass
    gives the hold's record. Else a held run: kind `file_refused`, whose fix names the
    cap to raise. Else a module whose dependency cannot be fetched from this host: noted
    `unavailable`, not failed. Else ok. Each record names the held and unreachable
    modules too, the broken last, where the kept tail keeps them."""
    # The refusal's own words name the cap it met: kept while the record carries them.
    record = await _tier_record(repo, cfg) if held else None
    cause = _refusal_cause(record)
    if broken:
        text = "; ".join(unreachable + held + broken)
        raise TierDegraded("\n".join([text, *cause]), kind="module")
    if held:
        error = TierDegraded(
            "\n".join(["; ".join(unreachable + held), *cause]), kind="file_refused"
        )
        if record is None or not _reads_as(record, error):
            raise error
        return False  # it reads so already: a held run ran nothing to count
    if unreachable:
        await note_unavailable(repo, cfg.org, cfg.namespace, PRODUCER, "; ".join(unreachable))
        return False  # the note stands for this run: no success record clears it
    return True


def _refusal_cause(record: TierHealth | None) -> list[str]:
    """The refusal's own lines in a failing record, whatever its kind: the cap its delta met.
    A held pass with a module that would not build writes kind `module` and keeps them."""
    if record is None or not record.failing:
        return []
    return [line for line in record.error.splitlines() if line.startswith("FileRefused: ")]


def _reads_as(record: TierHealth, error: TierDegraded) -> bool:
    """Whether `record` is the failing record `error` writes, but for its counters."""
    from server.code.domain.index import tier_health

    new = tier_health.failed(record, PRODUCER, error_text(error), utc_now(), kind=error.kind)
    return record.failing and (record.kind, record.error) == (new.kind, new.error)


async def _build(
    repo: CodeRepo,
    cfg: RepoConfig,
    checkout: Path,
    runs: dict[str, list[str]],
    target: str,
    shape: dict[str, object],
    result: CodeScipGoDeltaResult,
) -> tuple[list[str], list[str], list[str], dict[str, str], int]:
    """Run the harness once per base in `runs` and apply each module's delta. Returns
    the module failure lines (masked) that fail the tier, those whose dependency cannot
    be fetched here, a line per module of a held run (`refusal_held`), the modules to
    run again with the base each ran from (their dirs as printed), and the number of
    deltas applied."""
    from server.code.app.index.scip_delta import apply_delta

    failed: list[str] = []
    unreachable_lines: list[str] = []
    held: list[str] = []
    still_failing: dict[str, str] = {}
    unfetched: dict[str, str] = {}
    applied = 0
    for base, modules in sorted(runs.items()):
        if modules and await refusal_held(repo, cfg, WATERMARK, base, target, result, shape):
            still_failing.update(dict.fromkeys(modules, base))  # still owed from that base
            held.extend(
                f"{m}: delta refused at {target[:12]}; {REFUSAL_HELD}" for m in sorted(modules)
            )
            continue
        with tempfile.TemporaryDirectory(prefix="scip_go_delta_") as tmp:
            out_dir = Path(tmp)
            log = await _run_harness(
                checkout, base or "--full", target, out_dir, sorted(modules), cfg
            )
            # The lines are shown masked, and the kind and the dir come from the output as
            # printed: a value it carries can spell part of a line, or withhold it.
            shown_broken, shown_unreachable = log.module_failures()
            failed.extend(shown_broken)
            unreachable_lines.extend(shown_unreachable)
            # A dependency this host cannot fetch is noted; it is retried only beside a
            # module that failed (below).
            # One delta per module the harness ran over (a full run: every go.mod it lists)
            expected = modules or await _module_dirs(checkout)
            # The retry map keys the next pass's builds: only a module this run selected
            # enters it, whatever the output names.
            selected = {d or "." for d in expected}
            broken_dirs, unreachable_dirs = log.module_dirs()
            still_failing.update((m, base) for m in broken_dirs if m in selected)
            unfetched.update((m, base) for m in unreachable_dirs if m in selected)
            if foreign := len({*broken_dirs, *unreachable_dirs} - selected):
                logger.warning(
                    "code_scip_go_delta: %s: %d module names in the harness output are not "
                    "modules of this run; not retried",
                    cfg.namespace,
                    foreign,
                )
            paths = await asyncio.to_thread(_deltas, out_dir, len(expected))
            for path in paths:
                delta = await open_tier_delta(repo, cfg, WATERMARK, base, target, path, shape)
                stats = await apply_delta(repo, cfg.org, cfg.namespace, delta, tier=PRODUCER)
                del delta  # free this module's paths before the next one is read
                result.modules_indexed += 1
                logger.info(
                    "code_scip_go_delta: %s module %s applied %s",
                    cfg.namespace,
                    path.stem.replace("__", "/"),
                    stats.model_dump(),
                )
            applied += len(paths)
    # A failed or held module's record names the unreachable ones too: they run again
    # with it, so a retry that builds it alone cannot clear their note.
    if held or failed:
        still_failing.update(unfetched)
    return sorted(failed), sorted(unreachable_lines), held, still_failing, applied


def _bin_dirs() -> list[str]:
    scip_go = Path(settings.code_scip_go_path)
    return [
        d
        for d in (
            settings.code_scip_go_bin_dir,
            str(scip_go.parent) if scip_go.is_absolute() else "",
        )
        if d
    ]


def _cache_dirs(cfg: RepoConfig) -> tuple[Path, Path]:
    """(GOMODCACHE, GOPATH) of this entry alone. A shared cache would let one
    repository's job plant module sources another's reuses: go does not re-check
    the sums of what is already in its cache."""
    entry = tier_caches.entry_dir(settings.code_scip_go_modcache, cfg)
    return entry / "mod", entry / "gopath"


def _make_cache_dirs(cfg: RepoConfig) -> list[Path]:
    """The cache directories, created so the sandbox can mount them writable, in the
    entry directory, 0700 and marked tier=go, which the cache sweep removes once no
    entry names it. An unmarked entry is adopted: this worker made it at that exact
    path before it marked its entries. One another tier marked is refused (kind
    permission). Each is a real directory, 0700 (tier_caches.ensure_dir): a link a job
    left at its path is unlinked, never mounted."""
    tier_caches.ensure_entry(settings.code_scip_go_modcache, cfg, "go", adopt=True)
    return [tier_caches.ensure_dir(d) for d in _cache_dirs(cfg)]


def _delta_shape(cfg: RepoConfig) -> dict[str, object]:
    """What, besides the window, shapes the deltas the harness writes (`refusal_held`)."""
    return {"exclude_generated": cfg.exclude_generated}


def _harness_env(out_dir: Path, modules: list[str], cfg: RepoConfig) -> dict[str, str]:
    """The runner's environment (sync: resolves the binaries' paths). It carries
    none of the entry's credentials: `go mod download` runs the repository's module
    graph, so a private dependency the entry's token could read is not fetched. The
    variables `code_tier_env_passthrough` names reach an operator's entry only."""
    modcache, gopath = _cache_dirs(cfg)
    env = {
        **passthrough_env(cfg),
        **git_config_env(),
        "PATH": ":".join([*_bin_dirs(), os.environ.get("PATH", os.defpath)]),
        "PYTHON": sys.executable,  # converter needs the server's venv (protobuf runtime)
        "DELTA_OUT_DIR": str(out_dir),
        "SCIP_GO": str(Path(settings.code_scip_go_path)),
        "JOBS": str(settings.code_scip_go_jobs),
        "MIN_GO_FILES": "1",
        "EXCLUDE_GENERATED": "1" if cfg.exclude_generated else "0",
        "GOFLAGS": "-mod=mod",
        "GOMODCACHE": str(modcache),
        "GOPATH": str(gopath),
        "HOME": str(Path.home()),
    }
    if settings.code_scip_go_private:
        env["GOPRIVATE"] = settings.code_scip_go_private
        env["GONOSUMDB"] = settings.code_scip_go_private
    if modules:
        # A module directory is a path: one whose name ends in a newline cannot ride a
        # newline-joined variable (the harness would read a truncated `cd` and skip the
        # module while the watermark advanced). The list goes beside the deltas,
        # NUL-separated, so the harness reads every byte of it.
        modules_file = out_dir / "modules"
        modules_file.write_bytes(b"".join(os.fsencode(m) + b"\0" for m in modules))
        env["MODULES_FILE"] = str(modules_file)
    return env


def _deltas(out_dir: Path, most: int) -> list[Path]:
    """The `*.json` deltas the harness wrote, refused past `most`: the listing stops at
    the first delta too many."""
    found: list[Path] = []
    with os.scandir(out_dir) as entries:
        for entry in entries:
            if entry.name.endswith(".json"):  # the root module's is `.json`
                found.append(Path(entry.path))
                if len(found) > most:
                    raise RuntimeError(f"Go harness wrote more deltas than its {most} module(s)")
    return sorted(found)


async def _run_harness(
    checkout: Path,
    base: str,
    head: str,
    out_dir: Path,
    modules: list[str],
    cfg: RepoConfig,
) -> Unmasked:
    """`run_go_monorepo_delta.sh` in DELTA_OUT_DIR mode over `modules` (every
    module when empty): index, convert, write one JSON delta per module — no
    upload, no watermark read (the worker owns both). Returns its output as printed,
    whose module lines `_run_repo` reads. Module downloads go through the sandbox's
    egress proxy."""
    env = await asyncio.to_thread(_harness_env, out_dir, modules, cfg)
    caches = await asyncio.to_thread(_make_cache_dirs, cfg)
    returncode, text, printed = await run_harness(
        _HARNESS,
        checkout,
        [base, head],
        env,
        out_dir=out_dir,
        timeout_s=settings.code_scip_go_delta_timeout_seconds,
        writable=caches,
        readonly=[mount for d in _bin_dirs() for mount in tool_mounts(Path(d))],
        network=True,
    )
    if returncode != 0:
        # failed outright: a module it skipped earlier is not the cause
        raise harness_failure(returncode, text, printed, without_module_lines=True)
    return printed


__all__ = ["PRODUCER", "WATERMARK", "CodeScipGoDeltaResult", "modules_for_window", "run_pass"]
