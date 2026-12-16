"""A DOCX file's body as blocks, read from its XML parts with the standard
library: headings by their style (a `Heading N` or `Title` style, or an
outline level on the paragraph or its style chain; the other headings after
a title sit one level under their own), list paragraphs (a numbered
paragraph or a `List` style) as one list block per run, other paragraphs,
tables (one block each, a row per line and its cells joined by ` | `,
`attrs.table` its shape), then footnotes and endnotes.

Read as the document holds it: inserted text is kept, and a tracked deletion
(its runs, rows and cells) and moved text at its old place left out, a content
control's or a custom XML element's text is read in place (in the body, a
table's rows and its cells), and an alternate-content choice is read once (its
fallback copy is skipped). Headers, footers and comments are not the document's
body and are not read. An embedded document (`altChunk`) is a failed unit. A
document of pictures, charts, diagrams or embedded objects and no text fails the
same way; one of text with any of them warns that it is not read, in its body,
its tables or its notes; a text box's text is read, and a line or a plain shape
holds nothing to read. The body is one part, so a body nested past what the
reader walks fails the file. A DOCX has no pages of its own (pagination is the
renderer's), so a block's locator is empty and its section path is what a
citation names.

Text the document hides from its reader is lifted out of its paragraph, table or
note into a paragraph block of its own right after it (`attrs.hidden_text`, its
reason and its place): a run set vanished or special-vanished (with all it
holds, a text box included), or web-hidden (a table of contents' page numbers
aside), one of 2 points or less, and one whose colour is under 1.2:1 against its
background (its highlight, its shading, its paragraph's, its table cell's or its
table's, the page colour when the settings show it, else white). A shading
paints its fill under a clear pattern and its colour when solid; under any other
pattern, or in a text box, whose fill is not read, text is not judged by colour.
In a table whose style shades, a cell with no shading of its own is not judged by
colour: which cells the style shades is not read. A run's properties resolve as Word resolves
them: its own, then its character style's chain, its paragraph style's (the
default style's for a paragraph that names none) and the document defaults,
`w:vanish` a toggle between styles. The artifact says it checked the file
(`attrs.hidden_checked`) unless its styles could not be read.

Pure and I/O-free.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, fields, replace
from xml.etree.ElementTree import Element

from loom_extractor.artifact import Artifact, Blocks, Coverage, Failure, Locator
from loom_extractor.hidden import (
    HIGHLIGHT,
    PAGE_NUMBER,
    TINY_FONT_HALF_POINTS,
    WHITE,
    Passage,
    Passages,
    Rgb,
    hex_rgb,
    low_contrast,
    mark,
)
from loom_extractor.ooxml import Package, PartError, q

PARSER_VERSION = "5"  # hidden text is marked
_MAIN = "word/document.xml"
_STYLES = "word/styles.xml"
_SETTINGS = "word/settings.xml"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
# What the document no longer holds, or holds twice: a tracked deletion (its runs
# keep their tabs, breaks and pictures), the old place of moved text (a tracked move
# keeps its text in ordinary runs at both places), an alternate-content fallback copy.
_NOT_READ = {q("w:del"), q("w:moveFrom"), _MC_FALLBACK}
_HEADING_NAME = re.compile(r"heading ([1-9])")
# How far a style's `basedOn` chain is followed for an outline level or a run property.
_MAX_BASED_ON = 16  # not a setting: a bound on hostile input
_NO_LOC = Locator()
# An outline level, `0` to `8`, and the heading depth it makes; `9` sets body text
# (no heading, whatever the style says), and any other value sets no level (looked
# up, so no hostile number is parsed).
_OUTLINE = {str(i): i + 1 for i in range(9)}
_BODY_TEXT = "9"
_P, _R, _T = q("w:p"), q("w:r"), q("w:t")
# The run content read as text besides `w:t`.
_PIECES = {q("w:tab"): "\t", q("w:br"): "\n", q("w:cr"): "\n", q("w:noBreakHyphen"): "-"}
_HEX6 = re.compile(r"[0-9A-Fa-f]{6}")
_PATTERN = "pattern"  # a shading whose colour is not read: what it shows behind text is unknown
_TBL = q("w:tbl")
# A table and a table cell, and the properties their shading is in.
_SHADED = {_TBL: q("w:tblPr"), q("w:tc"): q("w:tcPr")}
_SIZE = re.compile(r"[0-9]{1,6}")
_ON = {"", "1", "true", "on"}
_OFF = {"0", "false", "off"}
_DEFAULT_SIZE = 20  # half points: Word's size where nothing sets one


def _val(el: Element | None, tag: str) -> str:
    """The `w:val` of `el`'s child `tag`, or ''."""
    child = el.find(q(tag)) if el is not None else None
    return child.get(q("w:val"), "") if child is not None else ""


def _heading_levels(styles: dict[str, tuple[str, str, str]]) -> tuple[dict[str, int], set[str]]:
    """Each paragraph style id that makes a heading, and its depth, and the ids
    of the `Title` styles, from each paragraph style's (name, outline level,
    based on)."""
    levels = {}
    titles: set[str] = set()
    for sid, (name, own, _) in styles.items():
        m = _HEADING_NAME.fullmatch(name)
        if own == _BODY_TEXT:
            continue  # a style set to body text is no heading, whatever its name
        if m:
            levels[sid] = int(m.group(1))
        elif name == "title":
            levels[sid] = 1
            titles.add(sid)
        else:
            cur, hops = sid, 0
            while cur in styles and hops < _MAX_BASED_ON:
                lvl = styles[cur][1]
                if lvl == _BODY_TEXT:
                    break  # the nearest level set says body text
                if lvl in _OUTLINE:
                    levels[sid] = _OUTLINE[lvl]
                    break
                cur, hops = styles[cur][2], hops + 1
    return levels, titles


@dataclass(frozen=True)
class _Look:
    """What one level's run properties say about how its text shows; None where
    that level sets nothing."""

    vanish: bool | None = None
    spec_vanish: bool | None = None
    web_hidden: bool | None = None
    color: str | None = None  # 'RRGGBB', 'auto', or 'theme' (a theme colour with no usable value)
    sz: int | None = None  # half points
    shd: str | None = None  # the run's shading, as `_shading` reads it
    highlight: str | None = None  # a `w:highlight` name


_UNSET = _Look()


def _nearest(*looks: _Look) -> _Look:
    """Each property as the first of `looks` that sets it says."""
    return _Look(
        **{
            f.name: next((v for look in looks if (v := getattr(look, f.name)) is not None), None)
            for f in fields(_Look)
        }
    )


def _on(rpr: Element, tag: str) -> bool | None:
    """An on/off property: unset when absent, on with no value or a true one, off
    with a false one; any other value sets nothing."""
    el = rpr.find(q(tag))
    if el is None:
        return None
    val = el.get(q("w:val"), "").lower()
    return True if val in _ON else False if val in _OFF else None


def _shading(props: Element | None) -> str | None:
    """The colour the shading (`w:shd`) of run, paragraph, cell or table properties
    paints (`_paint`), None when they set none."""
    shd = props.find(q("w:shd")) if props is not None else None
    return None if shd is None else _paint(shd)


def _paint(shd: Element) -> str | None:
    """The colour a shading paints: its fill under a clear pattern, its pattern
    colour when solid, `_PATTERN` for any other pattern (a blend, stripes) or a
    solid one of no hex colour; None when it paints nothing (`nil`, an `auto` fill)."""
    pattern = shd.get(q("w:val"), "clear")
    if pattern == "nil":
        return None
    if pattern == "clear":
        fill = shd.get(q("w:fill"), "")
        return fill if _HEX6.fullmatch(fill) else None
    color = shd.get(q("w:color"), "")
    return color if pattern == "solid" and _HEX6.fullmatch(color) else _PATTERN


def _color(rpr: Element) -> str | None:
    el = rpr.find(q("w:color"))
    if el is None:
        return None
    val = el.get(q("w:val"), "")
    if val == "auto" or _HEX6.fullmatch(val):
        return val
    return "theme" if el.get(q("w:themeColor")) else None


def _look(rpr: Element | None) -> _Look:
    """What run properties (`w:rPr`) say, looked up, never evaluated."""
    if rpr is None:
        return _UNSET
    sz, highlight = _val(rpr, "w:sz"), _val(rpr, "w:highlight")
    return _Look(
        vanish=_on(rpr, "w:vanish"),
        spec_vanish=_on(rpr, "w:specVanish"),
        web_hidden=_on(rpr, "w:webHidden"),
        color=_color(rpr),
        sz=int(sz) if _SIZE.fullmatch(sz) else None,
        shd=_shading(rpr),
        highlight=highlight if highlight != "none" else None,
    )


class _Styles:
    """`word/styles.xml`, read once: the paragraph styles that make headings, the
    run properties each paragraph and character style sets along its chain, and
    the table styles that shade."""

    def __init__(self, root: Element | None) -> None:
        # (style type, id): its own run properties, its paragraph shading, the style it is based on
        self._own: dict[tuple[str, str], tuple[_Look, str | None, str]] = {}
        self._chains: dict[tuple[str, str], tuple[_Look, str | None]] = {}
        self._tables: dict[str, tuple[bool, str]] = {}  # id: whether it paints a shading, based on
        self._default = {"paragraph": "", "character": "", "table": ""}  # each type's default style
        headings: dict[str, tuple[str, str, str]] = {}  # id: (name, outline level, based on)
        for s in root.iter(q("w:style")) if root is not None else ():
            kind, sid = s.get(q("w:type"), ""), s.get(q("w:styleId"), "")
            if kind not in self._default:
                continue
            ppr, based = s.find(q("w:pPr")), _val(s, "w:basedOn")
            if kind == "table":
                self._tables[sid] = (any(_paint(shd) for shd in s.iter(q("w:shd"))), based)
            else:
                self._own[kind, sid] = (_look(s.find(q("w:rPr"))), _shading(ppr), based)
            if kind == "paragraph":
                headings[sid] = (_val(s, "w:name").lower(), _val(ppr, "w:outlineLvl"), based)
            if s.get(q("w:default"), "").lower() in _ON - {""}:
                self._default[kind] = sid
        defaults = f"{q('w:docDefaults')}/{q('w:rPrDefault')}/{q('w:rPr')}"
        self.defaults = _look(root.find(defaults)) if root is not None else _UNSET
        self.levels, self.titles = _heading_levels(headings)

    def chain(self, kind: str, sid: str) -> tuple[_Look, str | None]:
        """A paragraph or character style's run properties along its `basedOn`
        chain (the nearest that sets one wins), and its paragraph shading; a style
        the part does not hold reads as its type's default style."""
        if (kind, sid) not in self._own:
            sid = self._default[kind]
        if (kind, sid) not in self._chains:
            looks, shading, cur, hops = [], None, sid, 0
            while (kind, cur) in self._own and hops < _MAX_BASED_ON:
                look, fill, based = self._own[kind, cur]
                looks.append(look)
                shading, cur, hops = shading or fill, based, hops + 1
            self._chains[kind, sid] = (_nearest(*looks), shading)
        return self._chains[kind, sid]

    def shades(self, table_style: str) -> bool:
        """Whether a table style, or one it is based on, paints a shading anywhere (its
        cells', its rows' or a conditional one's); a style the part does not hold
        reads as the default table style."""
        cur, hops = table_style if table_style in self._tables else self._default["table"], 0
        while cur in self._tables and hops < _MAX_BASED_ON:
            painted, cur = self._tables[cur]
            if painted:
                return True
            hops += 1
        return False


def _vanished(own: _Look, char: _Look, para: _Look, defaults: _Look) -> bool:
    """`w:vanish` as ECMA-376 17.7.3 resolves a toggle property: set on the run it
    is absolute; else the paragraph style's value replaces the defaults', and a
    character style that sets it flips it."""
    if own.vanish is not None:
        return own.vanish
    hidden = para.vanish if para.vanish is not None else bool(defaults.vanish)
    return not hidden if char.vanish else hidden


def _run_text(node: Element) -> Iterator[str]:
    """A run's own text: a text box's paragraph or a nested run inside it is not."""
    for child in node:
        tag = child.tag
        if tag in _NOT_READ or tag in (_P, _R):
            continue
        if tag == _T:
            yield child.text or ""
        elif tag in _PIECES:
            yield _PIECES[tag]
        else:
            yield from _run_text(child)


@dataclass(frozen=True)
class _Context:
    """What a run is read against: its paragraph's style chain and shading, the
    shading of the table cell around it (else of its table), whether it sits in a
    text box, and why a run holding that text box hides all it holds."""

    para: _Look = _UNSET
    shading: str | None = None
    cell: str | None = None
    textbox: bool = False
    hidden: str = ""  # vanish | spec_vanish of the run a text box is in


_BODY = _Context()


class _Runs:
    """Reads a paragraph, a table cell or a note as its visible text and its
    hidden passages, each run judged as one unit."""

    def __init__(self, styles: _Styles, background: str | None) -> None:
        self.styles = styles
        self.background = background  # the page's, when the document shows it

    def split(self, el: Element, around: _Context = _BODY) -> tuple[str, list[Passage]]:
        """`el`'s visible text in document order (runs, tabs and breaks; a tracked
        deletion, moved text at its old place and an alternate-content fallback
        are not read), and the hidden passages lifted out of it, read in `around`."""
        visible: list[str] = []
        passages = Passages()
        last: str | None = None  # the piece read last, hidden or visible

        def put(piece: str, reason: str) -> None:
            nonlocal last
            last = piece
            if not passages.add(piece, reason):
                visible.append(piece)

        def visit(node: Element, ctx: _Context, reason: str, in_paragraph: bool) -> None:
            tag = node.tag
            if tag in _NOT_READ:
                return
            if tag == _T:
                put(node.text or "", reason)
            elif tag in _PIECES:
                put(_PIECES[tag], reason)
            elif tag == _P:
                inner = self.context(node, ctx, textbox=in_paragraph or ctx.textbox)
                if last is not None and last != "\n":
                    # parts it from the paragraph read before, hidden with it in a hidden box
                    put("\n", inner.hidden)
                for child in node:
                    visit(child, inner, "", True)
            else:
                if tag == _R:
                    ctx, reason = self.run(node, ctx)
                elif tag in _SHADED:
                    ctx = self.within(node, ctx)
                for child in node:
                    visit(child, ctx, reason, in_paragraph)

        visit(el, around, "", False)
        return "".join(visible).strip(), passages.read()

    def within(self, cell_or_table: Element, around: _Context) -> _Context:
        """`around` inside a table or one of its cells, whose own shading, if any, is
        the one behind its text. Inside a table whose style shades, it is unknown
        behind a cell of no shading of its own: which cells a style shades is not read."""
        props = cell_or_table.find(_SHADED[cell_or_table.tag])
        own = _shading(props)
        if cell_or_table.tag == _TBL and self.styles.shades(_val(props, "w:tblStyle")):
            own = _PATTERN
        return replace(around, cell=own or around.cell)

    def context(self, p: Element, around: _Context, *, textbox: bool) -> _Context:
        ppr = p.find(q("w:pPr"))
        look, shading = self.styles.chain("paragraph", _val(ppr, "w:pStyle"))
        return _Context(look, _shading(ppr) or shading, around.cell, textbox, around.hidden)

    def run(self, run: Element, ctx: _Context) -> tuple[_Context, str]:
        """What a run's contents are read in, and why its own text is hidden ('' when it
        shows). A run set vanished or special-vanished hides all it holds (ECMA-376
        17.3.2.41), a text box's paragraphs included; spacing alone hides no text."""
        rpr = run.find(q("w:rPr"))
        own = _look(rpr)
        char, _ = self.styles.chain("character", _val(rpr, "w:rStyle"))
        look = _nearest(own, char, ctx.para, self.styles.defaults)
        if not ctx.hidden:
            vanished = _vanished(own, char, ctx.para, self.styles.defaults)
            hidden = "vanish" if vanished else "spec_vanish" if look.spec_vanish else ""
            ctx = replace(ctx, hidden=hidden) if hidden else ctx
        text = "".join(_run_text(run))
        if not text.strip():
            return ctx, ""
        return ctx, ctx.hidden or self._reason(text, look, ctx)

    def _reason(self, text: str, look: _Look, ctx: _Context) -> str:
        """Why a run's `text`, which nothing vanishes, is hidden under its properties
        `look`, '' when it shows."""
        if look.web_hidden and not PAGE_NUMBER.fullmatch(text):
            return "web_hidden"
        if (_DEFAULT_SIZE if look.sz is None else look.sz) <= TINY_FONT_HALF_POINTS:
            return "tiny_font"
        color = hex_rgb(look.color or "")
        behind = None if ctx.textbox else self._behind(look, ctx)
        if color is None or behind is None:
            return ""  # `auto` and theme colours, a text box's fill and a pattern are not judged
        return "low_contrast" if low_contrast(color, behind) else ""

    def _behind(self, look: _Look, ctx: _Context) -> Rgb | None:
        """The colour behind a run: its highlight, its shading, its paragraph's, its
        table cell's or table's, the page's, else white; None under a pattern."""
        highlight = HIGHLIGHT.get(look.highlight or "")
        if highlight is not None:
            return highlight
        fills = (look.shd, ctx.shading, ctx.cell, self.background)
        fill = next((f for f in fills if f), None)
        if fill is None:
            return WHITE
        return None if fill == _PATTERN else hex_rgb(fill)


def _children(el: Element, tag: str) -> list[Element]:
    """`el`'s children of `tag`, those inside a content control (`w:sdt`) or a
    custom XML element included, in document order."""
    out = []
    for child in el:
        if child.tag == tag:
            out.append(child)
        elif child.tag == q("w:sdt"):
            content = child.find(q("w:sdtContent"))
            if content is not None:
                out.extend(_children(content, tag))
        elif child.tag == q("w:customXml"):
            out.extend(_children(child, tag))
    return out


def _deleted(el: Element, props: str, mark: str) -> bool:
    """Whether a row or cell is a tracked deletion (`w:trPr/w:del`, `w:tcPr/w:cellDel`)."""
    pr = el.find(q(props))
    return pr is not None and pr.find(q(mark)) is not None


# An image's reference (DrawingML's, VML's), and the graphics read as charts or diagrams.
_IMAGES = (q("a:blip"), "{urn:schemas-microsoft-com:vml}imagedata")
_UNREAD_GRAPHICS = ("/chart", "/chartex", "/diagram")
_VML_FILL = "{urn:schemas-microsoft-com:vml}fill"
_VML_TEXTPATH = "{urn:schemas-microsoft-com:vml}textpath"
_R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_O_RELID = "{urn:schemas-microsoft-com:office:office}relid"


def _vml_picture_fill(el: Element) -> bool:
    """Whether `el` is a VML shape's fill that is a picture: one naming an image part,
    but for a pattern, whose part is the pattern's tile."""
    names = el.get(_R_ID) is not None or el.get(_O_RELID) is not None
    return el.tag == _VML_FILL and names and el.get("type") != "pattern"


def _pictures(el: Element, fallback: bool = False) -> bool:
    """Whether `el` holds what a drawing shows and the reader does not read: an
    image, drawn text (WordArt, a locked canvas's), a chart, a diagram or an
    embedded object; the same walk fails a document of these and no text. An
    alternate-content fallback is searched for images too: a drawing the reader
    does not know (a 3D model) holds its only picture there, where its text is the
    choice's, read already."""
    for child in el:
        tag = child.tag
        if tag in _NOT_READ and tag != _MC_FALLBACK:
            continue
        if tag == q("w:object") or tag in _IMAGES or _vml_picture_fill(child):
            return True
        # WordArt's text (`v:textpath`) and DrawingML's (`a:t`, as a locked canvas holds
        # it) are drawn, not read; a text box's is read (`w:t`).
        drawn = (tag == _VML_TEXTPATH and child.get("string")) or (tag == q("a:t") and child.text)
        if drawn and not fallback:
            return True
        if tag == q("a:graphicData") and child.get("uri", "").endswith(_UNREAD_GRAPHICS):
            return True
        if _pictures(child, fallback or tag == _MC_FALLBACK):
            return True
    return False


def _kept(tbl: Element) -> list[list[Element]]:
    """A table's rows, each its cells, a tracked deletion of either left out."""
    rows = []
    for tr in _children(tbl, q("w:tr")):
        if not _deleted(tr, "w:trPr", "w:del"):
            rows.append(
                [tc for tc in _children(tr, q("w:tc")) if not _deleted(tc, "w:tcPr", "w:cellDel")]
            )
    return rows


def _table(cells: list[list[str]]) -> tuple[str, int, int]:
    """A table's rows of cell texts as one text, a row per line, and its shape."""
    rows = [[" ".join(text.split()) for text in row] for row in cells]
    columns = max((len(r) for r in rows), default=0)
    return "\n".join(" | ".join(r) for r in rows), len(rows), columns


class _Body:
    def __init__(self, styles: _Styles, runs: _Runs) -> None:
        self.acc = Blocks()
        self.levels = styles.levels
        self.titles = styles.titles
        self.runs = runs
        self.shift = 0  # 1 once a title heading is read: the headings after it sit under it
        self.items: list[str] = []  # the open list's paragraphs
        self.units = 0  # paragraphs with text, and tables
        self.paragraphs = 0  # the body's paragraphs with text, visible or hidden: a place's number
        self.tables = 0  # the body's tables: a place's number
        self.failed: list[Failure] = []
        self.pictures = False  # whether it holds what a drawing shows and is not read (`_pictures`)

    def close_list(self) -> None:
        if self.items:
            self.acc.add("list", "\n".join(self.items), _NO_LOC)
            self.items = []

    def lift(self, passages: list[Passage], place: str) -> None:
        """Hidden passages as paragraph blocks after what they were lifted from."""
        if passages:
            self.close_list()
        for passage in passages:
            self.acc.add(
                "paragraph", passage.text, _NO_LOC, hidden_text=mark(passage.reason, place)
            )

    def paragraph(self, p: Element) -> None:
        text, hidden = self.runs.split(p)
        self.pictures = self.pictures or _pictures(p)
        if not text and not hidden:
            return
        self.units += 1
        self.paragraphs += 1
        if text:
            self.visible(p, text)
        self.lift(hidden, f"paragraph {self.paragraphs}")

    def visible(self, p: Element, text: str) -> None:
        """A paragraph's visible text as a heading, a list item or a paragraph."""
        ppr = p.find(q("w:pPr"))
        style = _val(ppr, "w:pStyle")
        own = _val(ppr, "w:outlineLvl")
        depth = 0 if own == _BODY_TEXT else _OUTLINE.get(own) or self.levels.get(style, 0)
        if depth:
            if style in self.titles:
                # a title is the document's top, whatever outline level it carries
                depth, self.shift = 1, 1
            else:
                depth += self.shift
            self.close_list()
            self.acc.heading(depth, " ".join(text.split()), _NO_LOC)
        elif (ppr is not None and ppr.find(q("w:numPr")) is not None) or "list" in style.lower():
            self.items.append(text)
        else:
            self.close_list()
            self.acc.add("paragraph", text, _NO_LOC)

    def table(self, tbl: Element) -> None:
        self.close_list()
        self.tables += 1
        kept = _kept(tbl)
        self.pictures = self.pictures or any(_pictures(tc) for row in kept for tc in row)
        around = self.runs.within(tbl, _BODY)
        cells = [[self.runs.split(tc, around) for tc in row] for row in kept]
        text, rows, columns = _table([[t for t, _ in row] for row in cells])
        hidden = [p for row in cells for _, passages in row for p in passages]
        if text.strip(" |\n") or hidden:
            self.units += 1
        if text.strip(" |\n"):
            self.acc.add("paragraph", text, _NO_LOC, table={"rows": rows, "columns": columns})
        self.lift(hidden, f"table {self.tables}")

    def read(self, container: Element) -> None:
        for child in container:
            if child.tag == q("w:p"):
                self.paragraph(child)
            elif child.tag == q("w:tbl"):
                self.table(child)
            elif child.tag == q("w:sdt"):
                content = child.find(q("w:sdtContent"))
                if content is not None:
                    self.read(content)
            elif child.tag == q("w:customXml"):
                self.read(child)
            elif child.tag == q("w:altChunk"):
                # Another document embedded whole (HTML, RTF, a second DOCX): not read.
                self.failed.append(Failure("embedded document", "an altChunk is not read"))
        self.close_list()

    def notes(self, pkg: Package, part: str, kind: str) -> None:
        if not pkg.has(part):
            return
        try:
            root = pkg.xml(part)
        except PartError as e:
            self.failed.append(Failure(f"{kind}s", str(e)))
            return
        number = 0
        for note in root.iter(q(f"w:{kind}")):
            if note.get(q("w:type"), "normal") != "normal":
                continue  # the separator lines between body and notes
            number += 1
            text, hidden = self.runs.split(note)
            self.pictures = self.pictures or _pictures(note)
            if text or hidden:
                self.units += 1
            if text:
                self.acc.add("paragraph", text, _NO_LOC, note=kind)
            self.lift(hidden, f"{kind} {number}")


def _styles(pkg: Package) -> tuple[_Styles, Failure | None]:
    """The styles part, read once; when it cannot be read, no style's headings or
    run properties, and why."""
    try:
        return _Styles(pkg.xml(_STYLES) if pkg.has(_STYLES) else None), None
    except PartError as e:  # the headings and looks a style makes are lost, not the text
        return _Styles(None), Failure("styles", str(e))


def _page_colour(pkg: Package, root: Element) -> str | None:
    """The page's colour (`w:background w:color`), which Word shows only when the
    settings part turns `w:displayBackgroundShape` on; else None, a white page."""
    page = root.find(q("w:background"))
    colour = page.get(q("w:color"), "") if page is not None else ""
    if not _HEX6.fullmatch(colour) or not pkg.has(_SETTINGS):
        return None
    try:
        shown = _on(pkg.xml(_SETTINGS), "w:displayBackgroundShape")
    except PartError:
        return None  # read as a white page, as when the setting is off
    return colour if shown else None


def extract_docx(data: bytes) -> Artifact:
    pkg = Package(data)
    root = pkg.xml(_MAIN)
    body = root.find(q("w:body"))
    styles, styles_failed = _styles(pkg)
    reader = _Body(styles, _Runs(styles, _page_colour(pkg, root)))
    if styles_failed:
        reader.failed.append(styles_failed)
    if body is not None:
        reader.read(body)
    reader.notes(pkg, "word/footnotes.xml", "footnote")
    reader.notes(pkg, "word/endnotes.xml", "endnote")
    if not reader.units and reader.pictures:
        # Pictures and no text, like a slide of pictures alone: what it says is in them.
        reader.failed.append(
            Failure(
                "document",
                "no text: its pictures, charts, diagrams or embedded objects are not read",
            )
        )
    failed = tuple(reader.failed)
    warnings = []
    if reader.units > 0 and reader.pictures:
        warnings.append(
            "its pictures, charts, diagrams or embedded objects are not read: text inside"
            " them is not extracted"
        )
    if styles_failed:
        warnings.append("hidden text was not checked: its styles could not be read")
    return Artifact(
        format="docx",
        parser="loom-docx",
        parser_version=PARSER_VERSION,
        blocks=tuple(reader.acc.blocks),
        coverage=Coverage("paragraphs", reader.units + len(failed), reader.units, failed=failed),
        warnings=tuple(warnings),
        attrs={"hidden_checked": styles_failed is None},
    )
