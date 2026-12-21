"""memory.recall — the raw turns behind the facts, searchable by text and by
time.

Every `memory.set_from_messages` call leaves the turns it extracted from in
`loom.memory_evidence`. The other readers are shaped by a question: the deep
pass opens the turns behind a fact key it already retrieved, the literal
completion scans for a value a count question names, the time-window
completion pulls the turns around a named minute. A fact the extractor never
wrote — the statement that became nothing, the date the fact lost — is in the
store and reachable only here.

This is the plain door: text match (every query token, or any) with an
optional time window and role filter, keyset-paginated newest-first, or
ranked by BM25 over the kept turns. No model call. The statements are
session search's evidence leg (`server.knowledge.store.session_lexical`);
this module holds the pure parts: the query's tokens, the order and the
page split.
"""

from __future__ import annotations

from typing import Any, Literal

MAX_QUERY_TOKENS = 32
MIN_TOKEN_LEN = 2

# Words that are in nearly every turn. `hasAnyTokens` on one of them is a
# scan of the namespace, and a relevance score that counts them says nothing.
_STOP: frozenset[str] = frozenset(
    """a an the and or but if then so of to in on at by for from with about
    as into like through after over between out against during without before
    under around among is am are was were be been being do does did have has
    had will would shall should can could may might must i me my we our you
    your he him his she her it its they them their this that these those what
    which who whom whose when where why how not no yes ok okay just also very
    really there here up down""".split()
)


def query_tokens(text: str) -> list[str]:
    """Lowercased alphanumeric tokens of length >= 2, stop words dropped,
    order kept, deduplicated, capped at MAX_QUERY_TOKENS. Mirrors the
    `splitByNonAlpha` tokenizer `hasAnyTokens` uses closely enough that a
    token here is a token there."""
    return list(dict.fromkeys(t for t in _words(text) if t not in _STOP))[:MAX_QUERY_TOKENS]


def query_words(text: str) -> list[str]:
    """`query_tokens` with the stop words kept: the words a score counts when it
    is scaled by how many words the query has."""
    return list(dict.fromkeys(_words(text)))[:MAX_QUERY_TOKENS]


def is_stop_word(token: str) -> bool:
    """Whether `query_tokens` drops `token`."""
    return token in _STOP


def _words(text: str) -> list[str]:
    """The lowercased alphanumeric runs of `text` of length >= MIN_TOKEN_LEN, in order."""
    out: list[str] = []
    cur: list[str] = []
    for ch in (text or "").lower():
        if ch.isalnum():
            cur.append(ch)
        else:
            if len(cur) >= MIN_TOKEN_LEN:
                out.append("".join(cur))
            cur = []
    if len(cur) >= MIN_TOKEN_LEN:
        out.append("".join(cur))
    return out


def resolve_order(order: str, tokens: list[str]) -> Literal["recent", "relevance"]:
    """`auto` is relevance when there is something to be relevant to."""
    if order == "recent":
        return "recent"
    return "relevance" if order == "relevance" or tokens else "recent"


def page_rows(rows: list[dict[str, Any]], limit: int) -> tuple[list[dict[str, Any]], bool]:
    """Split a limit+1 read into the page and the has-more flag."""
    rows = list(rows or [])
    more = len(rows) > limit
    return rows[:limit], more
