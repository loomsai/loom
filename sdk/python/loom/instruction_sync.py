"""The rules of `loom instructions sync`: one instruction file rendered into the files
other coding agents read, as one generated block per file, and the drift of each copy.

Pure functions over text, no I/O: `loom.cli_instructions` reads and writes the files,
and the server's `loom code lint-instructions` runs the same rules over a commit
through its copy, `server/code/domain/index/instruction_sync.py`, which holds the same
code below its docstring (`tests/unit/test_instruction_sync_parity.py`). The setup block
and lesson marker patterns are the coding-agent plugins' and the server's own.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import posixpath
import re
import textwrap
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Final

# Each client's target, in the order the command reports them. Codex reads AGENTS.md.
CLIENTS: Final[dict[str, str]] = {
    "claude-code": "CLAUDE.md",
    "copilot": ".github/copilot-instructions.md",
    "cursor": ".cursor/rules/loom-sync.mdc",
    "gemini": "GEMINI.md",
}
# The files that decide a double load and are no target: read through a link as the
# clients read them, and never written.
DECIDING: Final = (".claude/CLAUDE.md", ".gemini/settings.json")
# Every file `targets` reads.
READ_PATHS: Final = (*CLIENTS.values(), *DECIDING)
# The text of a deciding file a run cannot read: text, so a copy is written
# (`double_load`), since a client may read what the run cannot.
UNREAD: Final = "\ufffd"
CONFIG_PATH: Final = ".loom/instructions.toml"
DEFAULT_SOURCE: Final = "AGENTS.md"
MAX_BYTES: Final = 1 << 20  # not a setting: an instruction file that large is refused
COMMAND: Final = "loom instructions sync --apply"
BOM: Final = "\ufeff"

# The plugins' setup block (integrations/claude-code-plugin/lib/agent-instructions.mjs
# `BLOCK_RE`, `MARKER_RE`), the comment split of its `hasText`, and the server's lesson
# marker (`server/memory/domain/instruction_lines.py`).
SETUP_BLOCK_RE: Final = re.compile(
    r"<!-- loom:start[^>\n]*-->(?:(?!<!-- loom:start)[\s\S])*?<!-- loom:end -->"
)
SETUP_MARKER_RE: Final = re.compile(r"<!-- loom:(?:start|end)")
HTML_COMMENT_RE: Final = re.compile(r"<!--[\s\S]*?-->")
LESSON_MARKER_RE: Final = re.compile(r"<!-- loom:[0-9a-f]{12}\.[0-9a-f]{8} -->")
# The header line, whole and alone on its line, as the plugin's `SYNC_LINE_RE` takes it:
# the source class leaves out what either engine's `\s` holds.
SYNC_HEADER_RE: Final = re.compile(
    r"^<!-- loom-sync: generated from (?P<source>[^\s()\x1c-\x1f\x85\uFEFF]+) "
    r"\(sha256:(?P<digest>[0-9a-f]{12})\);[^\n]*-->[ \t]*\r?$",
    re.M,
)
SYNC_PREFIX: Final = "<!-- loom-sync:"
SYNC_END: Final = "<!-- loom-sync: end -->"
# The header's source class, and what the saved file cannot hold as `config_text` writes
# it: U+007F, which TOML takes only escaped, and a surrogate, which only an undecodable
# file name holds. No file name needs the other control characters.
_SOURCE_REFUSED: Final = re.compile(r"[\s()\\\x00-\x1f\x7f\ud800-\udfff\uFEFF]")
_FENCE: Final = re.compile(r"`{3,}|~{3,}")
# An import as Claude Code and Gemini CLI take one: `@` and a path at the start of a line
# or after a space, outside code. The path is the whole token, so `@AGENTS.md.` is no
# import of AGENTS.md: a copy skipped where a client finds no import loses the rules,
# and one more copy only repeats them.
_IMPORT: Final = re.compile(r"(?<!\S)@(\S+)")
# A code span on one line: a run of backticks, up to the next run of the same length.
_CODE_SPAN: Final = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
# A comment of `.gemini/settings.json`, which Gemini CLI strips before it parses the file,
# or a string, kept whole so a `//` inside one stays. An unclosed string or comment runs
# to the end, as Gemini CLI reads one, so each opener matches and the pass is linear.
_JSON_COMMENT: Final = re.compile(r'("(?:\\.|[^"\\])*"?)|//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)')
_NAMES: Final = {"claude-code": "Claude Code", "gemini": "Gemini CLI"}
# The files whose import or text of the source makes a client read it already.
_OWN_FILES: Final = {"claude-code": ("CLAUDE.md", ".claude/CLAUDE.md"), "gemini": ("GEMINI.md",)}
_RUN: Final = f"Run: {COMMAND}"
MALFORMED: Final = (
    "a loom-sync marker has lost its pair, or the file holds two generated blocks. "
    f"Delete the broken block, then run: {COMMAND}"
)
FOREIGN_MDC: Final = "a file loom instructions sync did not write. Move it, or leave cursor out"


class SyncRefused(ValueError):
    """The command writes nothing; `str(e)` is the line the person reads."""


class ConfigRefused(SyncRefused):
    """The saved file is refused. `source` is the source it names when that one holds, else
    the default, so naming the clients again, as the line says, keeps it."""

    def __init__(self, message: str, source: str) -> None:
        super().__init__(message)
        self.source = source


@dataclass(frozen=True)
class SyncBlock:
    """A generated block: `start` is its header line's, `end` is after its end marker."""

    start: int
    end: int
    source: str
    digest: str
    body: str


@dataclass(frozen=True)
class Drift:
    # missing, edited, stale, order, malformed, foreign, orphan, redundant, source_missing,
    # link
    kind: str
    message: str


@dataclass(frozen=True)
class Config:
    source: str
    clients: tuple[str, ...]


@dataclass(frozen=True)
class Target:
    """A client's target as read: its generated block (None also when its markers do not
    parse), why it gets no block (`skip`, "" when it gets one) and how it drifts."""

    client: str
    path: str
    text: str | None
    block: SyncBlock | None
    skip: str
    drift: tuple[Drift, ...]


def words(text: str) -> str:
    return " ".join(text.split())


def _fenced(text: str) -> Iterator[tuple[str, bool]]:
    """Each line of `text`, and whether it is a code fence's line or inside one."""
    fence = ""
    for line in text.split("\n"):
        mark = _FENCE.match(line.strip())
        yield line, bool(fence or mark)
        if mark:
            # A fence ends at a run of its own character, at least as long.
            fence = "" if fence and mark[0].startswith(fence) else fence or mark[0]


def digest(body: str) -> str:
    """The header's hash: of the words of prose, so a re-wrap leaves a copy current, and
    of each code fence's lines as written, where whitespace carries meaning, but for
    trailing blanks and the indent all its lines share."""
    parts: list[str] = []
    for fenced, run in itertools.groupby(_fenced(body), key=lambda item: item[1]):
        lines = [line.rstrip() for line, _ in run]
        # A fence left open runs to the end of the body, and a copy's ends with the blank
        # line `block_text` writes before the end marker: that line is not the source's.
        code = textwrap.dedent("\n".join(lines)).strip("\n")
        parts.append(code if fenced else words(" ".join(lines)))
    return hashlib.sha256("\n".join(p for p in parts if p).encode()).hexdigest()[:12]


def config(source: str, clients: Iterable[str]) -> Config:
    """The source and clients, checked: a path inside the repository and outside a `.git`
    folder, whose config can hold credentials, that no header misreads and the saved file
    holds, and known clients in `CLIENTS` order, none of whose targets is the source."""
    path = posixpath.normpath(source) if source else ""
    if (
        path in ("", ".")
        or source.startswith("/")
        or ".." in source.split("/")
        # A drive on Windows (`C:/`), where `root / source` is that absolute path.
        or ":" in source
        # A case-insensitive file system reads `.GIT` as `.git`.
        or ".git" in path.casefold().split("/")
        or _SOURCE_REFUSED.search(source)
    ):
        raise SyncRefused(
            f'the source "{source}" must be a file inside the repository and outside .git, '
            'written with "/" and without "..", colons, spaces, parentheses or control '
            "characters"
        )
    names = set(clients)
    if unknown := sorted(names - CLIENTS.keys()):
        raise SyncRefused(
            f'unknown client "{unknown[0]}"; targets: {", ".join(CLIENTS)} '
            "(Codex reads AGENTS.md itself)"
        )
    for client in names:
        if CLIENTS[client] == path:
            raise SyncRefused(f"the source and the {client} target are the same file ({path})")
    return Config(path, tuple(c for c in CLIENTS if c in names))


def parse_config(text: str) -> Config:
    """The saved file, checked as `config` checks flags: the source before the clients, so
    a refusal of the clients alone keeps the source (`ConfigRefused`)."""
    source = DEFAULT_SOURCE
    try:
        data = tomllib.loads(text)
        named, clients = data.get("source", DEFAULT_SOURCE), data.get("clients", [])
        if not isinstance(named, str):
            raise SyncRefused("source is not a string")
        source = config(named, ()).source
        if not isinstance(clients, list) or not all(isinstance(c, str) for c in clients):
            raise SyncRefused("clients is not a list of strings")
        return config(source, clients)
    except (tomllib.TOMLDecodeError, SyncRefused) as e:
        raise ConfigRefused(
            f"{CONFIG_PATH}: {e}; fix it, or name the clients again: "
            "loom instructions sync --client <clients> --apply",
            source,
        ) from None


def config_text(cfg: Config) -> str:
    """The saved file. A JSON string is a TOML basic string once it keeps non-ASCII text
    as it is (TOML refuses an escaped surrogate pair), and `config` refuses U+007F, the
    one character TOML refuses raw that JSON leaves raw."""
    clients = ", ".join(json.dumps(c) for c in cfg.clients)
    return (
        "# Written by loom instructions sync: the file rendered and the clients it is "
        f"rendered for.\nsource = {json.dumps(cfg.source, ensure_ascii=False)}\n"
        f"clients = [{clients}]\n"
    )


def link_refused(path: str) -> str:
    """The line the command refuses `path` with, and the lint's drift on it."""
    return (
        f"{path} is a symbolic link or leaves the repository; loom instructions sync reads "
        "and writes regular files only"
    )


def link_target(path: str, target: str) -> str | None:
    """The repository path the symbolic link `path` names by `target`, None when that
    leaves the repository."""
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
    return None if joined == ".." or joined.startswith(("/", "../")) else joined


def without_span(text: str, start: int, end: int) -> str:
    """`text` without `text[start:end]` and the blank line written before it: the
    plugin's `withoutBlock`, which undoes `placed` and the plugin's `withBlock`."""
    before, after = text[:start], re.sub(r"\A\r?\n", "", text[end:], count=1)
    if not after:
        return re.sub(r"(\r?\n)\r?\n\Z", r"\1", before)
    if not before or re.search(r"\n\r?\n\Z", before):
        after = re.sub(r"\A\r?\n", "", after, count=1)
    return before + after


def parse_sync(text: str) -> SyncBlock | None:
    """The generated block of `text`, None when it holds no loom-sync marker. Refuses a
    text whose markers are not one header line and one end marker after it."""
    if SYNC_PREFIX not in text:
        return None
    headers = list(SYNC_HEADER_RE.finditer(text))
    end = text.find(SYNC_END, headers[0].end()) if len(headers) == 1 else -1
    if end < 0 or text.count(SYNC_PREFIX) != 2:
        raise SyncRefused(MALFORMED)
    header = headers[0]
    body = text[header.end() + 1 : end]
    body = body[:-2] if body.endswith("\r\n") else body.removesuffix("\n")
    return SyncBlock(header.start(), end + len(SYNC_END), header["source"], header["digest"], body)


def _outside(text: str) -> str | None:
    """`text` without its generated block, None when its markers are malformed."""
    try:
        block = parse_sync(text)
    except SyncRefused:
        return None
    return without_span(text, block.start, block.end) if block else text


def render(source: str, text: str) -> tuple[str, list[str]]:
    """(body, notes): the source's text without Loom's setup block and without a block
    generated from another file, LF line ends, no blank lines around it."""
    text = text.removeprefix(BOM).replace("\r\n", "\n")
    setups = list(SETUP_BLOCK_RE.finditer(text))
    if len(setups) > 1:
        raise SyncRefused(f"{source} holds {len(setups)} Loom setup blocks; delete all but one")
    if SETUP_MARKER_RE.search(SETUP_BLOCK_RE.sub("", text)):
        raise SyncRefused(
            f"{source} holds a Loom marker without its pair; delete that line and run the "
            "command again"
        )
    if setups:
        text = without_span(text, setups[0].start(), setups[0].end())
    notes: list[str] = []
    try:
        block = parse_sync(text)
    except SyncRefused as e:
        if not SYNC_HEADER_RE.search(text):
            raise SyncRefused(
                f'{source} quotes "{SYNC_PREFIX}", which a copy cannot hold: every target '
                "would read as malformed. Reword that line"
            ) from None
        raise SyncRefused(f"{source}: {e}") from None
    if block:
        notes.append(
            f"note: {source} holds a block generated from {block.source}; the copies leave it out"
        )
        text = without_span(text, block.start, block.end)
    lines = text.split("\n")
    kept = [i for i, line in enumerate(lines) if line.strip()]
    if not kept:
        raise SyncRefused(f"{source} renders to nothing once Loom's setup block is left out")
    return "\n".join(lines[kept[0] : kept[-1] + 1]), notes


def block_text(source: str, body: str) -> str:
    """The generated block, LF line ends, no final line end. The blank lines inside the
    markers are the ones a Markdown formatter adds, so formatting a copy leaves it as
    written."""
    header = (
        f"<!-- loom-sync: generated from {source} (sha256:{digest(body)}); "
        f"edit {source}, then run loom instructions sync -->"
    )
    return f"{header}\n\n{body}\n\n{SYNC_END}"


def _cursor_head(source: str) -> str:
    return (
        f"---\ndescription: Repository instructions from {source}, generated by loom "
        "instructions sync\nalwaysApply: true\n---\n\n"
    )


def cursor_file(source: str, body: str) -> str:
    """The whole Cursor rule file: front matter that applies it to every request, then
    the block."""
    return f"{_cursor_head(source)}{block_text(source, body)}\n"


def order_ok(text: str, block: SyncBlock) -> bool:
    """Whether no setup block and no lesson line follows the generated block."""
    return not (SETUP_BLOCK_RE.search(text, block.end) or LESSON_MARKER_RE.search(text, block.end))


def placed(text: str, block: str, existing: SyncBlock | None) -> str:
    """`text` holding `block` in the file's line ends: in place of `existing` when
    nothing Loom orders above it follows it, else after the last line."""
    eol = "\r\n" if "\r\n" in text else "\n"
    own = block.replace("\n", eol)
    if existing and order_ok(text, existing):
        return text[: existing.start] + own + text[existing.end :]
    rest = without_span(text, existing.start, existing.end) if existing else text
    gap = "" if not rest or rest.endswith(eol * 2) else eol if rest.endswith(eol) else eol * 2
    return f"{rest}{gap}{own}{eol}"


def blanked(text: str, block: SyncBlock) -> str:
    """`text` with the block's lines emptied, so line numbers outside it hold."""
    lines = text.count("\n", block.start, block.end)
    return text[: block.start] + "\n" * lines + text[block.end :]


def imports(text: str, importer: str, source: str) -> int:
    """The 1-based line of `importer` that imports `source` (`_IMPORT`, from the
    importer's folder) outside its generated block, a code fence and a code span, 0 when
    none does: a copy of a source that names itself imports it, and a decision on that
    import would remove the copy that holds it."""
    try:
        own = parse_sync(text)
    except SyncRefused:
        own = None  # markers that do not parse hold no block
    folder = posixpath.dirname(importer)
    lines = _fenced(blanked(text, own) if own else text)
    for number, (line, fenced) in enumerate(lines, start=1):
        # A code span ends a text run, so a path right after one starts a token.
        tokens = () if fenced else _IMPORT.findall(_CODE_SPAN.sub(" ", line))
        # `~/` is the home folder, outside the repository.
        paths = (posixpath.join(folder, t) for t in tokens if not t.startswith("~/"))
        if any(posixpath.normpath(path) == source for path in paths):
            return number
    return 0


def contains(text: str, body: str) -> bool:
    """Whether the text outside its generated block holds the body's words in order."""
    rest = _outside(text)
    return rest is not None and f" {words(body)} " in f" {words(rest)} "


def has_text(text: str) -> bool:
    """Whether the text outside HTML comments and outside its generated block is not
    blank: the plugin's `hasText` applied to the file without the copy, so a CLAUDE.md
    that holds only a copy reads as empty."""
    rest = _outside(text)
    return rest is None or any(part.strip() for part in HTML_COMMENT_RE.split(rest))


def _context_files(settings: str | None) -> list[object]:
    try:
        plain = _JSON_COMMENT.sub(lambda m: m[1] or " ", settings or "")
        names = json.loads(plain)["context"]["fileName"]
    except (ValueError, TypeError, KeyError):
        return []
    return [names] if isinstance(names, str) else names if isinstance(names, list) else []


def double_load(client: str, files: Mapping[str, str], source: str, body: str) -> str:
    """Why `client` reads the source without a copy, "" when it needs one. `files` maps
    the repository paths `READ_PATHS` names to their text, `UNREAD` for a deciding file
    the run cannot read; a missing file has no key."""
    own = _OWN_FILES.get(client, ())
    if client == "claude-code" and source in ("AGENTS.md", ".claude/AGENTS.md"):
        if not any(has_text(files[p]) for p in own if p in files):
            return (
                f"Claude Code reads {source} where no CLAUDE.md holds text, and a "
                f"CLAUDE.md copy would stop it reading {source} and Loom's setup block in it"
            )
    for path in own:
        if path not in files:
            continue
        if line := imports(files[path], path, source):
            return f"{path} imports {source} (line {line}), so {_NAMES[client]} already reads it"
        if contains(files[path], body):
            return f"{path} already holds the text of {source}"
    if client == "gemini":
        # Gemini CLI joins each entry to every folder from the session's up to the
        # repository root, so `docs/AGENTS.md` names that file from the root.
        named = _context_files(files.get(".gemini/settings.json"))
        if any(isinstance(n, str) and posixpath.normpath(n) == source for n in named):
            return f".gemini/settings.json names {source} in context.fileName"
    return ""


def _orphan(client: str, clients: tuple[str, ...]) -> str:
    if not client:
        return "a generated block in a file that is no client's target. Delete it"
    with_it = ",".join(c for c in CLIENTS if c in clients or c == client)
    return (
        f"a generated block that {CONFIG_PATH} does not name. Delete it, or add the client: "
        f"loom instructions sync --client {with_it} --apply"
    )


def target_drift(
    client: str,
    text: str | None,
    block: SyncBlock | None,
    *,
    source: str,
    body: str | None,
    skip_reason: str,
    clients: tuple[str, ...],
) -> list[Drift]:
    """How `text`, `client`'s target, and `block`, its generated block (`parse_sync`), drift
    from the source rendered to `body` (None: the source is missing). A block where
    `client` is not one of `clients` ("" for a file that is no client's target) is an
    orphan, one where `skip_reason` says the client reads the source is redundant, and a
    Cursor file without one is foreign."""
    if client not in clients:
        return [Drift("orphan", _orphan(client, clients))] if block else []
    if body is None:
        return [
            Drift(
                "source_missing",
                f"{source} is missing or not UTF-8 text. Restore it, or name another source "
                "with --source",
            )
        ]
    if skip_reason:
        message = f"{skip_reason}; this generated block is not needed there. {_RUN}"
        return [Drift("redundant", message)] if block else []
    if client == "cursor" and text is not None and block is None:
        # The whole file is generated, so one that holds no block is someone else's.
        return [Drift("foreign", FOREIGN_MDC)]
    if text is None or block is None:
        return [Drift("missing", f"no generated block. {_RUN}")]
    drift: list[Drift] = []
    edited = digest(block.body) != block.digest
    if client == "cursor":
        # The whole file is generated: its front matter is part of the copy.
        frame = text[: block.start] + text[block.end :]
        edited |= words(frame) != words(_cursor_head(block.source))
    if edited:
        message = (
            "the generated block was edited by hand. "
            f"Move the change into {source}, then run: {COMMAND}"
        )
        drift.append(Drift("edited", message))
    if block.source != source:
        message = (
            f"stale (generated from {block.source}; the configured source is {source}). {_RUN}"
        )
        drift.append(Drift("stale", message))
    elif block.digest != digest(body):
        message = f"stale ({source} changed since sha256:{block.digest}). {_RUN}"
        drift.append(Drift("stale", message))
    if not order_ok(text, block):
        message = f"Loom's setup block or a lesson line comes after the generated block. {_RUN}"
        drift.append(Drift("order", message))
    return drift


def targets(
    files: Mapping[str, str], source: str, body: str | None, clients: tuple[str, ...]
) -> list[Target]:
    """Every client's target, in `CLIENTS` order, from `files` (repository path to text,
    `READ_PATHS` at least; a missing file has no key). Markers that do not parse are
    malformed in the target of a client in `clients`; any other file only quotes them."""
    out: list[Target] = []
    for client, path in CLIENTS.items():
        text = files.get(path)
        try:
            block = parse_sync(text) if text is not None else None
        except SyncRefused:
            malformed = (Drift("malformed", MALFORMED),) if client in clients else ()
            out.append(Target(client, path, text, None, "", malformed))
            continue
        skip = ""
        if body is not None and client in clients:
            skip = double_load(client, files, source, body)
        drift = target_drift(
            client, text, block, source=source, body=body, skip_reason=skip, clients=clients
        )
        out.append(Target(client, path, text, block, skip, tuple(drift)))
    return out
