"""Text an original hides from its reader, as the parsers mark it: the reasons a
block of hidden text carries (`attrs.hidden_text = {"reason", "place"}`), the
contrast and colour rules they are judged by, and the passages hidden text is
read in.

The thresholds are fixed, not settings: the same bytes give the same marks
whatever a deployment configures.

Pure and I/O-free.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

Rgb = tuple[int, int, int]
ColorKeyword = Literal["transparent", "inherit", "currentcolor"]

# What hid a passage: DOCX run properties, contrast and size, HTML attributes and
# inline styles, a PDF's text render mode; the extractor contract lists the same.
REASONS = frozenset(
    {
        "vanish",
        "spec_vanish",
        "web_hidden",
        "low_contrast",
        "tiny_font",
        "hidden_attribute",
        "display_none",
        "visibility_hidden",
        "font_size_zero",
        "opacity_zero",
        "color_matches_background",
        "render_mode_invisible",
    }
)
LOW_CONTRAST_MAX = 1.2  # not a setting: text under 1.2:1 against its background is hidden
TINY_FONT_HALF_POINTS = 4  # not a setting: a DOCX size in half points; 4 is 2 pt
SCAN_MIN_PPI = 50  # not a setting: an image this sharp under invisible PDF text is a scan
PLACE_CHARS_MAX = 200  # not a setting: the contract's bound on a place
WHITE: Rgb = (255, 255, 255)
# Word's web-hidden table-of-contents page numbers: digits hide no instruction.
PAGE_NUMBER = re.compile(r"[\s\dIVXLCDMivxlcdm.\-–]{0,12}")

# DOCX `w:highlight` names (ST_HighlightColor) and the colours Word draws them in.
HIGHLIGHT: Mapping[str, Rgb] = {
    "black": (0, 0, 0),
    "blue": (0, 0, 255),
    "cyan": (0, 255, 255),
    "green": (0, 255, 0),
    "magenta": (255, 0, 255),
    "red": (255, 0, 0),
    "yellow": (255, 255, 0),
    "white": (255, 255, 255),
    "darkBlue": (0, 0, 128),
    "darkCyan": (0, 128, 128),
    "darkGreen": (0, 128, 0),
    "darkMagenta": (128, 0, 128),
    "darkRed": (128, 0, 0),
    "darkYellow": (128, 128, 0),
    "darkGray": (128, 128, 128),
    "lightGray": (192, 192, 192),
}

# The named colours of CSS Color 4, name then hex.
_NAMED = """
aliceblue f0f8ff antiquewhite faebd7 aqua 00ffff aquamarine 7fffd4 azure f0ffff
beige f5f5dc bisque ffe4c4 black 000000 blanchedalmond ffebcd blue 0000ff
blueviolet 8a2be2 brown a52a2a burlywood deb887 cadetblue 5f9ea0 chartreuse 7fff00
chocolate d2691e coral ff7f50 cornflowerblue 6495ed cornsilk fff8dc crimson dc143c
cyan 00ffff darkblue 00008b darkcyan 008b8b darkgoldenrod b8860b darkgray a9a9a9
darkgreen 006400 darkgrey a9a9a9 darkkhaki bdb76b darkmagenta 8b008b
darkolivegreen 556b2f darkorange ff8c00 darkorchid 9932cc darkred 8b0000
darksalmon e9967a darkseagreen 8fbc8f darkslateblue 483d8b darkslategray 2f4f4f
darkslategrey 2f4f4f darkturquoise 00ced1 darkviolet 9400d3 deeppink ff1493
deepskyblue 00bfff dimgray 696969 dimgrey 696969 dodgerblue 1e90ff firebrick b22222
floralwhite fffaf0 forestgreen 228b22 fuchsia ff00ff gainsboro dcdcdc
ghostwhite f8f8ff gold ffd700 goldenrod daa520 gray 808080 green 008000
greenyellow adff2f grey 808080 honeydew f0fff0 hotpink ff69b4 indianred cd5c5c
indigo 4b0082 ivory fffff0 khaki f0e68c lavender e6e6fa lavenderblush fff0f5
lawngreen 7cfc00 lemonchiffon fffacd lightblue add8e6 lightcoral f08080
lightcyan e0ffff lightgoldenrodyellow fafad2 lightgray d3d3d3 lightgreen 90ee90
lightgrey d3d3d3 lightpink ffb6c1 lightsalmon ffa07a lightseagreen 20b2aa
lightskyblue 87cefa lightslategray 778899 lightslategrey 778899
lightsteelblue b0c4de lightyellow ffffe0 lime 00ff00 limegreen 32cd32 linen faf0e6
magenta ff00ff maroon 800000 mediumaquamarine 66cdaa mediumblue 0000cd
mediumorchid ba55d3 mediumpurple 9370db mediumseagreen 3cb371
mediumslateblue 7b68ee mediumspringgreen 00fa9a mediumturquoise 48d1cc
mediumvioletred c71585 midnightblue 191970 mintcream f5fffa mistyrose ffe4e1
moccasin ffe4b5 navajowhite ffdead navy 000080 oldlace fdf5e6 olive 808000
olivedrab 6b8e23 orange ffa500 orangered ff4500 orchid da70d6 palegoldenrod eee8aa
palegreen 98fb98 paleturquoise afeeee palevioletred db7093 papayawhip ffefd5
peachpuff ffdab9 peru cd853f pink ffc0cb plum dda0dd powderblue b0e0e6
purple 800080 rebeccapurple 663399 red ff0000 rosybrown bc8f8f royalblue 4169e1
saddlebrown 8b4513 salmon fa8072 sandybrown f4a460 seagreen 2e8b57 seashell fff5ee
sienna a0522d silver c0c0c0 skyblue 87ceeb slateblue 6a5acd slategray 708090
slategrey 708090 snow fffafa springgreen 00ff7f steelblue 4682b4 tan d2b48c
teal 008080 thistle d8bfd8 tomato ff6347 turquoise 40e0d0 violet ee82ee
wheat f5deb3 white ffffff whitesmoke f5f5f5 yellow ffff00 yellowgreen 9acd32
""".split()
_HEX = re.compile(r"#?([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")


def _rgb6(digits: str) -> Rgb:
    return int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)


def _hex_digits(value: str) -> str | None:
    """The six or eight hex digits `value` spells, a short form doubled; None when
    it spells none."""
    m = _HEX.fullmatch(value.strip())
    if m is None:
        return None
    digits = m.group(1)
    return "".join(d * 2 for d in digits) if len(digits) <= 4 else digits


def hex_rgb(value: str) -> Rgb | None:
    """`FFFFFF`, `fff`, `#ffffff`, `#fffa` or `#ffffffaa` (the alpha left out) as a
    colour; anything else None."""
    digits = _hex_digits(value)
    return _rgb6(digits) if digits is not None else None


CSS_NAMED: Mapping[str, Rgb] = {
    name: _rgb6(value) for name, value in zip(_NAMED[::2], _NAMED[1::2], strict=True)
}
_FUNCTION = re.compile(r"rgba?\(([^()]*)\)")
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?(%?)")
_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)", re.S)  # one left open runs to the end
_COLOR_KEYWORDS: Mapping[str, ColorKeyword] = {
    "transparent": "transparent",
    "inherit": "inherit",
    "currentcolor": "currentcolor",
}
_DECLARATION = re.compile(r"(?:[^;\\]|\\.)+", re.S)  # up to a `;` that no backslash escapes
_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n\r\f]?|(.))", re.S)
_IMPORTANT = re.compile(r"!\s*important\s*$")
_HTML_SPACE = " \t\n\f\r"
_SHORT_HEX = re.compile(r"#[0-9a-fA-F]{3}")
_ASTRAL = re.compile(r"[^\u0000-\uffff]")
_NOT_HEX = re.compile(r"[^0-9a-fA-F]")


def mark(reason: str, place: str) -> dict[str, str]:
    """A block's `attrs.hidden_text`: why its text is hidden and where a person
    finds it in the original."""
    return {"reason": reason, "place": place[:PLACE_CHARS_MAX]}


def relative_luminance(c: Rgb) -> float:
    """WCAG 2's relative luminance of an sRGB colour."""

    def linear(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = c
    return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b)


def contrast(a: Rgb, b: Rgb) -> float:
    """WCAG 2's contrast ratio of two colours, 1 to 21."""
    la, lb = sorted((relative_luminance(a), relative_luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def low_contrast(text: Rgb, background: Rgb) -> bool:
    return contrast(text, background) < LOW_CONTRAST_MAX


def number(value: str) -> float | None:
    """A CSS number, a percentage as its fraction; None for anything else."""
    m = _NUMBER.fullmatch(value.strip())
    if m is None:
        return None
    n = float(value.strip().rstrip("%"))
    return n / 100 if m.group(1) else n


def _channel(value: str) -> int | None:
    n = _NUMBER.fullmatch(value)
    if n is None:
        return None
    v = float(value.rstrip("%")) * (2.55 if n.group(1) else 1)
    return round(min(max(v, 0.0), 255.0))


def _rgb_function(args: str) -> Rgb | Literal["transparent"] | None:
    """`rgb()`/`rgba()`'s arguments, comma- or space-separated, an alpha after a
    fourth comma or a `/`: a colour, `transparent` at alpha 0, None when unread."""
    parts = [p for p in re.split(r"[\s,/]+", args.strip()) if p]
    if len(parts) not in (3, 4):
        return None
    r, g, b = (_channel(p) for p in parts[:3])
    alpha = number(parts[3]) if len(parts) == 4 else 1.0
    if r is None or g is None or b is None or alpha is None:
        return None
    return "transparent" if alpha <= 0 else (r, g, b)


def css_color(value: str) -> Rgb | ColorKeyword | None:
    """A CSS colour: hex (an alpha of 0 is `transparent`), `rgb()`/`rgba()`, a
    named colour, `transparent`, `inherit` or `currentcolor`; anything else
    (`var()`, `hsl()`, a gradient) None, unknown."""
    v = value.strip().lower()
    keyword = _COLOR_KEYWORDS.get(v)
    if keyword is not None:
        return keyword
    if v.startswith("#"):
        digits = _hex_digits(v)
        if digits is None:
            return None
        return "transparent" if digits[6:] == "00" else _rgb6(digits)
    m = _FUNCTION.fullmatch(v)
    if m is not None:
        return _rgb_function(m.group(1))
    return CSS_NAMED.get(v)


def legacy_color(value: str) -> Rgb | None:
    """A colour attribute of HTML's own (`bgcolor`, `<font color>`, `<body text>`)
    as HTML parses it: a named colour, `#rgb`, else its hex digits (any other
    character read as 0) split into three parts, two digits kept of each, so `fff`
    is #0f0f0f and `ffff` yellow; None for an empty value or `transparent`, which
    set no colour."""
    if not value:
        return None
    v = value.strip(_HTML_SPACE)
    if v.isascii() and v.lower() == "transparent":
        return None
    named = CSS_NAMED.get(v.lower()) if v.isascii() else None
    if named is not None:
        return named
    if _SHORT_HEX.fullmatch(v):
        r, g, b = (int(d, 16) * 17 for d in v[1:])
        return r, g, b
    v = _NOT_HEX.sub("0", _ASTRAL.sub("00", v)[:128].removeprefix("#")) or "0"
    v += "0" * (-len(v) % 3)
    n = len(v) // 3
    parts = [v[i * n : (i + 1) * n][-8:] for i in range(3)]
    while len(parts[0]) > 2 and all(p[0] == "0" for p in parts):
        parts = [p[1:] for p in parts]
    r, g, b = (int(p[:2], 16) for p in parts)
    return r, g, b


def _unescape(m: re.Match[str]) -> str:
    """A CSS escape's character: a hex code point (one out of range is U+FFFD), or
    the character after the backslash."""
    if m.group(1) is None:
        return m.group(2)
    n = int(m.group(1), 16)
    return chr(n) if 0 < n <= 0x10FFFF and not 0xD800 <= n <= 0xDFFF else "\ufffd"


def _css_text(text: str) -> str:
    """CSS text with its escapes decoded, lowercased."""
    return _ESCAPE.sub(_unescape, text).lower()


def inline_style(style: str) -> dict[str, str]:
    """A `style` attribute's declarations as CSS reads them: comments part tokens,
    an escaped `;` ends no declaration, escapes are decoded (`n\\one` is `none`),
    names and values lowercased and `!important` dropped. The last of a name is
    kept, in the place it was declared, so the order says which of two
    properties that set one thing (`background`, `background-color`) wins."""
    out: dict[str, str] = {}
    for declaration in _DECLARATION.findall(_COMMENT.sub(" ", style)):
        name, colon, value = declaration.partition(":")
        if colon:
            name = _css_text(name).strip()
            out.pop(name, None)
            out[name] = _IMPORTANT.sub("", _css_text(value)).strip()
    return out


@dataclass
class Passage:
    """Hidden text read in one piece: its reason, its parts as read, and where its
    text starts and ends as the parser counts (an HTML page's lines; 0 where a
    format has none)."""

    reason: str
    parts: list[str] = field(default_factory=list)
    first: int = 0
    last: int = 0

    @property
    def text(self) -> str:
        """Its text, each run of spacing one space."""
        return " ".join("".join(self.parts).split())


class Passages:
    """The hidden text of a block, in passages as a reader meets them: pieces of
    one reason in a row make one passage; visible text ends it, and visible spacing
    between two of its pieces parts their words."""

    def __init__(self) -> None:
        self.found: list[Passage] = []
        self._open = False

    def add(self, piece: str, reason: str, first: int = 0, last: int = 0) -> bool:
        """Read `piece`, hidden for `reason` ('' when visible), its text from line
        `first` to `last`; whether it was taken as hidden (a visible piece is the
        caller's)."""
        if reason:
            if not (self._open and self.found[-1].reason == reason):
                self.found.append(Passage(reason))
                self._open = True
            passage = self.found[-1]
            passage.parts.append(piece)
            if piece.strip():
                passage.first = passage.first or first
                passage.last = last
            return True
        if self._open:
            if piece.strip():
                self._open = False
            else:
                self.found[-1].parts.append(piece)
        return False

    def read(self) -> list[Passage]:
        """The passages that hold text, in order."""
        return [p for p in self.found if p.text]
