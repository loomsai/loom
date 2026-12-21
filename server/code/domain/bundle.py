"""A scope bundle (`code.read` with `prefix`): the indexed files under a directory as one
reply within a token budget. Whole when the scope fits; else each file's outline plus
the bodies of its most-called units. Estimates plan the bundle; an exact pass holds it
to the budget, measuring the text the reply carries ASCII-escaped (`json.dumps`), an
upper bound on what an MCP client receives.

Pure: `server.code.app.read_bundle` reads the rows and the blobs and serializes."""

from __future__ import annotations

import bisect
import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any, Literal

from server.code.domain.dir_scope import base_dir, counted
from server.code.domain.extract.chunker import _MIN_CHUNK_CHARS
from server.code.domain.units import (
    CHARS_PER_TOKEN,
    estimate_json_tokens,
    fill_budget,
    kind_of_path,
    reply_chars,
    reply_max_chars,
)

DEFAULT_BUDGET = 16_000  # not a setting: the token_budget field publishes it as its default
MIN_BUDGET = 500  # not a setting: the request schema publishes it as token_budget's least
MCP_MAX = 20_000  # not a setting: the token_budget field publishes it as MCP's most
HTTP_MAX = 64_000  # not a setting: the request schema publishes it as token_budget's most
MCP_FILL = 0.85
# A bundle reads at most this many files; a larger scope answers with its per-directory
# counts, so the caller picks a child.
# not a setting: the count's schema publishes it, and the summary bound derives from it
BUNDLE_MAX_FILES = 2_000
LEFT_OUT_MAX = 500  # not a setting: the most left_out rows a reply lists, as its schema says
CHILDREN_MAX = 200  # not a setting: the most children a count lists, as its schema says
# not a setting: units whose callers a bundle counts, about ten caller reads.
FAN_IN_UNITS_MAX = 4_000
# The least size of a file `declared_only` reads as declared without its text: the
# characters the chunker keeps a run for. A smaller file can have declarations and no
# chunk however it is indexed (an `x = 1` module).
DECLARED_ONLY_MIN_BYTES = _MIN_CHUNK_CHARS
# The fewest characters an outline line takes in a reply: `1-1 job x` (the shortest
# outline kind) and its escaped "\n".
OUTLINE_LINE_MIN_CHARS = 11
# The rows a declaration has: one per tier (parser and compiler).
OUTLINE_ROWS_PER_LINE = 2
# Estimates only: JSON escaping (newlines, quotes, \uXXXX) adds about this much to source.
ESCAPE = 1.08
# A file block's JSON besides its path and text:
# {"path":…,"blob":<40>,"mode":"outline","tokens":99999,"text":…}
HEADER_CHARS = 120
# The fields a transport adds after the handler (namespace_resolved, a default-namespace
# note). The `degraded` notes are costed with the reply's other fields.
TRANSPORT_ALLOWANCE = 50
# The least a reply reserves for the summary of every file whole (`whole_summary_reserve`);
# a bundle that is not whole costs the longest summary it can write (`summary_bound`).
SUMMARY_PLAN_CHARS = 450
# The widest count of expected-output files a reserved summary carries.
EXPECTED_OUTPUT_WIDEST = 9_999_999
# What the request adds to a built reply, its as_of block and the notes recorded before the
# build, is reserved at its serialized length rounded up to this step.
RESERVE_STEP = 250
# What `kind_of_path` reads as the extension (`PurePosixPath.suffix`), as one RE2 pattern
# over the whole path: the last segment's text after its last dot, when that dot is
# neither the segment's first nor its last character.
EXT_RE = r"(?s)^(?:.*/)?[^/]+\.([^./]+)$"
# `escaped_len` of a path in SQL, from RE2 classes over its code points: its length, plus 1
# for each character that escapes to 2 (a quote, a backslash, \b \f \n \r \t), plus 5 for
# each other one outside printable ASCII (`\uXXXX`), plus 6 more for each past U+FFFF (a
# surrogate pair, 12 in all).
ESCAPES_TO_TWO_RE = r'["\\\x08\x0c\n\r\t]'
ESCAPES_SHORT_RE = r"[ -~\x08\x0c\n\r\t]"
ASTRAL_RE = r"[\x{10000}-\x{10FFFF}]"

Mode = Literal["full", "outline", "left_out"]
Reason = Literal["budget", "unreadable"]


def child_of(base: str, path: str) -> str:
    """The child directory of `base` that holds `path` (`base` + one segment + `/`),
    or `base` for a file directly under it."""
    seg, slash, _ = path[len(base) :].partition("/")
    return f"{base}{seg}/" if slash else base


def named_child(prefix: str, path: str) -> str:
    """The child directory a summary names for `path`, left out of the scope `prefix`,
    always narrower than that scope; '' for a file directly in the directory the prefix
    names. A prefix without its `/` names its own directory too (`lib` reads `lib/**` and
    `lib_x/**`), so a path under `lib/` takes its child of `lib/`, not `lib/` itself."""
    own = f"{prefix}/"
    base = own if prefix and path.startswith(own) else base_dir(prefix)
    child = child_of(base, path)
    return "" if child == base else child


def declared_only(chunk_count: int, symbol_count: int, size_bytes: int) -> bool:
    """A file the index declares without its text (the generated rule,
    `ingest._declared_not_searched`): no chunks, yet declarations, in a file large enough
    to chunk. An empty `__init__.py` has neither chunks nor declarations. A bundle carries
    such a file as its outline; `prefix_token_counts` applies the same test in SQL."""
    return not chunk_count and symbol_count > 0 and size_bytes >= DECLARED_ONLY_MIN_BYTES


@dataclass(frozen=True)
class Budget:
    requested: int
    budget: int
    fill: float
    effective: int
    clamped: bool
    max_chars: int | None  # the reply's character budget over MCP, else None


def effective_max(max_chars: int | None = None) -> int:
    """The most estimated tokens an MCP bundle plans for: a quarter of the reply's
    character budget (`units.reply_max_chars`). 4.0 is the largest CHARS_PER_TOKEN rate, so
    a plan within it is close to that many characters and seldom needs a character
    demotion."""
    return (max_chars or reply_max_chars()) // 4


def budget_for(token_budget: int | None, *, mcp: bool) -> Budget:
    """MCP caps the budget at MCP_MAX, fills 85 % of it and never more than
    `effective_max()`, under the request's reply budget (`units.reply_max_chars`); HTTP,
    the SDK and the primer take up to HTTP_MAX, filled whole."""
    requested = token_budget or DEFAULT_BUDGET
    if not mcp:
        budget = min(requested, HTTP_MAX)
        return Budget(requested, budget, 1.0, budget, False, None)
    budget = min(requested, MCP_MAX)
    max_chars = reply_max_chars()
    effective = min(math.floor(budget * MCP_FILL), effective_max(max_chars))
    clamped = effective < math.floor(requested * MCP_FILL)
    return Budget(requested, budget, MCP_FILL, effective, clamped, max_chars)


def largest_budget(budget: Budget) -> Budget:
    """The largest budget of `budget`'s transport. The reply's own fields costed with its
    numbers cost the same at every budget of the transport, so the budgets
    `budgets_with_room` names for them still hold once one is sent."""
    mcp = budget.max_chars is not None
    return budget_for(MCP_MAX if mcp else HTTP_MAX, mcp=mcp)


def outline_rows_max(budget: Budget) -> int:
    """The declaration rows a bundle reads: those of every outline line its effective
    budget could carry at the highest rate, so the read grows with the budget, not with
    the scope's declarations."""
    lines = budget.effective * max(CHARS_PER_TOKEN.values()) // OUTLINE_LINE_MIN_CHARS
    return OUTLINE_ROWS_PER_LINE * int(lines)


def request_reserve(chars: int) -> int:
    """The characters a reply reserves for what the request adds to the built reply, `chars`
    characters serialized."""
    return max(1, math.ceil(chars / RESERVE_STEP)) * RESERVE_STEP


def rate(path: str) -> float:
    return CHARS_PER_TOKEN[kind_of_path(path)]


def escaped_len(text: str) -> int:
    """The length of `text` inside an ASCII-escaped JSON string, quotes excluded: at
    least its length in the MCP text block, which writes a visible non-ASCII character as
    itself. Escaping is per character, so a concatenation's is the sum of its parts'."""
    return len(json.dumps(text)) - 2


def text_tokens(text: str, path: str) -> int:
    return math.ceil(len(json.dumps(text)) / rate(path))


def header_tokens(path: str) -> int:
    return (len(path) + HEADER_CHARS) // 4 + 1


def block_tokens(path: str, text: str) -> int:
    """What one file block of the reply costs: its text at the path's rate, plus its
    other fields."""
    return text_tokens(text, path) + header_tokens(path)


def file_cost_estimate(path: str, size_bytes: int) -> int:
    """A whole file's block, estimated from its size: what count mode sums per directory
    (`prefix_token_counts` computes the same in SQL) and what plans a bundle."""
    return math.ceil(size_bytes * ESCAPE / rate(path)) + header_tokens(path)


def reply_tokens(reply: dict[str, Any]) -> int:
    """The token estimate of a serialized `code.read` reply that carries a bundle:
    everything but the bundle's files and left-out rows as compact JSON, the transport
    allowance, each file's `block_tokens`, and the left-out rows as compact JSON."""
    bundle = reply["bundle"]
    files, left = bundle["files"], bundle["left_out"]
    skeleton = {**reply, "bundle": {**bundle, "files": [], "left_out": []}}
    return (
        estimate_json_tokens(skeleton)
        + TRANSPORT_ALLOWANCE
        + sum(block_tokens(f["path"], f["text"]) for f in files)
        + estimate_json_tokens(left)
    )


@dataclass(frozen=True)
class Unit:
    """A body the bundle can carry: an outermost function, method or fixture."""

    path: str
    start_line: int
    end_line: int
    qualified_name: str
    ids: tuple[str, ...]  # every symbol id of the definition, both tiers
    fan_in: int = 0

    @property
    def key(self) -> str:
        """The definition its ids are counted for (`caller_counts`)."""
        return f"{self.path}:{self.start_line}"

    @property
    def header(self) -> str:
        return (
            f"--- body {self.start_line}-{self.end_line} {self.qualified_name} "
            f"(fan-in {self.fan_in})"
        )


@dataclass
class FilePlan:
    path: str
    blob: str
    size_bytes: int
    loc: int
    # its blob is one a bundle reads whole: an id within the per-file read cap, not a
    # notebook, not a file the index declares without its text (`declared_only`)
    readable: bool
    outline: list[str] = field(default_factory=list)  # `outline_line`s, source order
    units: list[Unit] = field(default_factory=list)
    score: int = 0  # the fan-in of its units
    mode: Mode = "left_out"
    bodies: list[Unit] = field(default_factory=list)
    text: str | None = None  # the blob, when read
    reason: Reason = "budget"
    # `code.read` serves its lines by range: readable, with chunks (the range read's gate),
    # and read when the plan asked for it. Only such a file is named as the next call.
    ranged: bool = False
    # the index declares it without its text (`declared_only`), as it does a generated
    # file: it has no units, and its outline takes only the room the other files leave
    declared_only: bool = False

    @cached_property
    def outline_len(self) -> int:
        """The outline lines' escaped length, each with its "\\n" separator: measured once,
        when the plan or the exact pass first needs it."""
        return _parts_len(self.outline)


def outline_line(entry: dict[str, Any]) -> str:
    """`<start>-<end> <kind> <qualified_name><signature>` of an `outline_entry`."""
    sig = " ".join(str(entry.get("signature") or "").split())
    return (
        f"{entry['start_line']}-{entry['end_line']} {entry['kind']} {entry['qualified_name']}{sig}"
    )


def units_of(
    path: str,
    entries: Sequence[dict[str, Any]],
    raw: Iterable[dict[str, Any]],
    kinds: Sequence[str],
) -> list[Unit]:
    """The outermost `outline_entry` rows of `kinds` in one file (no other one holds
    their span, so a nested body is never paid twice), each with every raw row id of its
    qualified name that starts inside it: parser-tier edges point at the parser's id."""
    ids: dict[str, list[tuple[int, str]]] = {}
    for row in raw:
        ids.setdefault(str(row.get("qualified_name") or ""), []).append(
            (int(row.get("start_line") or 0), str(row.get("symbol_id") or ""))
        )
    units: list[Unit] = []
    reach = 0  # the last line the outermost unit so far covers
    for e in sorted(
        (e for e in entries if e["kind"] in kinds), key=lambda e: (e["start_line"], -e["end_line"])
    ):
        if e["end_line"] <= reach:
            continue
        reach = e["end_line"]
        qn, start, end = e["qualified_name"], e["start_line"], e["end_line"]
        own = dict.fromkeys(i for line, i in ids.get(qn, ()) if start <= line <= end and i)
        units.append(Unit(path, start, end, qn, tuple(own)))
    return units


def with_fan_in(files: Sequence[FilePlan], call_sites: dict[str, int]) -> None:
    """Each unit's fan-in from `call_sites` (`Unit.key` -> live call sites; a unit not
    counted keeps 0, and only a counted one is copied), and each file's score."""
    for f in files:
        f.units = [replace(u, fan_in=n) if (n := call_sites.get(u.key)) else u for u in f.units]
        f.score = sum(u.fan_in for u in f.units)


def outline_text(outline: Sequence[str], bodies: Sequence[Unit], lines: Sequence[str]) -> str:
    """An outline block: the outline lines, then each body's `--- body` line and its
    source lines verbatim (`lines` is the file split on "\\n" only)."""
    parts = list(outline)
    for u in bodies:
        parts.append(u.header)
        parts.extend(lines[u.start_line - 1 : u.end_line])
    return "\n".join(parts)


def _parts_len(parts: Iterable[str]) -> int:
    """Σ escaped length of each part plus its "\\n" separator (one more than a block has)."""
    return sum(escaped_len(p) + 2 for p in parts)


def _outline_cost(f: FilePlan) -> int:
    return math.ceil(f.outline_len / rate(f.path)) + header_tokens(f.path)


def body_cost_estimate(f: FilePlan, u: Unit) -> int:
    avg = f.size_bytes / max(f.loc, 1)
    chars = (u.end_line - u.start_line + 1) * avg * ESCAPE + len(u.header) + 2
    return math.ceil(chars / rate(f.path))


def ranked(files: Iterable[FilePlan]) -> list[FilePlan]:
    """Highest score first, then by path: the order outlines are kept and whole files read."""
    return sorted(files, key=lambda f: (-f.score, f.path))


def _by_fan_in(units: Iterable[Unit]) -> list[Unit]:
    return sorted(units, key=lambda u: (-u.fan_in, u.path, u.start_line))


def left_out_room(effective: int) -> int:
    return min(1_500, effective // 10)


def fits_whole(files: Sequence[FilePlan], budget: Budget, reserve_env: int, whole_env: int) -> bool:
    """Whether every readable file fits whole by the estimate beside the outlines of the
    files a bundle does not read whole. It reads no fan-in, so a bundle checks it before
    reading any. `reserve_env` is the reply besides its files and left-out rows with the
    `summary_bound`; `whole_env` the same with the summary of every file whole, reserved
    when every file is readable."""
    need = sum(
        file_cost_estimate(f.path, f.size_bytes) if f.readable else _outline_cost(f)
        for f in files
        if f.readable or f.outline
    )
    return need <= budget.effective - (whole_env if all(f.readable for f in files) else reserve_env)


def plan(files: Sequence[FilePlan], budget: Budget, reserve_env: int, *, all_whole: bool) -> None:
    """Set each file's mode and bodies from estimates, whatever an earlier plan and exact
    pass left. With `all_whole` (`fits_whole`), every readable file whole (an unreadable
    one as its outline); else outlines by score, then bodies by fan-in, then a file whose
    whole text costs no more than its outline and bodies is promoted to whole, then the
    bodies that still fit, then the readable files without an outline that still fit
    whole, smallest first, and last the outlines of the files declared without their text
    that fit what is left. `reserve_env` is the reply besides its files and left-out rows
    with the `summary_bound`."""
    for f in files:
        f.mode, f.bodies = "left_out", []
        f.reason = "budget" if f.readable or f.outline else "unreadable"
    if all_whole:
        for f in files:
            f.mode = "full" if f.readable else "outline" if f.outline else "left_out"
        return
    room = budget.effective - reserve_env - left_out_room(budget.effective)
    outline_cost = {f.path: _outline_cost(f) for f in files if f.outline}
    order = ranked(files)
    kept, _ = fill_budget(
        [f for f in order if f.outline and not f.declared_only],
        lambda f: outline_cost[f.path],
        max(room, 0),
    )
    for f in kept:
        f.mode = "outline"
        room -= outline_cost[f.path]
    by_path = {f.path: f for f in kept}
    cost = {u: body_cost_estimate(f, u) for f in kept if f.readable for u in f.units}
    taken, rest = fill_budget(_by_fan_in(cost), cost.__getitem__, max(room, 0))
    for u in taken:
        by_path[u.path].bodies.append(u)
        room -= cost[u]
    for f in kept:
        whole = file_cost_estimate(f.path, f.size_bytes)
        planned = outline_cost[f.path] + sum(cost[u] for u in f.bodies)
        if f.readable and whole <= planned:
            f.mode, f.bodies = "full", []
            room += planned - whole
    more, _ = fill_budget(
        [u for u in rest if by_path[u.path].mode == "outline"], cost.__getitem__, max(room, 0)
    )
    for u in more:
        by_path[u.path].bodies.append(u)
        room -= cost[u]
    for f in kept:
        f.bodies.sort(key=lambda u: u.start_line)
    # A file without an outline (no declarations, as Markdown, configuration or an empty
    # `__init__.py` have, or past the outline rows' cap) is carried whole or not at all.
    plain = {f.path: f for f in files if f.readable and not f.outline}
    whole_cost = {p: file_cost_estimate(p, f.size_bytes) for p, f in plain.items()}
    fitting, _ = fill_budget(
        sorted(plain, key=lambda p: (whole_cost[p], p)), whole_cost.__getitem__, max(room, 0)
    )
    for p in fitting:
        plain[p].mode = "full"
        room -= whole_cost[p]
    # A file declared without its text, as a generated one is, takes only the room the
    # other files leave: its outline, by path, while it fits.
    generated, _ = fill_budget(
        [f for f in order if f.declared_only and f.outline],
        lambda f: outline_cost[f.path],
        max(room, 0),
    )
    for f in generated:
        f.mode = "outline"


@dataclass(frozen=True, kw_only=True)
class Scope:
    """What the summary says of the scope besides the plan's counts."""

    prefix: str
    files: int
    tokens: int  # every file whole, estimated
    expected_output: int  # reference fixtures under the prefix, counted, not included
    no_mirror: bool  # no source on this server: outlines only
    fan_in_units: tuple[int, int] = (0, 0)  # (counted, all) when not every unit was counted
    outline_capped: str = ""  # the file the outline rows were cut at; later ones have none
    # the cut fell in the files declared without their text, read after the hand-written
    # ones: only the generated files after it have none
    outline_capped_generated: bool = False


def summary(
    scope: Scope,
    budget: Budget,
    *,
    full: int,
    outline: int,
    bodies: int,
    left: int,
    unread: int,
    first: str,
    child: str,
) -> str:
    """The bundle's first line: what it holds against the budget, what was left out
    and why, and the next calls for what it does not carry. `first` is the first outlined
    or left-out file by path that `code.read` serves by range and `child` the child
    directory with the most tokens left out for the budget, each '' when there is none.
    A count of 1 takes the singular, the shorter form, so `summary_bound` stays the
    longest."""
    e = budget.effective
    whole = not (outline or left)
    bodied = counted(bodies, "body", "bodies")
    held = (
        "every file in full"
        if whole
        else f"{full:,} full, {outline:,} outline with {bodied} by fan-in"
    )
    text = (
        f"{scope.prefix or '(root)'}: {counted(scope.files, 'file', 'files')}, "
        f"est. {counted(scope.tokens, 'token', 'tokens')} "
        f"{'within' if scope.tokens <= e else 'over'} {e:,}: {held}; {left:,} left out"
    )
    if scope.expected_output:
        n = counted(scope.expected_output, "expected-output file", "expected-output files")
        text += f"; {n} not included"
    if budget.clamped:
        text += f"; budget clamped to {e:,} over MCP"
    if scope.no_mirror:
        text += "; source unread on this server: outlines only"
    if unread:
        text += "; " + counted(
            unread,
            "file with unreadable source as outline",
            "files with unreadable source as outlines",
        )
    if not whole:  # what qualifies the outlines, and the next calls
        if scope.fan_in_units[0]:
            read, every = scope.fan_in_units
            text += f"; fan-in read for {read:,} of {counted(every, 'unit', 'units')}"
        if scope.outline_capped:
            later = "generated files after it" if scope.outline_capped_generated else "later files"
            text += f"; outline rows capped at {scope.outline_capped}, {later} have none"
        calls = []
        if first:
            calls.append(
                f'for a file\'s body call code.read path="{first}" with start_line and end_line'
            )
        if child:
            calls.append(
                f'read a child directory with prefix="{child}" (count_only=true sizes them)'
            )
        if calls:
            text += "; " + ", or ".join(calls)
    return text + "."


def summary_bound(prefix: str, budget: Budget, *, files: int, tokens: int, widest: int) -> str:
    """The longest summary `fit` can write for `files` files under `prefix` of `tokens`
    estimated tokens whose longest escaped path is `widest` characters, at any budget of
    `budget`'s transport. It reads only what a count knows of a scope, so a count's `fits`
    and a bundle's room for its own fields agree. Every clause, each number at its
    largest (the transport's largest budget, a unit for every declaration row that budget
    reads, fan-in counted for FAN_IN_UNITS_MAX of them, EXPECTED_OUTPUT_WIDEST
    expected-output files, the outline cap's longer clause), each path `widest` characters
    long. Its cost bounds the real summary's in compact and in ASCII-escaped JSON alike."""
    largest = largest_budget(budget)
    units, path = outline_rows_max(largest), "x" * widest
    scope = Scope(
        prefix=prefix,
        files=files,
        tokens=tokens,
        expected_output=EXPECTED_OUTPUT_WIDEST,
        no_mirror=True,
        fan_in_units=(FAN_IN_UNITS_MAX, units),
        outline_capped=path,
        outline_capped_generated=True,
    )
    return summary(
        scope,
        largest,
        full=files,
        outline=files,
        bodies=units,
        left=files,
        unread=files,
        first=path,
        child=path,
    )


def whole_summary_reserve(prefix: str, budget: Budget) -> int:
    """The compact JSON characters a reply reserves for the summary of every file whole:
    its longest form for `prefix` (each clause it can carry, BUNDLE_MAX_FILES files, the
    effective budget in tokens, EXPECTED_OUTPUT_WIDEST expected-output files), at least
    SUMMARY_PLAN_CHARS. A count's `fits` and a bundle's all-whole check reserve the same,
    so they agree on the estimate."""
    scope = Scope(
        prefix=prefix,
        files=BUNDLE_MAX_FILES,
        tokens=budget.effective,
        expected_output=EXPECTED_OUTPUT_WIDEST,
        no_mirror=True,
    )
    longest = summary(
        scope,
        budget,
        full=BUNDLE_MAX_FILES,
        outline=0,
        bodies=0,
        left=0,
        unread=0,
        first="",
        child="",
    )
    return max(SUMMARY_PLAN_CHARS, len(json.dumps(longest, ensure_ascii=False)) - 2)


def _room(
    budget: Budget, skeleton_tokens: int, skeleton_chars: int, left_out: bool
) -> tuple[bool, bool]:
    """`leaves_room`'s two checks: (in tokens, in characters)."""
    room = left_out_room(budget.effective) if left_out else 0
    return (
        skeleton_tokens + room <= budget.effective,
        budget.max_chars is None or skeleton_chars + 4 * room <= budget.max_chars,
    )


def leaves_room(
    budget: Budget, skeleton_tokens: int, skeleton_chars: int, *, left_out: bool = True
) -> bool:
    """Whether `budget` leaves room for the reply's own fields (`skeleton_*`) and, with
    `left_out`, the left-out rows' room: in its tokens, and over MCP in its characters."""
    return all(_room(budget, skeleton_tokens, skeleton_chars, left_out))


def budgets_with_room(
    budget: Budget, skeleton_tokens: int, skeleton_chars: int, *, left_out: bool = True
) -> tuple[int, int] | None:
    """The least and the largest `token_budget` from MIN_BUDGET to the largest budget of
    `budget`'s transport that leave room (`leaves_room`), None when none does. A larger
    budget has more room in tokens and, since the left-out rows' room grows with it, less
    in characters, so the budgets with room are one run."""
    mcp = budget.max_chars is not None
    sent = range(MIN_BUDGET, largest_budget(budget).budget + 1)

    def room(token_budget: int) -> tuple[bool, bool]:
        at = budget_for(token_budget, mcp=mcp)
        return _room(at, skeleton_tokens, skeleton_chars, left_out)

    least = bisect.bisect_left(sent, True, key=lambda n: room(n)[0])
    if least == len(sent) or not room(sent[least])[1]:
        return None
    end = bisect.bisect_left(sent, True, lo=least, key=lambda n: not room(n)[1])
    return sent[least], sent[end - 1]


@dataclass(frozen=True)
class Fitted:
    files: list[dict[str, Any]]  # BundleFile rows, path order
    left_out: list[dict[str, Any]]  # BundleLeftOut rows, path order, fitted to their room
    left_out_count: int
    total: int  # the reply's tokens, at most budget.effective
    summary: str


@dataclass
class _Block:
    """One file's block in the exact pass: escaped lengths, computed once."""

    f: FilePlan
    rate: float
    head_tokens: int
    head_chars: int  # its JSON besides the text, ", " included
    lines: list[str] = field(default_factory=list)
    body_len: dict[Unit, int] = field(default_factory=dict)  # header and lines, separators included
    whole_len: int = 0  # the text's escaped length
    text_len: int = 0  # the block's escaped length as it stands

    def measure(self) -> None:
        f = self.f
        if f.mode == "full":
            self.text_len = self.whole_len
        else:
            self.text_len = f.outline_len + sum(self.body_len[u] for u in f.bodies) - 2

    @property
    def tokens(self) -> int:
        return math.ceil((self.text_len + 2) / self.rate) + self.head_tokens

    @property
    def chars(self) -> int:
        return self.text_len + 2 + self.head_chars


def _block(f: FilePlan, budget: Budget) -> _Block:
    head = {"path": f.path, "blob": f.blob, "mode": "outline", "tokens": budget.effective}
    b = _Block(
        f,
        rate(f.path),
        header_tokens(f.path),
        reply_chars({**head, "text": ""}),  # the "" stands in for ", " before the next block
    )
    if f.text is not None:
        b.lines = f.text.split("\n")
        sums = [0]
        for line in b.lines:
            sums.append(sums[-1] + escaped_len(line) + 2)
        b.whole_len = sums[-1] - 2
        for u in f.units:
            last = min(u.end_line, len(b.lines))
            if u.start_line <= last:
                b.body_len[u] = escaped_len(u.header) + 2 + sums[last] - sums[u.start_line - 1]
        f.bodies = [u for u in f.bodies if u in b.body_len]  # past the blob's last line
    b.measure()
    return b


class _LeftOut:
    """The left-out list, sorted by path, and the run of it the reply carries: within
    `tokens` and `chars` (None: no bound), with its cost."""

    def __init__(self, tokens: int, chars: int | None) -> None:
        self.room = (tokens, chars)
        self.paths: list[str] = []
        self.files: dict[str, FilePlan] = {}
        # path -> row and its `json_lengths`
        self.rows: dict[str, tuple[dict[str, Any], tuple[int, int]]] = {}
        self.shown = self.tokens = self.chars = 0

    def add(self, files: Iterable[FilePlan]) -> None:
        for f in files:
            row = {
                "path": f.path,
                "tokens": file_cost_estimate(f.path, f.size_bytes),
                "reason": f.reason,
            }
            self.files[f.path] = f
            self.rows[f.path] = (row, json_lengths(row))
            bisect.insort(self.paths, f.path)
        tokens, chars = self.room
        self.shown, self.tokens, self.chars = fit_rows(
            (self.rows[p][1] for p in self.paths[:LEFT_OUT_MAX]), tokens=tokens, chars=chars
        )

    def shown_rows(self) -> list[dict[str, Any]]:
        return [self.rows[p][0] for p in self.paths[: self.shown]]


def fit(
    files: Sequence[FilePlan],
    budget: Budget,
    scope: Scope,
    skeleton: tuple[int, int],
    whole: tuple[int, int],
) -> Fitted:
    """The exact pass over a plan whose sources are read: a file whose text did not
    arrive is an outline; then the outline of a file declared without its text (left
    out), else the weakest body, else the lowest-score whole file (made an outline), else
    the last outline (left out) goes until the reply fits its tokens and, over MCP, its
    characters; then the bodies that still fit are added at their exact cost. `skeleton`
    is the (tokens, characters) of the reply without its files and left-out rows, with
    the `summary_bound`, as_of and transport allowance; `leaves_room` has checked that the
    one it was planned with leaves room. `whole` is the same with the exact summary of
    every file whole, which costs the reply while no file is demoted."""
    unread = _drop_unread(files, scope)
    # The left-out rows take their room, never more than the reply's own fields leave, so
    # a note recorded after the plan (a failed source read) comes out of it.
    room, max_chars = left_out_room(budget.effective), budget.max_chars
    left = _LeftOut(
        min(room, budget.effective - skeleton[0]),
        None if max_chars is None else min(4 * room, max_chars - skeleton[1]),
    )
    left.add(f for f in files if f.mode == "left_out")
    reply = _Reply(
        budget,
        {f.path: _block(f, budget) for f in files if f.mode != "left_out"},
        left,
        whole if all(f.mode == "full" for f in files) else skeleton,
    )
    reply.demote(skeleton)
    reply.top_up()
    return reply.render(scope, unread)


def _drop_unread(files: Sequence[FilePlan], scope: Scope) -> int:
    """A file the plan carries whole or with bodies whose text did not arrive keeps its
    outline only (left out as unreadable without one), and is not named as the next call:
    the range read reads the same mirror. How many became outlines, unless no mirror."""
    unread = 0
    for f in files:
        if f.text is None and (f.mode == "full" or f.bodies):
            f.bodies, f.ranged = [], False
            if f.outline:
                f.mode = "outline"
                unread += not scope.no_mirror
            else:
                f.mode, f.reason = "left_out", "unreadable"
    return unread


@dataclass
class _Reply:
    """The reply's blocks and left-out rows in the exact pass, with its running cost:
    `base` (a skeleton) plus every block and the left-out rows shown."""

    budget: Budget
    blocks: dict[str, _Block]
    left: _LeftOut
    base: tuple[int, int]
    tokens: int = 0
    chars: int = 0

    def __post_init__(self) -> None:
        blocks = self.blocks.values()
        self.tokens = self.base[0] + sum(b.tokens for b in blocks) + self.left.tokens
        self.chars = self.base[1] + sum(b.chars for b in blocks) + self.left.chars

    def over(self, tokens: int = 0, chars: int = 0) -> bool:
        max_chars = self.budget.max_chars
        return self.tokens + tokens > self.budget.effective or (
            max_chars is not None and self.chars + chars > max_chars
        )

    def demote(self, skeleton: tuple[int, int]) -> None:
        blocks = self.blocks.values()
        bodies = _by_fan_in(u for b in blocks for u in b.f.bodies)
        whole = ranked(b.f for b in blocks if b.f.mode == "full")
        generated = ranked(b.f for b in blocks if b.f.declared_only)  # outlines, as planned
        outlines = ranked(b.f for b in blocks if b.f.mode == "outline" and not b.f.declared_only)
        while self.over():
            if self.base != skeleton:  # a demotion lengthens the summary: cost its bound
                self.tokens += skeleton[0] - self.base[0]
                self.chars += skeleton[1] - self.base[1]
                self.base = skeleton
                continue
            if generated:
                b = self.blocks[generated.pop().path]
                b.f.mode = "left_out"
            elif bodies:
                u = bodies.pop()
                b = self.blocks[u.path]
                b.f.bodies.remove(u)
            elif whole:
                b = self.blocks[whole.pop().path]
                b.f.mode = "outline" if b.f.outline else "left_out"
                if b.f.outline:
                    bisect.insort(outlines, b.f, key=lambda f: (-f.score, f.path))
            elif outlines:
                b = self.blocks[outlines.pop().path]
                b.f.mode = "left_out"
            else:
                return  # every file left out: `leaves_room` kept room for the rest
            self._remeasure(b)

    def _remeasure(self, b: _Block) -> None:
        self.tokens, self.chars = self.tokens - b.tokens, self.chars - b.chars
        if b.f.mode == "left_out":
            del self.blocks[b.f.path]
            self.tokens, self.chars = self.tokens - self.left.tokens, self.chars - self.left.chars
            self.left.add([b.f])
            self.tokens, self.chars = self.tokens + self.left.tokens, self.chars + self.left.chars
        else:
            b.measure()
            self.tokens, self.chars = self.tokens + b.tokens, self.chars + b.chars

    def top_up(self) -> None:
        """Every body not carried that still fits, by fan-in, at its exact cost."""
        for u in _by_fan_in(
            u
            for b in self.blocks.values()
            if b.f.mode == "outline"
            for u in b.f.units
            if u in b.body_len and u not in b.f.bodies
        ):
            b = self.blocks[u.path]
            step = math.ceil((b.text_len + b.body_len[u] + 2) / b.rate) + b.head_tokens - b.tokens
            if not self.over(step, b.body_len[u]):
                b.f.bodies.append(u)
                b.text_len += b.body_len[u]
                self.tokens += step
                self.chars += b.body_len[u]

    def render(self, scope: Scope, unread: int) -> Fitted:
        out: list[dict[str, Any]] = []
        for path in sorted(self.blocks):
            b = self.blocks[path]
            f = b.f
            f.bodies.sort(key=lambda u: u.start_line)
            text = outline_text(f.outline, f.bodies, b.lines) if f.mode == "outline" else f.text
            out.append(
                {"path": path, "blob": f.blob, "mode": f.mode, "tokens": b.tokens, "text": text}
            )
        left = self.left
        outlined = [r["path"] for r in out if r["mode"] == "outline"]
        # The next calls name only what a later read serves: a file the range read serves
        # (none without a mirror), a child directory with files left out for the budget.
        named = [p for p in outlined if self.blocks[p].f.ranged]
        named += [p for p in left.paths if left.files[p].ranged]
        first = "" if scope.no_mirror else min(named, default="")
        child_tokens: dict[str, int] = {}
        for path in left.paths:
            row = left.rows[path][0]
            if row["reason"] == "budget" and (c := named_child(scope.prefix, path)):
                child_tokens[c] = child_tokens.get(c, 0) + row["tokens"]
        said = summary(
            scope,
            self.budget,
            full=len(out) - len(outlined),
            outline=len(outlined),
            bodies=sum(len(self.blocks[p].f.bodies) for p in outlined),
            left=len(left.paths),
            unread=unread,
            first=first,
            child=min(child_tokens, key=lambda c: (-child_tokens[c], c), default=""),
        )
        return Fitted(out, left.shown_rows(), len(left.paths), self.tokens, said)


def json_lengths(row: Any) -> tuple[int, int]:
    """A row's JSON length compact, as `estimate_json_tokens` reads it, and ASCII-escaped,
    which bounds the MCP text block (`reply_chars`)."""
    return len(json.dumps(row, separators=(",", ":"), ensure_ascii=False)), reply_chars(row)


def fit_rows(
    lengths: Iterable[tuple[int, int]], *, tokens: int | None, chars: int | None
) -> tuple[int, int, int]:
    """(n, tokens, chars): how many leading rows, given by their `json_lengths`, fit as a
    JSON list within `tokens` (compact, estimated) and `chars` (ASCII-escaped), and that
    list's cost in each; None is no bound."""
    n, compact, ascii_ = 0, 2, 2
    for row_compact, row_ascii in lengths:
        c, a = compact + row_compact + (n > 0), ascii_ + row_ascii + 2 * (n > 0)
        if (tokens is not None and c // 4 > tokens) or (chars is not None and a > chars):
            break
        n, compact, ascii_ = n + 1, c, a
    return n, compact // 4, ascii_
