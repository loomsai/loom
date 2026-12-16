// Where a Markdown file's sections are and the hashes that say whether one
// changed (unit-tested): the port of server/knowledge/domain/section_split.py,
// which tests/fixtures/doc_sections/ pins for both. The file hook compares a
// marked section of a repository document with the checkout's copy by these
// hashes (lib/doc-context.mjs). A section is found by its heading path and its
// ordinal among same-path siblings, never by the server's section key.
//
// Python reads a string by code points and its patterns by Unicode classes:
// `\s` and str.strip() take str.isspace()'s characters, `\w` letters, numbers
// and `_`, `\d` decimal digits, and `.` any character but a newline. The
// patterns below spell those classes out, and the offsets a section reports
// count code points, as Python's do; the text itself is sliced in UTF-16 units.

import { createHash } from "node:crypto";

// str.isspace(): what Python's `\s`, strip() and split() read as whitespace.
const WS = "\\t\\n\\v\\f\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
const S = `[${WS}]`;
const NOT_S = `[^${WS}]`;
// Python's `\w` in a str pattern, for a pattern with the `u` flag.
export const WORD_CHAR = "\\p{L}\\p{N}_";
const LEADING_WS = new RegExp(`^${S}+`, "u");
const TRAILING_WS = new RegExp(`${S}+$`, "u");
const WS_RUN = new RegExp(`${S}+`, "u");

const strip = (s) => s.replace(LEADING_WS, "").replace(TRAILING_WS, "");
const rstripWs = (s) => s.replace(TRAILING_WS, "");
const lstripWs = (s) => s.replace(LEADING_WS, "");
const words = (s) => s.split(WS_RUN).filter(Boolean);

/** `s` without the trailing characters `chars` holds (Python's rstrip(chars)). */
function rstripChars(s, chars) {
  let end = s.length;
  while (end > 0 && chars.includes(s[end - 1])) end -= 1;
  return s.slice(0, end);
}

const sha256 = (text) => createHash("sha256").update(text, "utf8").digest("hex");

// An ATX heading's closing `#` run is taken off in withoutClosingHashes; a bare
// `#` is an empty heading, `#hashtag` none. Indented up to three spaces.
const ATX = /^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*\r?)$/su;
// A CRLF line keeps its `\r`.
const SETEXT_UNDERLINE = /^ {0,3}(?:=+|-+)[ \t]*\r?$/;
const HTML_H = new RegExp(`^${S}*<h([1-6])[^>]*>(.*?)</h\\1>${S}*$`, "isu");
const FENCE_RUN = new RegExp(`^${S}*(\`{3,}|~{3,})`, "u");

/** The fence `line` opens (its run of backticks or tildes), or "". A backtick
 *  fence's info string holds no backtick. */
function fenceMarker(line) {
  const m = FENCE_RUN.exec(line);
  if (!m || (m[1][0] === "`" && line.slice(m[0].length).includes("`"))) return "";
  return m[1];
}

/** Whether `line` closes the fence `opener` opened: a run of the same
 *  character at least as long, and nothing else on the line. */
function closesFence(line, opener) {
  const run = strip(line);
  return run.length >= opener.length && run.length > 0 && [...run].every((c) => c === opener[0]);
}

// The inline HTML a heading carries; any other `<...>` is text.
const INLINE = "a|abbr|b|br|code|del|em|i|img|ins|kbd|mark|picture|s|small|source|span|strong|sub|sup|u";
const PAIRED_TAG = new RegExp(`<(${INLINE})(?=[${WS}/>])[^>]*>([^<]*)</\\1>`, "gu");
const LONE_TAG = new RegExp(`</?(?:${INLINE})(?=[${WS}/>])[^>]*>`, "gu");
const AUTOLINK = new RegExp(`<([A-Za-z][A-Za-z0-9+.-]{1,31}:[^${WS}<>]*)>`, "gu");
// A code span opens and closes on backtick runs of one length.
const CODE_SPAN = /(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)/gsu;
const LIST_ITEM = new RegExp(`^${S}*(?:[-*+]|\\p{Nd}{1,9}[.)])(?:${S}+|$)`, "u");
// The tags that open an HTML block (CommonMark's block start condition 6).
const BLOCK_TAGS =
  "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|" +
  "details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|" +
  "h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|" +
  "optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|" +
  "tr|track|ul";
// The start of an HTML block, by CommonMark's start conditions 1-7.
const HTML_OPEN = new RegExp(
  `^ {0,3}(?:<(?<raw>pre|script|style|textarea)(?=[${WS}>]|$)|(?<comment><!--)` +
    "|(?<pi><\\?)|(?<cdata><!\\[CDATA\\[)|(?<decl><![A-Za-z])" +
    `|(?<block></?(?:${BLOCK_TAGS})(?=[${WS}/>]|$))` +
    `|(?<tags></?[A-Za-z][A-Za-z0-9-]*(?:[${WS}/][^>]*)?>[ \\t]*\\r?$))`,
  "iu",
);
const HTML_END = { comment: "-->", pi: "?>", cdata: "]]>", decl: ">" };

/** [the text that ends the HTML block `line` opens, "" for a blank line;
 *  whether it may interrupt a paragraph], or null when `line` opens none. */
function htmlBlock(line) {
  const m = HTML_OPEN.exec(line);
  if (!m) return null;
  const kind = Object.keys(m.groups).find((name) => m.groups[name] !== undefined) || "";
  if (kind === "raw") return [`</${m.groups.raw.toLowerCase()}>`, true];
  return [HTML_END[kind] ?? "", kind !== "tags"];
}

const THEMATIC_BREAK = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*\r?$/;
// A matched `*`/`**` pair; a lone `*` stays, and underscores are left alone.
const EMPHASIS = new RegExp(
  `(?<![${WORD_CHAR}*])(\\*{1,3})(?=${NOT_S})([^*]+?)(?<=${NOT_S})\\1(?![${WORD_CHAR}*])`,
  "gu",
);
// Code points of a heading line its markup is read in; the rest is kept as written.
const TITLE_MAX = 500;

/** The first `n` code points of `text`, and the rest. */
function splitAt(text, n) {
  if (text.length <= n) return [text, ""];
  const points = Array.from(text);
  return [points.slice(0, n).join(""), points.slice(n).join("")];
}

/** Where the trailing `{#anchor}` attribute of `text` starts, -1 when it has none. */
function anchorStart(text) {
  const start = text.lastIndexOf("{#");
  return text.endsWith("}") && start >= 0 && !text.slice(start, -1).includes("}") ? start : -1;
}

const withoutAnchor = (text) => {
  const start = anchorStart(text);
  return start >= 0 ? rstripWs(text.slice(0, start)) : text;
};

/** The `{#id}` attribute of a raw heading title, "" when it has none. */
function headingAnchor(title) {
  const text = strip(title);
  const start = anchorStart(text);
  return start >= 0 ? strip(text.slice(start + 2, -1)) : "";
}

/** An ATX heading's text without trailing blanks or `\r`, nor a closing `#`
 *  run that a blank precedes. */
function withoutClosingHashes(body) {
  let text = rstripChars(body, " \t\r");
  const bare = rstripChars(text, "#");
  if (bare !== text && (!bare || " \t".includes(bare[bare.length - 1]))) text = rstripChars(bare, " \t");
  return text;
}

/** Inline HTML, autolink brackets and `*` emphasis out of heading text outside code. */
function markupOut(text) {
  let out = text.replace(AUTOLINK, (_, url) => url);
  out = out.replace(PAIRED_TAG, (_, _tag, inner) => inner).replace(LONE_TAG, " ");
  // Twice: the inner pair of `**a *b* c**` goes first, then the outer.
  return out.replace(EMPHASIS, (_, _run, inner) => inner).replace(EMPHASIS, (_, _run, inner) => inner);
}

/** A heading's text without its markup, its `{#anchor}` and repeated blanks. */
function cleanTitle(raw) {
  const [head, rest] = splitAt(withoutAnchor(strip(raw)), TITLE_MAX);
  const codes = [];
  const aside = head.replaceAll("\0", "").replace(CODE_SPAN, (_, _run, code) => {
    codes.push(code);
    return `\0${codes.length - 1}\0`;
  });
  const cleaned = markupOut(aside).replace(/\0(\d+)\0/g, (_, i) => codes[Number(i)]);
  return words(cleaned + rest).join(" ");
}

/** [depth, text before cleanup] of an ATX heading line, or null. */
function atxLine(line) {
  const m = ATX.exec(line);
  return m ? [m[1].length, withoutClosingHashes(m[2] || "")] : null;
}

/** [depth, title, raw title, lines consumed] of a heading starting at line
 *  `i`: ATX, HTML, or setext; depth 0 when the line starts none. */
function headingAt(lines, i) {
  const line = lines[i];
  const atx = atxLine(line);
  if (atx) return atx[1] ? [atx[0], cleanTitle(atx[1]), atx[1], 1] : [0, "", "", 1];
  const h = HTML_H.exec(line);
  if (h) return [Number(h[1]), cleanTitle(h[2]), h[2], 1];
  const next = i + 1 < lines.length ? lines[i + 1] : "";
  if (
    SETEXT_UNDERLINE.test(next) &&
    strip(next).length >= 3 &&
    strip(line) &&
    !LIST_ITEM.test(line) &&
    !THEMATIC_BREAK.test(line) &&
    htmlBlock(line) === null &&
    !rstripWs(line).endsWith("-->") &&
    !lstripWs(line).startsWith(">")
  ) {
    return [strip(next)[0] === "=" ? 1 : 2, cleanTitle(line), line, 2];
  }
  return [0, "", "", 1];
}

/** Which lines are inside a fenced code block or an HTML block, where a `#` or
 *  an underline is text. */
class Opaque {
  fence = null;
  html = null;
  afterText = false;

  /** Whether `line` belongs to an open block, or opens a fence. */
  takes(line) {
    if (this.html !== null) {
      const ends = this.html ? line.toLowerCase().includes(this.html) : !strip(line);
      if (ends) this.html = null;
    } else {
      const fence = fenceMarker(line);
      if (!fence && this.fence === null) return false;
      if (this.fence === null) this.fence = fence;
      else if (closesFence(line, this.fence)) this.fence = null;
    }
    this.afterText = false;
    return true;
  }

  /** `line` is no heading: it may open an HTML block. */
  text(line) {
    const opened = htmlBlock(line);
    if (opened !== null && (opened[1] || !this.afterText)) {
      const end = opened[0];
      this.html = end && line.toLowerCase().includes(end) ? null : end;
      this.afterText = false;
      return;
    }
    this.afterText = Boolean(strip(line)) && !THEMATIC_BREAK.test(line) && atxLine(line) === null;
  }

  /** `line` started a heading; a one-line `<hN>` opens a block-tag HTML block. */
  heading(line) {
    this.afterText = false;
    if (HTML_H.test(line)) this.html = "";
  }
}

/** The body start after a YAML frontmatter at the start of `text`; 0 when it
 *  has none. Leading U+FEFF is skipped; the first line and a later one are
 *  `---` (each may end in `\r`). */
function frontmatterEnd(text) {
  let first = 0;
  while (text[first] === "\uFEFF") first += 1;
  let newline = text.indexOf("\n", first);
  if (newline < 0 || rstripChars(text.slice(first, newline), "\r") !== "---") return 0;
  let pos = newline + 1;
  for (;;) {
    newline = text.indexOf("\n", pos);
    const lineEnd = newline >= 0 ? newline : text.length;
    if (rstripChars(text.slice(pos, lineEnd), "\r") === "---") return newline >= 0 ? lineEnd + 1 : text.length;
    if (newline < 0) return 0;
    pos = newline + 1;
  }
}

/** The heading sections of `content` in order, the preamble first when text
 *  precedes the first heading; [] when it has no heading. Offsets in UTF-16 units. */
function detectSections(content) {
  const lines = content.split("\n");
  const bodyStart = frontmatterEnd(content);
  const sections = [];
  const stack = [];
  const opaque = new Opaque();
  let offset = 0;
  let cur = { path: [], depth: 0, start: 0, end: 0, lines: [], rawTitle: "" };
  let sawHeading = false;
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (offset < bodyStart) {
      cur.lines.push(line);
      offset += line.length + 1;
      i += 1;
      continue;
    }
    if (!opaque.takes(line)) {
      const [depth, title, rawTitle, consumed] = headingAt(lines, i);
      if (depth && title) {
        sawHeading = true;
        sections.push({ ...cur, end: offset });
        while (stack.length && stack[stack.length - 1][0] >= depth) stack.pop();
        stack.push([depth, title]);
        let headingLen = 0;
        for (let k = 0; k < consumed; k += 1) headingLen += lines[i + k].length + 1;
        cur = { path: stack.map(([, t]) => t), depth, start: offset + headingLen, end: 0, lines: [], rawTitle };
        opaque.heading(line);
        offset += headingLen;
        i += consumed;
        continue;
      }
      opaque.text(line);
    }
    cur.lines.push(line);
    offset += line.length + 1;
    i += 1;
  }
  sections.push({ ...cur, end: offset });
  if (!sawHeading) return [];
  return sections.filter((s) => s.path.length || strip(s.lines.join("")));
}

// A loom marker line (`<!-- loom: ... -->`): an instruction to Loom, never document text.
const MARKER_LINE = /^[ \t]{0,3}<!--[ \t]*loom:[^\n]*?-->[ \t]*\r?$/;
const ASCII_WS = /[ \t\n\r\f\v]+/;
const WORD = new RegExp(`[${WORD_CHAR}]+`, "gu");
const EMPTY_BODY_SHA256 = sha256("");

/** `body` without its marker lines, inside fences too: the hashes are fence-blind. */
const withoutMarkers = (body) =>
  body
    .split("\n")
    .filter((line) => !MARKER_LINE.test(line))
    .join("\n");

/** A body as its hash reads it: marker lines dropped, NFC, every run of ASCII
 *  whitespace one space, no leading or trailing space. */
const normalizeBody = (body) => withoutMarkers(body).normalize("NFC").split(ASCII_WS).filter(Boolean).join(" ");

/** The hex SHA-256 of a section body as normalizeBody reads it: the server's
 *  `section_sha256`. */
export const bodySha256 = (body) => sha256(normalizeBody(body));

/** The first 16 hex of the SHA-256 of the body's NFC word tokens, lowercased. */
const tokenSha256 = (body) =>
  sha256((withoutMarkers(body).normalize("NFC").match(WORD) || []).join(" ").toLowerCase()).slice(0, 16);

/** The sections of `text` with their hashes, offsets in UTF-16 units, each
 *  with `subtreeEnd`: where an empty-bodied heading's text ends. */
function hashedUnits(text) {
  const bodyStart = frontmatterEnd(text);
  const found = detectSections(text);
  if (!found.length) {
    const body = text.slice(bodyStart);
    if (!normalizeBody(body)) return [];
    return [hashed([], 1, 0, bodyStart, text.length, body, "")];
  }
  const out = [];
  const seen = new Map();
  for (const sec of found) {
    const start = sec.path.length ? sec.start : Math.max(sec.start, bodyStart);
    const end = Math.min(sec.end, text.length);
    const body = text.slice(start, end);
    if (!sec.path.length && !normalizeBody(body)) continue;
    const id = JSON.stringify(sec.path);
    seen.set(id, (seen.get(id) || 0) + 1);
    out.push(hashed(sec.path, seen.get(id), sec.depth, start, end, body, headingAnchor(sec.rawTitle)));
  }
  return withSubtreeHashes(out, text);
}

const hashed = (path, ordinal, depth, start, end, body, anchorId) => ({
  path,
  ordinal,
  depth,
  start,
  end,
  body_sha256: bodySha256(body),
  anchor_id: anchorId,
  subtree_sha256: "",
  token_sha256: tokenSha256(body),
  subtreeEnd: end,
});

/** `sections` with the subtree hash of each empty-bodied heading: its text runs
 *  to where the next section at the same or a higher level starts. */
function withSubtreeHashes(sections, text) {
  const subtreeEnd = sections.map(() => text.length);
  const open = [];
  sections.forEach((sec, i) => {
    while (sec.path.length && open.length && sections[open[open.length - 1]].depth >= sec.depth) {
      subtreeEnd[open.pop()] = sections[i - 1].end;
    }
    open.push(i);
  });
  return sections.map((sec, i) =>
    sec.path.length && sec.body_sha256 === EMPTY_BODY_SHA256
      ? { ...sec, subtree_sha256: bodySha256(text.slice(sec.start, subtreeEnd[i])), subtreeEnd: subtreeEnd[i] }
      : sec,
  );
}

/** The number of code points in `text` before the UTF-16 offset `at`. */
function codePoints(text, at) {
  let n = at;
  for (let i = 0; i < at - 1; i += 1) {
    const unit = text.charCodeAt(i);
    if (unit >= 0xd800 && unit <= 0xdbff) {
      const low = text.charCodeAt(i + 1);
      if (low >= 0xdc00 && low <= 0xdfff) {
        n -= 1;
        i += 1;
      }
    }
  }
  return n;
}

// A UTF-16 high surrogate: a text without one counts code points as UTF-16 units.
const HIGH_SURROGATE = /[\ud800-\udbff]/;

/** A section as the server's `hashed_sections` gives it, offsets in code
 *  points (`wide`: `text` holds a character past U+FFFF), and the text its hash
 *  reads (`text`) when asked for. */
function served(sec, text, wide, withText) {
  const { subtreeEnd, ...rest } = sec;
  const out = wide ? { ...rest, start: codePoints(text, sec.start), end: codePoints(text, sec.end) } : rest;
  return withText ? { ...out, text: text.slice(sec.start, subtreeEnd) } : out;
}

/** The preamble and every heading section of `text`, in order, as the server's
 *  `section_split.hashed_sections` gives them: path, ordinal, depth, start,
 *  end, body_sha256, anchor_id, subtree_sha256 and token_sha256. */
export function hashedSections(text) {
  const source = String(text);
  const wide = HIGH_SURROGATE.test(source);
  return hashedUnits(source).map((sec) => served(sec, source, wide, false));
}

const address = (path, ordinal) => `${ordinal}\n${JSON.stringify(path)}`;

/** The sections of `text`, split and hashed once, by address: a function of a
 *  heading path `path` (the preamble for []) and `ordinal` that answers the
 *  `ordinal`-th section of that path with `text`: its body, or for a heading
 *  whose own body is empty its subtree. It answers null when `text` has no such
 *  section. */
export function sectionFinder(text) {
  const source = String(text);
  const wide = HIGH_SURROGATE.test(source);
  const byAddress = new Map(hashedUnits(source).map((sec) => [address(sec.path, sec.ordinal), sec]));
  return (path, ordinal = 1) => {
    const sec = byAddress.get(address(Array.isArray(path) ? path.map(String) : [], ordinal));
    return sec ? served(sec, source, wide, true) : null;
  };
}

/** A section's text hash: its subtree's when its own body is empty, else its
 *  body's. Every comparison with the server's `section_sha256` reads this. */
export const textSha256 = (sec) => sec.subtree_sha256 || sec.body_sha256;
