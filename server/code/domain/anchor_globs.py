"""Globs a document declares as anchors: their syntax, their class and where they are stored.

A glob keeps `code.search`'s semantics (`search_scope.glob_to_re2`). It is stored at its
literal directory prefix under a class key (`#subtree:`, `#ext:.ts`, `#basename:Makefile`,
`#regex:`, `#all:`), so the question "which globs cover this path" is a handful of point
reads: `buckets(path)` lists the points a covering glob can sit at, the inverse of
`compile_glob`'s classes, and only the `#regex:` points need the RE2 test.

Pure: no I/O.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from typing import Any, Literal

from server.code.domain import search_scope
from server.core.caller_regex import compile_caller_regex
from server.core.errors import ValidationError

GlobClass = Literal["subtree", "ext", "basename", "regex", "all"]
GLOB_CHARS_MAX = search_scope.GLOB_CHARS_MAX
# not a setting: bounds the memory one cached RE2 program of a tenant's glob may hold
_RE2_MAX_MEM = 1 << 20

_META = re.compile(r"\*\*|\*|\?|\[|\{")
_GLOB_CHARS = frozenset("*?[{")
_EXT = re.compile(r"(\*\*/)?\*\.([^/*?\[\]{}]+)")
_BASENAME = re.compile(r"(\*\*/)?([^/*?\[\]{}]+)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_EVERYTHING = ("**", "**/*")


class GlobSyntax(ValueError):
    """A glob Loom does not read; `reason` is served in a `bad_syntax` warning: empty,
    glob_too_long, negation, backslash, control_char, parent_path, unbalanced_braces or
    bad_class."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CompiledGlob:
    text: str  # as written, a leading '/' removed and a trailing '/' read as '/**'
    prefix: str  # literal directory prefix ending in '/', '' when none
    cls: GlobClass
    key: str  # '.ts' for ext, 'Makefile' for basename, '' otherwise (case kept)
    re2: str  # search_scope.glob_to_re2(text): code.search semantics
    rank: int  # 64 * len(prefix) - wildcards: higher is nearer
    wildcards: int


def path_fault(text: str) -> str:
    """Why a file path or a glob is refused, '' when it is not: empty, negation (a
    leading `!`), backslash, control_char or parent_path (a `..` segment)."""
    if not text:
        return "empty"
    if text.startswith("!"):
        return "negation"
    if "\\" in text:
        return "backslash"
    if _CONTROL.search(text):
        return "control_char"
    if ".." in text.split("/"):
        return "parent_path"
    return ""


def is_glob(text: str) -> bool:
    """Whether `text` holds a glob metacharacter (`*`, `?`, `[`, `{`)."""
    return not _GLOB_CHARS.isdisjoint(text)


@functools.lru_cache(maxsize=256)
def _compiled(re2: str) -> Any:
    """The RE2 program of a glob's pattern. Process-wide and holding tenant patterns, so
    bounded twice: 256 entries, each at most _RE2_MAX_MEM."""
    return compile_caller_regex(re2, match_only=True, max_mem=_RE2_MAX_MEM)


def matches_re2(re2: str, path: str) -> bool:
    """Whether the glob pattern `re2` matches `path`."""
    return _compiled(re2).search(path) is not None


def matches(glob: CompiledGlob, path: str) -> bool:
    """Whether `glob` matches `path`, as `code.search` reads the glob."""
    return matches_re2(glob.re2, path)


def _split_prefix(text: str) -> tuple[str, str, bool]:
    """(literal directory prefix, the rest, whether the glob starts with `**/`)."""
    lead = text.startswith("**/")
    body = text[3:] if lead else text
    if lead or "/" not in body:
        return "", body, lead
    segments = body.split("/")
    first = next((i for i, s in enumerate(segments) if is_glob(s)), len(segments) - 1)
    prefix = "/".join(segments[:first]) + "/" if first else ""
    return prefix, "/".join(segments[first:]), lead


def _classify(text: str) -> tuple[str, GlobClass, str]:
    """(prefix, class, key) of a normalized glob. The class says which paths it matches
    beyond its prefix: every one (subtree, all), those whose base name ends with `key`
    (ext), whose base name is `key` (basename), or what its RE2 matches (regex)."""
    if text in _EVERYTHING:
        return "", "all", ""
    prefix, rest, lead = _split_prefix(text)
    if rest in _EVERYTHING:
        return prefix, ("subtree" if prefix else "all"), ""
    ext = _EXT.fullmatch(rest)
    # with a prefix, only `**/*.x` reaches any depth: `src/*.ts` is one level
    if ext and (ext[1] or not prefix):
        return prefix, "ext", "." + ext[2]
    base = _BASENAME.fullmatch(rest)
    if base and (base[1] or lead):
        return prefix, "basename", base[2]
    return prefix, "regex", ""


def compile_glob(text: str) -> CompiledGlob:
    """The stored form of a glob; GlobSyntax for one Loom does not read."""
    t = text.strip()
    if fault := path_fault(t):
        raise GlobSyntax(fault)
    t = t.removeprefix("/")
    if not t:
        raise GlobSyntax("empty")
    if t.endswith("/"):
        t += "**"
    # the stored form is bounded, as glob_to_re2 bounds what it is given
    if len(t) > GLOB_CHARS_MAX:
        raise GlobSyntax("glob_too_long")
    try:
        re2 = search_scope.glob_to_re2(t)
    except ValidationError:  # its length and emptiness are checked above
        raise GlobSyntax("unbalanced_braces") from None
    try:
        _compiled(re2)
    except ValidationError:
        raise GlobSyntax("bad_class") from None
    prefix, cls, key = _classify(t)
    wildcards = len(_META.findall(t))
    return CompiledGlob(t, prefix, cls, key, re2, 64 * len(prefix) - wildcards, wildcards)


def lookup_keys(path: str) -> list[str]:
    """Every directory prefix of `path`, '' first, then `path` itself:
    `src/billing/invoice.py` -> ['', 'src/', 'src/billing/', 'src/billing/invoice.py']."""
    parts = path.split("/")
    return ["/".join(parts[:i]) + "/" if i else "" for i in range(len(parts))] + [path]


def buckets(path: str) -> list[tuple[str, str]]:
    """The (prefix, '#class:key') points a glob covering `path` is stored at: for each
    directory a of `path` ('' first), (a, '#subtree:'), (a, '#ext:' + x) for every
    dot-suffix x of the base name ('a.test.ts' gives '.ts' and '.test.ts'),
    (a, '#basename:' + base name) and (a, '#regex:'); and ('', '#all:')."""
    base = path.rsplit("/", 1)[-1]
    suffixes = [base[i:] for i, ch in enumerate(base) if ch == "."]
    points: list[tuple[str, str]] = []
    for directory in lookup_keys(path)[:-1]:
        points.append((directory, "#subtree:"))
        points.extend((directory, "#ext:" + x) for x in suffixes)
        points.append((directory, "#basename:" + base))
        points.append((directory, "#regex:"))
    points.append(("", "#all:"))
    return points


def stored_name(glob: CompiledGlob) -> str:
    """The `qualified_name` a glob's anchor row is stored under: '#<class>:<key>'."""
    return f"#{glob.cls}:{glob.key}"
