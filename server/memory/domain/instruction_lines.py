"""The marker a repository's instruction file carries for a memory, which files count, and
the line edits a plan makes to such a file.

A line Loom writes into `AGENTS.md` or `CLAUDE.md` ends with `<!-- loom:<12 hex>.<8 hex> -->`:
the first 12 hex digits of the memory's id (dashes removed) and the first 8 of its
`content_sha256`. Written as text, the marker is `loom:3f2a9c1e7b4d.9e1c22ab`. Loom adds
lines only to its learned section, which starts at the line `<!-- loom:learned -->`, and
never edits a setup block (`<!-- loom:start … -->` to `<!-- loom:end -->`), a code fence, an
HTML comment block or a generated block (`<!-- loom-sync: generated from …` to
`<!-- loom-sync: end -->`), whose lines the client still reads. Pure functions, no I/O.
"""

from __future__ import annotations

import difflib
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from server.memory.domain.conflicts import canonical
from server.memory.domain.decision_statement import collapse_ws

# The memory id of a namespace's watermark row in loom.memory_instruction_refs.
NIL_ID = "00000000-0000-0000-0000-000000000000"

LEARNED = "<!-- loom:learned -->"
HEADING = "## Rules learned in Loom sessions"
# The block `loom setup` writes (integrations/claude-code-plugin/lib/agent-instructions.mjs).
SETUP_START = "<!-- loom:start"
SETUP_END = "<!-- loom:end -->"
# The block `loom instructions sync` writes (sdk/python/loom/instruction_sync.py): a copy of
# another instruction file, which the client reads and only that command rewrites.
SYNC_START = "<!-- loom-sync: generated from"
SYNC_END = "<!-- loom-sync: end -->"
# The placeholder the plugins put where they removed a secret (`redactSecrets`). The server
# never saw the real line, so it never replaces or marks one holding it.
REDACTED = "[redacted"
MAX_RULE_CHARS = 400  # not a setting: a rule line longer than this is refused
# Why `rule_text` refuses a memory value; "" when it does not.
TextRefusal = Literal["", "not_text", "multi_line", "has_html_comment", "too_long"]
# Words a file line may add around a memory's words and still restate it. Any other word
# ("forbidden", "deprecated", "no longer", "only", "rather") may change what the line says:
# the pair goes to the close tier, never to "already stated".
BENIGN = frozenset(
    {
        "always",
        "please",
        "we",
        "you",
        "should",
        "must",
        "the",
        "a",
        "an",
        "to",
        "in",
        "this",
        "repo",
        "repository",
        "project",
        "here",
    }
)

CLAUDE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md")
AGENTS_FILES = ("AGENTS.md", ".claude/AGENTS.md")
CODEX_OVERRIDE = "AGENTS.override.md"

# The repository files each coding-agent client loads by itself
# (tests/fixtures/host_loaded_paths.json holds the cases the plugins' copy also passes).
HOST_LOADED: Mapping[str, re.Pattern[str]] = {
    "claude-code": re.compile(
        r"^(?:(?:[^/]+/)*(?:CLAUDE|CLAUDE\.local)\.md|\.claude/rules/.+\.md)$"
    ),
    "codex": re.compile(r"^(?:[^/]+/)*(?:AGENTS|AGENTS\.override)\.md$"),
}
MARKER_RE = re.compile(r"<!-- loom:([0-9a-f]{12})\.([0-9a-f]{8}) -->")
_MARKER_AT_END = re.compile(r"<!-- loom:([0-9a-f]{12})\.([0-9a-f]{8}) -->\s*$")
_FENCE = re.compile(r"^(`{3,}|~{3,})")
_HEADING = re.compile(r"^ {0,3}#{1,6}(?:\s|$)")
# A heading that ends the learned section: a top or second level one.
_SECTION_END = re.compile(r"^ {0,3}#{1,2}(?:\s|$)")
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_IMPORT = re.compile(r"^@(\S+)$")
# A line as git splits a text: up to and with its "\n", or a last piece without one.
_GIT_LINE = re.compile(r"[^\n]*\n|[^\n]+")


def id12(memory_id: str) -> str:
    """The 12 hex digits a marker names a memory by."""
    return memory_id.replace("-", "").lower()[:12]


def uuid_prefix(id12_: str) -> str:
    """The text form of a memory id starts with this: "3f2a9c1e7b4d" → "3f2a9c1e-7b4d"."""
    return f"{id12_[:8]}-{id12_[8:12]}"


def marker_for(memory_id: str, sha256: str) -> str:
    """The marker of a memory at a content hash."""
    return f"loom:{id12(memory_id)}.{sha256[:8]}"


def parse_marker(marker: str) -> tuple[str, str]:
    """(id12, sha8) of a marker: "loom:a.b" → ("a", "b")."""
    id_part, _, sha_part = marker.removeprefix("loom:").partition(".")
    return id_part, sha_part


def host_loads(client: str, path: str) -> bool:
    """Whether `client` (`claude-code`, `codex`) loads `path`, a path from the repository
    root, by itself; for any other value (an unknown client) whether either does.
    `claude-code` loads CLAUDE.md and CLAUDE.local.md at any depth (.claude/CLAUDE.md
    included) and .claude/rules/**/*.md; `codex` loads AGENTS.md and AGENTS.override.md
    at any depth."""
    known = HOST_LOADED.get(client)
    patterns = [known] if known is not None else list(HOST_LOADED.values())
    return any(p.match(path) for p in patterns)


def loaded_path(path: str) -> bool:
    """A file Claude Code or Codex loads from the repository by itself (`host_loads` of an
    unknown client). A reviewer may move a line into any of them and tracking follows the
    marker. Which client loads the file is the marker's `loaded_by`, which only the plugin
    can work out from the tree."""
    return host_loads("", path)


# ---- the document


@dataclass(frozen=True, slots=True)
class Doc:
    """An instruction file split into lines. Each line keeps its own line end, so the lines
    a plan does not edit come back byte for byte."""

    bom: bool  # the text started with U+FEFF
    eol: str  # the line end of the lines a plan adds: "\r\n" when most lines end so
    lines: tuple[str, ...]  # without their line ends
    ends: tuple[str, ...]  # each line's end: "\n", "\r\n", or "" for a last line without one
    blocked: frozenset[int]  # indexes inside a setup block, a code fence or a comment block
    generated: frozenset[int]  # indexes inside a generated block: read, never edited
    section: tuple[int, int] | None  # [start, end) of the learned section; start is LEARNED
    generated_start: int | None  # start of the last generated block
    trailing_setup: int | None  # start of a setup block followed only by blank lines

    @property
    def final_eol(self) -> bool:
        """Whether the text ended with a line end."""
        return bool(self.ends) and self.ends[-1] != ""


def parse(text: str) -> Doc:
    """`text` as a `Doc`. Lines split at "\\n" only, as git splits them; a "\\r" before it
    belongs to the line end."""
    bom = text.startswith("﻿")
    lines, ends = _split(text.removeprefix("﻿"))
    eol = "\r\n" if ends.count("\r\n") > ends.count("\n") else "\n"
    blocked, generated, spans = _blocked(lines)
    # A span's start line joins its own set: `generated` for a generated block only.
    copies = [start for start, _ in spans if start in generated]
    return Doc(
        bom=bom,
        eol=eol,
        lines=tuple(lines),
        ends=tuple(ends),
        blocked=frozenset(blocked),
        generated=frozenset(generated),
        section=_learned_section(lines, blocked | generated, spans),
        generated_start=copies[-1] if copies else None,
        trailing_setup=_trailing_setup(lines, [s for s in spans if s[0] not in generated]),
    )


def _split(text: str) -> tuple[list[str], list[str]]:
    lines: list[str] = []
    ends: list[str] = []
    *full, rest = text.split("\n")
    for line in full:
        if line.endswith("\r"):
            lines.append(line[:-1])
            ends.append("\r\n")
        else:
            lines.append(line)
            ends.append("\n")
    if rest:
        lines.append(rest)
        ends.append("")
    return lines, ends


def _blocked(lines: list[str]) -> tuple[set[int], set[int], list[tuple[int, int]]]:
    """The indexes inside a code fence, a setup block or an HTML comment block; the indexes
    inside a generated block, from its header line through its end marker; and each setup
    or generated block's [start, end) span. A comment block starts at a line that begins
    with `<!--` and does not close it, and runs through the next line holding `-->`: Claude
    Code strips such a block, so none of its lines is read. A block's marker line ends a
    comment block left open above it, as the marker's `-->` does for the client, and the
    block then starts at the comment's first line. A generated block's lines are read, its
    fences and comment blocks as anywhere else, but `loom instructions sync` rewrites them
    from their source and reports any other edit. An unterminated block or fence runs to
    the end of the file: Loom never edits a block it did not see closed."""
    blocked: set[int] = set()
    generated: set[int] = set()
    spans: list[tuple[int, int]] = []
    fence = ""
    comment: int | None = None  # the first line of the open comment block
    # The open setup or generated block: its start, its end marker, the set its lines join.
    span: tuple[int, str, set[int]] | None = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if span is not None:
            span[2].add(i)
            if span[1] in line:
                # A fence or comment block the copy left open ends with it.
                spans.append((span[0], i + 1))
                span, fence, comment = None, "", None
                continue
        elif not fence and (SETUP_START in line or stripped.startswith(SYNC_START)):
            # Starting at the open comment keeps a new learned section out of it.
            start = i if comment is None else comment
            end, into = (SETUP_END, blocked) if SETUP_START in line else (SYNC_END, generated)
            into.update(range(start, i + 1))
            if end in line:
                spans.append((start, i + 1))
            else:
                span = (start, end, into)
            comment = None
            continue
        if fence:
            blocked.add(i)
            mark = _FENCE.match(stripped)
            if mark and mark.group(1)[0] == fence[0] and len(mark.group(1)) >= len(fence):
                fence = ""
        elif comment is not None:
            blocked.add(i)
            if "-->" in line:
                comment = None
        elif stripped.startswith("<!--") and "-->" not in stripped[4:]:
            blocked.add(i)
            comment = i
        elif mark := _FENCE.match(stripped):
            blocked.add(i)
            fence = mark.group(1)
    if span is not None:
        spans.append((span[0], len(lines)))
    return blocked, generated, spans


def _learned_section(
    lines: list[str], blocked: set[int], spans: list[tuple[int, int]]
) -> tuple[int, int] | None:
    """[start, end) of the learned section: from the first unblocked LEARNED line to the next
    unblocked `#` or `##` heading, the next setup or generated block, or the end. The first
    non-blank line after LEARNED belongs to it when it is HEADING."""
    start = next(
        (i for i, line in enumerate(lines) if i not in blocked and line.strip() == LEARNED), None
    )
    if start is None:
        return None
    span_starts = {s for s, _ in spans}
    first_text = next((i for i in range(start + 1, len(lines)) if lines[i].strip()), None)
    for i in range(start + 1, len(lines)):
        if i in span_starts:
            return start, i
        if i == first_text and lines[i].strip() == HEADING:
            continue
        if i not in blocked and _SECTION_END.match(lines[i]):
            return start, i
    return start, len(lines)


def _trailing_setup(lines: list[str], setups: list[tuple[int, int]]) -> int | None:
    if not setups:
        return None
    start, end = setups[-1]
    return start if all(not line.strip() for line in lines[end:]) else None


def file_markers(doc: Doc) -> list[tuple[int, str, str]]:
    """(line index, id12, sha8) for each unblocked line that ends with a marker."""
    out = []
    for i, line in enumerate(doc.lines):
        if i not in doc.blocked and (m := _MARKER_AT_END.search(line)):
            out.append((i, m.group(1), m.group(2)))
    return out


def ends_with_marker(line: str) -> bool:
    return _MARKER_AT_END.search(line) is not None


def rule_lines(doc: Doc) -> list[tuple[int, str]]:
    """(index, text) of the lines that may state a rule: unblocked, not blank, not a
    heading, not a comment alone and not LEARNED; the marker and a leading list bullet
    removed."""
    out = []
    for i, line in enumerate(doc.lines):
        stripped = line.strip()
        if (
            i in doc.blocked
            or not stripped
            or _HEADING.match(line)
            or not _COMMENT.sub("", stripped).strip()
        ):
            continue
        text = _BULLET.sub("", MARKER_RE.sub("", stripped).strip())
        if text:
            out.append((i, text))
    return out


# ---- a memory as a rule


def rule_text(value: object) -> tuple[str, TextRefusal]:
    """(text, refusal) for a memory value: a string on one line, its whitespace collapsed
    and a leading list bullet dropped; else ("", reason) with reason "not_text" (not a
    string, or empty), "multi_line", "has_html_comment" or "too_long"."""
    if not isinstance(value, str):
        return "", "not_text"
    non_blank = [line for line in value.splitlines() if line.strip()]
    if len(non_blank) > 1:
        return "", "multi_line"
    text = _BULLET.sub("", collapse_ws(non_blank[0])) if non_blank else ""
    if not text:
        return "", "not_text"
    if "<!--" in text or "-->" in text:
        return "", "has_html_comment"
    if len(text) > MAX_RULE_CHARS:
        return "", "too_long"
    return text, ""


def render(text: str, marker: str) -> str:
    """The file line of a rule."""
    return f"- {text} <!-- {marker} -->"


def rule_tokens(text: str) -> tuple[str, ...]:
    """The words `restates` compares: the conflict rule's canonical form, split."""
    return tuple(canonical(text).split())


def restates(memory_text: str, line_text: str) -> bool:
    """The line already says the memory (`restates_tokens`)."""
    return restates_tokens(rule_tokens(memory_text), rule_tokens(line_text))


def restates_tokens(memory: tuple[str, ...], line: tuple[str, ...]) -> bool:
    """Equal words, or the memory's words as one contiguous run in a line at most twice as
    long whose every other word is in BENIGN. One way only: a line that says less than the
    memory does not state it. Never a ratio: "use npm" and "use pnpm" are different
    rules."""
    if not memory or not line:
        return False
    if memory == line:
        return True
    n = len(memory)
    if n < 2 or len(line) > 2 * n:
        return False
    for i in range(len(line) - n + 1):
        if line[i : i + n] == memory:
            return all(t in BENIGN for t in line[:i] + line[i + n :])
    return False


# ---- which file a client reads


def _has_text(text: str) -> bool:
    """Whether `text` holds anything outside HTML comments."""
    return bool(_COMMENT.sub("", text).strip())


def _imports(text: str, importer: str, target: str) -> bool:
    """Whether a line of `importer` outside a code fence and an HTML comment block (setup
    blocks hold no import) is `@<path>` naming `target`, the path read from the importer's
    folder."""
    lines = text.removeprefix("\ufeff").split("\n")
    blocked, _, _ = _blocked(lines)
    folder = posixpath.dirname(importer)
    for i, line in enumerate(lines):
        if i not in blocked and (m := _IMPORT.match(line.strip())):
            if posixpath.normpath(posixpath.join(folder, m.group(1))) == target:
                return True
    return False


def startup_paths(texts: dict[str, str], client: str, target: str) -> set[str]:
    """The sent files the client loads at session start, with the target. codex: the target
    alone (AGENTS.override.md or AGENTS.md). Others: the target, CLAUDE.md and
    .claude/CLAUDE.md when sent, and AGENTS.md or .claude/AGENTS.md when one of those
    CLAUDE.md files imports it or none of them holds text."""
    paths = {target}
    if client == "codex":
        return paths
    claude = [p for p in CLAUDE_FILES if p in texts]
    paths.update(claude)
    any_text = any(_has_text(texts[p]) for p in claude)
    for agents in AGENTS_FILES:
        if agents in texts and (not any_text or any(_imports(texts[p], p, agents) for p in claude)):
            paths.add(agents)
    return paths


def default_target(texts: dict[str, str], client: str) -> str:
    """The file to edit for a client that names none. codex: AGENTS.override.md when sent,
    else AGENTS.md. Others: the first CLAUDE.md (root, then .claude/) that holds text
    outside HTML comments, or the AGENTS.md it imports; with none, a sent AGENTS.md (root,
    then .claude/); else a sent CLAUDE.md without text; else AGENTS.md, the one file both
    clients read. The plugin's `targetFile` gives the same answers for the same files
    (integrations/claude-code-plugin/tests/fixtures/instruction-targets.json)."""
    if client == "codex":
        return CODEX_OVERRIDE if CODEX_OVERRIDE in texts else "AGENTS.md"
    own = next((p for p in CLAUDE_FILES if p in texts and _has_text(texts[p])), None)
    if own is not None:
        return next((a for a in AGENTS_FILES if _imports(texts[own], own, a)), own)
    sent = [p for p in (*AGENTS_FILES, *CLAUDE_FILES) if p in texts]
    return sent[0] if sent else "AGENTS.md"


# ---- edits


@dataclass(slots=True)
class Edits:
    """What a plan changes in the target, by line index of the text as received."""

    add: list[str] = field(default_factory=list)  # rendered lines for the learned section
    replace: dict[int, str] = field(default_factory=dict)  # index → the new line
    remove: set[int] = field(default_factory=set)
    mark: dict[int, str] = field(default_factory=dict)  # index → the marker to append


@dataclass(frozen=True, slots=True)
class LineEdit:
    """One edit of the text as received; `line` is 1-based. `insert` puts `lines` before
    `line` (one past the last line appends them)."""

    op: Literal["insert", "replace", "remove", "mark"]
    line: int
    lines: tuple[str, ...] = ()
    marker: str = ""


def apply(doc: Doc, edits: Edits) -> tuple[str, list[LineEdit]]:
    """The new text, and the same change as line edits in descending line order, so each
    applied in turn leaves the later ones' line numbers valid. The new text is those edits
    applied (`apply_line_edits`), so the two always agree."""
    line_edits = [LineEdit("replace", i + 1, (text,)) for i, text in edits.replace.items()]
    line_edits += [LineEdit("remove", i + 1) for i in edits.remove]
    line_edits += [LineEdit("mark", i + 1, marker=m) for i, m in edits.mark.items()]
    if edits.add:
        at, block = _insertion(doc, edits.add)
        line_edits.append(LineEdit("insert", at + 1, tuple(block)))
    # At one line, the edit of that line goes before the insert in front of it.
    line_edits.sort(key=lambda e: (-e.line, e.op == "insert"))
    return apply_line_edits(doc, line_edits), line_edits


def _insertion(doc: Doc, adds: list[str]) -> tuple[int, list[str]]:
    """Where the added lines go and the lines to insert there: after the last unblocked
    non-blank line of the learned section; with none, a new section (LEARNED, HEADING, a
    blank line, the rules) before the generated block, wherever it sits, as `loom
    instructions sync` wants no lesson line below its copy, else before a trailing setup
    block, else at the end, set apart by blank lines from the text around it."""
    if doc.section is not None:
        start, end = doc.section
        last = max(i for i in range(start, end) if i not in doc.blocked and doc.lines[i].strip())
        return last + 1, list(adds)
    at = next(
        (i for i in (doc.generated_start, doc.trailing_setup) if i is not None), len(doc.lines)
    )
    block = [LEARNED, HEADING, "", *adds]
    if at > 0 and doc.lines[at - 1].strip():
        block.insert(0, "")
    if at < len(doc.lines):
        block.append("")
    return at, block


def apply_line_edits(doc: Doc, line_edits: list[LineEdit]) -> str:
    """The text with `line_edits` (in descending line order) applied. A replaced or marked
    line keeps its line end; an inserted line takes `doc.eol`. The last line keeps whether
    the text ended with a line end; an empty text gains one. The BOM is kept."""
    rows = [[line, end] for line, end in zip(doc.lines, doc.ends, strict=True)]
    for e in line_edits:
        i = e.line - 1
        if e.op == "replace":
            rows[i][0] = e.lines[0]
        elif e.op == "remove":
            del rows[i]
        elif e.op == "mark":
            rows[i][0] = f"{rows[i][0].rstrip()} <!-- {e.marker} -->"
        else:
            rows[i:i] = [[line, ""] for line in e.lines]
    final_eol = doc.final_eol or not doc.lines
    out = ["﻿"] if doc.bom else []
    for n, (line, end) in enumerate(rows, start=1):
        if n < len(rows) or final_eol:
            end = end or doc.eol
        else:
            end = ""
        out.append(line + end)
    return "".join(out)


def unified_diff(path: str, old: str, new: str, *, new_file: bool = False) -> str:
    """A unified diff `git apply` reads with -p1, "" when the texts are equal: a
    `diff --git` header ("new file mode 100644" and /dev/null for a new file), three lines
    of context, and "\\ No newline at end of file" after a line without a line end."""
    if old == new:
        return ""
    hunks = difflib.unified_diff(
        _GIT_LINE.findall(old),
        _GIT_LINE.findall(new),
        fromfile="/dev/null" if new_file else f"a/{path}",
        tofile=f"b/{path}",
        n=3,
    )
    out = [f"diff --git a/{path} b/{path}\n"]
    if new_file:
        out.append("new file mode 100644\n")
    for line in hunks:
        out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)
