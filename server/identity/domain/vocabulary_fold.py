"""The one comparison space of team vocabulary names and text (version 1): the names
filter, `alias_taken` and `name_taken`, and from later work the term matcher and draft
names all compare `fold_tokens` or `key_text`, so a name one of them finds is a name the
others find.

The text is NFKC-normalised, split into subtokens (at every character that is not a
letter or digit, at a lower-to-upper case change, at an acronym's end and at a
letter-digit change), each lowercased with `str.lower()` (an acronym's plural `s`
dropped), and every subtoken is singularised. A port of these rules to another language
is held to `integrations/claude-code-plugin/tests/fixtures/vocabulary-fold.json`, as
this one is (`tests/unit/test_vocabulary_fold.py`), so a change to a rule or a list is a
new fold version and changes the fixture.

Pure: no I/O.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from typing import Final

FOLD_VERSION: Final = 1

# Words ending in `s` that are not plurals: those the `s` rule would drop onto another
# word, those with no singular (so a drafted name reads right), and the singulars ending
# in `as` or `os` whose plural takes `es`, which would otherwise fold apart from it.
INVARIANT_S: Final[frozenset[str]] = frozenset(
    {
        "news",
        "lens",
        "means",
        "series",
        "species",
        "analytics",
        "physics",
        "economics",
        "mathematics",
        "logistics",
        "alias",
        "atlas",
        "bias",
        "canvas",
        "chaos",
        "cosmos",
        "ethos",
        "kudos",
    }
)

# The plurals the `ies`, `ches` and `uses` rules fold to another word, with their singular.
PLURALS: Final[Mapping[str, str]] = {
    "caches": "cache",
    "niches": "niche",
    "headaches": "headache",
    "avalanches": "avalanche",
    "houses": "house",
    "warehouses": "warehouse",
    "causes": "cause",
    "clauses": "clause",
    "uses": "use",
    "reuses": "reuse",
    "misuses": "misuse",
    "pauses": "pause",
    "excuses": "excuse",
    "fuses": "fuse",
    "abuses": "abuse",
    "spouses": "spouse",
    "cookies": "cookie",
    "movies": "movie",
    "zombies": "zombie",
    "rookies": "rookie",
    "calories": "calorie",
    "selfies": "selfie",
    "brownies": "brownie",
    "smoothies": "smoothie",
    "aliases": "alias",
    "atlases": "atlas",
    "biases": "bias",
    "canvases": "canvas",
    "quizzes": "quiz",
}

# The suffixes whose `es` is the plural's: `classes`, `statuses`, `indexes`, `batches`.
_ES_PLURALS: Final = ("sses", "uses", "xes", "ches", "shes")
# Singulars that end in `s`.
_S_SINGULARS: Final = ("ss", "us", "is")


def _kind(c: str) -> str:
    """'l' a letter, 'd' a digit, '' anything else: a separator."""
    if c.isalpha():
        return "l"
    return "d" if c.isalnum() else ""


def _starts_word(word: str, at: int) -> bool:
    """Whether a lowercase letter stands at `at` that is not a plural's lone `s` closing
    the letters: in `HTTPServer` the `e` makes `S` start a word, in `APIs` the `s` does
    not."""
    if at >= len(word) or not word[at].islower():
        return False
    return word[at] != "s" or (at + 1 < len(word) and word[at + 1].isalpha())


def _lowered(raw: str) -> str:
    """One subtoken lowercased, an acronym's plural `s` dropped (`APIs`, `IDs`): once
    lowercased, the singular rules cannot tell it from a word's own last letter."""
    if len(raw) > 2 and raw[-1] == "s" and raw[:-1].isupper():
        raw = raw[:-1]
    return raw.lower()


def subtokens(word: str) -> tuple[str, ...]:
    """The lowercased subtokens of `word`: split at each character that is not a letter or
    a digit (`_`, `-`, `.`, space), at lower to upper (`billingAccount`), before the last
    capital of an acronym that starts a word (`HTTPServer`, but not `APIs`, which gives
    `api`), and between a letter and a digit (`v2Api`). Case is Unicode's (`str.isupper`,
    `str.islower` on one character), so a script without case is never split inside a
    run."""
    out: list[str] = []
    start = -1
    for i, c in enumerate(word):
        kind = _kind(c)
        if not kind:
            if start >= 0:
                out.append(_lowered(word[start:i]))
                start = -1
            continue
        if start >= 0:
            prev = word[i - 1]
            split = (
                kind != _kind(prev)
                or (prev.islower() and c.isupper())
                or (prev.isupper() and c.isupper() and _starts_word(word, i + 1))
            )
            if split:
                out.append(_lowered(word[start:i]))
                start = i
        else:
            start = i
    if start >= 0:
        out.append(_lowered(word[start:]))
    return tuple(out)


def singular(token: str) -> str:
    """The singular of one lowercased subtoken, by the first rule that applies: three
    characters or fewer, or in `INVARIANT_S`, as is; in `PLURALS`, its singular; `ies`
    with five characters or more, `y`; `sses`, `uses`, `xes`, `ches` or `shes`, without
    `es`; `ss`, `us` or `is`, as is; `s`, without it."""
    if len(token) <= 3 or token in INVARIANT_S:
        return token
    if (listed := PLURALS.get(token)) is not None:
        return listed
    if token.endswith("ies") and len(token) >= 5:
        return token[:-3] + "y"
    if token.endswith(_ES_PLURALS):
        return token[:-2]
    if token.endswith(_S_SINGULARS):
        return token
    return token[:-1] if token.endswith("s") else token


def fold_tokens(text: str) -> tuple[str, ...]:
    """Every subtoken of `text`, NFKC-normalised first, singularised:
    `sales_orders`, "sales orders", `SalesOrder` and "Sales-Order" all give
    ('sale', 'order')."""
    return tuple(singular(t) for t in subtokens(unicodedata.normalize("NFKC", text)))


def key_text(name: str) -> str:
    """A name in the comparison space: its `fold_tokens` joined by `_`
    (`SalesOrders` -> 'sale_order')."""
    return "_".join(fold_tokens(name))


COMMON_WORDS_VERSION: Final = 1

# Generic English and programming words, each singular (a fixed point of `singular`):
# a one-token term spelled as one of them matches a prompt only in code form. Business
# nouns a team registers as its own (`customer`, `account`, `invoice`, `report`) are left
# off on purpose: in a prompt they almost always mean the team's concept.
COMMON_WORDS: Final[frozenset[str]] = frozenset(
    {
        # the words a prompt about any product uses
        "user",
        "order",
        "session",
        "event",
        "test",
        "type",
        "data",
        "state",
        "value",
        # generic English and programming words
        "item",
        "file",
        "name",
        "id",
        "key",
        "list",
        "map",
        "set",
        "node",
        "task",
        "run",
        "step",
        "role",
        "group",
        "time",
        "date",
        "status",
        "result",
        "error",
        "message",
        "request",
        "response",
        "service",
        "client",
        "server",
        "model",
        "view",
        "page",
        "table",
        "row",
        "record",
        "entry",
        "field",
        "token",
        "config",
        "setting",
        "option",
        "rule",
        "check",
        "change",
        "update",
        "version",
        "release",
        "build",
        "link",
        "path",
        "source",
        "target",
        "input",
        "output",
        "query",
        "search",
        "index",
        "cache",
        "queue",
        "stream",
        "channel",
        "thread",
        "process",
        "worker",
        "pool",
        "batch",
        "block",
        "line",
        "level",
        "limit",
        "count",
        "total",
        "cost",
        "rate",
        "score",
        "rank",
        "tag",
        "label",
        "note",
        "comment",
        "thing",
        "object",
        "class",
        "method",
        "function",
        "module",
        "package",
        "scope",
        "context",
        "handler",
        "action",
        "command",
        "goal",
        "issue",
        "bug",
        "fix",
        "feature",
        "repo",
        "branch",
        "commit",
        "merge",
        "admin",
        "alert",
        "log",
        "trace",
        "span",
        "point",
        "area",
        "zone",
        "host",
        "app",
        "api",
        "code",
        "text",
        "string",
        "number",
        "array",
        "flag",
        "hook",
        "call",
    }
)


def code_only(tokens: tuple[str, ...]) -> bool:
    """A key of one token on `COMMON_WORDS`: it matches a prompt only in code form."""
    return len(tokens) == 1 and tokens[0] in COMMON_WORDS


def guarded(name: str, aliases: Sequence[str]) -> bool:
    """Whether no prompt in plain prose names the term: its name and every alias each
    fold to one common word. One alias of two or more words makes it matchable."""
    return all(code_only(fold_tokens(spelling)) for spelling in (name, *aliases))
