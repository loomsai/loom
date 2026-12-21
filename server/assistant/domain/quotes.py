"""Whether a quoted passage is in a text a read returned, compared in a folded form that
ignores Markdown and HTML markup, runs of whitespace and case. Pure: the app layer
decides which text a quote is checked against."""

from __future__ import annotations

import re
import unicodedata

# An HTML tag, a run of Markdown emphasis, heading, quote or table marks, or a Markdown
# link, whose label (group 1) is kept.
_MARKUP = re.compile(r"<[^>\n]{1,200}>|[*_`~#>|]+|\[([^\]\n]*)\]\([^)\n]*\)")
_SPACE = re.compile(r"\s+")


def fold(text: str) -> str:
    """`text` in the form quotes are compared in: NFKC-normalized, markup removed (a link
    keeps its label), each whitespace run one space, casefolded and stripped."""
    unmarked = _MARKUP.sub(lambda m: m.group(1) or " ", unicodedata.normalize("NFKC", text))
    return _SPACE.sub(" ", unmarked).casefold().strip()


def quote_in(quote: str, text: str) -> bool:
    """Whether `quote`, folded, is non-empty and a substring of `text` folded."""
    folded = fold(quote)
    return bool(folded) and folded in fold(text)


__all__ = ["fold", "quote_in"]
