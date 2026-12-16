"""What an HTML element's attributes and inline style say about whether its text
shows, and the styles its text reads under, its own over its ancestors'.

An element's own styles are read once, at its start tag (`declared`): a `hidden`
attribute (not `until-found`) or an element HTML's own stylesheet hides (`datalist`,
`noembed`, `noframes`, `rp`, a `dialog` without `open`), unless an inline `display`
shows the element, `display:none`, `opacity:0`, `visibility`, a zero font size (that
of `font-size` or a `font` shorthand, whichever is declared last), its colour, fill
and outline, its background, and a background clipped to its text. An element whose `role` is
`tabpanel` keeps its own `hidden`, `display` and `visibility` from hiding it (an
inactive tab). Over its parent's styles they give the element's (`Css.child`), which
say why its text is hidden (`Css.reason`): text whose fill is transparent or under
1.2:1 against the nearest background known is hidden, unless an outline that can be
seen draws it.

A page holding no stylesheet is black on white; under a stylesheet, which may set
any element's colours, they are not known until an inline style sets them. A link,
`mark`, a dialog and the form controls that hold text have colours of the browser's
own, not known either.

Pure and I/O-free.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from loom_extractor.hidden import (
    WHITE,
    ColorKeyword,
    Rgb,
    css_color,
    inline_style,
    legacy_color,
    low_contrast,
    number,
)

# A colour as styles hold it: a colour, a keyword, or None when it is not known. In what
# an element declares, `inherit` is its parent's.
Paint = Rgb | ColorKeyword | None

BLACK: Rgb = (0, 0, 0)
# The attributes that can change whether an element's text shows.
STYLED = frozenset({"style", "hidden", "bgcolor", "background", "color", "text", "role"})
_LEGACY_COLOR = {"font": "color", "body": "text"}  # the attribute that sets an element's colour
_BGCOLOR = frozenset("body table thead tbody tfoot tr td th marquee".split())  # paint `bgcolor`
_BACKGROUND = _BGCOLOR - {"marquee"}  # the elements whose `background` attribute is an image
# The elements the browser's own stylesheet colours: a link (an `a` with an `href`), `mark`,
# a dialog, and the form controls that hold text. A link keeps its parent's background.
_OWN_COLOR = frozenset({"a", "button", "dialog", "mark", "select", "textarea"})
_OWN_BACKGROUND = _OWN_COLOR - {"a"}
# The elements that hold text and HTML's own stylesheet sets to `display: none`, as it
# does a `dialog` without `open`; an inline `display` shows them.
_UNDISPLAYED = frozenset({"datalist", "noembed", "noframes", "rp"})
# The `display` values that show an element over HTML's own `[hidden] { display: none }`;
# `none`, `revert` and a value CSS drops leave it hidden.
_SHOWN = frozenset(
    "block inline run-in flow flow-root table flex grid ruby list-item contents math"
    " inline-block inline-table inline-flex inline-grid table-row-group table-header-group"
    " table-footer-group table-row table-cell table-column-group table-column table-caption"
    " ruby-base ruby-text ruby-base-container ruby-text-container -webkit-box"
    " -webkit-inline-box inherit initial unset".split()
)
_ZERO_SIZE = re.compile(r"[+-]?(?:0+(?:\.0*)?|\.0+)(?:[a-z]+|%)?")
# A size that does not scale its parent's (so lifts a zero one); `em`, `%` and the
# other relative sizes of a zero size are zero.
_ABSOLUTE_SIZE = re.compile(
    r"(?:\d+(?:\.\d*)?|\.\d+)(?:px|pt|pc|mm|cm|in|q|rem|vw|vh|vmin|vmax)"
    r"|(?:xx?x?-)?(?:small|large)|medium|initial"
)
# A size in a `font` shorthand, a unitless zero aside: a length, a percentage or a keyword.
_FONT_SIZE = re.compile(
    r"(?:\d+(?:\.\d*)?|\.\d+)(?:[a-z]+|%)|(?:xx?x?-)?(?:small|large)|medium|larger|smaller"
)
_SYSTEM_FONTS = frozenset("caption icon menu message-box small-caption status-bar".split())
_WIDTH = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)[a-z]*|thin|medium|thick")  # a line's width
# An outline colour's keywords: the property is inherited, and it starts as the text colour.
_STROKE_KEYWORDS: dict[str, Paint] = {"unset": "inherit", "initial": "currentcolor"}
_TOKEN = re.compile(r"[^\s(]+\([^)]*\)?|\S+")
# A `background` or `background-image` that shows what is behind it.
_NO_IMAGE = frozenset({"none", "transparent", "inherit", "initial", "unset"})
# What clips an element's background to its text (gradient text), shown through it.
_CLIPS = ("background", "background-clip", "-webkit-background-clip")
_STYLE_TAG = re.compile(r"<style\b", re.I)
_LINK_TAG = re.compile(r"<link\b", re.I)
_STYLESHEET = re.compile(r"\bstylesheet\b", re.I)


def has_stylesheet(text: str) -> bool:
    """Whether the page holds a stylesheet, a `<style>` element or a stylesheet
    `<link>`, whose rules may set any element's colours. One pass: each link is
    read to its own `>`."""
    if _STYLE_TAG.search(text):
        return True
    at = 0
    while (m := _LINK_TAG.search(text, at)) is not None:
        end = text.find(">", m.end())
        if _STYLESHEET.search(text, m.end(), end if end >= 0 else len(text)):
            return True
        if end < 0:
            return False
        at = end
    return False


@dataclass(frozen=True, slots=True)
class Declared:
    """What one element's attributes and inline style set, read once at its start
    tag. None, and `inherit` for a colour, leaves the parent's."""

    absolute: str = ""  # hidden_attribute | display_none | opacity_zero, for the whole subtree
    invisible: bool | None = None  # visibility: hidden or collapse (True), visible (False)
    zero_size: bool | None = None  # a zero font size (True), an absolute one (False)
    color: Paint = "inherit"
    fill: Paint = "inherit"  # -webkit-text-fill-color
    outlined: bool | None = None  # a -webkit-text-stroke width that is not zero
    stroke: Paint = "inherit"  # -webkit-text-stroke-color
    background: Paint = "inherit"  # what it paints; `currentcolor` is its own text colour
    clipped: bool = False  # its background is clipped to its text, which shows it


def declared(tag: str, attrs: dict[str, str]) -> Declared | None:
    """What `tag` with `attrs` sets; None when nothing that changes whether text shows."""
    browser = tag in _OWN_COLOR and (tag != "a" or "href" in attrs)
    undisplayed = tag in _UNDISPLAYED or (tag == "dialog" and "open" not in attrs)
    if not (browser or undisplayed) and attrs.keys().isdisjoint(STYLED):
        return None
    style = inline_style(attrs.get("style", ""))
    panel = "tabpanel" in attrs.get("role", "").lower().split()
    legacy = attrs.get(_LEGACY_COLOR[tag]) if tag in _LEGACY_COLOR else None
    fill = style.get("-webkit-text-fill-color")
    outlined, stroke = _stroke(style)
    return Declared(
        absolute=_absolute(attrs, style, panel, undisplayed),
        invisible=_invisible(style.get("visibility"), panel),
        zero_size=_zero_size(style),
        color=_color(style, legacy, browser),
        fill="inherit" if fill is None else css_color(fill),
        outlined=outlined,
        stroke=stroke,
        background=_background(style, tag, attrs),
        clipped=_clips(style),
    )


def _absolute(attrs: dict[str, str], style: dict[str, str], panel: bool, undisplayed: bool) -> str:
    """Why the element and all it holds are hidden, '' when they are not; `undisplayed`
    when HTML's own stylesheet does not display it."""
    # HTML matches `until-found` exactly: any other value, spaced too, hides
    hidden = "hidden" in attrs and attrs["hidden"].lower() != "until-found"
    display = style.get("display")
    if hidden and not panel and not _shows(display):
        return "hidden_attribute"
    if (display == "none" or (undisplayed and not _shows(display))) and not panel:
        return "display_none"
    opacity = number(style.get("opacity", "1"))
    return "opacity_zero" if opacity is not None and opacity <= 0 else ""


def _shows(display: str | None) -> bool:
    """Whether an inline `display` shows an element HTML's own stylesheet hides."""
    words = display.split() if display is not None else []
    return bool(words) and all(w in _SHOWN for w in words)


def _invisible(visibility: str | None, panel: bool) -> bool | None:
    """Whether `visibility` hides the element's text (True) or shows it (False)."""
    if visibility in ("hidden", "collapse"):
        return None if panel else True
    return False if visibility == "visible" else None


def _zero_size(style: dict[str, str]) -> bool | None:
    """Whether the font size a style sets is zero (True), lifts a zero one (False), or
    scales or keeps its parent's (None): of `font-size` and `font`, the one declared
    last sets it."""
    zero = None
    for name, value in style.items():
        size = value if name == "font-size" else _font_size(value) if name == "font" else None
        if size is None:
            continue
        if _ZERO_SIZE.fullmatch(size):
            zero = True
        else:
            zero = False if _ABSOLUTE_SIZE.fullmatch(size) else None
    return zero


def _font_size(value: str) -> str | None:
    """The `font-size` a `font` shorthand sets: the size before its line height or its
    family, the last token (`0/0 a` sets 0), `initial` for `initial` or a system font,
    `inherit` for `inherit` or `unset`; None when it sets none the reader knows."""
    if value in ("inherit", "unset"):
        return "inherit"
    if value == "initial" or value in _SYSTEM_FONTS:
        return "initial"
    for token in value.split()[:-1]:
        size, slash, _ = token.partition("/")
        if _FONT_SIZE.fullmatch(size) or _ZERO_SIZE.fullmatch(size):
            return size
        if slash:
            return None  # a line height: the size before it is not one the reader knows
    return None


def _color(style: dict[str, str], legacy: str | None, browser: bool) -> Paint:
    """`color`, else a legacy attribute's colour, else not known for an element the
    browser colours, else the parent's."""
    if "color" in style:
        color = css_color(style["color"])
        return "inherit" if color in ("inherit", "currentcolor") else color
    known = legacy_color(legacy) if legacy is not None else None
    if known is not None:
        return known
    return None if browser else "inherit"


def _stroke(style: dict[str, str]) -> tuple[bool | None, Paint]:
    """Whether the text is outlined and in what colour, as `-webkit-text-stroke` and its
    longhands set them in order; `inherit` and `unset` keep the parent's."""
    outlined: bool | None = None
    color: Paint = "inherit"
    for name, value in style.items():
        if name == "-webkit-text-stroke":
            outlined, color = _stroke_shorthand(value)
        elif name == "-webkit-text-stroke-width":
            inherited = value in ("inherit", "unset")
            outlined = None if inherited else value != "initial" and not _ZERO_SIZE.fullmatch(value)
        elif name == "-webkit-text-stroke-color":
            color = _STROKE_KEYWORDS[value] if value in _STROKE_KEYWORDS else css_color(value)
    return outlined, color


def _stroke_shorthand(value: str) -> tuple[bool | None, Paint]:
    """A `-webkit-text-stroke`'s width, as whether it outlines the text, and its colour
    (`currentcolor` when it names none). A token neither a width nor a colour (`var()`)
    leaves an outline of a colour not known."""
    if value in ("inherit", "unset"):
        return None, "inherit"
    outlined: bool = False
    color: Paint = "currentcolor"
    if value == "initial":
        return outlined, color
    for token in _TOKEN.findall(value):
        paint = css_color(token)
        if _WIDTH.fullmatch(token):
            outlined = outlined or not _ZERO_SIZE.fullmatch(token)
        elif paint is not None and paint != "inherit":
            color = paint
        else:
            return True, None
    return outlined, color


def _background(style: dict[str, str], tag: str, attrs: dict[str, str]) -> Paint:
    """What an element paints over the background behind it: the colour of `background`
    or `background-color`, whichever is declared last, else the `bgcolor` a table's
    element or the body sets, else, for an element the browser colours, a colour not
    known. An image, a gradient or a value not read (a `background` with no colour, any
    `background-image`, a table's or the body's `background` attribute) is not known."""
    value: str | None = None
    image = tag in _BACKGROUND and bool(attrs.get("background", "").strip())
    for name, declared_value in style.items():
        if name == "background":
            value, image = _shorthand(declared_value)
        elif name == "background-color":
            value = declared_value
        elif name == "background-image":
            image = declared_value not in _NO_IMAGE
    if image:
        return None
    if value is not None:
        painted = css_color(value)
        return "inherit" if painted == "transparent" else painted
    bgcolor = legacy_color(attrs["bgcolor"]) if tag in _BGCOLOR and "bgcolor" in attrs else None
    if bgcolor is not None:
        return bgcolor
    return None if tag in _OWN_BACKGROUND else "inherit"


def _shorthand(value: str) -> tuple[str, bool]:
    """A `background` shorthand's colour (`transparent` when it names none) and whether
    something may paint over it: an image, a gradient, or a value not read (`var()`,
    no colour) may."""
    if value in _NO_IMAGE:
        return "transparent", False
    tokens = _TOKEN.findall(value)
    colours = [t for t in tokens if css_color(t) is not None]
    image = not colours or any("(" in t and css_color(t) is None for t in tokens)
    return (colours[0] if colours else "transparent"), image


def _clips(style: dict[str, str]) -> bool:
    """Whether a style clips its background to its text, so the text shows it."""
    return any(
        t == "text" for k in _CLIPS for t in _TOKEN.findall(style.get(k, "").replace(",", " "))
    )


@dataclass(frozen=True, slots=True)
class Css:
    """The styles an element's text reads under: its own over its ancestors'."""

    absolute: str = ""  # hidden_attribute | display_none | opacity_zero, for the whole subtree
    invisible: bool = False  # visibility:hidden in force (a child's visibility:visible lifts it)
    zero_size: bool = False  # font-size:0 in force (a child's own absolute size lifts it)
    color: Paint = None  # the text colour, `transparent`, or None when not known
    fill: Paint = "currentcolor"  # -webkit-text-fill-color; `currentcolor` is `color`
    outlined: bool = False  # a -webkit-text-stroke of some width outlines the text
    stroke: Paint = "currentcolor"  # the outline's colour
    background: Rgb | None = None  # the nearest known background; None when not known
    clipped: bool = False  # a background clipped to the text shows through it: not judged

    @classmethod
    def page(cls, stylesheet: bool) -> Css:
        """What text outside any element reads under: black on white, or with a
        stylesheet, which may set either, colours not known."""
        return cls() if stylesheet else cls(color=BLACK, background=WHITE)

    def reason(self) -> str:
        """Why text under these styles is hidden, '' when it shows: an outlined text
        shows unless its outline cannot be seen either."""
        if self.absolute:
            return self.absolute
        if self.invisible:
            return "visibility_hidden"
        if self.zero_size:
            return "font_size_zero"
        if (
            not self.clipped
            and self._unseen(self.fill)
            and (not self.outlined or self._unseen(self.stroke))
        ):
            return "color_matches_background"
        return ""

    def _unseen(self, paint: Paint) -> bool:
        """Whether what is painted `paint` (`currentcolor` the text colour) cannot be
        seen: transparent, or under 1.2:1 against the background."""
        if paint == "currentcolor":
            paint = self.color
        return paint == "transparent" or (
            isinstance(paint, tuple)
            and self.background is not None
            and low_contrast(paint, self.background)
        )

    def child(self, own: Declared) -> Css:
        """The styles of a child element that declares `own`, under these."""
        color = self.color if own.color == "inherit" else own.color
        painted = color if own.background == "currentcolor" else own.background
        if painted in ("inherit", "transparent"):
            background = self.background  # shows this one through
        else:
            background = painted if isinstance(painted, tuple) else None
        return Css(
            absolute=self.absolute or own.absolute,
            invisible=self.invisible if own.invisible is None else own.invisible,
            zero_size=self.zero_size if own.zero_size is None else own.zero_size,
            color=color,
            fill=self.fill if own.fill == "inherit" else own.fill,
            outlined=self.outlined if own.outlined is None else own.outlined,
            stroke=self.stroke if own.stroke == "inherit" else own.stroke,
            background=background,
            clipped=self.clipped or own.clipped,
        )
