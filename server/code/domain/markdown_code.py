"""Where Markdown text quotes code, and what else hides a reference: a fenced block that
opens a line, a code span on one line and an HTML comment. GitHub links no reference and
renders no markup inside any of them. An indented code block and a fence inside a
blockquote are not found: telling an indented block from a nested list item needs the
list structure."""

from __future__ import annotations

import re
from typing import Final

from server.core.html_comments import OPEN, comment_close

# a fenced block, three or more ` or ~, to the line that opens with at least as many of
# the same (an unclosed one runs to the end). A backtick fence's info string holds no
# backtick: "```a``` b" is a code span. The runs are possessive: a run of `~` read back
# one at a time into the info string is quadratic in a line that never ends.
_FENCED = r"^[ \t]*(?:(`{3,}+)[^`\n]*|(~{3,}+)[^\n]*)\n.*?(?:^[ \t]*(?:\1|\2)[^\n]*$|\Z)"
# a code span on one line
TICKED: Final = re.compile(r"`([^`\n]+)`")
# whichever of a fenced block or a code span opens first; the fence comes first, so its
# backreferences keep their numbers
_CODE = re.compile(rf"{_FENCED}|{TICKED.pattern}", re.M | re.S)
# the same, or a comment's `<!--`
_HIDING = re.compile(rf"{_CODE.pattern}|(?P<comment>{re.escape(OPEN)})", re.M | re.S)
# What a fenced block or code span leaves in the text: not a space, which would join a
# word before the code to a word after it.
_CODE_MARK = "`"


def without_code_or_comments(text: str) -> str:
    """`text` with each fenced block and code span replaced by one backtick and each HTML
    comment by a space, whichever opens first: a fence or a backtick inside a comment
    hides nothing, and a `<!--` inside code opens no comment. A `<!--` that nothing ends
    is kept, and so is any `<!--` after it, as in `drop_comments`; the code after it is
    still replaced. Each search starts where the last one ended, so a fence opens only at
    a real line start."""
    out: list[str] = []
    i = 0
    hiding = _HIDING
    while m := hiding.search(text, i):
        if m.lastgroup != "comment":
            out += [text[i : m.start()], _CODE_MARK]
            i = m.end()
        elif close := comment_close(text, m.start()):
            out += [text[i : m.start()], " "]
            i = close.end
        else:
            hiding = _CODE
    return "".join(out) + text[i:]
