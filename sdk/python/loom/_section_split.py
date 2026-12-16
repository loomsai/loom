# Generated from server/knowledge/domain/section_split.py by
# `python scripts/codegen/sdk_section_split.py`; do not edit this copy.
"""Where a Markdown document's sections are, and the hashes that say whether one changed.

`detect_sections` splits a text on its headings (ATX, setext and HTML `<hN>`), with
fenced code, HTML blocks and a YAML frontmatter opaque. `hashed_sections` gives each
section its place and the hashes the anchor plane compares across revisions: the body
hash (after whitespace and marker lines are normalized away), the subtree hash of a
heading whose own body is empty, and the hash of the visible word tokens alone, which a
formatting-only edit keeps.

Standard library only, and valid Python 3.11, so it can be copied into the SDK;
`tests/fixtures/doc_sections/` pins its answers.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

# The closing `#` run is stripped in `_without_closing_hashes` (a pattern tail
# backtracks on long blanks); a bare `#` is an empty heading, `#hashtag` none.
# Indented up to three spaces.
_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*\r?)$")
# Indented up to three spaces (a tab is four columns); `\r?`: a CRLF line keeps its `\r`.
_SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*\r?$")
_HTML_H = re.compile(r"^\s*<h([1-6])[^>]*>(.*?)</h\1>\s*$", re.IGNORECASE)
_FENCE_RUN = re.compile(r"^\s*(`{3,}|~{3,})")


def fence_marker(line: str) -> str:
    """The fence `line` opens (its run of backticks or tildes), or ''. A backtick
    fence's info string holds no backtick: "```js``` is inline" opens nothing.
    Checked after the match, not by a lookahead the run would backtrack into."""
    m = _FENCE_RUN.match(line)
    if m is None or (m.group(1)[0] == "`" and "`" in line[m.end() :]):
        return ""
    return m.group(1)


SEPARATOR = " > "


@dataclass
class Section:
    path: tuple[str, ...]
    depth: int
    start: int  # char offset of the section body (after the heading line)
    end: int = 0  # exclusive
    idx: int = 0
    lines: list[str] = field(default_factory=list)
    raw_title: str = ""  # the heading's title before `_clean_title`, its `{#id}` kept


# The inline HTML a heading carries; any other `<...>` (`<your token>`,
# `Promise<T extends Base>`) is text.
_INLINE = "a|abbr|b|br|code|del|em|i|img|ins|kbd|mark|picture|s|small|source|span|strong|sub|sup|u"
# Lowercase only, as Markdown writers spell tags: `Into<S>` and `Option<A>` are text.
# A tag name ends at a space, `/` or `>`: `Map<a, b>` is text.
_PAIRED_TAG = re.compile(rf"<({_INLINE})(?=[\s/>])[^>]*>([^<]*)</\1>")
_LONE_TAG = re.compile(rf"</?(?:{_INLINE})(?=[\s/>])[^>]*>")
# An autolink (`<https://example.com>`): its URL is the text.
_AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*)>")
# A code span opens and closes on backtick runs of one length: ``a`b`` is `a`b`.
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
# A marker alone on its line (`-`, `1.`) is an empty item.
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])(?:\s+|$)")
# The tags that open an HTML block (CommonMark's block start condition 6).
_BLOCK_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|"
    "details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|"
    "h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|"
    "optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|"
    "tr|track|ul"
)
# The start of an HTML block, by CommonMark's start condition: 1-5 (a raw-text
# tag, `<!--`, `<?`, `<![CDATA[`, `<!X`) end on the line holding their end
# marker, 6 (a block-level tag) and 7 (a line holding one open or closing tag)
# at a blank line. A tag name is CommonMark's (letters, digits, `-`: `<YOUR_KEY>`
# is text); its attributes are one `[^>]*` run, so the pattern stays linear.
_HTML_OPEN = re.compile(
    r"^ {0,3}(?:<(?P<raw>pre|script|style|textarea)(?=[\s>]|$)|(?P<comment><!--)"
    r"|(?P<pi><\?)|(?P<cdata><!\[CDATA\[)|(?P<decl><![A-Za-z])"
    rf"|(?P<block></?(?:{_BLOCK_TAGS})(?=[\s/>]|$))"
    r"|(?P<tags></?[A-Za-z][A-Za-z0-9-]*(?:[\s/][^>]*)?>[ \t]*\r?$))",
    re.IGNORECASE,
)
_HTML_END = {"comment": "-->", "pi": "?>", "cdata": "]]>", "decl": ">"}


def _html_block(line: str) -> tuple[str, bool] | None:
    """(the text that ends the HTML block `line` opens, on this line or a later
    one, '' for a blank line; whether it may interrupt a paragraph, which a line
    of only tags may not), or None when `line` opens none."""
    m = _HTML_OPEN.match(line)
    if not m:
        return None
    kind = m.lastgroup or ""
    if kind == "raw":
        return f"</{m.group('raw').lower()}>", True
    return _HTML_END.get(kind, ""), kind != "tags"


# A thematic break (`***`, `- - -`, `___`): a rule, never a heading's title.
_THEMATIC_BREAK = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*\r?$")
# A matched `*`/`**` pair: a lone `*` (`2 * 3`, `*args`) stays, and underscores
# are left alone, since `__init__` and `max_rows` are names far more often than emphasis.
_EMPHASIS = re.compile(r"(?<![\w*])(\*{1,3})(?=\S)([^*]+?)(?<=\S)\1(?![\w*])")
# Characters of a heading line its markup is read in (the rest is kept as written),
# so the title patterns above stay bounded.
_TITLE_MAX = 500  # not a setting: a bound on hostile input, not a tuning knob


def _clean_title(raw: str) -> str:
    """A heading's text without its markup: inline HTML tags (not other `<...>`
    text), code backticks (not the code), and matched `*` emphasis outside code
    (not a lone `*`, and never an underscore), and a trailing heading-id
    attribute (`{#anchor}`). The markup is read in the first `_TITLE_MAX`
    characters; the rest is kept as written."""
    text = _without_anchor(raw.strip())
    head, rest = text[:_TITLE_MAX], text[_TITLE_MAX:]
    # Code spans stand aside as placeholders while the markup around them goes,
    # so `**The `foo` option**` loses its emphasis and keeps `foo` as written.
    codes: list[str] = []

    def aside(m: re.Match[str]) -> str:
        codes.append(m.group(2))
        return f"\x00{len(codes) - 1}\x00"

    cleaned = _markup_out(_CODE_SPAN.sub(aside, head.replace("\x00", "")))
    cleaned = re.sub("\x00(\\d+)\x00", lambda m: codes[int(m.group(1))], cleaned)
    return " ".join((cleaned + rest).split())


def _anchor_start(text: str) -> int:
    """Where the trailing `{#anchor}` attribute of `text` starts, -1 when it has none."""
    start = text.rfind("{#")
    if text.endswith("}") and start >= 0 and "}" not in text[start:-1]:
        return start
    return -1


def _without_anchor(text: str) -> str:
    """`Title {#anchor}` without its anchor."""
    start = _anchor_start(text)
    return text[:start].rstrip() if start >= 0 else text


def heading_anchor(title: str) -> str:
    """The `{#id}` attribute of a raw heading title (`Title {#auth}` -> 'auth'), '' when
    it has none: the attribute `_without_anchor` takes off."""
    text = title.strip()
    start = _anchor_start(text)
    return text[start + 2 : -1].strip() if start >= 0 else ""


def _without_closing_hashes(body: str) -> str:
    """An ATX heading's text: without trailing blanks or `\r`, nor a closing `#`
    run that a blank precedes (`## Closed ##`; `## Using C#` keeps its `#`)."""
    body = body.rstrip(" \t\r")
    bare = body.rstrip("#")
    if bare != body and (not bare or bare[-1] in " \t"):
        body = bare.rstrip(" \t")
    return body


def _markup_out(text: str) -> str:
    """Inline HTML, autolink brackets and `*` emphasis out of heading text outside
    code."""
    text = _AUTOLINK.sub(r"\1", text)
    text = _LONE_TAG.sub(" ", _PAIRED_TAG.sub(r"\2", text))
    # Twice: the inner pair of `**a *b* c**` goes first, then the outer.
    return _EMPHASIS.sub(r"\2", _EMPHASIS.sub(r"\2", text))


def closes_fence(line: str, opener: str) -> bool:
    """Whether `line` closes the fence `opener` opened: a run of the same
    character at least as long, and nothing else on the line."""
    run = line.strip()
    return len(run) >= len(opener) and set(run) == {opener[0]}


def _atx_line(line: str) -> tuple[int, str] | None:
    """(depth, text before cleanup) of an ATX heading line, the text `''` for an
    empty heading such as `# #`; None when `line` is no ATX heading."""
    m = _ATX.match(line)
    return (len(m.group(1)), _without_closing_hashes(m.group(2) or "")) if m else None


def _heading_at(lines: list[str], i: int) -> tuple[int, str, str, int]:
    """(depth, title, raw title, lines consumed) of a heading starting at line `i`:
    ATX, HTML, or setext (the text line plus its underline); depth 0 when the line
    starts none."""
    line = lines[i]
    atx = _atx_line(line)
    if atx is not None:  # an ATX line, even an empty one (`# #`), is never a setext title
        depth, body = atx
        return (depth, _clean_title(body), body, 1) if body else (0, "", "", 1)
    h = _HTML_H.match(line)
    if h:
        return int(h.group(1)), _clean_title(h.group(2)), h.group(2), 1
    # The underline first, which almost no line has; then a list item, a quote, a
    # rule or an HTML block's line over it is that, not a heading's title.
    nxt = lines[i + 1] if i + 1 < len(lines) else ""
    if (
        _SETEXT_UNDERLINE.match(nxt)
        and len(nxt.strip()) >= 3  # unlike CommonMark: `Title` over `--` is text
        and line.strip()
        and not _LIST_ITEM.match(line)
        and not _THEMATIC_BREAK.match(line)
        and _html_block(line) is None
        # A comment opened inside a paragraph is not a block and is not tracked, so a
        # line ending one (`Intro <!-- a` ... `b -->`) is refused: a heuristic, as
        # CommonMark would take a plain `Next step -->` over `---` as a title.
        and not line.rstrip().endswith("-->")
        and not line.lstrip().startswith(">")
    ):
        return (1 if nxt.strip()[0] == "=" else 2), _clean_title(line), line, 2
    return 0, "", "", 1


def heading_start(text: str, body_start: int) -> int:
    """Where the heading over the section body starting at `body_start` (`Section.start`)
    begins in `text`: its line, or for a setext heading its title line over the
    underline."""
    last = text.rfind("\n", 0, max(body_start - 1, 0)) + 1  # where its last line starts
    if last and _SETEXT_UNDERLINE.match(text[last : body_start - 1]):
        return text.rfind("\n", 0, last - 1) + 1
    return last


class _Opaque:
    """Which lines are inside a fenced code block or an HTML block, where a `#`
    or an underline is text, never a heading (CommonMark's block rules)."""

    def __init__(self) -> None:
        self.fence: str | None = None
        # What ends the open HTML block: its end marker, or '' for a blank line.
        self.html: str | None = None
        self.after_text = False  # a paragraph line before, which a tag-only line cannot interrupt

    def takes(self, line: str) -> bool:
        """Whether `line` belongs to an open block, or opens a fence."""
        if self.html is not None:
            ends = self.html in line.lower() if self.html else not line.strip()
            if ends:
                self.html = None
        else:
            fence = fence_marker(line)
            if not fence and self.fence is None:
                return False
            if self.fence is None:
                self.fence = fence
            elif closes_fence(line, self.fence):
                self.fence = None
        self.after_text = False
        return True

    def text(self, line: str) -> bool:
        """`line` is no heading: whether it opens an HTML block, which makes the line
        itself HTML."""
        opened = _html_block(line)
        if opened is not None and (opened[1] or not self.after_text):
            end = opened[0]
            # A block ends on its opening line when its end marker is there too.
            self.html = None if end and end in line.lower() else end
            self.after_text = False
            return True
        # Only a paragraph's line: a rule or an empty `#` line ends what is above it.
        self.after_text = (
            bool(line.strip()) and not _THEMATIC_BREAK.match(line) and _atx_line(line) is None
        )
        return False

    def heading(self, line: str) -> bool:
        """`line` started a heading: whether it opens an HTML block. A one-line `<hN>`
        opens a block-tag HTML block in CommonMark, which runs to the next blank line."""
        self.after_text = False
        if _HTML_H.match(line):
            self.html = ""
            return True
        return False


def detect_sections(content: str, *, frontmatter: bool = True) -> list[Section]:
    """Split `content` on headings. Returns sections in document order, the
    first being the preamble (empty path) when text precedes the first
    heading. Fenced code blocks and HTML blocks are opaque: a `#` inside them is
    text, not a heading. A YAML frontmatter block is never a heading: its lines join
    the preamble; `frontmatter=False` reads none, for a caller that removed its own.
    Returns [] when the document has no headings at all."""
    lines = content.split("\n")
    body_start = frontmatter_end(content) if frontmatter else 0
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []  # (depth, title)
    opaque = _Opaque()
    offset = 0
    cur = Section(path=(), depth=0, start=0)
    saw_heading = False

    def _close(sec: Section, end: int) -> None:
        sec.end = end
        sections.append(sec)

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if offset < body_start:
            cur.lines.append(line)
            offset += len(line) + 1
            i += 1
            continue
        if not opaque.takes(line):
            depth, title, raw_title, consumed = _heading_at(lines, i)
            if depth and title:
                saw_heading = True
                _close(cur, offset)
                while stack and stack[-1][0] >= depth:
                    stack.pop()
                stack.append((depth, title))
                heading_len = sum(len(lines[i + k]) + 1 for k in range(consumed))
                cur = Section(
                    path=tuple(t for _, t in stack),
                    depth=depth,
                    start=offset + heading_len,
                    raw_title=raw_title,
                )
                opaque.heading(line)
                offset += heading_len
                i += consumed
                continue
            opaque.text(line)
        cur.lines.append(line)
        offset += len(line) + 1
        i += 1

    _close(cur, offset)
    if not saw_heading:
        return []
    out = [s for s in sections if s.path or "".join(s.lines).strip()]
    for k, s in enumerate(out):
        s.idx = k
    return out


def prose_lines(text: str, start: int = 0) -> Iterator[tuple[int, int, str]]:
    """(1-based line number, offset, line) of each line of `text` at or after `start` that
    lies outside fenced code and HTML blocks, by the walk `detect_sections` makes: a
    Markdown heading's lines are prose, a line that opens an HTML block (`<!--`,
    `<details>`, `<h2>`) is HTML, and the lines before `start` are not read."""
    lines = text.split("\n")
    opaque = _Opaque()
    offset = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        consumed = 1
        if offset >= start and not opaque.takes(line):
            depth, title, _raw, taken = _heading_at(lines, i)
            if depth and title:
                html = opaque.heading(line)
                consumed = taken
            else:
                html = opaque.text(line)
            for k in range(consumed):
                if not html:
                    yield i + k + 1, offset, lines[i + k]
                offset += len(lines[i + k]) + 1
        else:
            offset += len(line) + 1
        i += consumed


# A loom marker line (`<!-- loom: ... -->`): an instruction to Loom, never document text.
MARKER_LINE: re.Pattern[str] = re.compile(r"^[ \t]{0,3}<!--[ \t]*loom:[^\n]*?-->[ \t]*\r?$")
_ASCII_WS = re.compile(r"[ \t\n\r\f\v]+")
_WORD = re.compile(r"\w+")
# body_sha256 of a body with no words: every empty heading has it, so it identifies none.
EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()


def frontmatter_block(text: str) -> tuple[int, int, int]:
    """(yaml_start, yaml_end, body_start) of a YAML frontmatter at the start of `text`,
    offsets into `text`; (0, 0, 0) when it has none. Leading U+FEFF is skipped, the
    first line is `---` and a later line is `---` (each may end in `\r`). yaml_end is
    the offset of the newline before the closing line (yaml_start for an empty block);
    body_start is just past the closing line's newline, len(text) when the closing line
    ends the text."""
    first = len(text) - len(text.lstrip("\ufeff"))
    newline = text.find("\n", first)
    if newline < 0 or text[first:newline].rstrip("\r") != "---":
        return 0, 0, 0
    yaml_start = pos = newline + 1
    while True:
        newline = text.find("\n", pos)
        line_end = newline if newline >= 0 else len(text)
        if text[pos:line_end].rstrip("\r") == "---":
            body_start = line_end + 1 if newline >= 0 else len(text)
            return yaml_start, max(pos - 1, yaml_start), body_start
        if newline < 0:
            return 0, 0, 0
        pos = newline + 1


def frontmatter_end(text: str) -> int:
    """Where the body after a YAML frontmatter starts; 0 when there is no frontmatter."""
    return frontmatter_block(text)[2]


def marker_lines(text: str, *, frontmatter: bool = True) -> Iterator[tuple[int, str]]:
    """(offset, line) of each MARKER_LINE outside fenced code and outside the frontmatter,
    in text order. `frontmatter=False` for a slice of a document, which opens with none."""
    body_start = frontmatter_end(text) if frontmatter else 0
    offset = 0
    fence = ""
    for line in text.split("\n"):
        if offset >= body_start:
            if fence:
                fence = "" if closes_fence(line, fence) else fence
            elif opened := fence_marker(line):
                fence = opened
            elif MARKER_LINE.match(line):
                yield offset, line
        offset += len(line) + 1


def blank_markers(text: str, *, frontmatter: bool = True) -> str:
    """`text` with each line `marker_lines` finds replaced by spaces (every character but
    the newline), so offsets are kept."""
    parts: list[str] = []
    end = 0
    for offset, line in marker_lines(text, frontmatter=frontmatter):
        parts += (text[end:offset], " " * len(line))
        end = offset + len(line)
    parts.append(text[end:])
    return "".join(parts)


def _without_markers(body: str) -> str:
    """`body` without its marker lines, inside fences too: the hashes are fence-blind."""
    return "\n".join(line for line in body.split("\n") if not MARKER_LINE.match(line))


def normalize_body(body: str) -> str:
    """A body as its hash reads it: marker lines dropped, NFC, every run of ASCII
    whitespace one space, no leading or trailing space."""
    text = unicodedata.normalize("NFC", _without_markers(body))
    return " ".join(token for token in _ASCII_WS.split(text) if token)


def body_sha256(body: str) -> str:
    """The hex SHA-256 of normalize_body(body)."""
    return hashlib.sha256(normalize_body(body).encode("utf-8")).hexdigest()


def token_sha256(body: str) -> str:
    """The first 16 hex of the SHA-256 of the body's NFC word tokens, lowercased and
    joined by one space: punctuation, list markers, emphasis and table pipes drop out,
    so a formatting-only edit keeps it."""
    words = _WORD.findall(unicodedata.normalize("NFC", _without_markers(body)))
    return hashlib.sha256(" ".join(words).lower().encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class HashedSection:
    path: tuple[str, ...]  # () for the preamble
    ordinal: int  # 1-based among sections with the same path, in text order
    depth: int
    start: int  # body start offset in `text`
    end: int  # body end offset, exclusive: the next heading at any depth
    body_sha256: str
    anchor_id: str = ""  # the heading's explicit `{#id}`; '' none
    # Set only when the own body is empty: the hash of the text from `start` to the next
    # heading at the same or a higher level, descendant headings included.
    subtree_sha256: str = ""
    token_sha256: str = ""  # 16 hex, from the visible text


def text_sha256(sec: HashedSection) -> str:
    """The section's text hash: its subtree's when its own body is empty, else its body's.
    An empty-bodied heading is described by its subsections."""
    return sec.subtree_sha256 or sec.body_sha256


def hashed_sections(text: str, *, shape: str | None = None) -> list[HashedSection]:
    """The preamble and every heading section of `text`, in order. The preamble runs from
    the frontmatter's end to the first heading (to the end when there is no heading) and
    is listed only when it holds a word. Headings, fences and the frontmatter end are
    found in `shape` (same length as `text`, offsets unchanged, hidden passages blanked;
    default `text`); bodies and their hashes come from `text`, the token hash from
    `shape`, so it covers the words a reader sees."""
    shape = text if shape is None else shape
    if len(shape) != len(text):
        raise ValueError("shape must be as long as text")
    body_start = frontmatter_end(shape)
    found = detect_sections(shape)
    if not found:
        body = text[body_start:]
        if not normalize_body(body):
            return []
        return [
            HashedSection(
                (),
                1,
                0,
                body_start,
                len(text),
                body_sha256(body),
                token_sha256=token_sha256(shape[body_start:]),
            )
        ]
    out: list[HashedSection] = []
    seen: Counter[tuple[str, ...]] = Counter()
    for sec in found:
        start = sec.start if sec.path else max(sec.start, body_start)
        end = min(sec.end, len(text))
        body = text[start:end]
        if not sec.path and not normalize_body(body):
            continue
        seen[sec.path] += 1
        out.append(
            HashedSection(
                sec.path,
                seen[sec.path],
                sec.depth,
                start,
                end,
                body_sha256(body),
                anchor_id=heading_anchor(sec.raw_title),
                token_sha256=token_sha256(shape[start:end]),
            )
        )
    return _with_subtree_hashes(out, text)


def _with_subtree_hashes(sections: list[HashedSection], text: str) -> list[HashedSection]:
    """`sections` with the subtree hash of each empty-bodied heading. One pass with a
    stack of open sections: a subtree ends where the heading line of the next section at
    the same or a higher level starts, which is where the section before it ends."""
    subtree_end = [len(text)] * len(sections)
    open_at: list[int] = []
    for i, sec in enumerate(sections):
        while sec.path and open_at and sections[open_at[-1]].depth >= sec.depth:
            subtree_end[open_at.pop()] = sections[i - 1].end
        open_at.append(i)
    return [
        replace(sec, subtree_sha256=body_sha256(text[sec.start : subtree_end[i]]))
        if sec.path and sec.body_sha256 == EMPTY_BODY_SHA256
        else sec
        for i, sec in enumerate(sections)
    ]
