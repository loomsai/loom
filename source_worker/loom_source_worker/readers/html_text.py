"""An HTML page as Markdown text, read with the standard library's parser.

The text is that of the page's `<main>` elements, of its `<article>` elements when it
has no `<main>`, and of its body otherwise. Scripts, styles, navigation, page headers
and footers, asides and forms leave no text. Headings, list items, code blocks, table
rows and link texts stay; an address a link points to does not. A table row is one line
with ` | ` between its cells: inside a row a paragraph, a line break and a list read as
a space.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import NamedTuple

# Elements whose content is no text of the page.
_DROPPED = frozenset({"script", "style", "nav", "header", "footer", "aside", "form"})
# The elements a page's own text is taken from, the first that the page has.
_REGIONS = ("main", "article")
_HEADINGS = {f"h{level}": level for level in range(1, 7)}
# Elements that start and end a block of text.
_BLOCKS = frozenset(
    {
        "address",
        "blockquote",
        "body",
        "dd",
        "details",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "hr",
        "p",
        "section",
        "summary",
        "table",
    }
)
# Elements that end no line inside a table row: there each reads as a space, so a cell
# of paragraphs or of a list leaves the row one line. A heading and a code block still
# start their own.
_IN_ROW = (_BLOCKS - {"table"}) | {"li", "ol", "ul"}
_BACKTICKS = re.compile(r"`+")
# The deepest indent of a list item, in lists around it. An item below it reads as one
# at this depth, so the text grows with the page and not with the square of its depth.
_MAX_INDENT = 8


class Converted(NamedTuple):
    """A page's title, '' when it has none, and its text."""

    title: str
    text: str


class _Converter(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        # Finished lines; '' stands between two blocks, and a code block is one entry.
        self._lines: list[str] = []
        # The text of the line being read, and what that line starts with.
        self._inline: list[str] = []
        self._prefix = ""
        self._dropped = 0
        self._in_head = self._in_body = False
        # The text of the open `<title>` and of the open `<pre>`.
        self._title: list[str] | None = None
        self._pre: list[str] | None = None
        # One number an open list: the last item's for an ordered list, -1 otherwise.
        self._lists: list[int] = []
        # Whether a table row is open, and the cells it has so far.
        self._row = False
        self._cells = 0
        # Per region: how many are open, where the outermost began, and the line
        # ranges of those that closed.
        self._open = dict.fromkeys(_REGIONS, 0)
        self._began = dict.fromkeys(_REGIONS, 0)
        self._ranges: dict[str, list[tuple[int, int]]] = {name: [] for name in _REGIONS}

    def _flush(self) -> None:
        """End the line being read."""
        text = " ".join("".join(self._inline).split())
        self._inline.clear()
        if text:
            self._lines.append(self._prefix + text)
            self._prefix = ""

    def _break(self) -> None:
        """End the block being read."""
        self._flush()
        if self._lines and self._lines[-1]:
            self._lines.append("")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROPPED:
            self._dropped += 1
        if self._dropped:
            return
        if tag == "body":
            self._in_head, self._in_body = False, True
        elif tag == "head":
            self._in_head = True
        elif tag == "title" and not self._in_body and not self.title:
            self._title = []
        if self._in_head:
            return
        if tag in ("tr", "table"):
            # A row is open from its `<tr>` to the next one. A table inside a cell
            # ends the row around it: its rows are lines of their own.
            self._row = tag == "tr"
        if tag in _REGIONS:
            self._break()
            if not self._open[tag]:
                self._began[tag] = len(self._lines)
            self._open[tag] += 1
        elif tag in _HEADINGS:
            self._break()
            self._prefix = "#" * _HEADINGS[tag] + " "
        elif self._row and tag in _IN_ROW:
            # A row leaves out a list's line ending and its marker, not its count: a
            # table inside an item ends the row, and the items after it are numbered on.
            if tag in ("ul", "ol"):
                self._lists.append(0 if tag == "ol" else -1)
            elif tag == "li" and self._lists and self._lists[-1] >= 0:
                self._lists[-1] += 1
            self._inline.append(" ")
        elif tag in ("ul", "ol"):
            self._flush()
            self._lists.append(0 if tag == "ol" else -1)
        elif tag == "li":
            self._item()
        elif tag == "pre":
            self._break()
            self._pre = []
        elif tag == "br":
            self._newline()
        elif tag == "tr":
            self._flush()
            self._cells = 0
        elif tag in ("td", "th"):
            if self._cells:
                self._inline.append(" | ")
            self._cells += 1
        elif tag in _BLOCKS:
            self._break()

    def _item(self) -> None:
        """Start a list item: a dash, or its number in an ordered list."""
        self._flush()
        indent = "  " * min(max(0, len(self._lists) - 1), _MAX_INDENT)
        if self._lists and self._lists[-1] >= 0:
            self._lists[-1] += 1
            self._prefix = f"{indent}{self._lists[-1]}. "
        else:
            self._prefix = indent + "- "

    def _newline(self) -> None:
        if self._pre is not None:
            self._pre.append("\n")
        elif self._row:
            self._inline.append(" ")
        else:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROPPED:
            self._dropped = max(0, self._dropped - 1)
            return
        if self._dropped:
            return
        if tag in ("tr", "table"):
            # A page may leave `</tr>` out: a table's end ends its last row.
            self._row = False
        if tag == "title" and self._title is not None:
            self.title = " ".join("".join(self._title).split())
            self._title = None
        elif tag == "head":
            self._in_head = False
        elif tag in _REGIONS and self._open[tag]:
            self._break()
            self._open[tag] -= 1
            if not self._open[tag]:
                self._ranges[tag].append((self._began[tag], len(self._lines)))
        elif self._row and tag in _IN_ROW:
            if tag in ("ul", "ol") and self._lists:
                self._lists.pop()
            self._inline.append(" ")
        elif tag in ("ul", "ol"):
            self._flush()
            self._prefix = ""
            if self._lists:
                self._lists.pop()
            if not self._lists:
                self._break()
        elif tag in ("li", "tr"):
            self._flush()
            self._prefix = ""
        elif tag == "pre" and self._pre is not None:
            self._code("".join(self._pre))
            self._pre = None
        elif tag in _HEADINGS or tag in _BLOCKS:
            self._break()
            self._prefix = ""

    def _code(self, code: str) -> None:
        """A code block as written, inside a fence longer than any run of backticks in it."""
        code = code.strip("\n")
        if code.strip():
            longest = max(map(len, _BACKTICKS.findall(code)), default=0)
            fence = "`" * max(3, longest + 1)
            self._lines += [f"{fence}\n{code}\n{fence}", ""]

    def handle_data(self, data: str) -> None:
        if self._title is not None:
            self._title.append(data)
        elif self._dropped or self._in_head:
            return
        elif self._pre is not None:
            self._pre.append(data)
        else:
            self._inline.append(data)

    def text(self) -> str:
        """The text read so far: the first region the page has, else all of it."""
        self._break()
        ranges = [(0, len(self._lines))]
        for name in _REGIONS:
            closed = list(self._ranges[name])
            if self._open[name]:
                # A region the page never closed runs to its end.
                closed.append((self._began[name], len(self._lines)))
            if closed:
                ranges = closed
                break
        kept: list[str] = []
        for start, end in ranges:
            for line in [*self._lines[start:end], ""]:
                if line or (kept and kept[-1]):
                    kept.append(line)
        return "\n".join(kept).strip("\n")


def to_markdown(html: str) -> Converted:
    """The title and the text of the page `html`."""
    converter = _Converter()
    converter.feed(html)
    converter.close()
    return Converted(converter.title, converter.text())
