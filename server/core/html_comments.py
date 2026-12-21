"""Where an HTML comment ends, as HTML ends it.

GitHub renders a pull request description and an issue report through HTML, so the text
after a comment's end is shown. One rule for every reader of such text: the decisions
block's end comment (`server/memory/domain/pr_block.py`), the PR text the history leg
scores and read-back reads (`server/code/domain/pr_lexemes.py`), the PR text read for the
issues it closes (`server/code/domain/markdown_code.py`), a bug report's text
(`server/tracker/domain/bisect.py`) and the text a reference rule reads
(`server/knowledge/domain/reference_rules.py`). Pure, and linear in the text."""

from __future__ import annotations

import re
from typing import Final, NamedTuple

OPEN: Final = "<!--"
_EMPTY = re.compile(r"<!---?>")
_CLOSE = re.compile(r"--!?>")


class Close(NamedTuple):
    start: int  # offset of what ends the comment
    end: int  # offset just past it


def comment_close(text: str, start: int) -> Close | None:
    """What ends the comment whose `<!--` sits at `start` in `text`, or None when nothing
    does. `<!-->` and `<!--->` end at once; any other at the first `-->` or `--!>` after its
    `<!--`, with any dashes before it."""
    if empty := _EMPTY.match(text, start):
        return Close(start + len(OPEN), empty.end())
    close = _CLOSE.search(text, start + len(OPEN))
    return Close(close.start(), close.end()) if close else None


def drop_comments(text: str) -> str:
    """`text` with each HTML comment replaced by a space. A `<!--` that nothing ends hides
    the rest from HTML, but the rest is kept, and the search stops there: no `<!--` after
    it has an end either."""
    out: list[str] = []
    i = 0
    while (start := text.find(OPEN, i)) >= 0 and (close := comment_close(text, start)):
        out += [text[i:start], " "]
        i = close.end
    return "".join(out) + text[i:]
