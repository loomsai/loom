"""Code-shaped identifiers named inline in a natural-language query. Pure.

Identifiers must be code-shaped (camelCase / PascalCase with 2+ humps, snake_case, or
ns-qualified) so plain English words never match. code.search's embedded-symbol prior and
memory's code grounding read the same detector. `spelled_names` also reads the names a
query marks as code by calling, backticking or qualifying them, and which of them it
only calls from pasted Python, for code.search's definition leg. `marked_literals` reads
the terms it marks as code that are no identifier."""

from __future__ import annotations

import re
from bisect import bisect_right

EMBEDDED_IDENT_RE = re.compile(
    r"\b(?:"
    r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_~][A-Za-z0-9_]*)+"  # Foo::bar
    r"|[A-Z][a-z0-9]+[A-Z][a-zA-Z0-9]*"  # PascalCase, 2+ humps
    r"|[a-z][a-z0-9]*[A-Z][a-zA-Z0-9]*"  # camelCase
    r"|[a-z][a-z0-9]*(?:_[a-z0-9]+)+"  # snake_case
    r")\b"
)


def embedded_idents(query: str) -> frozenset[str]:
    """Lowercased identifier components named inline in an NL query.

    Qualified names contribute each component ("Foo::bar" -> foo, bar) so a
    unit scoped either way matches.
    """
    out: set[str] = set()
    for m in EMBEDDED_IDENT_RE.findall(query):
        for comp in m.split("::"):
            comp = comp.lstrip("~")
            if len(comp) > 2:
                out.add(comp.lower())
    return frozenset(out)


_NAME = r"[A-Za-z_]\w*"
# A name with the owners it is written with: `combine`, `Query.combine`, `DB::Field`,
# `parser->actions`.
_SPELLED_RE = re.compile(rf"(?<!\w){_NAME}(?:(?:\.|::|->){_NAME})*")
_ACCESS_RE = re.compile(r"\.|::|->")
_PLURAL_RE = re.compile(r"\(e?s\)")  # "model(s)" is a plural, not a call
# A capital inside the word: `executeStep`, `QuerySet`, `S3Queue`, `SQLCompiler`; not
# `Field`, `HTTP` or the plural `URLs`.
_HUMP_RE = re.compile(r"[a-z0-9][A-Z]|[A-Z]{2}[a-z]{2}")
# The object or class the code is written inside. It names no owner and no definition.
_RECEIVERS = frozenset({"self", "cls", "this", "super", "Self"})
_RUN_RE = re.compile(r"\S+")
_WORD_RE = re.compile(r"\w")
_EXTENSION_RE = re.compile(r"\.\w+(?![\w(])")  # `query.py`, not the call `obj.save()`
# A fenced block marked as Python, to its closing fence or to the end of a text that
# was cut inside it. A fence that names no language may hold output, where `save()` is
# an error message's spelling of a method. Only a fence that starts a line closes the
# block: one written after the last line of the code does not, and the block then runs
# to the next fence or to the end, with the prose in between read as its code.
_PYTHON_FENCE_RE = re.compile(
    r"^[ \t]*(```|~~~)[ \t]*py(?:thon)?3?[ \t\r]*\n.*?(?:^[ \t]*\1|\Z)", re.I | re.M | re.S
)
# What a Python block holds that is not its code, where `save()` is the text's spelling
# of a method as in any sentence: a comment, a string literal and a line of output
# pasted under the code. A string runs to its closing quote, and one that has none to
# the end of its line, or of the block when it opens with three quotes. A call inside
# an f-string is in a string. A line of output is one that leads with a dotted name or
# a path and a colon, as the interpreter and pytest (`E   `) print what was raised
# (`ValueError: save() prohibited`) and a warning prints its place
# (`/app/x.py:3: DeprecationWarning: save() is deprecated`); output that leads with
# anything else is read as code. Code has that shape too: an `else:`, `try:` or
# `finally:` one-liner, a line of a dict literal (`key: load(path),`), an annotated
# assignment and a dataclass field (`rows: list = load()`). A call in any of these is
# read as one outside a block. An escape takes the character after its backslash, and
# a CRLF line end whole, so a string continued over a line end goes on whichever line
# end the paste has. A string always ends: at its quote, where its line or the block
# does, or at a backslash the text was cut after. That tail matches wherever the
# escapes and the other characters stop, so no opening quote is read twice.
_NOT_CODE_RE = re.compile(
    r"^[ \t]*(?:E[ \t]+)?[\w./-]+:[^\n]*"
    r'|""".*?(?:"""|\Z)'
    r"|'''.*?(?:'''|\Z)"
    r'|"(?:\\(?:\r\n|.)|[^"\\\n])*(?:"|$|\\\Z)'
    r"|'(?:\\(?:\r\n|.)|[^'\\\n])*(?:'|$|\\\Z)"
    r"|#[^\n]*",
    re.M | re.S,
)
_DEFINES_RE = re.compile(r"\b(?:def|class)[ \t]+$")  # `def save(` defines, it does not call
# A token with a hyphen inside: the id of a message (`unnecessary-lambda`), the name
# of an option. It opens with a letter, so a date, a version and a range of numbers
# are not one, and it holds no dot. The tokenizer splits it into its words.
_HYPHENATED = r"[A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)+"
# Such a token between backticks or one kind of quote, and after the two hyphens of a
# long option of a command line. An apostrophe inside a word opens no quote (`don't`).
_LITERAL_RE = re.compile(rf"([`\"]|(?<!\w)')({_HYPHENATED})\1|(?<![\w-])--({_HYPHENATED})(?![\w-])")
# A shorter one is a word pair of the prose (`utf-8`, `co-op`) more often than an id.
# A longer one is a generated key, and its bytes are bound into the statement.
_MIN_LITERAL_CHARS = 6
_MAX_LITERAL_CHARS = 64  # not a setting: what an id is, not a capacity
# The characters of a literal: one next to it makes a longer token.
_LITERAL_CHARS = "A-Za-z0-9_-"


def _path_runs(query: str) -> list[tuple[int, int]]:
    """The span of each whitespace-free run that is a path: a run with two slashes
    (`pkg/db/models`, a URL), with a file extension after its slash (`models/query.py`)
    or with nothing on one side of it (`tests/`). Any other single slash separates two
    alternatives (`bulk_create()/bulk_update()`)."""
    runs = []
    for run in _RUN_RE.finditer(query):
        head, slash, tail = run.group(0).rpartition("/")
        two_sided = _WORD_RE.search(head) and _WORD_RE.search(tail)
        if slash and ("/" in head or not two_sided or _EXTENSION_RE.search(tail)):
            runs.append(run.span())
    return runs


def _pasted_python(query: str) -> list[tuple[int, int]]:
    """The spans of the code a query pastes as Python, in text order: each block of
    `_PYTHON_FENCE_RE` without what `_NOT_CODE_RE` takes out of it."""
    spans = []
    for block in _PYTHON_FENCE_RE.finditer(query):
        at = block.start()
        for cut in _NOT_CODE_RE.finditer(query, at, block.end()):
            spans.append((at, cut.start()))
            at = cut.end()
        spans.append((at, block.end()))
    return spans


def _pasted_call(query: str, at: int, pasted: list[tuple[int, int]]) -> bool:
    """Whether the name called at `at` is called from pasted Python: inside one of
    the spans of `_pasted_python`, and not on the `def` or `class` line that defines
    it."""
    span = bisect_right(pasted, (at, at)) - 1  # the last span that opens before `at`
    inside = span >= 0 and at < pasted[span][1]
    return inside and not _DEFINES_RE.search(query, max(at - 16, 0), at)


def spelled_names(
    query: str, limit: int
) -> tuple[list[tuple[str, ...]], frozenset[tuple[str, ...]]]:
    """The first `limit` names a query spells out as code, each as its parts
    (`Query.combine` -> `("Query", "combine")`), in the order it mentions them, and
    those of them the query only calls from pasted Python.

    A name counts when it is called (`timesince()`), backticked, qualified
    (`Query.combine`, `DB::Field`) or code-shaped (an underscore or a capital inside:
    `bulk_update`, `executeStep`). A plain word is never one, so an ordinary word that
    is also a symbol name is not looked up. A path component (`models/query.py`) is not
    a name either, where one of two alternatives (`select_related/prefetch_related`)
    is. A receiver is dropped (`self.save_base()` spells `save_base`) and is
    no name by itself (`super()`); any other owner stays as written, so `json.dumps()`
    does not spell `dumps`. A member of something that is not a name
    (`get_parser()._actions`, `rows[0]->name`) has an owner the text does not spell,
    and is no name.

    A name is only called from pasted Python when the query spells it nowhere but in
    calls without an owner or a receiver, inside fenced blocks marked as Python
    (`len(rows)` in a reproducer), up to its end and not only up to the last name
    kept. A call like that reaches a function or a class of a module and never a
    method. A name the prose spells too, or the code calls on `self` or `cls`
    (`self.len()`) or defines (`def len(self):`), is not one, and neither is one the
    block spells in a comment, a string or a line of output
    (`ValueError: save() prohibited`), as `_NOT_CODE_RE` reads them."""
    found: dict[tuple[str, ...], bool] = {}
    paths, at = _path_runs(query), 0
    python = _pasted_python(query)
    for m in _SPELLED_RE.finditer(query):
        ahead, after = query[max(m.start() - 2, 0) : m.start()], query[m.end() : m.end() + 4]
        before = ahead[-1:]
        if ahead.endswith((".", "::", "->")):
            continue
        while at < len(paths) and paths[at][1] <= m.start():
            at += 1
        in_path = at < len(paths) and paths[at][0] <= m.start()
        if in_path and (before == "/" or after.startswith("/")):
            continue
        parts = tuple(_ACCESS_RE.split(m.group(0)))
        lead = 0
        while lead < len(parts) - 1 and parts[lead] in _RECEIVERS:
            lead += 1
        parts = parts[lead:]
        last = parts[-1]
        if len(last.strip("_")) < 2 or last in _RECEIVERS:
            continue
        called = after.startswith("(") and not _PLURAL_RE.match(after)
        ticked = before == "`" and after.startswith("`")
        if len(parts) == 1 and not (called or ticked or "_" in last or _HUMP_RE.search(last)):
            continue
        if parts not in found and len(found) >= limit:
            continue  # a later mention of a name already found still says how it is used
        pasted = called and not lead and len(parts) == 1 and _pasted_call(query, m.start(), python)
        found[parts] = found.get(parts, True) and pasted
    return list(found), frozenset(parts for parts, pasted in found.items() if pasted)


def marked_literals(query: str, limit: int) -> list[str]:
    """The first `limit` literals a query marks as code that are no identifier, in the
    order it mentions them: a token with a hyphen inside between backticks or quotes
    (`unnecessary-lambda`, the id of a message), and the name of a long option of a
    command line (`--known-third-party`) with underscores (`known_third_party`), as
    the code that reads the option spells it. As spelled, the name is where a table
    declares the option, or follows the hyphens of its declaration, which make it a
    longer token; a text that also quotes the name has it read as any quoted token.

    A token of fewer than `_MIN_LITERAL_CHARS` characters or more than
    `_MAX_LITERAL_CHARS` is none, and neither is a hyphenated word the text does not
    mark, a long option of one word, or a token of underscores, dots or digits alone:
    those are plain words, or names `spelled_names` reads."""
    found: dict[str, None] = {}
    for m in _LITERAL_RE.finditer(query):
        literal = m.group(2) or m.group(3).replace("-", "_")
        if _MIN_LITERAL_CHARS <= len(literal) <= _MAX_LITERAL_CHARS:
            found.setdefault(literal)
    return list(found)[:limit]


def whole_literal_pattern(literal: str) -> str:
    """The RE2 pattern that finds `literal` as a whole token: next to no letter, digit,
    underscore or hyphen, so `unnecessary-lambda` is not found inside
    `unnecessary-lambda-assignment`. Python's `re` reads the pattern the same way."""
    return rf"(?:^|[^{_LITERAL_CHARS}]){re.escape(literal)}(?:[^{_LITERAL_CHARS}]|$)"
