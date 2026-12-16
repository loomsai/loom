"""Identifier rules per language, and the whole-word scan of an identifier in text. Pure.

`lang` is a grammar name: "python" reads Python's rules; "typescript", "tsx" and
"javascript" read JavaScript's, with TypeScript's type-name rules for the TS grammars.
The scan is lexical and not string-aware: `identifier_columns` serves the files a rename
plan does not parse, and `word_starts` is also the lexical find whose matches the
tree-sitter pass in `server/code/domain/rename/` classifies.
"""

from __future__ import annotations

import keyword
import re
import unicodedata
from collections.abc import Iterator

_JS = frozenset({"typescript", "tsx", "javascript"})
_TS = frozenset({"typescript", "tsx"})

JS_RESERVED = frozenset(
    "break case catch class const continue debugger default delete do else enum export"
    " extends false finally for function if import in instanceof new null return super"
    " switch this throw true try typeof var void while with yield let static implements"
    " interface package private protected public await arguments eval".split()
)
# TypeScript refuses these as the name of a class, interface, type alias or enum.
TS_TYPE_RESERVED = frozenset(
    "any unknown never number bigint boolean string symbol void object undefined".split()
)
TYPE_KINDS = frozenset({"class", "interface", "type", "enum"})
# A member with one of these names is the language's own machinery, never one to rename.
MEMBER_RESERVED = frozenset({"constructor", "prototype", "__proto__"})

# The ASCII bytes an identifier continues with. A non-ASCII neighbour is decoded and judged
# by `_continues_name`: `é` continues a name, `’` and `—` do not.
_WORD_BYTES = {"python": rb"A-Za-z0-9_"} | dict.fromkeys(_JS, rb"$A-Za-z0-9_")
_JOINERS = frozenset("\u200c\u200d")  # ZWNJ and ZWJ continue a JavaScript name


def _js_identifier(name: str) -> bool:
    """Unicode ID_Start then ID_Continue, as near as Python's `isidentifier` reads them:
    `$` is a letter, and ZWNJ and ZWJ continue a name."""
    head, rest = name[:1], name[1:]
    tail = "_" + "".join(c for c in rest if c not in _JOINERS).replace("$", "_")
    return (head in ("$", "_") or head.isidentifier()) and tail.isidentifier()


def _continues_name(char: str, lang: str) -> bool:
    """Whether a non-ASCII `char` can sit inside a name; '' and ASCII are False."""
    return char > "\x7f" and (("_" + char).isidentifier() or (lang in _JS and char in _JOINERS))


def _lexical_reason(name: str, lang: str) -> str:
    if lang == "python":
        if not name.isidentifier():
            return "not_an_identifier"
        if keyword.iskeyword(name):  # soft keywords (`match`, `type`) stay names
            return "reserved_word"
        # Python reads every identifier as its NFKC form, so this spelling names another one.
        return "not_nfkc" if unicodedata.normalize("NFKC", name) != name else ""
    if lang in _JS:
        if not _js_identifier(name):
            return "not_an_identifier"
        return "reserved_word" if name in JS_RESERVED else ""
    raise ValueError(f"no identifier rules for {lang!r}")


def is_valid_identifier(name: str, lang: str) -> bool:
    """Whether `name` is a name the language can declare."""
    return not _lexical_reason(name, lang)


def _dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def _mangled(name: str) -> bool:
    return name.startswith("__") and not name.endswith("__")


def invalid_reason(
    name: str, lang: str, *, kind: str = "", old: str = "", scope: str = "module"
) -> str:
    """'' when `name` may replace `old`; else one of: same_name, not_an_identifier,
    reserved_word, dunder_name, mangled_name, not_nfkc."""
    if name == old:
        return "same_name"
    if reason := _lexical_reason(name, lang):
        return reason
    if lang == "python":
        # A protocol name is called by the language itself, never through a reference.
        if _dunder(name) or _dunder(old):
            return "dunder_name"
        # A leading `__` turns name mangling on or off, which changes who can read it.
        return "mangled_name" if scope == "member" and _mangled(name) != _mangled(old) else ""
    if kind in TYPE_KINDS and lang in _TS and name in TS_TYPE_RESERVED:
        return "reserved_word"
    if scope == "member" and (name in MEMBER_RESERVED or old in MEMBER_RESERVED):
        return "reserved_word"
    return ""


def word_starts(data: bytes, name: str, lang: str) -> Iterator[int]:
    """Byte offset of every whole-word `name` in UTF-8 `data`. The pattern refuses an ASCII
    identifier byte on either side; a non-ASCII character there refuses the match only when
    it continues a name, so `Fooé` is no match and `Foo’s` and `“Foo”` are."""
    word = _WORD_BYTES[lang]
    pattern = rb"(?<![%s])%s(?![%s])" % (word, re.escape(name.encode()), word)
    for m in re.finditer(pattern, data):
        start, end = m.span()
        # A UTF-8 character is at most 4 bytes, so each window holds the whole neighbour.
        before = data[max(start - 4, 0) : start].decode(errors="replace")[-1:]
        after = data[end : end + 4].decode(errors="replace")[:1]
        if not (_continues_name(before, lang) or _continues_name(after, lang)):
            yield start


def identifier_columns(text: str, name: str, lang: str) -> list[tuple[int, int]]:
    """(1-based line, 0-based byte column) of every whole-word `name` in `text`. One pass
    over the encoded text: only the bytes since the previous match are searched for
    newlines, so a long line costs no more than a short one."""
    data = text.encode()
    out: list[tuple[int, int]] = []
    line, at, line_start = 1, 0, 0
    for pos in word_starts(data, name, lang):
        if newlines := data.count(b"\n", at, pos):
            line += newlines
            line_start = data.rfind(b"\n", at, pos) + 1
        at = pos
        out.append((line, pos - line_start))
    return out
