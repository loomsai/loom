"""The elements an HTML page opens, nested as HTML's tree construction nests them,
each with the styles its text reads under (`htmlstyle`).

Followed: the end tags HTML lets a writer leave out, the scopes an end tag or an
implied end does not close across, a slash that does not close an element that is
not void (`<div hidden/>`), a table that ends an open `p` unless the doctype says
quirks mode, what a table holds outside its cells (read under the table's parent),
the formatting elements (`b`, `font`) HTML opens again after a block closed them, and
the attributes a later `<html>` or `<body>` start tag gives the page's one element of
that name, which style the whole page. Where the reader does not follow the nesting
the tree says so (`Tree.unchecked`): a formatting element's end tag across a block,
more than MAX_FORMATTING formatting elements, a table in an open `p` under a doctype
whose mode it does not know, a `<html>` or `<body>` that restyles text already read,
and past MAX_STYLE_DEPTH.

Pure and I/O-free.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from loom_extractor.htmlstyle import STYLED, Css, Declared, declared

# Elements that hold no text, so push no style: the void ones, and a column group, which
# holds only columns (text in one goes before its table, as it would in no column group).
_TEXTLESS = frozenset(
    "area base br col colgroup embed hr img input link meta source track wbr".split()
)
# The page's one `html` and one `body`: never open elements here, their attributes style
# the page (`Tree._page_element`). A template's contents are not read either.
_PAGE = ("html", "body")
_HEADINGS = frozenset(f"h{d}" for d in range(1, 7))
# HTML's scopes: the open elements a search for the nearest open element of a name
# stops at, so a stray end tag or an implied end never ends a hidden element early.
# MathML's text elements are among them; SVG contents are not read.
_SCOPE = frozenset(
    "applet caption table td th marquee object mi mo mn ms mtext annotation-xml".split()
)
_BUTTON_SCOPE = _SCOPE | {"button"}
_LIST_SCOPE = _SCOPE | {"ol", "ul"}
_TABLE_SCOPE = frozenset({"table"})
# The start tags that end an open `p`; a table ends one outside quirks mode (`_quirks`).
_ENDS_P = frozenset(
    "address article aside blockquote center details dialog dir div dl fieldset figcaption"
    " figure footer form h1 h2 h3 h4 h5 h6 header hgroup hr listing main menu nav ol p plaintext"
    " pre search section summary ul xmp".split()
)
_CLOSES_P = (frozenset({"p"}), _BUTTON_SCOPE)
_GROUPS = frozenset({"thead", "tbody", "tfoot"})
_TABLE_PARTS = frozenset({"table", "caption", "colgroup", "col", "tr", "td", "th", *_GROUPS})
# HTML's special elements (those that can be open): an inline element's end tag does
# not close across one.
_SPECIAL = frozenset(
    "address applet article aside blockquote button caption center col colgroup dd details"
    " dir div dl dt fieldset figcaption figure footer form frame frameset h1 h2 h3 h4 h5 h6 header"
    " hgroup hr iframe li listing main marquee menu nav noembed noframes object ol p plaintext"
    " pre search section select summary table tbody td textarea tfoot th thead tr ul xmp"
    " mi mo mn ms mtext annotation-xml".split()
)
_ITEM_STOPS = _SPECIAL - {"address", "div", "p"}  # what an `li`, `dd` or `dt` does not end across
# For each start tag that ends elements HTML lets a writer leave open, in order: the
# names it ends, and the names an open element of which, above that one, stops it.
_IMPLIED: dict[str, tuple[tuple[frozenset[str], frozenset[str]], ...]] = {
    **dict.fromkeys(_ENDS_P, (_CLOSES_P,)),
    "li": ((frozenset({"li"}), _ITEM_STOPS), _CLOSES_P),
    **dict.fromkeys(("dd", "dt"), ((frozenset({"dd", "dt"}), _ITEM_STOPS), _CLOSES_P)),
    "button": ((frozenset({"button"}), _SCOPE),),
}
# The start tags that end the current element when it is one of these names.
_ENDS_CURRENT = {
    **dict.fromkeys(_HEADINGS, _HEADINGS),
    **dict.fromkeys(("option", "optgroup"), frozenset({"option"})),
}
# The elements whose end tags HTML implies; inside a `ruby`, a start tag of `_ENDS_RUBY`
# ends the current element while it is one of them.
_IMPLIED_ENDS = frozenset("dd dt li optgroup option p rb rp rt rtc".split())
_ENDS_RUBY = {
    **dict.fromkeys(("rb", "rtc"), _IMPLIED_ENDS),
    **dict.fromkeys(("rp", "rt"), _IMPLIED_ENDS - {"rtc"}),
}
# Inside a table, a table part's start tag ends what is open inside the nearest open one
# of these: a cell, a caption, and what the table holds outside its cells.
_CONTEXT = {
    **dict.fromkeys(("td", "th"), frozenset({"tr", *_GROUPS, "table"})),
    "tr": frozenset({*_GROUPS, "table"}),
    **dict.fromkeys(("caption", "colgroup", "col", *_GROUPS), frozenset({"table"})),
}
# The row group and the row HTML opens around a row or a cell put straight into a
# table or a row group, so that their end tags find them.
_IMPLIED_ROWS = {
    ("tr", "table"): ("tbody",),
    **{(cell, "table"): ("tbody", "tr") for cell in ("td", "th")},
    **{(cell, group): ("tr",) for cell in ("td", "th") for group in _GROUPS},
}
# A table's own elements, which hold no text: what goes into one goes before the
# table, under the table's parent (HTML's foster parenting).
_FOSTERING = frozenset({"table", "tbody", "thead", "tfoot", "tr"})
# The nearest open one of these says whether a start tag goes into a table's cells.
_TABLE_MODES = frozenset({*_FOSTERING, "td", "th", "caption"})
# What an end tag does not close across, by its name: a table part's stops at a
# table, `</p>` at its button scope, `</li>` at its list item scope, `</dialog>` and
# a special element's at its scope (`_SCOPE`), and any other element's at a special one.
_END_STOPS = {
    **dict.fromkeys(_TABLE_PARTS, _TABLE_SCOPE),
    "p": _BUTTON_SCOPE,
    "li": _LIST_SCOPE,
    "dialog": _SCOPE,
}
# Every set of names a search stops at: where their open elements lie is kept.
_STOP_SETS = frozenset(
    {stops for closes in _IMPLIED.values() for _, stops in closes}
    | set(_END_STOPS.values())
    | {_SCOPE, _SPECIAL}
)
# HTML's formatting elements: one a block closed opens again before the next text or
# inline element, with its attributes, up to its own end tag or the end of its cell.
_FORMATTING = frozenset("a b big code em font i nobr s small strike strong tt u".split())
# Where that stops: a cell, a caption or an object. Closing a cell or a caption, or an
# object's end tag, drops what was listed since the last one (HTML's markers).
_CELL_MARKERS = frozenset({"td", "th", "caption"})
_OBJECTS = frozenset({"applet", "marquee", "object"})
_MARKERS = _CELL_MARKERS | _OBJECTS
# The start tags HTML does not open formatting elements again before (`xmp` does).
_NO_REOPEN = (
    (_ENDS_P - {"xmp"})
    | _TABLE_PARTS
    | frozenset(
        "li dd dt textarea iframe noembed param source track base basefont bgsound link meta"
        " noframes frame frameset rb rp rt rtc".split()
    )
)
MAX_FORMATTING = 64  # not a setting: the formatting elements followed since a cell's start
MAX_STYLE_DEPTH = 1024  # not a setting: the open elements whose styles are followed
_DEPTH_WARNING = (
    f"nested past {MAX_STYLE_DEPTH} elements: hidden text was not checked below that depth"
)
_ADOPTION_WARNING = (
    "a formatting element's end tag crosses a block, which is not followed:"
    " hidden text was not checked after it"
)
_FORMATTING_WARNING = (
    f"more than {MAX_FORMATTING} formatting elements left open:"
    " hidden text was not checked after them"
)
_MODE_WARNING = (
    "a table in an open paragraph under a doctype whose mode is not known:"
    " hidden text was not checked after it"
)
_PAGE_WARNING = (
    "a later <html> or <body> start tag styles the whole page, text read before it"
    " included: hidden text was not checked"
)
# A doctype as the parser hands it over: its name, then `public` or `system` and up to
# two quoted identifiers. Possessive spacing: a doctype that does not match fails in
# one pass, however much spacing it holds.
_DOCTYPE = re.compile(
    r"doctype\s++([^\s>]+)\s*+(?:(public|system)\s*+(\"[^\"]*\"|'[^']*')\s*+"
    r"(\"[^\"]*\"|'[^']*')?)?\s*+",
    re.I | re.A,
)
# Public identifiers of pages in no quirks mode or limited quirks mode, where a table
# ends an open `p`; a transitional HTML 4.01 one is in quirks mode without a system
# identifier.
_STANDARD_IDS = ("-//w3c//dtd xhtml ", "-//w3c//dtd html 4.01//")
_TRANSITIONAL_IDS = ("-//w3c//dtd html 4.01 transitional//", "-//w3c//dtd html 4.01 frameset//")


def _quirks(decl: str) -> bool | None:
    """Whether the doctype `decl` puts its page in quirks mode, where a table does not
    end an open `p`: not for `<!DOCTYPE html>` or a strict, XHTML or transitional
    HTML 4.01 one with its system identifier; yes for one naming no `html` or a
    transitional HTML 4.01 one without; None for any other, whose mode is not known."""
    m = _DOCTYPE.fullmatch(decl)
    if m is None:
        return None
    name, keyword, first, second = m.groups()
    if name.lower() != "html":
        return True
    if keyword is None:
        return False
    ident = first[1:-1].lower()
    if keyword.lower() == "system":
        return False if ident == "about:legacy-compat" and second is None else None
    if ident.startswith(_STANDARD_IDS):
        return False
    return second is None if ident.startswith(_TRANSITIONAL_IDS) else None


class _Element(NamedTuple):
    """An open element and the styles its text reads under."""

    tag: str
    css: Css
    places: tuple[list[int], ...]  # the lists of places in `_Elements` it is in


class _Listed(NamedTuple):
    """A formatting element HTML may open again: its tag, its attributes and what they
    declare (read once, so opening it again costs no reading), and the element it
    opened, open while the stack holds it at `at`."""

    tag: str
    attrs: dict[str, str]
    own: Declared | None
    element: _Element
    at: int


class _Formatting:
    """HTML's list of active formatting elements: those opened and not ended by their
    own end tag, None marking where a cell, a caption or an object starts."""

    def __init__(self) -> None:
        self.entries: list[_Listed | None] = []

    def find(self, tag: str) -> tuple[int, _Listed] | None:
        """The last entry of `tag` after the last marker, and where it is."""
        for i in range(len(self.entries) - 1, -1, -1):
            entry = self.entries[i]
            if entry is None:
                return None
            if entry.tag == tag:
                return i, entry
        return None

    def add(self, entry: _Listed) -> bool:
        """List `entry`, dropping the earliest of three alike after the last marker, as
        HTML does; False, listing nothing, past MAX_FORMATTING entries there."""
        start = len(self.entries)
        while start and self.entries[start - 1] is not None:
            start -= 1
        alike = [
            i
            for i in range(start, len(self.entries))
            if (e := self.entries[i]) and (e.tag, e.attrs) == (entry.tag, entry.attrs)
        ]
        if len(alike) >= 3:
            del self.entries[alike[0]]
        elif len(self.entries) - start >= MAX_FORMATTING:
            return False
        self.entries.append(entry)
        return True

    def clear_to_marker(self) -> None:
        while self.entries and self.entries.pop() is not None:
            pass


class _Elements:
    """The open elements, each with its styles, as HTML nests them, and the formatting
    elements HTML may open again. Where the nearest open element of each name lies,
    and of each set of names a search stops at, is kept as elements open and close,
    so finding one walks nothing."""

    def __init__(self, root: Css) -> None:
        self.root = root  # what text outside any element reads under
        self._open: list[_Element] = []
        self._names: dict[str, list[int]] = {}  # each open name's places, nearest last
        self._stops: dict[frozenset[str], list[int]] = {s: [] for s in _STOP_SETS}  # likewise
        self.formatting = _Formatting()

    def __len__(self) -> int:
        return len(self._open)

    def has(self, name: str) -> bool:
        return name in self._names

    def current(self) -> str:
        """The current element's name, '' when none is open."""
        return self._open[-1].tag if self._open else ""

    def css(self) -> Css:
        return self._open[-1].css if self._open else self.root

    def insertion_css(self) -> Css:
        """The styles of what goes in now: the current element's, or when that is one of
        a table's own elements, the table's parent's, as HTML puts it before the table."""
        if self.current() in _FOSTERING:
            at = self._names["table"][-1]
            return self._open[at - 1].css if at else self.root
        return self.css()

    def fostering(self) -> bool:
        """Whether the current element is one of a table's own, which holds no text."""
        return self.current() in _FOSTERING

    def in_table_body(self) -> bool:
        """Whether a start tag now goes into a table outside its cells and captions."""
        at = self.nearest(_TABLE_MODES)
        return at >= 0 and self._open[at].tag in _FOSTERING

    def push(self, tag: str, css: Css) -> _Element:
        at = len(self._open)
        names = self._names.setdefault(tag, [])
        places = (names, *(p for stops, p in self._stops.items() if tag in stops))
        for p in places:
            p.append(at)
        element = _Element(tag, css, places)
        self._open.append(element)
        if tag in _MARKERS:
            self.formatting.entries.append(None)
        return element

    def is_open(self, listed: _Listed) -> bool:
        return listed.at < len(self._open) and self._open[listed.at] is listed.element

    def in_scope(self, name: str, stops: frozenset[str] = _SCOPE) -> bool:
        at = self.nearest((name,))
        return at >= 0 and not self.above(at, stops)

    def above(self, at: int, stops: frozenset[str]) -> bool:
        """Whether an open element of `stops` lies above the one at `at`."""
        stop = self._stops[stops]
        return bool(stop) and stop[-1] > at

    def close(self, names: Iterable[str], stops: frozenset[str]) -> bool:
        """Close the nearest open element of `names`, and those inside it, unless an
        open element of `stops` lies above it; whether it closed one."""
        at = self.nearest(names)
        if at < 0 or self.above(at, stops):
            return False
        self.close_from(at)
        return True

    def close_current(self, names: frozenset[str]) -> None:
        """Close the current element if it is one of `names`."""
        if self._open and self._open[-1].tag in names:
            self.close_from(len(self._open) - 1)

    def close_while(self, names: frozenset[str]) -> None:
        """Close the current element while it is one of `names`."""
        while self._open and self._open[-1].tag in names:
            self.close_from(len(self._open) - 1)

    def clear_to(self, names: frozenset[str]) -> None:
        """Close what is open inside the nearest open element of `names`."""
        self.close_from(self.nearest(names) + 1)

    def nearest(self, names: Iterable[str]) -> int:
        """Where the nearest open element of `names` is, -1 when none is open."""
        return max((p[-1] for n in names if (p := self._names.get(n))), default=-1)

    def close_from(self, at: int) -> None:
        """Close the open element at `at` and those inside it; a cell or a caption
        closing drops the formatting elements listed since the last marker."""
        closed = self._open[at:]
        for element in reversed(closed):
            for p in element.places:
                p.pop()
            if element.places and not element.places[0]:
                del self._names[element.tag]
        del self._open[at:]
        if any(element.tag in _CELL_MARKERS for element in closed):
            self.formatting.clear_to_marker()

    def take_out(self, at: int) -> None:
        """End the open element at `at` while those inside it stay open, as `</form>`
        does: its place holds its styles, which theirs were read under, and no name."""
        element = self._open[at]
        for p in element.places:
            p.remove(at)
        if not element.places[0]:
            del self._names[element.tag]
        self._open[at] = _Element("", element.css, ())


class Tree:
    """A page's open elements as its tags arrive, and why the text read now is hidden.
    `unchecked` holds, in order, why hidden text was not checked somewhere."""

    def __init__(self, stylesheet: bool) -> None:
        self._page_css = Css.page(stylesheet)  # what the page's html and body style
        self._elements = _Elements(self._page_css)
        self._page: dict[str, dict[str, str]] = {tag: {} for tag in _PAGE}  # their attributes
        self._read = False  # text was read under the page's styles
        self._unpushed = 0  # elements opened past MAX_STYLE_DEPTH, so not followed
        self._deep_hidden = ""  # why the rest of the page hides, once an element past it hid
        self._quirks: bool | None = True  # no doctype: quirks mode; None when not known
        self._form = False  # a form started and no `</form>` read since: another is ignored
        self.unchecked: dict[str, None] = {}

    def doctype(self, decl: str) -> None:
        """The page's doctype, read before anything else, which sets its mode."""
        self._quirks = _quirks(decl)

    def text(self, data: str) -> str:
        """Text `data` goes in: where the formatting elements a block closed are open
        again (spacing in a table's own element stays there). Why it is hidden, ''
        when it shows or is spacing alone, which hides nothing."""
        s = self._elements
        if not self._unpushed and (data.strip() or not s.fostering()):
            self._reopen()
        if not data.strip():
            return ""
        self._read = True
        return self._deep_hidden or s.insertion_css().reason()

    def start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """A start tag: the elements it ends leave the stack, the formatting elements a
        block closed open again before it, and unless it is void, or a table's part
        outside a table (which HTML ignores), it goes on with its styles. Past
        MAX_STYLE_DEPTH what a start tag ends is not known, so it ends nothing."""
        s = self._elements
        # the first of a repeated attribute, as HTML keeps it
        named = {k: v or "" for k, v in reversed(attrs)}
        if tag in _PAGE:
            self._page_element(tag, named)
            return
        if tag == "form" and not self._unpushed:
            if self._form:
                return  # ignored, as HTML ignores a form while one is started
            self._form = True
            if s.in_table_body():
                return  # HTML closes it at once there
        if not self._unpushed:
            self._close_implied(tag)
            if tag not in _NO_REOPEN:
                self._reopen()
            if tag == "nobr" and s.in_scope("nobr"):
                self._adopt("nobr")
                self._reopen()
        if tag in _TEXTLESS or (tag in _CONTEXT and not s.has("table")):
            return
        for implied in _IMPLIED_ROWS.get((tag, s.current()), ()):
            self._open_element(implied, None)
        own = declared(tag, named)
        element = self._open_element(tag, own)
        if element is not None and tag in _FORMATTING:
            if not s.formatting.add(_Listed(tag, named, own, element, len(s) - 1)):
                self._unchecked(_FORMATTING_WARNING)

    def end(self, tag: str) -> None:
        """An end tag closes its element as HTML would, or nothing. The page's own
        end tags close nothing (text after them still sits in what is open), and
        neither does a void element's; a heading's end tag ends any heading."""
        if tag in _PAGE or tag in _TEXTLESS:
            return
        if self._unpushed:
            self._unpushed -= 1  # it ends an element opened past the depth followed
            return
        if tag in _FORMATTING and self._adopt(tag):
            return
        if tag == "form":
            self._end_form()
            return
        s = self._elements
        if tag in _OBJECTS:
            if s.close((tag,), _SCOPE):
                s.formatting.clear_to_marker()
            return
        names = _HEADINGS if tag in _HEADINGS else (tag,)
        s.close(names, _END_STOPS.get(tag, _SCOPE if tag in _SPECIAL else _SPECIAL))

    def _unchecked(self, warning: str) -> None:
        """Hidden text was not checked somewhere, for the reason `warning` gives."""
        self.unchecked[warning] = None

    def _page_element(self, tag: str, attrs: dict[str, str]) -> None:
        """A `<html>` or `<body>` start tag gives the page's one element of that name each
        attribute it does not hold yet, as HTML does, and those style the whole page,
        text read before included. When that restyles text already read, or elements
        open, the page is not checked. Only an attribute that styles reads them again,
        so each name is read at most a few times."""
        held = self._page[tag]
        added = attrs.keys() - held.keys()
        held.update((name, attrs[name]) for name in added)
        if added.isdisjoint(STYLED):
            return
        css = self._page_css
        for name in _PAGE:
            own = declared(name, self._page[name])
            css = css if own is None else css.child(own)
        s = self._elements
        if css != s.root and (self._read or len(s)):
            self._unchecked(_PAGE_WARNING)
        s.root = css

    def _close_implied(self, tag: str) -> None:
        """Close the elements HTML ends at a start tag `tag`."""
        s = self._elements
        if tag in _CONTEXT and s.has("table"):
            s.clear_to(_CONTEXT[tag])
        elif tag == "table":
            if s.in_table_body():
                s.close(("table",), _TABLE_SCOPE)  # a table there ends the one open
            # in quirks mode a table does not end a `p`; where the mode is not known
            # the reader ends it, as most doctypes do
            if self._quirks is not True and s.close(*_CLOSES_P) and self._quirks is None:
                self._unchecked(_MODE_WARNING)
        elif tag == "a" and self._adopt("a") and (left := s.formatting.find("a")) is not None:
            # out of scope: HTML takes it off the stack, which the reader does not follow
            del s.formatting.entries[left[0]]
            self._unchecked(_ADOPTION_WARNING)
        for names, stops in _IMPLIED.get(tag, ()):
            s.close(names, stops)
        if tag in _ENDS_CURRENT:
            s.close_current(_ENDS_CURRENT[tag])
        if tag in _ENDS_RUBY and s.in_scope("ruby"):
            s.close_while(_ENDS_RUBY[tag])

    def _open_element(self, tag: str, own: Declared | None) -> _Element | None:
        """Open `tag`, its styles `own` read under where it goes in. Past
        MAX_STYLE_DEPTH it is only counted (None), its styles read under the deepest
        element followed, and once one reads as hidden the rest of the page does: end
        tags there are counted, not matched, so where it ends is not known."""
        s = self._elements
        css = s.css() if tag in _TABLE_PARTS else s.insertion_css()
        if own is not None:
            css = css.child(own)
        if self._unpushed or len(s) >= MAX_STYLE_DEPTH:
            self._unpushed += 1
            self._unchecked(_DEPTH_WARNING)
            self._deep_hidden = self._deep_hidden or css.reason()
            return None
        return s.push(tag, css)

    def _reopen(self) -> None:
        """Open again, in order, the formatting elements listed since the last marker
        that a block closed, as HTML does before text and inline elements."""
        s = self._elements
        entries = s.formatting.entries
        closed: list[_Listed] = []
        for entry in reversed(entries):
            if entry is None or s.is_open(entry):
                break
            closed.append(entry)
        for i, entry in enumerate(reversed(closed), len(entries) - len(closed)):
            element = self._open_element(entry.tag, entry.own)
            if element is None:
                return
            entries[i] = entry._replace(element=element, at=len(s) - 1)

    def _adopt(self, tag: str) -> bool:
        """A formatting element's end tag, as HTML's adoption agency reads it: the one
        of its name listed since the last marker ends, with what it holds. When a block
        it holds is still open, HTML moves the block out of it, which the reader does
        not follow: the page is not checked. False when none of the name is listed."""
        s = self._elements
        found = s.formatting.find(tag)
        if found is None:
            return False
        i, entry = found
        if s.is_open(entry):
            if s.above(entry.at, _SCOPE):
                return True  # out of scope: ignored, as HTML ignores it
            if s.above(entry.at, _SPECIAL):
                self._unchecked(_ADOPTION_WARNING)
            else:
                s.close_from(entry.at)
        del s.formatting.entries[i]
        return True

    def _end_form(self) -> None:
        """`</form>` ends the form started, when it is open in scope, and nothing
        inside it but the elements whose end tags HTML implies."""
        s = self._elements
        started, self._form = self._form, False
        if not started or not s.in_scope("form"):
            return
        s.close_while(_IMPLIED_ENDS)
        at = s.nearest(("form",))
        if at == len(s) - 1:
            s.close_from(at)
        else:
            s.take_out(at)
