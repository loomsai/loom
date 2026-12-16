"""Instruction-file drift: do the paths (and symbols) an agent-instruction
file names still exist at the indexed head?

CLAUDE.md, AGENTS.md, copilot-instructions and skill files are read into every agent
session and rot silently: a file is moved or deleted and the instruction keeps pointing
at the old path until an agent follows it and wastes a turn.

The index already knows every path (the bare clone's tree at head) and every
symbol (loom.code_symbols), so the check is deterministic — no LLM, no
heuristic re-reading of the repo. Pure functions here take text and a tree;
`lint_repo` wires them to a configured repo entry.

A copy `loom instructions sync` generated is checked against its source at the same
head (`instruction_sync`): a hand edit, a source changed since, a client the
repository's `.loom/instructions.toml` no longer names. Its references are the
source's, so where the run lints the source only the source reports them. A file that
only quotes the markers holds no copy.
"""

from __future__ import annotations

import fnmatch
import logging
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any

from server.code.domain.index import instruction_sync as sync
from server.settings import settings

logger = logging.getLogger(__name__)

# Files agents read automatically or on demand. Matched against the tree
# at head, so a repo with none of them yields an empty report, not an error.
INSTRUCTION_FILE_PATTERNS: tuple[str, ...] = (
    r"^CLAUDE\.md$",
    r"^AGENTS\.md$",
    r"^AGENTS\.override\.md$",
    r"^GEMINI\.md$",
    r"^\.cursorrules$",
    r"^\.github/copilot-instructions\.md$",
    r"^\.github/instructions/.*\.md$",
    r"^\.github/(agents|skills|prompts)/.*\.md$",
    r"^\.claude/.*\.md$",
    r"^\.cursor/rules/.*\.mdc?$",
    r"^\.agents?/.*\.md$",
    r"^skills/[^/]+/SKILL\.md$",
)
_INSTRUCTION_RE = re.compile("|".join(f"(?:{p})" for p in INSTRUCTION_FILE_PATTERNS))

# A repo-relative path: at least one directory component, a file name with
# a short extension, no URL scheme in front. Leading `./` is tolerated.
_PATH_RE = re.compile(
    r"(?<![\w/@:.-])"  # not glued to a URL, an @handle or another path
    r"(?:\./)?"
    # each component starts with a word char or dot: "-DFLAG=cmake/x.txt"
    # must not yield "-cmake/x.txt"
    r"((?:[A-Za-z0-9_.][A-Za-z0-9_.-]*/)+[A-Za-z0-9_.][A-Za-z0-9_.-]*\.[A-Za-z0-9]{1,8})"
    r"(?![\w/])"
)
# C++/Rust-style qualified names in backticks: `DB::IColumn::insert`.
_SYMBOL_RE = re.compile(r"`((?:[A-Za-z_]\w*::)+[A-Za-z_]\w*)(?:\([^)`]*\))?`")

# Components that mark an illustrative path rather than a real one.
_PLACEHOLDER_PARTS = frozenset(
    {
        "path",
        "to",
        "some",
        "foo",
        "bar",
        "baz",
        "example",
        "examples",
        "your",
        "my",
        "xxx",
        "yyy",
        "nn",
        "n",
        "file",
        "name",
        "module",
    }
)
_PLACEHOLDER_CHARS = re.compile(r"[<>{}$*|]")
_VERSIONISH = re.compile(r"^\d+(\.\d+)+$")  # "1.2.3" caught by the path regex
_OVER_CAP = "over code_ingest_max_file_bytes"  # why a file was not linted


@dataclass
class Ref:
    kind: str  # path | symbol
    value: str
    line: int
    in_code_block: bool = False


@dataclass
class Finding:
    ref: Ref
    suggestions: list[str] = field(default_factory=list)


@dataclass
class FileReport:
    path: str
    tokens: int
    refs: int
    stale: list[Finding] = field(default_factory=list)
    skipped: str = ""  # why the file was not linted (over the byte cap)
    # How a copy `loom instructions sync` generated differs from its source.
    drift: list[sync.Drift] = field(default_factory=list)
    # A file outside the run's instruction files: one reported for its drift alone, such as
    # the config, the source or a configured target missing from the tree, or a source over
    # the byte cap, reported as not linted.
    drift_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "tokens": self.tokens,
            "refs": self.refs,
            "skipped": self.skipped,
            "stale": [
                {
                    "kind": f.ref.kind,
                    "ref": f.ref.value,
                    "line": f.ref.line,
                    "in_code_block": f.ref.in_code_block,
                    "suggestions": f.suggestions,
                }
                for f in self.stale
            ],
            "drift": [{"kind": d.kind, "message": d.message} for d in self.drift],
        }


@dataclass
class LintReport:
    head: str
    files: list[FileReport]

    @property
    def stale_count(self) -> int:
        return sum(len(f.stale) for f in self.files)

    @property
    def drift_count(self) -> int:
        return sum(len(f.drift) for f in self.files)

    @property
    def instruction_files(self) -> int:
        return sum(1 for f in self.files if not f.drift_only)

    @property
    def tokens(self) -> int:
        return sum(f.tokens for f in self.files)

    def to_dict(self) -> dict[str, Any]:
        return {
            "head": self.head,
            "files": [f.to_dict() for f in self.files],
            "instruction_files": self.instruction_files,
            "instruction_tokens": self.tokens,
            "stale_refs": self.stale_count,
            "drift_findings": self.drift_count,
        }


def is_instruction_file(path: str) -> bool:
    return bool(_INSTRUCTION_RE.match(path))


def find_instruction_files(tree: list[str] | set[str]) -> list[str]:
    return sorted(p for p in tree if is_instruction_file(p))


def select_targets(tree: list[str] | set[str], globs: list[str] | None = None) -> list[str]:
    """Instruction files plus every tree path matching one of `globs`
    (fnmatch semantics: `*` crosses `/`, so `docs/*.md` is the whole docs
    tree). Product documentation drifts the same way instruction files do,
    and the resolver does not care what the file is called."""
    out = set(find_instruction_files(tree))
    for g in globs or []:
        out.update(p for p in tree if fnmatch.fnmatchcase(p, g))
    return sorted(out)


def _is_placeholder(path: str) -> bool:
    if _PLACEHOLDER_CHARS.search(path):
        return True
    parts = path.lower().split("/")
    if any(p in _PLACEHOLDER_PARTS for p in parts[:-1]):
        return True
    stem = parts[-1].rsplit(".", 1)[0].lower()
    if stem in _PLACEHOLDER_PARTS or _VERSIONISH.match(parts[-1]):
        return True
    # "src/path/File.cpp" — CamelCase generic file names next to a
    # placeholder directory are examples, not references.
    return False


def extract_refs(text: str, *, symbols: bool = False) -> list[Ref]:
    """Path (and optionally qualified-symbol) references with line numbers.
    Fenced code blocks are tracked so a caller can weigh `in_code_block`
    refs differently — a stale path in a command block still misfires when
    an agent runs it, so they are reported, not dropped."""
    refs: list[Ref] = []
    seen: set[tuple[str, str]] = set()
    in_block = False
    for lineno, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("```"):
            in_block = not in_block
            continue
        for m in _PATH_RE.finditer(line):
            value = posixpath.normpath(m.group(1))
            if value.startswith("..") or _is_placeholder(value):
                continue
            if ("path", value) in seen:
                continue
            seen.add(("path", value))
            refs.append(Ref("path", value, lineno, in_block))
        if symbols:
            for m in _SYMBOL_RE.finditer(line):
                value = m.group(1)
                if ("symbol", value) in seen:
                    continue
                seen.add(("symbol", value))
                refs.append(Ref("symbol", value, lineno, in_block))
    return refs


def suggest_paths(missing: str, tree: set[str], *, limit: int = 3) -> list[str]:
    """Same file name elsewhere in the tree — the usual shape of a move."""
    base = posixpath.basename(missing)
    cands = sorted(p for p in tree if posixpath.basename(p) == base)
    if len(cands) > limit:
        # Prefer the candidate sharing the longest directory prefix.
        want = missing.split("/")

        def shared(p: str) -> int:
            got = p.split("/")
            return sum(1 for a, b in zip(want, got, strict=False) if a == b)

        cands.sort(key=lambda p: (-shared(p), p))
    return cands[:limit]


def resolve_path(ref: str, tree: set[str], *, relative_to: str = "") -> str | None:
    """The tree path a reference denotes, or None. A reference resolves
    from the repo root or relative to the instruction file's own directory
    (skills say `scripts/run.sh` meaning `.claude/skills/x/scripts/run.sh`)."""
    if ref in tree:
        return ref
    if relative_to:
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(relative_to), ref))
        if joined in tree:
            return joined
    return None


def _top_level_dirs(tree: set[str]) -> set[str]:
    return {p.split("/", 1)[0] for p in tree if "/" in p}


def lint_text(
    path: str, text: str, tree: set[str], *, symbol_exists: dict[str, bool] | None = None
) -> FileReport:
    """Report for one instruction file against a tree (set of blob paths).
    `symbol_exists` maps qualified names already resolved by the caller;
    symbols absent from it are not judged.

    A path whose first component is not a directory of the repo (or of the
    instruction file's own directory) is not a reference INTO the repo —
    `tmp/perf.tsv`, `left/server.log` are runtime artefacts the instruction
    tells the agent to produce — so it is neither checked nor counted."""
    refs = extract_refs(text, symbols=symbol_exists is not None)
    top = _top_level_dirs(tree)
    here = posixpath.dirname(path)
    kept: list[Ref] = []
    stale: list[Finding] = []
    for ref in refs:
        if ref.kind == "path":
            first = ref.value.split("/", 1)[0]
            local_first = posixpath.normpath(posixpath.join(here, first)) if here else first
            if first not in top and not any(p.startswith(local_first + "/") for p in tree):
                continue  # runtime artefact, not a repo reference
            kept.append(ref)
            if resolve_path(ref.value, tree, relative_to=path) is not None:
                continue
            stale.append(Finding(ref, suggest_paths(ref.value, tree)))
            continue
        kept.append(ref)
        if symbol_exists is not None and ref.value in symbol_exists:
            if not symbol_exists[ref.value]:
                stale.append(Finding(ref))
    return FileReport(path=path, tokens=len(text) // 4, refs=len(kept), stale=stale)


async def lint_repo(
    cfg: Any,
    *,
    files: list[str] | None = None,
    symbols: bool = False,
    repo: Any | None = None,
    globs: list[str] | None = None,
) -> LintReport:
    """Lint every instruction file at the bare clone's head (or `files`),
    plus any tree path matching `globs` (e.g. `docs/*.md`). With `symbols`,
    qualified names in backticks are checked against loom.code_symbols
    through `repo` (a CodeRepo)."""
    from server.code.app.index import gitrepo

    head = await gitrepo.head_sha(cfg.git_dir, cfg.git_branch)
    modes = await gitrepo.ls_tree_modes(cfg.git_dir, head)
    tree = set(modes)
    # A symbolic link holds no copy, and the command refuses one where it reads a file
    # whole (`_sync_drift`).
    links = {path for path, mode in modes.items() if mode == gitrepo.LINK_MODE}
    regular = tree - links
    targets = files if files else select_targets(tree, globs)
    checker = repo if symbols else None
    reports: list[FileReport] = []
    texts: dict[str, str] = {}  # the regular files read that `_sync_drift` may read too
    copies: dict[str, sync.SyncBlock] = {}  # the regular instruction files holding a copy
    linted: set[str] = set()  # the targets read: none over the cap or missing from the tree
    held: list[tuple[str, str, sync.SyncBlock]] = []  # each file holding a copy, and its text
    for path in targets:
        try:
            raw = await gitrepo.show_file(
                cfg.git_dir, head, path, max_bytes=settings.code_ingest_max_file_bytes
            )
        except gitrepo.BlobTooLarge as e:
            logger.warning("instructions lint: %s: %s not read: %s", cfg.label, path, e)
            reports.append(FileReport(path=path, tokens=0, refs=0, skipped=_OVER_CAP))
            continue
        if raw is None:
            reports.append(
                FileReport(
                    path=path,
                    tokens=0,
                    refs=0,
                    stale=[
                        Finding(Ref("path", path, 0), suggest_paths(path, tree)),
                    ],
                )
            )
            continue
        text = _decoded(raw)
        linted.add(path)
        block = _copy_block(path, text)
        # Any instruction file may be the source.
        if path in regular and (is_instruction_file(path) or path in sync.READ_PATHS):
            texts[path] = text
        if block and path in regular:
            copies[path] = block
        if block:
            held.append((path, text, block))
        else:
            reports.append(await _lint_file(cfg, tree, path, text, text, checker))
    # A generated copy's references are its source's: reported there once when this run
    # read the source, else here.
    for path, text, block in held:
        scanned = sync.blanked(text, block) if block.source in linted else text
        reports.append(await _lint_file(cfg, tree, path, text, scanned, checker))
    order = {path: i for i, path in enumerate(targets)}
    reports.sort(key=lambda r: order[r.path])
    by_path = {r.path: r for r in reports}
    drifts, unread_source = await _sync_drift(cfg, head, regular, links, texts, copies)
    if unread_source and unread_source not in by_path:
        # A source outside the run's files: its line says why its copies show no drift.
        reports.append(
            FileReport(path=unread_source, tokens=0, refs=0, skipped=_OVER_CAP, drift_only=True)
        )
    for path, drift in drifts.items():
        named = by_path.get(path)
        if (files and path not in files) or (named and named.skipped):
            continue  # an unread file's drift is unknown, and its report says why
        if named is None:
            # A configured target missing from the tree, or a file the lint did not read.
            reports.append(named := FileReport(path=path, tokens=0, refs=0, drift_only=True))
        named.drift = drift
    return LintReport(head=head, files=reports)


async def _lint_file(
    cfg: Any, tree: set[str], path: str, text: str, scanned: str, repo: Any | None
) -> FileReport:
    """The report of `path`, holding `text`, on the references in `scanned`. With `repo` (a
    CodeRepo), qualified names are checked against loom.code_symbols."""
    resolved: dict[str, bool] | None = None
    if repo is not None:
        resolved = {}
        for ref in extract_refs(scanned, symbols=True):
            if ref.kind != "symbol" or ref.value in resolved:
                continue
            rows = await repo.symbols_by_name(cfg.org, cfg.namespace, ref.value, limit=1)
            resolved[ref.value] = bool(rows)
    report = lint_text(path, scanned, tree, symbol_exists=resolved)
    report.tokens = len(text) // 4
    return report


def _decoded(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").removeprefix(sync.BOM)


def _copy_block(path: str, text: str) -> sync.SyncBlock | None:
    """The block `loom instructions sync` generated in `path`, None when it holds none. Only
    an instruction file holds one, and markers that do not parse hold none: a configured
    target reports them as malformed (`sync.targets`), and any other file quotes them."""
    if not is_instruction_file(path):
        return None
    try:
        return sync.parse_sync(text)
    except sync.SyncRefused:
        return None


def _through_link(path: str, links: set[str]) -> bool:
    """Whether `path` is one of the symbolic `links` or lies in a folder that is one."""
    parts = path.split("/")
    return any("/".join(parts[:n]) in links for n in range(1, len(parts) + 1))


async def _sync_drift(
    cfg: Any,
    head: str,
    regular: set[str],
    links: set[str],
    texts: dict[str, str],
    copies: dict[str, sync.SyncBlock],
) -> tuple[dict[str, list[sync.Drift]], str]:
    """(drift, source): the drift of every copy `loom instructions sync` generated, by path, at
    `head` (each client `.loom/instructions.toml` names, and any other instruction file the lint
    read that holds a generated block, `copies`), and the source when the lint could not read it
    for the byte cap, else "". `regular` holds the paths at `head` that are no symbolic link and
    `links` the ones that are; `texts` the files the lint read already, those in `copies` among
    them. Only a regular file is read, but a file that decides a double load is read through a
    link, as the command reads it. A file the command refuses, the config, the source or a
    configured target that is a link or lies under one, is the only drift, on that file and with
    the command's line. A configured copy of a source past the byte cap has no drift other than
    a malformed block."""
    from server.code.app.index import gitrepo

    def refused(*paths: str) -> dict[str, list[sync.Drift]]:
        return {
            p: [sync.Drift("link", sync.link_refused(p))] for p in paths if _through_link(p, links)
        }

    unread: set[str] = set()  # the paths past the byte cap

    async def blob(path: str, over: str | None) -> str | None:
        """The text of the blob at `path`, None for none and `over` past the byte cap."""
        if path in texts:
            return texts[path]
        try:
            raw = await gitrepo.show_file(
                cfg.git_dir, head, path, max_bytes=settings.code_ingest_max_file_bytes
            )
        except gitrepo.BlobTooLarge:
            unread.add(path)
            return over
        return None if raw is None else _decoded(raw)

    async def read(path: str) -> str | None:
        return await blob(path, None) if path in regular else None

    async def deciding(path: str) -> str | None:
        """A file `sync.DECIDING` names, as the command reads it: through a link in its
        folder to a regular file, and `sync.UNREAD` where it cannot be read."""
        if path in links:
            # A link's blob holds its target.
            link = await blob(path, None)
            target = sync.link_target(path, link) if link is not None else None
            if target is None:
                return sync.UNREAD
            path = target
        if _through_link(path, links):
            return sync.UNREAD
        return await blob(path, sync.UNREAD) if path in regular else None

    if found := refused(sync.CONFIG_PATH):
        return found, ""
    saved = await read(sync.CONFIG_PATH)
    try:
        config = sync.parse_config(saved) if saved is not None else None
    except sync.SyncRefused as e:
        return {sync.CONFIG_PATH: [sync.Drift("malformed", str(e))]}, ""
    source = config.source if config else sync.DEFAULT_SOURCE
    clients = config.clients if config else ()
    if clients and (found := refused(source, *(sync.CLIENTS[c] for c in clients))):
        return found, ""
    # With no client the source is copied nowhere: only an orphaned block can drift.
    source_text = await read(source) if clients else None
    try:
        body = sync.render(source, source_text)[0] if source_text is not None else None
    except sync.SyncRefused as e:
        return {source: [sync.Drift("malformed", str(e))]}, ""
    files = {p: text for p in sync.CLIENTS.values() if (text := await read(p)) is not None}
    files |= {p: text for p in sync.DECIDING if (text := await deciding(p)) is not None}
    drift = {t.path: list(t.drift) for t in sync.targets(files, source, body, clients) if t.drift}
    unread_source = source if source in unread else ""
    if unread_source:
        # How a configured copy differs from a source the lint cannot read is unknown, as
        # for a target it cannot read: only a malformed or orphaned block is drift.
        drift = {p: d for p, d in drift.items() if d[0].kind != "source_missing"}
    for path, block in copies.items():
        if path not in sync.CLIENTS.values() and path != source:
            drift[path] = sync.target_drift(
                "", texts[path], block, source=source, body=body, skip_reason="", clients=clients
            )
    return drift, unread_source


def render_report(report: LintReport, *, stale_only: bool = False) -> str:
    lines = [
        f"instruction files: {report.instruction_files} · tokens: {report.tokens:,} · "
        f"stale refs: {report.stale_count} · drift: {report.drift_count} · "
        f"head {report.head[:12]}",
    ]
    for f in report.files:
        if stale_only and not f.stale and not f.skipped and not f.drift:
            continue
        if f.skipped:
            lines.append(f"  {f.path}  (not linted: {f.skipped})")
        else:
            drift = f", {len(f.drift)} drift" if f.drift else ""
            counts = f"{f.tokens:,} tok, {f.refs} refs, {len(f.stale)} stale{drift}"
            lines.append(f"  {f.path}  ({counts})")
        for finding in f.stale:
            where = f":{finding.ref.line}" if finding.ref.line else ""
            tag = " [code block]" if finding.ref.in_code_block else ""
            lines.append(f"    - {finding.ref.kind} {finding.ref.value}{where}{tag}")
            if finding.suggestions:
                lines.append(f"        did you mean: {', '.join(finding.suggestions)}")
        lines.extend(f"    - drift {d.kind}: {d.message}" for d in f.drift)
    return "\n".join(lines)
