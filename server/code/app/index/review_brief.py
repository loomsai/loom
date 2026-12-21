"""A merged PR's review brief: every section a senior reviewer checks before reading the
diff, assembled ONCE from the code plane's own ops and stored as canonical JSON in
`loom.code_review_briefs`, keyed (org, namespace, pr_number, merge_sha).
`code.review_brief` is a point read of that row; a miss builds the brief on demand and
stores it; the ingest step that writes the PR's context pack builds it for every newly
merged PR.

The brief extends the pack, it does not replace it: same trigger (a merge
subject naming `#N`), same inputs (the PR's changed paths, the diff on the
mirror, the namespace head), the same QA gating (a restricted tracker namespace
never feeds a row cached under a code namespace). The pack is prose for a
model; the brief is the same ground as sectioned facts, each with a
verdict — the measured rule on the consumer side is "facts as decisions,
not lead lists", so a section says `uncovered` / `randomized` /
`regressions` / `test_only` and shows the rows behind it, never a list of
things to go and look at.

Sections, each `{status, verdict, epistemic, causes, rows, rows_total,
tokens, truncated}`:

- `paths` — the class of every changed path and whether
                the change is test-only;
- `symbols`   — the definitions the hunks touch, read one per changed file
                before a second, each file's most-called first, with hop-1 call
                sites and weekly fan-in; the ones past `MAX_SYMBOL_ROWS` are named
                by file in `not_read`, stored as the payload's `symbols_not_read`
                and served in the section; the wiring the PR adds that nothing but a
                registry or its own class reaches (`WIRING_KINDS`) is a count per
                kind in `collapsed`, not a row, and is claimed like any other row;
- `tests`     — the first tests code.test_gate lists for the diff, one per test
                with the reason it is there and how many were left out; a coverage
                claim per touched definition and setting, with the claim's strongest
                evidence tier and only the tests of that tier; and the test file this
                PR's fingerprint belongs in;
- `settings`  — the facts of every setting the diff declares, changes in the
                history file or uses in a new stateless test;
- `history`   — each touched definition's regression record;
- `blame`     — the merged PRs that last touched the lines this PR deleted
                at the parent of the merge commit;
- `qa`        — the tracker record at the PR and its symbols, when bound;
- `risk`      — two calibrated priors: `jit_risk`, the per-repository
                logistic calibration of lines added, files changed and the
                author's revert prior, and `author_revert_prior` itself, both
                scored from the fit the weekly pass stored; ranking signals,
                never a gate, so no `decisions` bit reads them;
- `do_not_flag` — reserved; always `not_built`;
- `rationale` — the design decisions and constraints of the repository's trunk code
                namespace whose files or code links touch the PR's files, each with a
                token check against the diff; read on every call and never stored
                (`rationale_section`).

Tiers select sections; a positive request budget trims the largest section first, by
whole rows; the symbols section drops `not_read`'s names first, counts each row it trims
in its file's `not_read` count, and drops the counts last (`apply_budget`). A trimmed
section keeps its verdict and says `truncated`. The read answers with one `verdict`
before any section (`brief_verdict`), from the whole brief.

Pure helpers (diff parsing, section verdicts, tiering, canonical JSON) are
module functions; the reads go through the caller's `call(op, body)` — the op
handlers themselves, injected by the handler and the ingest worker
(`server.code.app.review_brief.call_code_op`) — so the brief is
byte-for-byte what a consumer would have assembled from the ops, and a stub
`call` tests the assembly offline.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from server.code.domain.anchor import bare_name, mentions
from server.code.domain.index.coverage_claim import COVERED_BY, PR_COOCCURRENCE
from server.code.domain.index.epistemic import CAUSE_NEW_SIDE_UNREAD, CAUSE_UNMAPPED
from server.code.domain.index.verdicts import ABSTAIN_VERDICTS, VERDICT_NO_SEEDS_IN_HUNKS
from server.code.domain.lines_since import Hunk, HunkIndex
from server.memory.domain import code_change
from server.memory.domain.decision_schema import CONSTRAINT_TAG

logger = logging.getLogger(__name__)

# The version of the rules a brief is built and answered by. Bump it in the change that
# alters what a build stores (a section, a row field, a cap, a cause) or what
# `brief_verdict` answers over a stored brief: a read of a brief stored at a lower version
# builds it again (`server.code.app.review_brief._rebuild`). The previous release answers
# a brief of this version by its own rules, so a new cause ships its reading there first
# (rolling-upgrades rule 103).
PAYLOAD_VERSION = 7

SECTION_ORDER: tuple[str, ...] = (
    "paths",
    "symbols",
    "tests",
    "settings",
    "history",
    "blame",
    "tracker",
    "risk",
    "do_not_flag",
)
# A section each read computes and no build stores: the decisions it lists change after
# the merge, and a stored copy would serve them as they were.
RATIONALE = "rationale"
SERVED_ORDER: tuple[str, ...] = (*SECTION_ORDER, RATIONALE)
TIERS: dict[str, tuple[str, ...]] = {
    "trivial": ("paths", "symbols", "do_not_flag"),
    "standard": (
        "paths",
        "symbols",
        "tests",
        "settings",
        "history",
        "risk",
        "do_not_flag",
        RATIONALE,
    ),
    "full": SERVED_ORDER,
}
# Sections a stored payload may lack (built before the section existed, or never stored):
# a read serves them only from a payload that has them, or when asked for by name.
OPTIONAL_SECTIONS: tuple[str, ...] = ("risk", RATIONALE)
DEFAULT_TIER = "standard"

# Section statuses.
SERVED = "served"  # rows present
EMPTY = "empty"  # built; nothing to say (e.g. no setting touched)
NOT_BUILT = "not_built"  # a reserved section (do_not_flag)
FAILED = "failed"  # the op raised; the brief fails open to absence
NOT_BOUND = "not_bound"  # qa: no tracker namespace bound to this code namespace
RESTRICTED = "restricted"  # qa: bound namespace is restricted; never cached here

# Per-PR read caps: the brief is built once, but on the ingest path it sits
# between a merge and the watermark advance, so every fan-out is bounded.
MAX_COVERAGE_SYMBOLS = 6
MAX_HISTORY_SYMBOLS = 6
MAX_SETTINGS = 8
MAX_COVERAGE_SETTINGS = 4
MAX_BLAME_RANGES = 5
MAX_DIFF_CHARS = 200_000  # CodeImpactInput.diff's and CodeTestGateInput.diff's cap
# The changed files the brief's impact and test-gate reads seed from.
# not a setting: CodeImpactInput.files' and CodeTestGateInput.files' max_length
SEED_FILES = 50
# The touched definitions the symbols section reads, one per file before a second.
# not a setting: it bounds a stored row list
MAX_SYMBOL_ROWS = 50
# The rows of code.test_gate the tests to run first are picked from.
# not a setting: CodeTestGateInput.limit's maximum
GATE_ROWS = 200
# The paths section stores the first this many changed paths as rows (impact's
# `paths_seen` cut); `rows_total` counts them all, and its verdict and causes read all.
# not a setting: it bounds a stored row list
PATHS_ROWS = 200
MAX_BLAME_RANGE_LINES = 400  # code.blame_range's own cap

CallOp = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

_SETTINGS_FILES = (
    "src/Core/Settings.cpp",
    "src/Storages/MergeTree/MergeTreeSettings.cpp",
    "src/Core/ServerSettings.cpp",
    "src/Core/FormatFactorySettings.h",
)
_HISTORY_FILE = "src/Core/SettingsChangesHistory.cpp"
_STATELESS = "tests/queries/0_stateless/"
# Each starts a word and reads it once (a prefixed `M_DECLARE` included), so a run of
# macro names is searched once, not from each.
_DECL_RE = re.compile(r"(?<!\w)(?>\w*DECLARE)\w*+\(\s*\w+\s*,\s*([a-z][a-z0-9_]{2,80})\s*,")
_OBSOLETE_RE = re.compile(
    r"(?<!\w)(?>\w*MAKE_OBSOLETE)\w*+\(\s*\w+\s*,\s*\w+\s*,\s*([a-z][a-z0-9_]{2,80})\s*,"
)
_HISTORY_RE = re.compile(r'\{\s*"([a-z][a-z0-9_]{2,80})"\s*,')
_TEST_SET_RE = re.compile(r"(?i)\b(?:SET|SETTINGS)\s+([a-z][a-z0-9_]{2,80})\s*=")
_TEST_SET_MORE_RE = re.compile(r",\s*([a-z][a-z0-9_]{2,80})\s*=")


# ---------------------------------------------------------------------------
# Pure: diff parsing
# ---------------------------------------------------------------------------


@dataclass
class DiffFacts:
    """What the brief reads off the unified diff: the paths (the new side's, the old
    side's for a file the diff deletes), the old-side ranges of the lines it deletes per
    path (blame reads them at the parent), the new-side runs of lines it adds where it
    deletes none (`_Insertions`: a definition inside one is one the PR adds, not one it
    changes), and the setting names it declares, changes or uses, with the class of the
    evidence."""

    paths: list[str] = field(default_factory=list)
    deleted: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    added: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    settings: list[tuple[str, str]] = field(default_factory=list)  # (name, source)


_HUNK_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)")
# What may follow a hunk whose counted lines ran out (`--- ` starts the next file of a
# plain `diff -u` with no `diff` lines).
_AFTER_HUNK = ("diff ", "@@", "--- ")


@dataclass
class _Cursor:
    """A walk of a diff: the lines its hunks add, whether a hunk's header miscounted its
    lines, and what is left of the hunk it is in."""

    added: list[str] = field(default_factory=list)
    malformed: bool = False
    old_left: int = 0
    new_left: int = 0
    ended: bool = False  # a hunk's counts just ran out

    def in_hunk(self) -> bool:
        return self.old_left > 0 or self.new_left > 0


def _walk_hunks(diff: str) -> _Cursor:
    """The token check's walker, strict on purpose: a check must never say `clear` on a
    diff it cannot read, so anything odd marks the diff malformed. `parse_diff` stays
    lenient on purpose: the brief's facts read what they can of any diff.

    Walk `diff` hunk by hunk, counting each hunk's lines off its `@@ -a,b +c,d @@`
    header, so a file header (with or without `a/` and `b/`) is never read as a line and
    a line that looks like one (`--- x` removing a SQL comment) is. Lines split on `\\n`
    only. `malformed` when a header miscounts: lines go on after its counts ran out, or
    the next file starts, or the diff ends, before they did."""
    cur = _Cursor()
    lines = diff.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # the newline that ends the last line
    for line in lines:
        if cur.in_hunk() and _hunk_line(cur, line):
            continue
        _between_hunks(cur, line)
    if cur.in_hunk():
        cur.malformed = True  # the diff ended inside a hunk
    return cur


def _hunk_line(cur: _Cursor, line: str) -> bool:
    """Read one line inside a hunk; False when it ends the hunk early (the next file
    starts, or a line no hunk can hold), so the caller reads it as a header."""
    if line.startswith("\\"):
        return True  # "\ No newline at end of file"
    marker = line[:1] or " "
    if marker not in "+- ":  # `diff --git` of the next file among them
        cur.malformed = True
        cur.old_left = cur.new_left = 0
        return False
    if marker == "+":
        cur.added.append(line[1:])
    if marker != "+":
        cur.old_left -= 1
    if marker != "-":
        cur.new_left -= 1
    if cur.old_left < 0 or cur.new_left < 0:
        cur.malformed = True
    cur.ended = not cur.in_hunk()
    return True


def _between_hunks(cur: _Cursor, line: str) -> None:
    """Read one line outside a hunk: a hunk header starts one; file headers and the rest
    are passed over."""
    if cur.ended and line.startswith("\\"):
        return  # "\ No newline at end of file" after the hunk's last line
    if cur.ended and not line.startswith(_AFTER_HUNK):
        cur.malformed = True  # lines go on after the counts ran out
    cur.ended = False
    if line.startswith("@@"):
        m = _HUNK_HEADER.match(line)
        if m is None:
            cur.malformed = True
            return
        cur.old_left = int(m.group(2) if m.group(2) is not None else 1)
        cur.new_left = int(m.group(4) if m.group(4) is not None else 1)
        cur.ended = not cur.in_hunk()


@dataclass
class _Insertions:
    """The `+` lines of the change block being read (the `-` and `+` lines between two
    context lines), kept in `runs` only when the block deletes nothing: a block that
    deletes a line and adds one changed it."""

    runs: dict[str, list[tuple[int, int]]]
    path: str = ""
    lines: list[int] = field(default_factory=list)
    deletes: bool = False

    def end(self) -> None:
        if self.lines and self.path and not self.deletes:
            self.runs.setdefault(self.path, []).append((self.lines[0], self.lines[-1]))
        self.lines, self.deletes = [], False


def _side_path(header: str, prefix: str) -> str:
    """The path a `--- a/x` or `+++ b/x` header names; '' for `/dev/null`."""
    p = header[4:].strip()
    return "" if p == "/dev/null" else (p[len(prefix) :] if p.startswith(prefix) else p)


_INDEX_LINE = re.compile(r"index ([0-9a-f]+)\.\.[0-9a-f]+(?: \d+)?$")


def _git_header_paths(line: str) -> tuple[str, str]:
    """(old, new) from a `diff --git a/x b/y` line when the two halves can be told
    apart: the same path twice (a mode change), else ('', '')."""
    rest = line[len("diff --git a/") :]
    half = (len(rest) - len(" b/")) // 2
    if rest[half : half + 3] == " b/" and rest[:half] == rest[half + 3 :]:
        return rest[:half], rest[:half]
    return "", ""


def old_blobs(diff: str) -> dict[str, tuple[str, bool]]:
    """{path: (the blob its old side had, whether the file arrives at that path)} for
    each file of a git diff, under its old and its new path: the blob from the `index
    <old>..<new>` line, all zeros for a file the diff adds, and '' for a file git names
    with no `index` line and no hunk (a rename, a copy or a mode change that leaves the
    text as it was). A file arrives at the path of an add (its blob all zeros) and at
    the new path of a rename or a copy. A file with hunks and no `index` line, as in a
    diff not made by git, is absent, and so is a path two sections own (a series of
    patches) or a section with no `diff --git` header names, whatever another section
    says of it."""
    out: dict[str, tuple[str, bool]] = {}
    owned: set[str] = set()
    unplaced: set[str] = set()
    old = new = blob = ""
    open_ = False

    def close() -> None:
        # a section owns its new path (its old one when it deletes the file); a copy's
        # or rename's other path holds only when no section of its own names it
        if not open_ or not (old or new):
            return
        path = new or old
        if path in owned:
            unplaced.add(path)
        owned.add(path)
        added = bool(blob) and not blob.strip("0")
        out[path] = (blob, (bool(new) and new != old) or added)
        if old and new and old != new:
            out.setdefault(old, (blob, False))

    lines = [x.removesuffix("\r") for x in diff.split("\n")]
    for previous, line in zip(["", *lines], lines, strict=False):
        if line.startswith("diff --git "):
            close()
            old, new = _git_header_paths(line)
            blob, open_ = "", True
        elif not open_:
            # a section with no git header names no blob, whatever path it shares
            if line.startswith("+++ ") and previous.startswith("--- "):
                unplaced |= {_side_path(previous, "a/"), _side_path(line, "b/")} - {""}
        elif line.startswith("@@") or line.startswith("Binary files "):
            if blob:  # text to place needs the blob it is placed against
                close()
            else:
                unplaced |= {old, new} - {""}
            open_ = False
        elif line.startswith(("rename from ", "copy from ")):
            old = line.split(" from ", 1)[1]
        elif line.startswith(("rename to ", "copy to ")):
            new = line.split(" to ", 1)[1]
        elif m := _INDEX_LINE.match(line):
            blob = m.group(1)
        elif line.startswith("--- "):
            old = _side_path(line, "a/")
        elif line.startswith("+++ "):
            new = _side_path(line, "b/")
    close()
    return {p: b for p, b in out.items() if p not in unplaced}


def parse_diff(diff: str) -> DiffFacts:
    """One pass over the unified diff. Deleted lines are tracked by their
    OLD-side number through each hunk (`-` lines advance the old cursor,
    context lines too, `+` lines do not) and folded into runs, so the blame
    section reads exactly what the PR removed — the lines to blame — not the
    hunk's span with its context."""
    facts = DiffFacts()
    old_path = new_path = ""
    old_cursor = new_cursor = 0
    in_hunk = False
    seen_settings: dict[str, str] = {}
    inserted = _Insertions(facts.added)
    for line in diff.split("\n"):
        line = line.removesuffix("\r")  # a form feed in a line is no line break
        if not line.startswith(("+", "-", "\\")) or line.startswith(("+++ ", "--- ")):
            inserted.end()  # a context line or a header ends the change block
        if line.startswith(("diff --git ", "--- ", "+++ ")):
            in_hunk = False
            if line.startswith("--- "):
                old_path = _side_path(line, "a/")
            elif line.startswith("+++ "):
                new_path = _side_path(line, "b/")
                changed = new_path or old_path
                if changed and changed not in facts.paths:
                    facts.paths.append(changed)
            continue
        if line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,\d+)? @@", line)
            in_hunk = bool(m)
            old_cursor = int(m.group(1)) if m else 0
            new_cursor = int(m.group(3)) if m else 0
            continue
        if not in_hunk:
            continue
        if line.startswith("\\"):
            continue  # "\ No newline at end of file"
        marker = line[:1]
        if marker == " " or line == "":
            old_cursor += 1
            new_cursor += 1
            continue
        if marker == "-":
            if old_path:
                _add_deleted(facts.deleted.setdefault(old_path, []), old_cursor)
            inserted.deletes = True
            old_cursor += 1
        elif marker == "+":
            inserted.path = new_path
            inserted.lines.append(new_cursor)
            new_cursor += 1
        else:
            continue
        for name, source in _setting_names(line[1:], marker=marker, path=new_path or old_path):
            seen_settings.setdefault(name, source)
    inserted.end()
    facts.settings = list(seen_settings.items())
    return facts


def reversed_diff(diff: str) -> str:
    """`diff` read from its new side to its old one: each `+` line a `-` line and back,
    each hunk's ranges swapped, both file headers naming the file, and the `-` lines of a
    block that replaces lines ahead of its `+` lines, as git writes them. A merged PR's
    diff reversed has the merge commit, which the index holds, as its old side: its added
    and changed lines fall on the definitions the index holds there, and the lines it
    removed are inserted where they were. Hunks are walked as `_walk_hunks` walks them, so
    a body line that looks like a header (`--- x` removing a SQL comment) stays one, and a
    "\\ No newline at end of file" stays after its line."""
    out: list[str] = []
    old = last = ""
    # The block's lines by their marker in `diff`; `+` lines are written first, flipped
    block: dict[str, list[str]] = {"+": [], "-": []}
    cur = _Cursor()
    for line in diff.split("\n"):
        if line.startswith("\\") and last:
            block[last].append(line)
            continue
        body = cur.in_hunk() and _hunk_line(cur, line)
        if body and line[:1] in ("+", "-"):
            last = line[0]
            block[last].append(("-" if last == "+" else "+") + line[1:])
            continue
        out += block["+"] + block["-"]
        block, last = {"+": [], "-": []}, ""
        m = None if body else _HUNK_HEADER.match(line)
        if not body:
            _between_hunks(cur, line)
        if m:
            new_range = m.group(3) + (f",{m.group(4)}" if m.group(4) is not None else "")
            old_range = m.group(1) + (f",{m.group(2)}" if m.group(2) is not None else "")
            out.append(f"@@ -{new_range} +{old_range} @@{m.group(5)}")
        elif not body and line.startswith("--- "):
            old = line
        elif not body and line.startswith("+++ "):
            path = _side_path(line, "b/") or _side_path(old, "a/")
            out += [f"--- a/{path}", f"+++ b/{path}"]
        else:
            out.append(line)
    return "\n".join(out + block["+"] + block["-"])


@dataclass
class _DiffHunk:
    """A hunk header of the diff `placed_old_side` places: its line index in the output
    (None when its file is not in `since`), its file, the header and the markers of its
    first and last body lines."""

    at: int | None
    path: str
    header: re.Match[str]
    first: str = ""
    last: str = ""


def placed_old_side(diff: str, since: dict[str, list[Hunk]]) -> tuple[str, set[str]]:
    """(`diff` with the old side of each hunk of a file in `since` moved to where its lines
    are at a later commit, the files of `since` that cannot be placed so). `since` holds a
    file's `-U0` hunks from the diff's old side to that later commit. A hunk is placed when
    the later commit changed none of its old lines, context lines included, and inserted no
    line between two of them, nor next to lines it adds before its first old line or after
    its last (`HunkIndex.moved_start`); a file with a hunk that is not keeps its line
    numbers, as does one of `since` the diff names by no header (a path git quotes). Other
    files pass unchanged."""
    out: list[str] = []
    hunks: list[_DiffHunk] = []
    seen: set[str] = set()
    old = path = ""
    cur = _Cursor()
    for line in diff.split("\n"):
        out.append(line)
        if cur.in_hunk() and _hunk_line(cur, line):
            if hunks and hunks[-1].at is not None and not line.startswith("\\"):
                mark = line[:1] or " "
                hunks[-1].first = hunks[-1].first or mark
                hunks[-1].last = mark
            continue
        _between_hunks(cur, line)
        m = _HUNK_HEADER.match(line)
        if line.startswith("diff "):
            old = path = ""
        elif line.startswith("--- "):
            old = line
        elif line.startswith("+++ "):
            path = _side_path(line, "b/") or _side_path(old, "a/")
            seen.add(path)
        elif m:
            hunks.append(_DiffHunk(len(out) - 1 if path in since else None, path, m))
    indexed = {p: HunkIndex(h) for p, h in since.items()}
    unplaced = since.keys() - seen
    moved: list[tuple[int, str, str]] = []  # (line index, path, the header placed)
    for h in hunks:
        if h.at is None or h.path in unplaced:
            continue
        count = int(h.header.group(2) or 1)
        start = indexed[h.path].moved_start(
            int(h.header.group(1)), count, before=h.first == "+", after=h.last == "+"
        )
        if start is None:
            unplaced.add(h.path)
            continue
        old_count, new_count = h.header.group(2), h.header.group(4)
        old_len = f",{old_count}" if old_count is not None else ""
        new_len = f",{new_count}" if new_count is not None else ""
        header = f"@@ -{start}{old_len} +{h.header.group(3)}{new_len} @@{h.header.group(5)}"
        moved.append((h.at, h.path, header))
    # a file is placed whole or not at all
    for i, p, header in moved:
        if p not in unplaced:
            out[i] = header
    return "\n".join(out), unplaced


def placed_runs(
    runs: dict[str, list[tuple[int, int]]], since: dict[str, list[Hunk]]
) -> dict[str, list[tuple[int, int]]]:
    """`DiffFacts.added` with the runs of each file in `since` moved as `placed_old_side`
    moves its hunks. `since` holds only the files `placed_old_side` placed: a run lies
    inside a placed hunk, so both its ends move by the same lines."""
    out = dict(runs)
    for p, hunks in since.items():
        if p in runs:
            s = HunkIndex(hunks)
            out[p] = [(s.line(a), s.line(b)) for a, b in runs[p]]
    return out


def _setting_names(body: str, *, marker: str, path: str) -> list[tuple[str, str]]:
    """The setting names one changed line names, with the class of the
    evidence: `declared` / `obsoleted` in a settings-defining file, `history`
    in the changes-history file, `test_uses` for a `SET a = …, b = …` or
    `SETTINGS a = …` an ADDED stateless-test line carries."""
    names: list[tuple[str, str]] = []
    if path in _SETTINGS_FILES:
        names += [(n, "declared") for n in _DECL_RE.findall(body)]
        names += [(n, "obsoleted") for n in _OBSOLETE_RE.findall(body)]
    elif path == _HISTORY_FILE:
        names += [(n, "history") for n in _HISTORY_RE.findall(body)]
    elif marker == "+" and path.startswith(_STATELESS) and path.endswith((".sql", ".sh")):
        for m in _TEST_SET_RE.finditer(body):
            names.append((m.group(1), "test_uses"))
            tail = body[m.end() :].split(";")[0]
            names += [(n, "test_uses") for n in _TEST_SET_MORE_RE.findall(tail)]
    return names


def _add_deleted(runs: list[tuple[int, int]], line_no: int) -> None:
    """Fold a deleted line into the last run when it continues it (a gap of
    one context line still counts as the same hunk of removal)."""
    if runs and line_no <= runs[-1][1] + 2:
        runs[-1] = (runs[-1][0], max(runs[-1][1], line_no))
    else:
        runs.append((line_no, line_no))


def deleted_ranges(
    facts: DiffFacts,
    *,
    src_only: Callable[[str], bool],
    cap: int = MAX_BLAME_RANGES,
) -> list[tuple[str, int, int]]:
    """The old-side deleted ranges worth blaming: source paths only, each
    range clamped to blame's line cap, largest first, at most `cap`. The
    deleted lines are what blame reads — what the fix replaced."""
    out: list[tuple[str, int, int]] = []
    for path, ranges in facts.deleted.items():
        if not src_only(path):
            continue
        for start, end in ranges:
            end = min(end, start + MAX_BLAME_RANGE_LINES - 1)
            out.append((path, start, end))
    out.sort(key=lambda r: (-(r[2] - r[1] + 1), r[0], r[1]))
    return out[:cap]


def source_stems(paths: list[str]) -> list[str]:
    """Bare file stems of the non-test source paths, for the test-home
    fingerprint (`MergeTreeData` from src/Storages/MergeTree/MergeTreeData.cpp)."""
    from server.code.domain.index.test_gate import is_test_path

    stems: list[str] = []
    for p in paths:
        if is_test_path(p) or not p.startswith(("src/", "base/", "programs/")):
            continue
        stem = p.rsplit("/", 1)[-1].split(".", 1)[0]
        if stem and stem not in stems:
            stems.append(stem)
    return stems


# ---------------------------------------------------------------------------
# Pure: sections, tokens, tiers
# ---------------------------------------------------------------------------


def canonical(value: Any) -> str:
    """Byte-stable JSON: sorted keys, no whitespace, UTF-8 as is."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def estimate_tokens(value: Any) -> int:
    from server.code.domain.units import estimate_tokens as _est

    return _est(canonical(value))


def section(
    status: str,
    *,
    verdict: str = "",
    epistemic: str = "",
    causes: list[str] | None = None,
    rows: list[dict[str, Any]] | None = None,
    note: str = "",
    failed: list[str] | None = None,
) -> dict[str, Any]:
    """One section. `failed` names the reads of it that raised (`failure_cause`), or the
    PR's diff when the brief needed it and did not read it, so the brief is not of its
    change; they are among its `causes` too unless no verdict rests on the read
    (`code.test_home`, `code.test_gate`). The key rides only when there are any."""
    rows = rows or []
    out: dict[str, Any] = {
        "status": status if rows or status != SERVED else EMPTY,
        "verdict": verdict,
        "epistemic": epistemic,
        "causes": list(causes or []),
        "rows": rows,
        "rows_total": len(rows),
        "tokens": estimate_tokens(rows),
        "truncated": False,
    }
    if note:
        out["note"] = note
    if failed:
        out["failed"] = list(failed)
    return out


def failure_cause(op: str, exc: BaseException) -> str:
    """The cause a section names for a read that raised: `<op>:<exception class>`."""
    return f"{op}:{type(exc).__name__}"


def refused(exc: BaseException) -> bool:
    """Whether a read raised because its request is invalid, as it will on every build (a
    compiler-tier name past an op's 300-character field): the subject is left out as a
    cap is, and the brief is stored, where a read that failed is not."""
    from pydantic import ValidationError as PydanticValidationError

    from server.core.errors import ValidationError

    return isinstance(exc, PydanticValidationError | ValidationError)


def failed_reads(sections: dict[str, dict[str, Any]]) -> list[str]:
    """`<section>:<read>` for each of the brief's sections' `failed` reads (`section`). A
    brief with any is served and not stored, so the next read builds it again."""
    return [
        f"{name}:{c}" for name, sec in sections.items() for c in (sec or {}).get("failed") or []
    ]


def failed_section(op: str, exc: BaseException) -> dict[str, Any]:
    return failed_of([failure_cause(op, exc)])


def failed_of(causes: list[str]) -> dict[str, Any]:
    """A section that rests on reads that failed, `causes`, and serves nothing else."""
    return section(FAILED, verdict="unknown", causes=causes, failed=causes)


def tier_sections(
    tier: str,
    requested: list[str],
    *,
    present: set[str] | None = None,
) -> list[str]:
    """The sections a read serves: the tier's set, narrowed to `requested`
    when given (unknown names ignored), in SERVED_ORDER. An optional
    section (`risk`, `rationale`) is served from a payload that has it, or when
    asked for by name — never as a placeholder on a brief built before it existed."""
    allowed = set(TIERS.get(tier, TIERS[DEFAULT_TIER]))
    if requested:
        allowed &= {s for s in requested if s in SERVED_ORDER}
    else:
        for opt in OPTIONAL_SECTIONS:
            if present is not None and opt not in present:
                allowed.discard(opt)
    return [s for s in SERVED_ORDER if s in allowed]


def apply_budget(
    sections: dict[str, dict[str, Any]],
    names: list[str],
    budget: int,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Trim whole rows, largest section first, until the served sections fit
    the budget. Every section keeps its verdict (and `rows_total`); a
    trimmed one says `truncated`. In the symbols section each `not_read` group, last
    first, drops its `definitions` and keeps its count; then each row, last first, adds
    one to its file's count, so every file stays named until the counts go, last first.
    Deterministic: ties break on the order of `names` (SERVED_ORDER)."""
    out: dict[str, dict[str, Any]] = {}
    for n in names:
        sec = sections.get(n) or section(
            NOT_BUILT,
            verdict="",
            note="the build had no such section",
        )
        out[n] = {**sec, "rows": list(sec.get("rows") or [])}
        if NOT_READ in sec:
            # copies: the budget edits the groups
            out[n][NOT_READ] = [dict(g) for g in sec[NOT_READ]]
        out[n]["tokens"] = _served_tokens(out[n])
    # the symbols section's stored groups: the counts of trimmed rows go after them
    stored_groups = len(sections.get("symbols", {}).get(NOT_READ) or [])
    total = sum(int(s["tokens"]) for s in out.values())
    while budget and total > budget:
        biggest = max(
            (n for n in names if out[n]["rows"] or out[n].get(NOT_READ)),
            key=lambda n: (int(out[n]["tokens"]), -names.index(n)),
            default=None,
        )
        if biggest is None:
            break
        sec = out[biggest]
        groups = sec.get(NOT_READ) or []
        named = [g for g in groups if "definitions" in g]
        if named:
            del named[-1]["definitions"]
        elif sec["rows"]:
            row = sec["rows"].pop()
            if biggest == "symbols":
                _count_left_out(sec, row["path"], stored_groups)
        else:
            groups.pop()
            if not groups:
                # no empty list: the cause and `truncated` still say what is left out
                del sec[NOT_READ]
        sec["truncated"] = True
        sec["tokens"] = _served_tokens(sec)
        total = sum(int(s["tokens"]) for s in out.values())
    return out, total


def _count_left_out(sec: dict[str, Any], path: str, at: int) -> None:
    """Counts one more definition of `path` in the section's `not_read`. A file not
    counted yet goes in at `at`, after the stored groups, so the files of the rows
    trimmed keep the rows' order and the last row's file is the first count dropped."""
    groups = sec.setdefault(NOT_READ, [])
    for g in groups:
        if g["path"] == path:
            g["definitions_left_out"] += 1
            return
    groups.insert(at, {"path": path, "definitions_left_out": 1})


def _served_tokens(sec: dict[str, Any]) -> int:
    """The tokens of a section's rows and its `not_read`."""
    return estimate_tokens(sec["rows"]) + estimate_tokens(sec.get(NOT_READ) or [])


def decisions_of(sections: dict[str, dict[str, Any]]) -> dict[str, bool]:
    """The one-bit answers a consumer routes on, read off the sections'
    verdicts — never off their rows, so a trimmed brief carries the same
    decisions as the full one."""
    v = {n: str((sections.get(n) or {}).get("verdict") or "") for n in SECTION_ORDER}
    # `risk` is a ranking signal, never a gate — no bit reads it
    out = {
        "test_only": v["paths"] == "test_only",
        "symbol_with_regressions": v["history"] == "regressions",
        "uncovered_symbol": v["tests"] == "uncovered",
        "randomized_setting": v["settings"] == "randomized",
        "deleted_lines_blamed": v["blame"] == "candidates",
    }
    return out


# The brief's one answer, in the order `brief_verdict` tries them.
BriefVerdict = Literal[
    "gaps", "no_source_change", "nothing_to_check", "covered_no_gaps", "unsettled"
]
BRIEF_VERDICTS: tuple[BriefVerdict, ...] = get_args(BriefVerdict)
# The causes a build adds when a fan-out cap, or a request the op refuses (`refused`),
# left subjects out: `not_claimed:<n>` on `tests` (touched definitions and settings no
# coverage claim was read for), `not_read:<n>` on `symbols` (touched definitions it did
# not read, named in the section's `not_read` unless impact's list left them out),
# `history`, `settings` and `blame`.
NOT_CLAIMED = "not_claimed"
NOT_READ = "not_read"
# The payload key of the symbols section's `not_read`, served in the section.
SYMBOLS_NOT_READ = "symbols_not_read"
# Symbols causes for lines mapped onto no row at their commit: changed source files that
# differ between the commit the diff's old side is and the one the index rows are at, and
# whose lines `placed_old_side` does not place there (`drifted:<n>`), changed source files
# the index holds no row of (`ungraphed:<n>`), and changed files whose row records an index
# error, whose symbol rows are an older commit's or none (`index_error:<n>`)
DRIFTED = "drifted"
UNGRAPHED = "ungraphed"
INDEX_ERROR = "index_error"
# Set on a brief the build would not store: a read failed or fell back, or a later read may
# build it differently. Never in a stored row, since such a brief is not stored.
HELD_BACK = "held_back"
# Why a brief of a posted post-image has no diff.
NO_DIFF_POSTED = "no pr_diff posted"
# A history or settings row that did not decide (`unknown:<n>`)
UNDECIDED = "unknown"
# The tests cause the verdict adds when it reads the brief, for `covered_by` claims whose
# strongest evidence is a test file that changed with the source (`cooccurrence_only:<n>`)
COOCCURRENCE_ONLY = "cooccurrence_only"
# Section verdicts that leave nothing open.
_SETTLED_HISTORY = frozenset({"clean", "file_fixes", "no_symbols"})
_SETTLED_SETTINGS = frozenset({"none", "known", "not_a_setting"})
_SETTLED_RATIONALE = frozenset({"clear", "none"})
# A symbols verdict under which the brief cannot say which functions the PR touched: the
# section failed (`unknown`) or the index could not answer.
_UNREAD_SYMBOLS = frozenset({"unknown", *ABSTAIN_VERDICTS})


def brief_verdict(
    sections: dict[str, dict[str, Any]],
    *,
    overlay_note: str = "",
    version: int = PAYLOAD_VERSION,
) -> tuple[BriefVerdict, list[str]]:
    """(verdict, causes) of a brief over every section it holds, served or not, in order:

    - `gaps`: a touched definition or setting is uncovered, a touched definition has a
      regression record, a setting CI randomizes, or a design decision to read against
      the diff (`rationale` says `check`); the causes name each, as the `decisions`
      key that holds it or `rationale_check`, then what the brief did not read in full,
      as the first `unsettled` below names it, then the causes of `tests` (with
      `tests:cooccurrence_only:<n>`), `history` and `settings`;
    - `unsettled`, when what the brief is of was not read in full: no changed path
      (`paths:no_paths`), an unread diff (`paths:diff_unread`) or one git read with no line
      of the changed files (`paths:diff_empty`), a symbols read that could not answer
      (`symbols:<verdict>`, with `symbols:<op>:<error>` when it raised) or was cut
      (`symbols:not_read:<n>`), a changed source line in no function and placed on no
      definition (`symbols:unmapped_changes`), a changed source file whose new side was not
      read to place the lines the diff adds (`symbols:new_side_unread`), whose lines are
      mapped onto rows of another commit (`symbols:drifted:<n>`) or that has no row
      (`symbols:ungraphed:<n>`), a changed file whose row records an index error
      (`symbols:index_error:<n>`), an open PR's overlay that was off (`overlay:<reason>`) or
      partial (`overlay:partial`), a brief stored at an older payload `version`, built by
      rules that have changed since (`brief:v<n>`);
    - `no_source_change`: every changed path is a test, a document, configuration or
      outside the index;
    - `unsettled`, when a check did not run in full, did not decide or rests on a
      co-change alone: a read of `tests`, `history` or `settings` that raised or was cut
      (`<section>:<cause>`), `rationale` not served on this call
      (`rationale:not_requested`) or `unknown`, a claim, record or setting that did not
      decide (`<section>:<verdict>`), or a `covered_by` claim whose strongest evidence is
      a test file that changed in a PR with the source (`tests:cooccurrence_only:<n>`);
    - `nothing_to_check`: the PR's source lines are all in no function and leave no
      cause (`symbols:no_seeds_in_hunks`); any other PR with no claim (a change only in a
      language the call graph is not built for, `symbols:<verdict>`) is `unsettled`;
    - `covered_no_gaps`: every claim says `covered_by` on a coverage run or a test that
      names or includes its subject, the regression record is clean or file-level, every
      setting is known and the rationale `clear` or `none`.

    `rationale` is never stored: it counts where this read served it, so a read without
    it (the trivial tier, or `sections` that leave it out) answers `gaps`, `unsettled` or
    `no_source_change` only."""
    v = {n: str((sections.get(n) or {}).get("verdict") or "") for n in SERVED_ORDER}
    hits = (
        ("uncovered_symbol", v["tests"] == "uncovered"),
        ("symbol_with_regressions", v["history"] == "regressions"),
        ("randomized_setting", v["settings"] == "randomized"),
        ("rationale_check", v[RATIONALE] == "check"),
    )
    gaps = [name for name, hit in hits if hit]
    symbols = sections.get("symbols") or {}
    unread = [f"paths:{c}" for c in (sections.get("paths") or {}).get("causes") or []]
    if v["paths"] == "no_paths":
        unread.append("paths:no_paths")
    if v["symbols"] in _UNREAD_SYMBOLS:
        unread.append(f"symbols:{v['symbols']}")
    # a read that raised, a cap, lines mapped to no function (outside every definition, in
    # a class body or in a source file with none, or added on a side nobody read) or onto
    # rows of another commit or none
    failed = set(symbols.get("failed") or [])
    unread += [
        f"symbols:{c}"
        for c in symbols.get("causes") or []
        if c.startswith((NOT_READ, DRIFTED, UNGRAPHED, INDEX_ERROR))
        or c in (CAUSE_UNMAPPED, CAUSE_NEW_SIDE_UNREAD)
        or c in failed
    ]
    if overlay_note:
        from server.code.app.index.pr_overlay import overlay_off

        # why the overlay is off (`no_merge_base`), or that it did not read every file
        off = overlay_off(overlay_note)
        unread.append(f"overlay:{overlay_note.split(':', 1)[0] if off else 'partial'}")
    if version < PAYLOAD_VERSION:
        unread.append(f"brief:v{version}")
    unread = list(dict.fromkeys(unread))
    # the checks that did not run in full, decide or rest on more than a co-change
    causes_of = {
        n: list((sections.get(n) or {}).get("causes") or [])
        for n in ("tests", "history", "settings")
    }
    # A claim whose strongest test only changed in a PR with the source is a lead, not
    # proof: the claim op says `covered_by` on it, the brief does not settle on it
    co_changed = sum(
        1
        for r in (sections.get("tests") or {}).get("rows") or []
        if r.get("verdict") == COVERED_BY and r.get("strongest_tier") == PR_COOCCURRENCE
    )
    if co_changed:
        causes_of["tests"].append(f"{COOCCURRENCE_ONLY}:{co_changed}")
    checks = [f"{n}:{c}" for n, causes in causes_of.items() for c in causes]
    if gaps:
        # a gap on what was read says nothing of the rest: name what was not read too
        return "gaps", list(dict.fromkeys([*gaps, *unread, *checks]))
    if unread:
        return "unsettled", unread
    if v["paths"] in ("test_only", "no_src"):
        return "no_source_change", []
    if v[RATIONALE] not in _SETTLED_RATIONALE:
        checks.append(f"rationale:{v[RATIONALE] or 'not_requested'}")
    if v["tests"] not in ("covered", "no_subjects"):
        checks.append(f"tests:{v['tests']}")
    if v["history"] not in _SETTLED_HISTORY:
        checks.append(f"history:{v['history']}")
    if v["settings"] not in _SETTLED_SETTINGS:
        checks.append(f"settings:{v['settings']}")
    if checks:
        return "unsettled", list(dict.fromkeys(checks))  # each failed read named once
    if v["tests"] == "no_subjects":
        if v["symbols"] == VERDICT_NO_SEEDS_IN_HUNKS:
            return "nothing_to_check", []
        return "unsettled", [f"symbols:{v['symbols']}"]
    return "covered_no_gaps", []


# Touched functions that wire a class into a registry rather than carry what a review
# checks. The symbols section counts the ones the PR adds in `collapsed` instead of a row
# each, when nothing reaches them but a registration (a factory and a constructor: or a
# method of their own class); the claims and records are read for them all the same
# (`review_brief_build._collapse`).
WIRING_REGISTRATION = "registration"  # `REGISTER_FUNCTION(X)`, `registerStorageFoo`
WIRING_FACTORY = "factory"  # `create`, the method a registry builds its class through
WIRING_CONSTRUCTOR = "constructor"  # `A::A`, `__init__`, `__new__`
WIRING_ONE_LINE = "one_line"  # a definition the parser holds as one line
WIRING_KINDS: tuple[str, ...] = (
    WIRING_REGISTRATION,
    WIRING_FACTORY,
    WIRING_CONSTRUCTOR,
    WIRING_ONE_LINE,
)
_PY_CONSTRUCTORS = ("__init__", "__new__")


def wiring_kind(qualified_name: str, *, lines: int, path: str) -> str:
    """The wiring kind of a touched function by the index's own name rules, '' for any
    other function: a registration function of a C++ file (the registry convention
    `registration.is_registration_caller` models, and the one the edge extractor binds),
    a factory (the `create` of `registration.INTERFACE_METHODS`), a constructor
    (`edges_treesitter.is_constructor_name`, or a Python `__init__` / `__new__`), or a
    definition `lines` (its parser extent; 0 when unknown) says is one line, such as
    `bool isDeterministic() const override { return false; }`."""
    from server.code.domain.extract.edges_treesitter import is_constructor_name
    from server.code.domain.extract.registration import is_registration_caller
    from server.code.domain.extract.treesitter import lang_for_path

    if lang_for_path(path) == "cpp" and is_registration_caller(qualified_name):
        return WIRING_REGISTRATION
    bare = class_member(qualified_name)[1]
    if bare == "create":  # the factory among `registration.INTERFACE_METHODS`
        return WIRING_FACTORY
    if is_constructor_name(qualified_name) or bare in _PY_CONSTRUCTORS:
        return WIRING_CONSTRUCTOR
    return WIRING_ONE_LINE if lines == 1 else ""


def deleted_paths(diff: str) -> set[str]:
    """The paths of the files a git diff deletes or moves away: a `+++ /dev/null` side
    (`whole_files`), a `deleted file mode` line for a deletion git prints with no sides (a
    binary or an empty file), or a rename's `rename from` path."""
    marked: set[str] = set()
    header = ""
    for line in diff.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("diff --git "):
            header = line
        elif line.startswith("deleted file mode") and header:
            marked.add(_git_header_paths(header)[0])
        elif line.startswith("rename from "):
            marked.add(line[len("rename from ") :])
    marked.discard("")
    return marked | set(whole_files(diff))


def whole_files(diff: str, *, added: bool = False) -> dict[str, list[str]]:
    """The lines of each file the diff deletes (`+++ /dev/null`), by its old path, or with
    `added` of each file it adds (`--- /dev/null`), by its new path."""
    out: dict[str, list[str]] = {}
    old = path = ""
    lines: list[str] = []
    left = 0  # lines left in a whole file's hunk, read by its count: `-- x` is one
    for line in diff.split("\n"):
        line = line.removesuffix("\r")
        if left:
            if not line.startswith("\\"):  # `\ No newline at end of file` counts none
                left -= 1
                lines.append(line[1:])
        elif line.startswith("--- "):
            old = _side_path(line, "a/")
        elif line.startswith("+++ "):
            new = _side_path(line, "b/")
            path = (new if not old else "") if added else (old if not new else "")
            lines = out.setdefault(path, []) if path else []
        elif path and (m := _HUNK_HEADER.match(line)):
            left = int(m.group(4 if added else 2) or 1)
    return out


def class_member(qualified_name: str) -> tuple[str, str]:
    """(class, member) of a qualified name: its last two `::` parts, a parameter list
    dropped; the class is '' for a name with one part. The compiler tier scopes a
    file-local class under `$anonymous_namespace_<path>`, the parser does not, and both
    agree on these two."""
    parts = qualified_name.split("(", 1)[0].strip().split("::")
    return (parts[-2] if len(parts) > 1 else "", parts[-1])


def paths_verdict(rows: list[dict[str, Any]]) -> str:
    classes = {str(r.get("class") or "") for r in rows}
    if not classes:
        return "no_paths"
    if classes == {"test"}:
        return "test_only"
    if "src" not in classes:
        return "no_src"
    return "src"


def tests_verdict(rows: list[dict[str, Any]]) -> str:
    claims = [r for r in rows if r.get("kind") in ("symbol", "setting")]
    if not claims:
        return "no_subjects"
    verdicts = {str(r.get("verdict") or "") for r in claims}
    if "uncovered" in verdicts:
        return "uncovered"
    if verdicts <= {"covered_by"}:
        return "covered"
    if "covered_by" in verdicts:
        return "partly_covered"
    # Tests were found for every subject, none names one
    if "weak_evidence" in verdicts and verdicts <= {"weak_evidence", "unknown"}:
        return "weak_evidence"
    return "unknown"


def settings_verdict(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "none"
    if any(bool(r.get("randomized_in_ci")) for r in rows):
        return "randomized"
    verdicts = {str(r.get("verdict") or "") for r in rows}
    if "known" in verdicts:
        return "known"
    if verdicts <= {"not_a_setting"}:
        return "not_a_setting"
    return "unknown"


def history_verdict(rows: list[dict[str, Any]]) -> str:
    """`regressions` on a fix PR that NAMES the function (the tracker record's diff match,
    else a review comment in its span), a revert that touched it (or, without the tracker
    record, its file), or an issue traced back to a PR touching it. A fix that merely
    touched the file, its title naming the function or not, is `file_fixes`: on a hot file
    nearly every window holds one, so it decides nothing. `clean` when the window holds
    neither."""
    if not rows:
        return "no_symbols"
    if any(
        int(r.get("named_fix_prs") or 0) > 0
        or int(r.get("reverts") or 0) > 0
        or int(r.get("caused_issues") or 0) > 0
        for r in rows
    ):
        return "regressions"
    if any(int(r.get("fix_prs") or 0) > 0 for r in rows):
        return "file_fixes"
    verdicts = {str(r.get("verdict") or "") for r in rows}
    if verdicts <= {"unknown"}:
        return "unknown"
    return "clean"


def blame_verdict(rows: list[dict[str, Any]], *, ranges: int) -> str:
    if not ranges:
        return "no_deleted_lines"
    if any(int(r.get("latest_pr") or 0) > 0 or r.get("candidates") for r in rows):
        return "candidates"
    if rows and all(str(r.get("verdict") or "") == "no_candidates" for r in rows):
        return "no_candidates"
    return "unknown"


# ---------------------------------------------------------------------------
# Pure: the rationale section
# ---------------------------------------------------------------------------

_REJECTED = re.compile(r"\bRejected:(.*)", re.S)
# decision.record's value closes its rejected options with the realized outcome
_REALIZED = "Realized:"
_SETTING_NAME = re.compile(r"\A[a-z][a-z0-9]*(?:_[a-z0-9]+)+")  # fullmatch only


def checked_names(text: str, *, constraint: bool) -> list[str]:
    """The names the token check looks for in a PR's diff: the code-shaped names of the
    row's `Rejected:` clause, up to a `Realized:` one (backticked, qualified like `A::b`,
    or calls like `f()`) and, for a constraint, the snake_case names anywhere in its
    value, backticked or not."""
    names: list[str] = []
    # `mentions` caps how many it returns; no text holds more names than characters
    cap = len(text)
    rejected = _REJECTED.search(text)
    if rejected:
        options = rejected.group(1).split(_REALIZED, 1)[0]
        names += [m.name for m in mentions(options, cap=cap) if not m.in_prose]
    if constraint:
        # `Setting::distinct_spill_ratio` is the setting `distinct_spill_ratio`
        names += [
            m.name for m in mentions(text, cap=cap) if _SETTING_NAME.fullmatch(bare_name(m.name))
        ]
    return list(dict.fromkeys(names))


def added_text(diff: str) -> tuple[str, bool]:
    """(the lines a unified diff adds without their `+`, whether a hunk miscounted)."""
    walk = _walk_hunks(diff)
    return "\n".join(walk.added), walk.malformed


def names_in(added: str, names: list[str]) -> list[str]:
    """The `names` the added text spells as a whole word: the name itself, or its last
    part when that is four characters or more (`DB::HashSet` written as `HashSet`)."""
    found = []
    for name in names:
        forms = {name}
        if len(bare_name(name)) >= 4:
            forms.add(bare_name(name))
        if any(re.search(rf"(?<!\w){re.escape(f)}(?!\w)", added) for f in forms):
            found.append(name)
    return found


def row_names(d: dict[str, Any]) -> list[str]:
    """The names the token check looks for in a `decisions_for_paths` row, worked out
    once and kept on the row (the ranking, the diff gate and the check all ask)."""
    if "_names" not in d:
        d["_names"] = checked_names(d["text"], constraint=CONSTRAINT_TAG in d["tags"])
    return list(d["_names"])


def row_kind(d: dict[str, Any]) -> Literal["decision", "constraint"]:
    """A `decisions_for_paths` row's kind: `constraint` when it carries the tag."""
    return "constraint" if CONSTRAINT_TAG in d["tags"] else "decision"


def has_check(d: dict[str, Any]) -> bool:
    """Whether the token check has something to look at in a `decisions_for_paths` row:
    names to look for, or a value cut at the read that may hide some."""
    return bool(d.get("value_truncated") or row_names(d))


def _checked_row(d: dict[str, Any], added: str, *, unsure: bool) -> dict[str, Any]:
    """One served row with its token check against the `added` lines: `check` when the
    diff adds one of its names; else `unknown` when `unsure` (the diff could not be read
    whole: unread, cut or malformed) or the row's value was cut at the read, `clear`
    otherwise; '' when it has nothing to check."""
    value_cut = bool(d.get("value_truncated"))
    names = row_names(d)
    found = names_in(added, names) if names else []
    if not names and not value_cut:
        verdict = ""
    elif found:
        verdict = "check"
    elif unsure or value_cut:
        verdict = "unknown"
    else:
        verdict = "clear"
    row = {
        "memory_key": d["memory_key"],
        "kind": row_kind(d),
        "pinned": bool(d["pinned"]),
        "code_state": d["code_state"],
        "verdict": verdict,
        "line": d["line"],
    }
    if found:
        row["names"] = found
    return row


def rationale_section(
    decisions: list[dict[str, Any]],
    diff: str | None,
    *,
    diff_cut: bool = False,
    paths_left: int = 0,
    left_out: Sequence[dict[str, Any]] = (),
    paths_full: int = 0,
    links_skipped: int = 0,
    refused: bool = False,
    narrowed: bool = False,
    paths_maybe_cut: bool = False,
    no_repo: bool = False,
    no_paths: bool = False,
    budget_tokens: int,
) -> dict[str, Any]:
    """The `rationale` section over the rows `decisions_for_paths` read and the PR's diff
    (None: it could not be read): each row's token check (`_checked_row`), `check` rows
    first, then constraints, then the rest, whole rows within a positive `budget_tokens`
    (0 is unlimited). The verdict reads every row: check | unknown | clear | none (no row has
    anything to check). It is `clear` or `none` only when every changed path and every
    matching row was checked; otherwise `unknown`, each flag and count naming its cause
    (the causes are listed under `rationale` in docs/features/code-index/history-and-prs.md).
    `note` says what a served row's code state was compared with (`code_change.compared`),
    from the row's `code_state` field: it holds a `fresh` state too, which the row's
    `line` does not show."""
    added, malformed = added_text(diff) if diff is not None else (None, False)
    malformed = malformed and not diff_cut  # a cut diff ends inside a hunk anyway
    unsure = added is None or diff_cut or malformed
    rows = [_checked_row(d, added or "", unsure=unsure) for d in decisions]
    rows.sort(key=lambda r: (r["verdict"] != "check", r["kind"] != "constraint"))
    verdicts = {r["verdict"] for r in rows}
    verdict = next((v for v in ("check", "unknown", "clear") if v in verdicts), "none")
    left_to_check = sum(1 for d in left_out if has_check(d))
    counts = (paths_left, paths_full, links_skipped, left_to_check)
    flags = (no_repo, no_paths, refused, narrowed, paths_maybe_cut)
    incomplete = any(flags) or any(n > 0 for n in counts)
    if incomplete and verdict in ("clear", "none"):
        verdict = "unknown"
    causes = ["no_repo"] if no_repo else []
    if no_paths:
        causes.append("no_paths")
    if refused:
        causes.append("trunk_not_readable")
    if narrowed:
        # its own cause: the grant on the trunk is not read for a narrowed request
        causes.append("read_scope_narrowed")
    if diff is None and "unknown" in verdicts:
        causes.append("diff_unread")
    if diff_cut:
        causes.append("diff_cut")
    if malformed:
        causes.append("diff_malformed")
    if any(d.get("value_truncated") for d in decisions):
        causes.append("value_cut")
    if paths_maybe_cut:
        causes.append("paths_maybe_cut")
    if paths_left > 0:
        causes.append(f"paths_not_read:{paths_left}")
    if left_to_check:
        causes.append(f"rows_not_read:{left_to_check}")
    if paths_full > 0:
        causes.append(f"paths_at_row_ceiling:{paths_full}")
    if links_skipped > 0:
        causes.append(f"links_not_read:{links_skipped}")
    kept: list[dict[str, Any]] = []
    for r in rows:
        if budget_tokens and estimate_tokens([*kept, r]) > budget_tokens:
            break
        kept.append(r)
    out = section(
        SERVED,
        verdict=verdict,
        epistemic="lower_bound",
        causes=causes,
        rows=kept,
        note=code_change.compared(r["code_state"] for r in kept),
    )
    out["rows_total"] = len(rows)
    out["truncated"] = len(kept) < len(rows)
    return out


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


@dataclass
class BriefInputs:
    org: str
    ns: str
    pr_number: int
    merge_sha: str
    title: str
    changed_paths: list[str]
    diff: str
    # the PR changed files but their diff could not be read; an empty diff git returned
    # counts as read
    diff_unread: bool
    parent_sha: str = ""
    indexed_commit: str = ""
    path_prefixes: tuple[str, ...] = ()
    author: str = ""  # The PR author's login, for the revert prior
    # An open PR: its diff is the head's, which the index does not hold
    open: bool = False
    head_sha: str = ""  # an open PR's head: the commit its diff is read at
    # The changed paths inside the indexed prefixes, tests aside, that differ between the
    # commit the diff's old side is and the one the index rows are at, including those
    # `build_brief` may place (`hunks_since_merge`), and the drift read that raised
    # (`failure_cause`)
    drifted: tuple[str, ...] = ()
    drift_failed: str = ""
    # The files of `drifted` whose `-U0` hunks between those two commits were read:
    # `build_brief` places their diff lines at the rows' commit (`placed_old_side`) and
    # takes the ones it places out of `drifted`
    hunks_since_merge: dict[str, list[Hunk]] = field(default_factory=dict)
    # The history section reads the record as it stood before this time (ISO-8601, the
    # PR's merge), as code.symbol_history's `before`; "" = up to the indexed head
    history_before: str = ""
    # Why the PR's diff was not read (`failure_cause`, `git_diff:no_git_mirror`)
    diff_failed: str = ""

    @property
    def diff_empty(self) -> bool:
        """The PR changed files and git read their diff with no line in it, as for a merge
        whose changes were on its branch already."""
        return bool(self.changed_paths) and not self.diff and not self.diff_unread


# ---------------------------------------------------------------------------
# Store + serve
# ---------------------------------------------------------------------------


def serve(
    payload: dict[str, Any],
    *,
    tier: str,
    requested: list[str],
    budget: int = 0,
) -> tuple[dict[str, dict[str, Any]], int, int]:
    """(sections, tokens_used, budget) for one read of a stored payload."""
    tier = tier if tier in TIERS else DEFAULT_TIER

    stored = dict(payload.get("sections") or {})
    not_read = payload.get(SYMBOLS_NOT_READ)
    if not_read and "symbols" in stored:
        stored["symbols"] = {**stored["symbols"], NOT_READ: not_read}
    names = tier_sections(tier, requested, present=set(stored))
    out, used = apply_budget(stored, names, budget)
    return out, used, budget


__all__ = [
    "BRIEF_VERDICTS",
    "DEFAULT_TIER",
    "DRIFTED",
    "EMPTY",
    "FAILED",
    "GATE_ROWS",
    "INDEX_ERROR",
    "NOT_BOUND",
    "NOT_BUILT",
    "NOT_CLAIMED",
    "NOT_READ",
    "OPTIONAL_SECTIONS",
    "PATHS_ROWS",
    "RATIONALE",
    "RESTRICTED",
    "SECTION_ORDER",
    "SEED_FILES",
    "SERVED",
    "SERVED_ORDER",
    "SYMBOLS_NOT_READ",
    "TIERS",
    "UNDECIDED",
    "UNGRAPHED",
    "WIRING_KINDS",
    "BriefInputs",
    "DiffFacts",
    "added_text",
    "apply_budget",
    "brief_verdict",
    "canonical",
    "checked_names",
    "class_member",
    "decisions_of",
    "deleted_paths",
    "deleted_ranges",
    "failed_reads",
    "failure_cause",
    "has_check",
    "names_in",
    "parse_diff",
    "placed_old_side",
    "placed_runs",
    "rationale_section",
    "refused",
    "reversed_diff",
    "row_kind",
    "row_names",
    "serve",
    "source_stems",
    "tier_sections",
    "whole_files",
    "wiring_kind",
]
