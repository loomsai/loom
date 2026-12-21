"""A module's document drafted from the code index: the scope it covers, which of its
symbols it lists, its sections and their caps, the Markdown it renders, the digest that
says whether its inputs changed, its address and its change note.

Pure: `server.code.app.draft_doc_facts` reads the index and hands the rows in.
"""

from __future__ import annotations

import ast
import hashlib
import itertools
import json
import re
import shlex
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlencode

from server.code.domain.anchor import bare_name
from server.code.domain.extract.context_text import module_of
from server.code.domain.index import repo_documents
from server.code.domain.index.remote import entry_host_owner_name
from server.knowledge.domain.anchor_grammar import AnchorWarning, Declared, parse_entry

Section = Literal["entry_points", "public", "called_by", "calls_into", "tests"]
PurposeFrom = Literal["docstring", "readme", "model", "none"]
PublicHeading = Literal["Public symbols", "Top-level symbols"]
# What a call does with one document: write a draft, or answer why it writes none.
Step = Literal["unchanged", "skipped", "edited_since_draft", "write"]
# A scope Explore offers to draft for a file: its directory, or the module above it.
DraftTargetKind = Literal["directory", "module"]
DOC_TAG = "source-kind:code_doc"  # on every document drafted from code, with repo:<id>
INDEX_PREFIX = "code-doc-index:"  # a tree's index page's address

# The sections in the order a document prints them.
SECTIONS: tuple[Section, ...] = ("entry_points", "public", "called_by", "calls_into", "tests")
SECTION_CAPS: Mapping[Section, int] = MappingProxyType(
    {"entry_points": 50, "public": 60, "called_by": 20, "calls_into": 20, "tests": 20}
)
_HEADINGS: Mapping[Section, str] = MappingProxyType(
    {
        "entry_points": "Entry points",
        "called_by": "Called by",
        "calls_into": "Calls into",
        "tests": "Tests",
    }
)
DECISIONS_MAX = 20  # not a setting: the most decisions a document lists
PURPOSE_SENTENCES_MAX = 5  # not a setting: a Purpose is one short paragraph
PURPOSE_MAX_TOKENS = 400  # not a setting: one model call writes one short paragraph
# Raised by one when the purpose prompt changes, so every model-written purpose redrafts.
PROMPT_VERSION = "code-doc-purpose-1"
FILES_MAX = 5_000  # not a setting: the largest module a draft reads
INDEX_MODULES_MAX = 500  # not a setting: the index page's lines before "and N more"
PATH_CHARS_MAX = 1_024  # not a setting: the wire bound of `path`
# code_files.lang values that hold no symbols: a group of only these is no module.
NON_CODE_LANGS = frozenset({"doc", "config", "css", ""})

# Visibility by convention (Python, Go); every other language lists top-level symbols.
CONVENTION_LANGS = frozenset({"python", "go"})
# Languages whose qualified names are `<scope>::<name>`, so top-level is one `::`.
QUALIFIED_TOP_LEVEL_LANGS = frozenset({"python", "go", "typescript", "javascript"})
# Symbols that contain others without making them members: a C++ namespace.
CONTAINER_KINDS = frozenset({"namespace", "module", "package"})
LISTED_KINDS = frozenset(
    {"function", "class", "struct", "interface", "type", "enum", "trait", "const"}
)
KIND_WORDS: Mapping[str, str] = MappingProxyType(
    {"entry_point": "entry point", "http_route": "HTTP route", "command": "command"}
)

HEADER = (
    "Drafted by Loom from the code index at `{commit}`. It describes what the code "
    "does; the Decisions section says why where a decision was recorded."
)
EMPTY = "None found in the index."
UNREAD = "Not read this time: the code index did not answer. Redraft to fill it."
MORE = "and {n} more"
NO_PURPOSE = "Purpose: not stated in the code."
MODEL_HEADING = "Purpose (written by a model from the facts below)"
UNDECIDED_ONE = (
    "1 undecided decision touches these files; a maintainer of {repo} decides "
    "it on the [Memories page]({url}) (Status Undecided)."
)
UNDECIDED_MANY = (
    "{n} undecided decisions touch these files; a maintainer of {repo} "
    "decides them on the [Memories page]({url}) (Status Undecided)."
)
PURPOSE_WORDS: Mapping[PurposeFrom, str] = MappingProxyType(
    {
        "docstring": "purpose from the docstring",
        "readme": "purpose from README",
        "model": "purpose from a model",
        "none": "no purpose found",
    }
)
CHANGE_NOTE = (
    "Drafted from the code index at {commit}: {facts} facts, {checked} citations "
    "checked, {dropped} dropped; {purpose}{truncated}. Check the Purpose; reject it with a "
    "note if it is wrong. After publishing, add why where you know it with "
    "knowledge.upsert; a redraft then asks before replacing your edits."
)
TRUNCATED = f"; only the first {FILES_MAX:,} files under the path were read"
REPLACES_EDITS = " It replaces text edited after the last draft."
INDEX_CHANGE_NOTE = "Drafted from the code index at {commit}: an index of {n} modules."
# The `note` of each outcome, a sentence or two an agent relays to the user.
NOTE_DRAFT = (
    "Held as a draft; nobody's search returns it until {publisher} publishes it. Ask them "
    "to review it: {review_url}"
)
NOTE_UNCHANGED = (
    "Nothing changed in the code or decisions {uri} describes since its last draft; "
    "nothing was written."
)
NOTE_WAITING = " Its draft still waits for review: {review_url}"
NOTE_SKIPPED = (
    'Not drafted: {by} rejected its last draft at these same inputs on {date}: "{note}". '
    "Ask the user before drafting it again for this one path: {command} (again redrafts "
    "every document of a call)."
)
NOTE_EDITED = (
    "Not drafted: people edited {uri} after its last draft. Ask the user before replacing "
    "their edits for this one path: {command} (replace_edits replaces the edits of every "
    "document of a call); else update the marked sections by hand."
)
# An index page's: its command runs the whole tree again, the flag on every module.
NOTE_SKIPPED_INDEX = (
    'Not drafted: {by} rejected its last draft at these same inputs on {date}: "{note}". '
    "Ask the user before drafting it again: {command} runs the whole tree again, and again "
    "also redrafts each of its modules whose last draft a person rejected."
)
NOTE_EDITED_INDEX = (
    "Not drafted: people edited {uri} after its last draft. Ask the user before replacing "
    "their edits: {command} runs the whole tree again, and replace_edits also replaces the "
    "edits of each of its modules; else update the page by hand."
)

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_PARAGRAPH_END = re.compile(r"\n[ \t]*\n")
_TICKS = re.compile(r"`+")
# A character of a literal path that a `paths` glob would misread: a glob metacharacter,
# and what the anchor grammar reads as syntax (a '#' or a backslash anywhere; a leading
# '!'; a quote or white space at an end, which it strips).
_GLOB_LITERAL = re.compile(r"""[\[*?{#\\]|^[!"'`\s]|["'`\s]\Z""")
# A character that can end a Markdown line: a control character or a Unicode line or
# paragraph separator. A format character (a joiner in Persian text) stays.
_LINE_BREAKING = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# CommonMark punctuation that opens a link, an HTML tag or comment, or emphasis.
_MARKUP = re.compile(r"([\\\[\]<>*_])")
# JSON's escape of a character past U+FFFF (a UTF-16 surrogate pair), matched after any
# escaped backslash so a path's own text `\ud83d` is never taken for one.
_JSON_PAIR = re.compile(r"\\\\|\\u(d[89ab][0-9a-f]{2})\\u(d[c-f][0-9a-f]{2})")
# A model's Purpose sentence: its words, then one citation as the facts it was sent write
# them, `(path:start-end)` or `(path:line)`, then its end mark.
_CITED_SENTENCE = re.compile(
    r"(?P<text>.*?\S)\s*\((?P<path>[^()\s]+):(?P<start>\d+)(?:-(?P<end>\d+))?\)(?P<mark>[.!?]?)"
)
# A citation inside a sentence's words, which no check would read.
_INNER_CITATION = re.compile(r"\([^()\s]+:\d+(?:-\d+)?\)")


@dataclass(frozen=True, slots=True)
class Scope:
    path: str  # normalized; "" is the repository root
    is_dir: bool

    @property
    def key(self) -> str:
        """The path, or "/" for the root."""
        return self.path or "/"

    @property
    def prefix(self) -> str:
        """`path/`, which a file scope's path never starts with; "" for the root."""
        return f"{self.path}/" if self.path else ""

    @property
    def exact(self) -> str:
        """A file scope's path; "" for a directory (no file has an empty path)."""
        return "" if self.is_dir else self.path

    def covers(self, path: str) -> bool:
        return path == self.exact or path.startswith(self.prefix)


@dataclass(frozen=True, slots=True)
class Fact:
    section: Section | Literal["purpose"]
    text: str  # one line of Markdown: names as code spans, `render` escapes the rest
    path: str
    start: int  # 1-based
    end: int  # == start for a one-line citation
    symbol: str = ""  # a listed public symbol's qualified name (its inline anchor)
    rank: tuple[Any, ...] = ()  # the order inside the section; never part of the digest


@dataclass(frozen=True, slots=True)
class DecisionLine:
    key: str  # memory_key, "decision:<16 hex>"
    ref: str  # as frontmatter names it: the key in the trunk, "<trunk>/<key>" elsewhere
    scenario: str  # masked, one line
    outcome: str  # masked, one line
    version: str  # claims digest ":" outcome digest


@dataclass(frozen=True, slots=True)
class Facts:
    scope: Scope
    commit: str  # 12 hex
    files: tuple[tuple[str, str], ...]  # (path, blob sha), sorted, the covered files
    facts: tuple[Fact, ...]  # every gathered fact, uncut and unverified
    public_heading: PublicHeading
    purpose: tuple[Fact, ...]  # docstring or README sentences; () for none
    purpose_from: PurposeFrom  # docstring, readme or none: a model purpose is the op's
    files_truncated: bool  # the scope held more than FILES_MAX files
    unread: frozenset[Section] = frozenset()  # sections whose index read failed


@dataclass(frozen=True, slots=True)
class Cut:
    listed: Mapping[Section, tuple[Fact, ...]]  # at most SECTION_CAPS[s] each, ranked
    more: Mapping[Section, int]  # candidates past the cap


@dataclass(frozen=True, slots=True)
class DocText:
    scope: Scope
    repo_label: str  # owner/name
    repo_ref: str  # loom-repo value: host/owner/name, else repo:<id>
    commit: str  # 40 hex, for links
    purpose_from: PurposeFrom
    purpose: tuple[Fact, ...]  # verified purpose sentences
    cut: Cut  # verified
    public_heading: PublicHeading
    decisions: tuple[DecisionLine, ...]
    decisions_more: int
    undecided: int
    undecided_url: str  # the trunk's Memories page at Status Undecided
    link: Callable[[str, int, int], str | None]  # `citation_link` of the repository
    unread: frozenset[Section] = frozenset()


@dataclass(frozen=True, slots=True)
class IndexEntry:
    path: str  # the module's scope path
    url: str  # `library_path` of its address
    purpose: str | None  # its first purpose sentence; None when not drafted yet


def normalize_path(raw: str) -> str:
    """The scope path as code_files stores paths: '.', '/' and '' are the root (''); a
    leading './' or '/' and a trailing '/' are dropped and '//' collapsed. ValueError
    for a '.' or '..' segment elsewhere, a control character or more than
    PATH_CHARS_MAX characters."""
    p = raw.strip()
    if len(p) > PATH_CHARS_MAX:
        raise ValueError(f"path is longer than {PATH_CHARS_MAX:,} characters.")
    if any(c < " " or c == "\x7f" for c in p):
        raise ValueError("path holds a control character.")
    parts = [s for s in p.split("/") if s]
    if parts[:1] == ["."]:
        parts = parts[1:]
    if "." in parts or ".." in parts:
        raise ValueError("path holds a '.' or '..' segment; name it from the repository root.")
    return "/".join(parts)


def paths_entry_fault(scope: Scope) -> str:
    """Why the anchor grammar refuses the scope's `paths` entry, as its `bad_syntax`
    detail (`glob_too_long` for a glob past GLOB_CHARS_MAX, each escaped '[', '*', '?'
    and '{' counting three); '' when it reads it. A document whose entry it refuses
    anchors nothing, so it is not drafted: this checks a resolved path and each module
    of a tree, which `normalize_path` never sees."""
    parsed = parse_entry(_glob(scope))
    return parsed.detail if isinstance(parsed, AnchorWarning) else ""


def scope_of(path: str, file_at_path: bool) -> Scope:
    """The file at `path` when one lives there, else the directory; the root is always
    a directory."""
    return Scope(path, is_dir=not (file_at_path and path))


def targets_of(path: str) -> list[tuple[str, DraftTargetKind]]:
    """The scopes Explore offers to draft for the file at `path` (normalized, not the
    root): its directory, then its module (`module_of`, the first two segments, as
    code_files.module stores it) when that is a directory above the file's.
    `src/pkg/storage/s3.py` gives `src/pkg/storage` and `src/pkg`; `src/pkg/x.py` gives
    `src/pkg`; `src/a.py` gives `src` (its module is the file itself); `a.py` gives the
    root, ''."""
    directory = path.rpartition("/")[0]
    module = module_of(path)
    out: list[tuple[str, DraftTargetKind]] = [(directory, "directory")]
    if directory.startswith(f"{module}/"):
        out.append((module, "module"))
    return out


def all_names(symbols: Sequence[Mapping[str, Any]]) -> frozenset[str] | None:
    """A Python module's `__all__` when its value is a literal list or tuple of
    strings: the `const` symbol `__all__` stores that text as its signature, cut at 500
    characters. None for no such symbol, a cut or computed value, or another element."""
    for s in symbols:
        if s.get("name") == "__all__" and s.get("kind") == "const":
            try:
                value = ast.literal_eval(str(s.get("signature") or ""))
            except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                return None
            if isinstance(value, list | tuple) and all(isinstance(v, str) for v in value):
                return frozenset(value)
            return None
    return None


def top_level(symbols: Sequence[Mapping[str, Any]], lang: str) -> list[Mapping[str, Any]]:
    """A file's top-level symbols: one `::` in the qualified name for the languages that
    write `<scope>::<name>`; otherwise those no other symbol of the file strictly
    contains (CONTAINER_KINDS aside), read in one pass over the spans by start."""
    if lang in QUALIFIED_TOP_LEVEL_LANGS:
        return [s for s in symbols if str(s.get("qualified_name") or "").count("::") == 1]
    out: list[Mapping[str, Any]] = []
    open_spans: list[tuple[int, int]] = []
    for s in sorted(symbols, key=lambda s: (_start(s), -_end(s))):
        start, end = _start(s), _end(s)
        while open_spans and open_spans[-1][1] < start:
            open_spans.pop()
        if not any(end <= e and (b, e) != (start, end) for b, e in open_spans):
            out.append(s)
        if s.get("kind") not in CONTAINER_KINDS:
            open_spans.append((start, end))
    return out


def is_public(
    symbol: Mapping[str, Any], lang: str, *, exported: frozenset[str] | None
) -> bool | None:
    """None when `lang` has no convention here: the index stores no export flag for
    TypeScript or JavaScript. Python: top-level, and named in `exported` (its `__all__`)
    when known, else not starting with '_'. Go: top-level, starting with an upper-case
    letter."""
    if lang not in CONVENTION_LANGS:
        return None
    name = str(symbol.get("name") or "")
    if str(symbol.get("qualified_name") or "").count("::") != 1:
        return False
    if lang == "python":
        return name in exported if exported is not None else not name.startswith("_")
    return name[:1].isupper()


def public_symbols(
    symbols_by_path: Mapping[str, Sequence[Mapping[str, Any]]],
    langs: Mapping[str, str],
    *,
    is_test: Callable[[str], bool],
) -> tuple[list[Mapping[str, Any]], PublicHeading]:
    """The symbols the public section lists, from every file but tests: a Python or Go
    file's public ones, any other file's top-level ones; headed "Public symbols" only
    when every file holding one has a convention."""
    chosen: list[Mapping[str, Any]] = []
    known = True
    for path in sorted(symbols_by_path):
        rows = symbols_by_path[path]
        if is_test(path) or not any(map(_listable, rows)):
            continue
        lang = langs.get(path, "")
        if lang in CONVENTION_LANGS:
            exported = all_names(rows) if lang == "python" else None
            chosen += [s for s in rows if _listable(s) and is_public(s, lang, exported=exported)]
        else:
            known = False
            chosen += [s for s in top_level(rows, lang) if _listable(s)]
    return chosen, "Public symbols" if known else "Top-level symbols"


def public_facts(symbols: Sequence[Mapping[str, Any]], fan_in: Mapping[str, int]) -> list[Fact]:
    """One fact per listed symbol, ranked by its callers outside tests (`fan_in`, by
    symbol id), then name."""
    out = []
    for s in symbols:
        name, kind = str(s["name"]), str(s["kind"])
        # the line goes on with ", <citation>"
        doc = first_sentence(str(s.get("doc_comment") or ""), 120).removesuffix(".")
        out.append(
            Fact(
                "public",
                f"{code(name)} ({kind})" + (f": {doc}" if doc else ""),
                str(s["path"]),
                _start(s),
                _end(s),
                symbol=str(s["qualified_name"]),
                rank=(-fan_in.get(str(s["symbol_id"]), 0), name, str(s["path"]), _start(s)),
            )
        )
    return out


def entry_point_facts(facets: Sequence[Mapping[str, Any]]) -> list[Fact]:
    """One fact per entry point, HTTP route and command facet with a line."""
    out: dict[tuple[str, int, str], Fact] = {}
    for r in facets:
        kind, line = str(r["facet_kind"]), int(r["line"])
        if kind not in KIND_WORDS or line <= 0:
            continue
        name, path = str(r["name"]), str(r["path"])
        text = f"{code(name)} ({KIND_WORDS[kind]})"
        fact = Fact("entry_points", text, path, line, line, rank=(path, line, name))
        out.setdefault((path, line, text), fact)
    return list(out.values())


def called_by_facts(edges: Sequence[Mapping[str, Any]], scope: Scope) -> list[Fact]:
    """One fact per caller outside the scope and its file, citing its first call site,
    the callers with the most call sites first."""
    sites: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for e in edges:
        caller, path, line = str(e["from_qualified_name"]), str(e["path"]), int(e["line"])
        if caller and line > 0 and not scope.covers(path):
            sites.setdefault((caller, path), []).append((line, str(e["to_qualified_name"])))
    out = []
    for (caller, path), calls in sites.items():
        line, callee = min(calls)
        n = len({c[0] for c in calls})
        text = f"{code(short(caller))} calls {code(short(callee))}"
        out.append(Fact("called_by", text, path, line, line, rank=(-n, path, line, caller)))
    return out


def calls_into_facts(
    sites: Mapping[str, int], spans: Mapping[str, Mapping[str, Any]], scope: Scope
) -> list[Fact]:
    """One fact per definition outside the scope that its code calls (`sites`: target
    id to how many of the scope's call sites reach it; `spans`: target id to its span),
    citing the definition, the most called first."""
    out = []
    for target, n in sites.items():
        span = spans.get(target)
        if span is None or _start(span) <= 0 or scope.covers(str(span["path"])):
            continue
        name = str(span["qualified_name"])
        text = f"{code(short(name))}, called from {n} {'place' if n == 1 else 'places'} here"
        out.append(
            Fact(
                "calls_into",
                text,
                str(span["path"]),
                _start(span),
                _end(span),
                rank=(-n, name, target),
            )
        )
    return out


def test_facts(
    rows: Sequence[Mapping[str, Any]], first_test: Mapping[str, tuple[int, int]]
) -> list[Fact]:
    """One fact per test file of the test map's rows (strongest first), citing its first
    test function, else its first line."""
    tests: dict[str, tuple[set[str], set[str]]] = {}
    for r in rows:
        sources, methods = tests.setdefault(str(r["test_path"]), (set(), set()))
        sources.add(str(r["src_path"]))
        methods.update(str(m) for m in r["methods"])
    out = []
    for i, (path, (sources, methods)) in enumerate(tests.items()):
        k = len(sources)
        start, end = first_test.get(path, (1, 1))
        files = "file" if k == 1 else "files"
        text = f"{code(path)} tests {k} {files} here ({', '.join(sorted(methods))})"
        out.append(Fact("tests", text, path, start, end, rank=(i,)))
    return out


def docstring_facts(text: str, path: str) -> tuple[Fact, ...]:
    """A Python file's module docstring as purpose facts: its first paragraph, at most
    PURPOSE_SENTENCES_MAX sentences, each citing the docstring's lines. () when the
    text does not parse or has no docstring."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return ()
    doc = ast.get_docstring(tree, clean=True)
    if not doc:
        return ()
    node = tree.body[0]
    end = node.end_lineno or node.lineno
    return tuple(Fact("purpose", s, path, node.lineno, end) for s in _sentences(doc))


def doc_comment_facts(symbol: Mapping[str, Any]) -> tuple[Fact, ...]:
    """A Go package symbol's or a README section's doc comment as purpose facts: its
    first paragraph, each sentence citing the symbol's span."""
    path, start, end = str(symbol["path"]), _start(symbol), _end(symbol)
    if start <= 0:
        return ()
    doc = str(symbol.get("doc_comment") or "")
    return tuple(Fact("purpose", s, path, start, end) for s in _sentences(doc))


def short(qualified_name: str) -> str:
    """The last two `::` parts (`Uploader::put`), or the name."""
    return "::".join(qualified_name.split("::")[-2:])


def first_sentence(text: str, limit: int) -> str:
    """The first sentence of a doc comment on one line, cut at `limit` with '…'."""
    first = _SENTENCE_END.split(_one_line(text), maxsplit=1)[0]
    return first if len(first) <= limit else first[: limit - 1] + "…"


def code(text: str) -> str:
    """`text` as a Markdown code span: fenced by one backtick more than its longest run
    of them, and padded when it holds one."""
    if "`" not in text:
        return f"`{text}`"
    fence = "`" * (max(map(len, _TICKS.findall(text))) + 1)
    return f"{fence} {text} {fence}"


def escape_inline(text: str) -> str:
    """`text` with its code spans kept and every other `\\ [ ] < > * _` and unmatched
    backtick escaped, so text read from the repository never opens a link, an HTML
    comment or emphasis; and kept on one line, a character that can end a line written
    '?' (a git path may hold a line feed)."""
    text = _LINE_BREAKING.sub("?", text)
    out: list[str] = []
    i = 0
    while (tick := _TICKS.search(text, i)) is not None:
        out.append(_MARKUP.sub(r"\\\1", text[i : tick.start()]))
        run = tick.group()
        close = re.compile(rf"(?<!`){run}(?!`)").search(text, tick.end())
        if close is None:
            out.append("\\`" * len(run))
            i = tick.end()
        else:
            out.append(text[tick.start() : close.end()])
            i = close.end()
    out.append(_MARKUP.sub(r"\\\1", text[i:]))
    return "".join(out)


def cut(facts: Sequence[Fact]) -> Cut:
    """Each section's facts by rank, at most its cap, and how many more there were."""
    listed: dict[Section, tuple[Fact, ...]] = {}
    more: dict[Section, int] = {}
    for s in SECTIONS:
        ranked = sorted((f for f in facts if f.section == s), key=lambda f: f.rank)
        listed[s] = tuple(ranked[: SECTION_CAPS[s]])
        more[s] = max(0, len(ranked) - SECTION_CAPS[s])
    return Cut(listed, more)


def without(cut: Cut, dropped: Collection[Fact]) -> Cut:
    """The cut with the lines whose citation failed removed and `more` unchanged: a
    dropped line is counted, never replaced by a later candidate."""
    return Cut(
        {s: tuple(f for f in fs if f not in dropped) for s, fs in cut.listed.items()}, cut.more
    )


def render(d: DocText) -> tuple[str, str]:
    """(title, content). The frontmatter's values are double-quoted YAML scalars in
    ASCII (`_yaml_str`), so no path or scenario can break it; each listed decision's
    scenario follows its key as a comment. Then the title, the header, the Purpose,
    the five sections (an inline anchor for each listed public symbol after its list)
    and the Decisions. Every fact line ends in its citation, linked to the indexed
    commit when `d.link` answers a URL."""
    title = d.scope.path or d.repo_label
    out = [
        "---",
        f"loom-repo: {_yaml_str(d.repo_ref)}",
        "paths:",
        f"  - {_yaml_str(_glob(d.scope))}",
    ]
    if d.decisions:
        out.append("decisions:")
        for x in d.decisions:
            comment = "".join(c for c in _one_line(x.scenario) if c.isprintable())
            out.append(f"  - {_yaml_str(x.ref)}" + (f"  # {comment}" if comment else ""))
    out += ["---", f"# {escape_inline(title)}", "", HEADER.format(commit=d.commit[:12]), ""]
    heading = MODEL_HEADING if d.purpose_from == "model" and d.purpose else "Purpose"
    out += [f"## {heading}", "", _paragraph(d.purpose, d.link) if d.purpose else NO_PURPOSE, ""]
    for s in SECTIONS:
        facts, more = d.cut.listed.get(s, ()), d.cut.more.get(s, 0)
        out += [f"## {d.public_heading if s == 'public' else _HEADINGS[s]}", ""]
        if s in d.unread:
            out.append(UNREAD)
        elif not facts and not more:
            out.append(EMPTY)
        out += [f"- {escape_inline(f.text)}, {_citation(f, d.link)}" for f in facts]
        if more:
            out.append(f"- {MORE.format(n=more)}")
        if s == "public" and (covers := _covers(facts)):
            out += ["", *covers]
        out.append("")
    out += ["## Decisions", ""]
    out += [
        f"- {code(x.ref)}: {escape_inline(_one_line(x.scenario).rstrip('.'))}. "
        f"Decided: {escape_inline(_one_line(x.outcome))}"
        for x in d.decisions
    ] or [EMPTY]
    if d.decisions_more:
        out.append(f"- {MORE.format(n=d.decisions_more)}")
    if d.undecided:
        line = UNDECIDED_ONE if d.undecided == 1 else UNDECIDED_MANY
        out += [
            "",
            line.format(n=d.undecided, repo=escape_inline(d.repo_label), url=d.undecided_url),
        ]
    return title, "\n".join(out) + "\n"


def citation_link(
    template: str, *, forge: str, commit: str
) -> Callable[[str, int, int], str | None]:
    """A citation's link: the repository's link template at the indexed commit (which
    fills `{branch}` too), plus the line anchor GitHub and Forgejo read. None without a
    template, and for one that names `{doc_path}`: it links a rendered documentation
    site, which holds no source file."""
    lines = forge in ("github", "forgejo")
    if repo_documents.DOC_PATH in template:
        template = ""

    def link(path: str, start: int, end: int) -> str | None:
        url = repo_documents.link(template, branch=commit, path=path, commit=commit)
        if url is None or not lines:
            return url
        return f"{url}#L{start}" + (f"-L{end}" if end != start else "")

    return link


def digest(
    *,
    facts: Sequence[Fact],
    files: Sequence[tuple[str, str]],
    decisions: Sequence[DecisionLine],
    purpose_plan: str,
    unread: Collection[Section],
    files_truncated: bool,
) -> str:
    """sha256 hex of what a draft says and what it was drafted from: the listed facts
    (purpose included), the covered files' blob shas, the listed decisions' versions,
    the purpose plan, the sections left unread and whether FILES_MAX cut the files (a
    file added past the cut changes nothing else, yet the change note then says so).
    The facts are sorted, so a change of rank alone (the weekly fan-in) redrafts
    nothing; the commit, links and the undecided count are not in it."""
    body = [
        "code-doc-1",
        sorted([f.section, f.text, f.path, f.start, f.end] for f in facts),
        sorted([p, sha] for p, sha in files),
        sorted([x.key, x.version] for x in decisions),
        purpose_plan,
        ["unread", sorted(unread)],
        ["files_truncated", files_truncated],
    ]
    return _sha256(body)


def purpose_plan(source: PurposeFrom, *, text_sha: str = "", model: str = "") -> str:
    """How the purpose is written, known before any model call: a docstring or README
    by the sha of its sentences, a model by the prompt version and the model, or none.
    A model's purpose enters the digest as this plan, never as its output."""
    if source == "model":
        return f"model:{PROMPT_VERSION}:{model}"
    if source in ("docstring", "readme"):
        return f"{source}:{text_sha}"
    return "none"


def next_step(
    digest: str,
    *,
    open_digests: Collection[str],
    live_digest: str,
    rejected_digest: str,
    edited: bool,
    again: bool,
    replace_edits: bool,
) -> Step:
    """What a call does with a document whose inputs digest to `digest`:
    `unchanged` when an open draft or the live document was drafted at it, so nothing is
    asked of a model and nothing is written; `skipped` when a person rejected the last
    draft at it, unless `again`; `edited_since_draft` when people edited the live text
    after its last draft, or Loom never drafted it (`edited`), unless `replace_edits`;
    else `write`."""
    if digest in open_digests or digest == live_digest:
        return "unchanged"
    if digest == rejected_digest and not again:
        return "skipped"
    if edited and not replace_edits:
        return "edited_since_draft"
    return "write"


def citation_text(f: Fact) -> str:
    """`path:start-end`, or `path:line` for a one-line fact."""
    return f"{f.path}:{f.start}" if f.start == f.end else f"{f.path}:{f.start}-{f.end}"


def model_sentences(answer: str) -> tuple[list[Fact], int]:
    """A model's Purpose answer as purpose facts, one a sentence that ends in a citation,
    taken off its text, with its end mark kept; and how many sentences end in none (or in
    a range that ends before it starts, or hold another citation, which is never checked)."""
    kept: list[Fact] = []
    uncited = 0
    for s in _SENTENCE_END.split(_one_line(answer)):
        m = _CITED_SENTENCE.fullmatch(s)
        start = int(m["start"]) if m else 0
        end = int(m["end"] or start) if m else 0
        if m is None or end < start or _INNER_CITATION.search(m["text"]):
            uncited += bool(s)
            continue
        text = m["text"] if m["text"][-1] in ".!?" else m["text"] + (m["mark"] or ".")
        kept.append(Fact("purpose", text, m["path"], start, end))
    return kept, uncited


def cited_within(path: str, start: int, end: int, given: Sequence[Fact]) -> bool:
    """Whether a model sentence's citation copies one of the facts it was given: the same
    path, and its lines inside that fact's. A line the verifier would resolve but no given
    fact cites does not hold: the model saw only the facts."""
    return any(f.path == path and f.start <= start and end <= f.end for f in given)


def publisher(*, in_trunk: bool, repo_label: str, namespace: str) -> str:
    """Who publishes a draft: a maintainer of the repository on its trunk, else a writer
    of the namespace."""
    return f"a maintainer of {repo_label}" if in_trunk else f"a writer of {namespace}"


def repo_ref(git_remote: str, repo: str, repo_id: str) -> str:
    """How a document names its repository (`loom-repo`, and its address outside the
    trunk): `host/owner/name` of the entry `repo` fetched from `git_remote`, else
    `repo:<id>` where the entry names no host, owner and name. An entry whose remote is
    a path on the machine is named by its name, never by the folders of a path."""
    return entry_host_owner_name(git_remote, repo) or f"repo:{repo_id}"


def address(*, scope: Scope, in_trunk: bool, repo_ref: str) -> str:
    """`code-doc:<scope key>` in the repository's trunk, `code-doc:<repo_ref>/<path>`
    elsewhere."""
    return _address("code-doc:", scope, in_trunk, repo_ref)


def index_address(*, scope: Scope, in_trunk: bool, repo_ref: str) -> str:
    """The index page's address, by `address`'s rule."""
    return _address(INDEX_PREFIX, scope, in_trunk, repo_ref)


def library_path(namespace: str, source_uri: str) -> str:
    # every build serves /library; the page moves it to /documents
    return "/library?" + urlencode({"namespace": namespace, "doc": source_uri})


def from_code_command(path: str, *, repo: str, namespace: str | None, flag: str = "") -> str:
    """The `loom docs from-code` command that drafts `path`, as a shell runs it."""
    cmd = f"loom docs from-code {shlex.quote(path or '.')} --repo {shlex.quote(repo)}"
    if namespace:
        cmd += f" --namespace {shlex.quote(namespace)}"
    return f"{cmd} {flag}" if flag else cmd


def change_note(
    *,
    commit: str,
    facts: int,
    checked: int,
    dropped: int,
    purpose_from: PurposeFrom,
    replaces_edits: bool,
    files_truncated: bool,
) -> str:
    """The draft's change note: at most 400 characters with 6-digit counts, within the
    500 a change note takes."""
    note = CHANGE_NOTE.format(
        commit=commit[:12],
        facts=facts,
        checked=checked,
        dropped=dropped,
        purpose=PURPOSE_WORDS[purpose_from],
        truncated=TRUNCATED if files_truncated else "",
    )
    return note + REPLACES_EDITS if replaces_edits else note


def modules_count(n: int, *, more_exist: bool) -> str:
    """A count of modules as a page writes it: `1,234`, or `2,000+` when the read stopped at
    `n` and more exist."""
    return f"{n:,}+" if more_exist else f"{n:,}"


def index_page(
    root: Scope, entries: Sequence[IndexEntry], *, more: str, repo_label: str, commit: str
) -> tuple[str, str]:
    """(title, content) of a tree's index page: a line per module with its link and
    first purpose sentence, or `not drafted yet`, then `and N more` with `more`, the
    modules past `entries` as `modules_count` writes them ('' none). Its lines name
    documents, not code, so they cite nothing."""
    title = f"{root.path or repo_label}: modules"
    out = [f"# {escape_inline(title)}", "", HEADER.format(commit=commit[:12]), ""]
    for e in entries:
        if e.purpose is None:
            out.append(f"- {escape_inline(e.path)}: not drafted yet")
        else:
            out.append(
                f"- [{escape_inline(e.path)}]({e.url})"
                + (f": {escape_inline(e.purpose)}" if e.purpose else "")
            )
    if more:
        out.append(f"- {MORE.format(n=more)}")
    return title, "\n".join(out) + "\n"


def index_digest(entries: Sequence[IndexEntry], *, more: str) -> str:
    """sha256 hex of the index page's modules, their purposes (links aside) and the count
    past them."""
    return _sha256(["code-doc-index-1", [[e.path, e.purpose] for e in entries], more])


def _start(s: Mapping[str, Any]) -> int:
    return int(s.get("start_line") or 0)


def _end(s: Mapping[str, Any]) -> int:
    return max(int(s.get("end_line") or 0), _start(s))


def _listable(s: Mapping[str, Any]) -> bool:
    """A kind the public section lists, with a span to cite."""
    return s.get("kind") in LISTED_KINDS and _start(s) > 0


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _sentences(doc: str) -> list[str]:
    """The first paragraph's sentences, on one line each, at most PURPOSE_SENTENCES_MAX."""
    paragraph = _one_line(_PARAGRAPH_END.split(doc.strip(), maxsplit=1)[0])
    return [s for s in _SENTENCE_END.split(paragraph) if s][:PURPOSE_SENTENCES_MAX]


def _glob(scope: Scope) -> str:
    """The `paths` glob of the scope, which the anchor grammar reads as written and which
    matches the scope's literal path: a glob metacharacter is written as the
    one-character class `search_scope.glob_to_re2` matches literally (`app/[slug]`
    covers that directory, not `app/s`), a character the grammar reads as syntax as `?`
    (`bindings/c#` covers `bindings/c#` and any sibling differing in that character).
    A file whose path needs neither is its plain path."""
    literal = _GLOB_LITERAL.sub(_glob_char, scope.path)
    if scope.is_dir:
        return f"{literal}/**" if literal else "**"
    if "/" in literal or literal == scope.path:
        return literal
    # A glob without a '/' matches its base name at any depth, and the grammar drops a
    # leading '/', so a root file's glob ends in an empty-or-'/' alternation: its '/'
    # anchors the glob at the root, and no indexed path ends in '/'.
    return literal + "{,/}"


def _glob_char(m: re.Match[str]) -> str:
    return f"[{m[0]}]" if m[0] in "[*?{" else "?"


def _yaml_str(value: str) -> str:
    """`value` as a double-quoted YAML scalar in ASCII: its JSON string, whose escapes
    YAML reads, with a character past U+FFFF written as YAML's `\\U` escape, since YAML
    reads JSON's surrogate pair as two lone surrogates."""
    return _JSON_PAIR.sub(_astral, json.dumps(value))


def _astral(m: re.Match[str]) -> str:
    if m[1] is None:
        return m[0]  # an escaped backslash
    point = 0x10000 + ((int(m[1], 16) - 0xD800) << 10) + int(m[2], 16) - 0xDC00
    return f"\\U{point:08x}"


def _citation(f: Fact, link: Callable[[str, int, int], str | None]) -> str:
    text = escape_inline(citation_text(f))
    url = link(f.path, f.start, f.end)
    return f"[{text}]({url})" if url else text


def _paragraph(purpose: Sequence[Fact], link: Callable[[str, int, int], str | None]) -> str:
    """The purpose sentences as one paragraph, each run of sentences with one citation
    followed by it once."""
    runs = itertools.groupby(purpose, key=lambda f: (f.path, f.start, f.end))
    return " ".join(
        " ".join(escape_inline(f.text) for f in group) + f" ({_citation(group[0], link)})"
        for group in (list(g) for _, g in runs)
    )


def _covers(facts: Sequence[Fact]) -> list[str]:
    """An inline anchor per listed symbol whose entry the anchor grammar reads (it
    refuses a path holding a glob metacharacter, a '#' or a backslash), a path with
    white space quoted; a path holding a quote or a control character is left out."""
    out: dict[str, None] = {}
    for f in facts:
        entry = f"{f.path}#{bare_name(f.symbol)}"
        if '"' in entry or not entry.isprintable() or not isinstance(parse_entry(entry), Declared):
            continue
        out[f'"{entry}"' if " " in entry else entry] = None
    return [f"<!-- loom:covers {entry} -->" for entry in out]


def _address(kind: str, scope: Scope, in_trunk: bool, repo_ref: str) -> str:
    return kind + (scope.key if in_trunk else f"{repo_ref}/{scope.path}")


def _sha256(body: Any) -> str:
    return hashlib.sha256(json.dumps(body, separators=(",", ":")).encode()).hexdigest()
