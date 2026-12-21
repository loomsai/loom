"""Code anchors: a memory's claim about code, resolved to the definition it names and
followed as the code changes.

Identity is the tree-sitter (path, qualified_name): every indexed language has it right
after ingest, and the compiler tier hashes signatures differently, so a `symbol_id` is no
identity across tiers. Overloads share that identity and are one target. A claim is
linked only when it resolves to one target; a homonym is skipped, never linked.
Definitions are what tree-sitter finds in the file at a commit: the index only proposes
where to look.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

from server.code.domain.anchor_state import definition_state, fingerprint
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.lang_go import go_dir_scope
from server.code.domain.extract.lang_rust import module_scope_rust
from server.code.domain.extract.treesitter import lang_for_path
from server.code.domain.markdown_code import TICKED
from server.code.domain.python_names import import_forms

_TICKS = re.compile(r"`([^`\n]{3,160})`")
# One code name as written: `Name`, `A::b`, `a.b`, `~Dtor`.
IDENT = re.compile(r"~?[A-Za-z_]\w*(?:(?:::|\.)~?[A-Za-z_]\w*)*")
_PYTEST_NODE_ID = re.compile(
    r"(?<![\w./\\-])(?:[A-Za-z]:)?(?:[\w.-]*[/\\])+[\w.-]+\.py(?:::[^\W\d]\w*)+"
)
_PYTEST_PARAM_TOKENS = re.compile(r"[\[\]`\r\n]")
_QUALIFIED = re.compile(r"\b[A-Za-z_]\w*(?:::~?[A-Za-z_]\w*)+")
_DOTTED_CALL = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?=\()")
_EMPTY_CALL = re.compile(r"\b[A-Za-z_]\w{3,}(?=\(\))")
_CAMEL = re.compile(r"\b(?:[a-z]+[A-Z]|[A-Z][a-z0-9]+[A-Z])[A-Za-z0-9]*\b")
_SNAKE = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]{2,}\b")
_MIN_BARE = 4


class Shape(NamedTuple):
    """A declaration's rename shapes: its tokens with the declared name blanked, and its
    bare uses of that name blanked too. A rename alone leaves them the same."""

    # every bare use of the name (call or read) blanked; '' when a use inside may mean
    # something else (a parameter or local of that name, a call that may be another's)
    exact: str
    # only the bare calls blanked: a rename matching on this alone may be another's
    calls: str
    # every bare use blanked, whatever it may mean: likewise
    reads: str


NO_SHAPE = Shape("", "", "")
# the baseline of a changed link whose original text is gone: no fingerprint matches it
NO_BASELINE = "-"


@dataclass(frozen=True)
class Definition:
    path: str
    qualified_name: str
    name: str
    symbol_id: str = ""
    start_line: int = 0
    end_line: int = 0
    # The fingerprint of the definition's text, all overloads together.
    body_hash: str = ""
    # Its rename shapes, over all overloads; NO_SHAPE where no grammar parses it.
    shape: Shape = NO_SHAPE
    # the index's kind: function, class, struct, …
    kind: str = ""
    # what the judge reads of it: every declaration its fingerprint covers, each under the
    # conditions that select it (`Prints.shown`)
    shown: str = ""
    # the prints of its heads, of its text but docstrings, and of its own statements with
    # each member as a placeholder ('' for a leaf): `Prints.signature`, `doc_blind`, `own`
    sig_hash: str = ""
    doc_blind_hash: str = ""
    own_hash: str = ""
    # a container's (member name, member fingerprint), source order (`Prints.members`)
    member_prints: tuple[tuple[str, str], ...] = ()
    # a container's direct members, each its name and head, in source order
    # (`Prints.member_heads`); '' for a leaf
    members_sig: str = ""
    # the line naming each of those members, stripped: what a reviewer reads of them
    member_lines: tuple[str, ...] = ()


@dataclass(frozen=True)
class Link:
    """One anchor: a symbol (or, with `qualified_name` '', the file) a memory is about.
    `body_hash` is the definition's fingerprint when the memory was written,
    `checked_hash` at the last check (a new edit to changed code moves it); a file
    link's are those of the lines its memory cites (`cited_fingerprint`)."""

    path: str
    qualified_name: str = ""
    body_hash: str = ""
    state: str = "fresh"
    changed_since: str = ""
    start_line: int = 0
    end_line: int = 0
    checked_hash: str = ""
    # its renamed class carried it: what surrounds it changed, so it reads changed until
    # a revalidation, whatever its own text
    carried: bool = False
    # where the memory was written against (its path and name then): a link elsewhere
    # reads moved. A new link is anchored where it is.
    anchored_path: str = ""
    anchored_name: str = ""
    # the file its qualified name was last read in, when that file has since moved on
    # without it (code not found): where its old text and module are
    checked_path: str = ""
    # the definition's other prints where the last check found it ('' when it found none
    # or the link is a file's): what a document anchor compares with its baselines. Never
    # stored for a memory.
    checked_sig_hash: str = ""
    checked_doc_blind_hash: str = ""
    checked_own_hash: str = ""
    checked_member_prints: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.anchored_path:
            object.__setattr__(self, "anchored_path", self.path)
            object.__setattr__(self, "anchored_name", self.qualified_name)

    def moved_from_anchor(self, path: str, qualified_name: str) -> bool:
        """`path`/`qualified_name` is not where the memory says the code is."""
        return (path, qualified_name) != (self.anchored_path, self.anchored_name)

    @property
    def read_path(self) -> str:
        """The file its qualified name was last read in."""
        return self.checked_path or self.path

    def matched_baseline(self) -> bool:
        """Its last check found the text the memory was written against (whatever state
        it reads now: an unresolved or missing link keeps both hashes)."""
        return not self.carried and self.body_hash == self.checked_hash


def bare_name(name: str) -> str:
    return re.split(r"::|\.", name)[-1]


class Mention(NamedTuple):
    name: str
    # a bare camelCase or snake_case word of the prose (`GitHub`, `max_threads`): it is
    # code only where the memory's files define it
    in_prose: bool


_RECEIVER = re.compile(r"^(?:self|cls|this)\.")


def _pytest_parameter_ends(text: str, start: int) -> dict[int, int]:
    """Pair nested brackets without crossing lines or backticks."""
    openings: list[int] = []
    ends: dict[int, int] = {}
    for token in _PYTEST_PARAM_TOKENS.finditer(text, start):
        if token[0] == "[":
            openings.append(token.start())
        elif token[0] != "]":
            openings.clear()
        elif openings:
            ends[openings.pop()] = token.end()
    return ends


def _mask_pytest_nodes(text: str) -> str:
    parts: list[str] = []
    parameter_ends: dict[int, int] | None = None
    end = 0
    for node in _PYTEST_NODE_ID.finditer(text):
        if node.start() < end:
            continue
        parts.append(text[end : node.start()])
        end = node.end()
        if text.startswith("[", end):
            if parameter_ends is None:
                parameter_ends = _pytest_parameter_ends(text, end)
            end = parameter_ends.get(end, end)
        # Keep the span so backticks still pair.
        parts.append(" " * (end - node.start()))
    parts.append(text[end:])
    return "".join(parts)


def mentions(text: str, *, cap: int = 16) -> list[Mention]:
    """The first `cap` code-shaped names in `text`, each once: its backticked identifiers
    in text order, then by kind (`A::b`, `a.b(` calls, `f()` calls, camelCase /
    PascalCase, snake_case), each kind in text order; so a backticked name is never
    capped out by one of the prose. Plain words never qualify, and a part of a qualified
    name is not a mention of its own."""
    text = _mask_pytest_nodes(text or "")
    found: list[tuple[int, int, str, bool]] = []
    for m in _TICKS.finditer(text):
        span = m.group(1).strip().split("(", 1)[0]
        if IDENT.fullmatch(span):
            found.append((m.start(), m.end(), span, False))
    for rx, in_prose in (
        (_QUALIFIED, False),
        (_DOTTED_CALL, False),
        (_EMPTY_CALL, False),
        (_CAMEL, True),
        (_SNAKE, True),
    ):
        found.extend((m.start(), m.end(), m.group(0), in_prose) for m in rx.finditer(text))
    # the spans inside another: by start, the longer first, each against the furthest
    # end reached before it
    inside: set[tuple[int, int]] = set()
    reach = -1
    for start, end in sorted({(s, e) for s, e, _, _ in found}, key=lambda x: (x[0], -x[1])):
        if end <= reach:
            inside.add((start, end))
        reach = max(reach, end)
    out: dict[str, bool] = {}
    for start, end, spelled, in_prose in found:
        name = _RECEIVER.sub("", spelled)  # `self.read_rows()` names `read_rows`
        if (start, end) not in inside and mention_worthy(name):
            out[name] = out.get(name, True) and in_prose  # backticked anywhere: not prose
    return [Mention(name, in_prose) for name, in_prose in list(out.items())[:cap]]


def mention_worthy(name: str) -> bool:
    """A name `mentions` keeps: qualified (`Reader.get`: resolution decides), or a bare
    name of _MIN_BARE or more characters."""
    return "::" in name or "." in name or len(bare_name(name).lstrip("~")) >= _MIN_BARE


class Span(NamedTuple):
    """A name written as code: where it is in the text and how it is spelled, without
    the `self.`, `cls.` or `this.` before it (`receiver`, '' when it has none)."""

    start: int
    end: int
    name: str
    receiver: str = ""


# what quotes code and names none: a fenced block (an unclosed one runs to the end), a
# URL, a quoted string (an apostrophe inside a word opens none). The fence is not
# `markdown_code`'s, which reads "```a``` b" as a code span and closes a longer fence
# only on as long a line: a change to what this parse yields raises
# `anchor_grammar.PARSE_VERSION` and the `code_rename_edits` rule's version.
_FENCED = re.compile(r"^[ \t]*(```|~~~)[^\n]*\n.*?(?:^[ \t]*\1[^\n]*$|\Z)", re.M | re.S)
_URL = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s`]+")
_QUOTED = re.compile(r"\"[^\"\n]*\"|(?<!\w)'[^'\n]+'(?!\w)")
_TICKED_NAME = re.compile(rf"\s*({IDENT.pattern})(?:\(\))?\s*")
# what joins a name to something longer when it touches it: a path, a flag, an anchor,
# an assignment, an address, a quote
_JOINS_BEFORE = frozenset("/-#=@\"'.:")
_JOINS_AFTER = frozenset("/-#=@\"'")
_FILE_SUFFIX = re.compile(r"\.\w")


def _joined(text: str, start: int, end: int) -> bool:
    """What is written from `start` to `end` is a part of something longer: a path, a
    flag, a URL fragment, an assignment, a file name."""
    before = text[start - 1] if start else " "
    after = text[end] if end < len(text) else " "
    return before in _JOINS_BEFORE or after in _JOINS_AFTER or bool(_FILE_SUFFIX.match(text, end))


def code_spans(text: str) -> tuple[list[Span], list[tuple[int, int]]]:
    """The names `text` writes as code, in text order, and the spans that quote code
    without naming any. A name is a whole backticked identifier (`` `Reader.get` ``,
    `` `load_rows()` ``), an `A::b`, or a call written `a.b(` or `f()`; never a word
    of the prose, which `mentions` reads and a rewrite may not. Quoted are a fenced
    block, a URL, a quoted string and a backticked span that is more than one name. A
    name joined to something longer (`--load_rows`, `load_rows.py`, `x=Reader::get`)
    is neither."""
    quoted: list[tuple[int, int]] = []
    found: list[Span] = []

    def blank(m: re.Match[str]) -> str:
        quoted.append(m.span())
        return re.sub(r"[^\n]", " ", m[0])

    def ticked(m: re.Match[str]) -> str:
        name = _TICKED_NAME.fullmatch(m[1])
        if name is None:
            return blank(m)
        if not _joined(m.string, m.start(), m.end()):
            found.append(_span(m.start(1) + name.start(1), name[1]))
        return " " * len(m[0])

    masked = _mask_pytest_nodes(text or "")
    for rx in (_FENCED, _URL, _QUOTED):
        masked = rx.sub(blank, masked)
    masked = TICKED.sub(ticked, masked)
    for rx in (_QUALIFIED, _DOTTED_CALL, _EMPTY_CALL):
        found.extend(
            _span(m.start(), m[0]) for m in rx.finditer(masked) if not _joined(masked, *m.span())
        )
    return sorted(found), sorted(quoted)


def _span(start: int, spelled: str) -> Span:
    """The span of a name spelled `spelled` at `start`, its receiver apart."""
    name = _RECEIVER.sub("", spelled)
    receiver = spelled[: len(spelled) - len(name)]
    return Span(start + len(receiver), start + len(spelled), name, receiver)


def code_shaped(word: str) -> bool:
    """`word` alone is a name `mentions` reads in prose: camelCase, PascalCase or
    snake_case."""
    return bool(_CAMEL.fullmatch(word) or _SNAKE.fullmatch(word))


def names_symbol(mention: str, qualified_name: str, path: str) -> bool:
    """`mention` is the qualified name or a `::`- / `.`-separated suffix of it."""
    m, q = mention.replace("::", "."), qualified_name.replace("::", ".")
    return any(
        form == m or form.endswith("." + m)
        for form in (q, *import_forms(path, qualified_name.split("::")))
    )


def path_matches(path: str, ref: str) -> bool:
    """`ref` (a memory's files entry: repo-relative or a bare filename) names `path`."""
    return path == ref or path.endswith("/" + ref) or ref.endswith("/" + path)


def resolve(
    mention: str, defs: Sequence[Definition], files: Sequence[str], *, in_prose: bool = False
) -> Definition | None:
    """The one target `mention` names: the only match inside the memory's `files`, else
    (unless it is a word of the prose) the only match anywhere. None when nothing or more
    than one target matches."""
    targets: dict[tuple[str, str], Definition] = {}
    for d in sorted(defs, key=lambda d: d.start_line):
        if names_symbol(mention, d.qualified_name, d.path):
            targets.setdefault((d.path, d.qualified_name), d)
    if files:
        inside = [d for d in targets.values() if any(path_matches(d.path, f) for f in files)]
        if inside:
            return inside[0] if len(inside) == 1 else None
    if in_prose:
        return None
    return next(iter(targets.values())) if len(targets) == 1 else None


_ORDINAL = re.compile(r"(?<=.)#\d+$")


def unnumbered(name: str) -> str:
    """`name` without the index's ordinal: `load_rows#2` is its second `load_rows`."""
    return _ORDINAL.sub("", name)


def extension(path: str) -> str:
    """`path`'s extension, lowercased, with its dot; '' when it has none."""
    file = path.rsplit("/", 1)[-1]
    return file[file.rfind(".") :].lower() if "." in file else ""


def language(path: str) -> str:
    """The language the index parses `path` as by its name; '' for one it names by its
    content or not at all."""
    return lang_for_path(path) or detect_by_extension(path)


def _pathless(path: str) -> bool:
    """A C or C++ file: its names never carry the path, so a namespace named like its file
    is still a namespace."""
    return language(path) == "cpp"


def local_name(qualified_name: str, path: str) -> str:
    """`qualified_name` without the part its path makes, dot-separated: the module; for
    Go the package (its directory and name: a file has one package clause, and a move
    may rename it); for Rust the crate and module path; whole for C and C++."""
    file, ext = path.rsplit("/", 1)[-1], extension(path)
    if _pathless(path):
        return qualified_name.replace("::", ".")
    if ext == ".go":
        scope = go_dir_scope(path.rsplit("/", 1)[0] if "/" in path else "") + "."
        if qualified_name.startswith(scope):
            rest = qualified_name[len(scope) :]
            return (rest.partition("::")[2] or rest).replace("::", ".")
    if ext == ".rs":
        scope = module_scope_rust(path) + "::"
        if qualified_name.startswith(scope):
            return qualified_name[len(scope) :].replace("::", ".")
    q = qualified_name.replace("::", ".")
    stem = path[: path.rfind(".")] if "." in file else path
    directory = path.rsplit("/", 1)[0] if "/" in path else ""
    for prefix in (stem, directory):
        p = prefix.replace("/", ".")
        if p and q.startswith(p + "."):
            return q[len(p) + 1 :]
    return q


def cited_names(found: Sequence[Mention]) -> list[str]:
    """The bare names of a memory's mentions `found`, each once, of `_MIN_BARE` or more
    characters: a shorter one, the `get` of `Reader.get`, is a word of any file."""
    names = (bare_name(m.name).lstrip("~") for m in found)
    return list(dict.fromkeys(n for n in names if len(n) >= _MIN_BARE))


# not a setting: a file link's stored fingerprint is of the lines this selects
_MAX_CITED_LINES = 8


def cited_lines(lines: Sequence[str], names: Sequence[str]) -> list[str]:
    """The lines of a file that hold one of `names` as a whole word, in file order, runs
    of whitespace as one space: what a memory linked to the file says of it. An edit to
    a line that holds none of `names`, a shift of these and a new indentation leave them
    as they were. A name on more than `_MAX_CITED_LINES` lines is a word of the file
    (`None`, `self`) and selects none: an edit that takes a name across that count
    changes the lines selected."""
    held: set[int] = set()
    for name in names:
        word = re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)")
        on = [i for i, line in enumerate(lines) if word.search(line)]
        if len(on) <= _MAX_CITED_LINES:
            held.update(on)
    return [" ".join(lines[i].split()) for i in sorted(held)]


def cited_fingerprint(lines: Sequence[str], names: Sequence[str]) -> str:
    """A file link's fingerprint: its `cited_lines`; '' when the file holds none."""
    return fingerprint(cited_lines(lines, names))


def locate(
    link: Link,
    path_now: str,
    here: Sequence[Definition],
    *,
    renamed: Definition | None = None,
    elsewhere: Sequence[Definition] = (),
) -> Definition | None:
    """Where a symbol link's definition is now, in order: its qualified name at
    `path_now`; its name inside the module after a file move; `renamed`; or the one
    same name in `elsewhere`. None when none of these; a namesake in another scope never
    counts."""
    same = [d for d in here if d.qualified_name == link.qualified_name]
    if same:
        return same[0]
    # its module renamed: the file moved, or a Go package clause was renamed in place
    local = local_name(link.qualified_name, link.read_path)
    moved = {d.qualified_name: d for d in here if local_name(d.qualified_name, path_now) == local}
    if len(moved) == 1:
        return next(iter(moved.values()))
    if renamed is not None:
        return renamed
    paths = {d.path: d for d in elsewhere if d.qualified_name == link.qualified_name}
    if len(paths) == 1 and not _pathless(link.read_path):
        return next(iter(paths.values()))
    # moved, unchanged, into another module: the one with its name and its text
    texts = {link.body_hash, link.checked_hash} - {""}
    unchanged = {
        (d.path, d.qualified_name): d
        for d in elsewhere
        if local_name(d.qualified_name, d.path) == local and d.body_hash in texts
    }
    return next(iter(unchanged.values())) if len(unchanged) == 1 else None


def recheck(
    link: Link,
    *,
    path_now: str,
    here: Sequence[Definition] = (),
    renamed: Definition | None = None,
    renamed_exactly: bool = True,
    elsewhere: Sequence[Definition] = (),
    uncertain: bool = False,
    carried: bool = False,
    cited: str = "",
    head: str,
) -> Link:
    """The link once its code is read at `head`, where its file is `path_now` ('' when
    deleted) defining `here`: found (`locate`), or `unresolved` when `uncertain`, else
    `missing`. A link not found keeps its name and follows its file, so a revert finds
    it again. A file link's code is the lines its memory cites, `cited` their
    fingerprint at `head` (`cited_fingerprint`): it reads `changed` while they are not
    the ones it was written against, and one written against none takes the first it
    finds as its baseline."""
    if not link.qualified_name:
        if not path_now:
            return _in_state(link, "missing", head)
        if link.body_hash and cited != link.body_hash:
            state = "changed"
        else:
            state = "moved" if link.moved_from_anchor(path_now, "") else "fresh"
        return replace(
            _in_state(link, state, head),
            path=path_now,
            body_hash=link.body_hash or cited,
            checked_hash=cited,
            **_UNPRINTED,
        )
    d = locate(link, path_now, here, renamed=renamed, elsewhere=elsewhere)
    if d is None:
        lost = _in_state(link, "unresolved" if uncertain else "missing", head)
        path = path_now or link.path
        return replace(
            lost,
            path=path,
            checked_path="" if path == link.read_path else link.read_path,
            **_UNPRINTED,
        )
    if d is renamed and carried:
        link = replace(link, carried=True)
    elif d is renamed and renamed_exactly and link.matched_baseline():
        # only the name changed since a check that matched the baseline: it is the new one
        link = replace(link, body_hash=d.body_hash)
    state = definition_state(
        link.body_hash,
        d.body_hash,
        moved=link.moved_from_anchor(d.path, d.qualified_name),
        carried=link.carried,
    )
    return replace(
        _in_state(link, state, head),
        path=d.path,
        checked_path="",
        qualified_name=d.qualified_name,
        body_hash=link.body_hash or d.body_hash,
        checked_hash=d.body_hash,
        start_line=d.start_line,
        end_line=d.end_line,
        checked_sig_hash=d.sig_hash,
        checked_doc_blind_hash=d.doc_blind_hash,
        checked_own_hash=d.own_hash,
        checked_member_prints=d.member_prints,
    )


# a link whose check found no definition: no prints to compare
_UNPRINTED: dict[str, Any] = {
    "checked_sig_hash": "",
    "checked_doc_blind_hash": "",
    "checked_own_hash": "",
    "checked_member_prints": (),
}


def _in_state(link: Link, state: str, head: str) -> Link:
    """`link` in `state`; `changed_since` is the commit it entered that state at."""
    if state in ("fresh", "moved"):
        return replace(link, state=state, changed_since="")
    since = link.changed_since if link.state == state else head
    return replace(link, state=state, changed_since=since)
