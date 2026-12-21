"""The identifier-shaped words of a search's query, which a fused search under
`literal: "auto"` also runs as whole-identifier passes over the documents (the literal
leg, `search.literal_scan`)."""

from __future__ import annotations

from server.knowledge.domain.docset import literal_tokens
from server.memory.domain.query_planner import identifier_tokens, technical_identifiers

# The passes one search runs at most: one OR arm each in the literal leg's statement.
MAX_LITERAL_TERMS = 3  # not a setting: bounds the arms one statement carries


def literal_terms(query: str) -> tuple[str, ...]:
    """The identifier-shaped words of `query`, lower-cased, at most `MAX_LITERAL_TERMS`:
    the planner's ids (UUIDs, hex runs, letter-and-digit tokens) first, then symbols,
    file names and quoted text. A word holding no token the text index prunes by
    (`literal_tokens`) is dropped, so no pass reads the text of the whole scope.
    First-seen order, each once."""
    terms: dict[str, None] = {}
    for raw in (*identifier_tokens(query), *technical_identifiers(query)):
        term = raw.strip().lower()
        if 2 <= len(term) <= 200 and literal_tokens(term):
            terms.setdefault(term)
            if len(terms) == MAX_LITERAL_TERMS:
                break
    return tuple(terms)
