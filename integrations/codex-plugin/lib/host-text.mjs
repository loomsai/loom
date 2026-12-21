// Text a hook hands its host, written so that its reader sees every character
// of it. A memory, an index's name or a server's line can hold a character
// that is not drawn: it reaches the host as an escape. The set is that of the
// server's MCP transport in a tool result (`json_literal` in
// server/core/invisible_chars.py), less the tab, the line feed and a carriage
// return before a line feed, which a hook's text keeps. The form is the JSON
// escape, each UTF-16 unit of the character as `\uXXXX`, so a value a hook
// quotes as JSON still parses to itself; the two short forms JSON has, `\b`
// for a backspace and `\f` for a form feed, are `\u0008` and `\u000c` here.
// tests/fixtures/hook_text_rows.json holds both to one table.

import { INVISIBLE_CLASS } from "./code-shunt.mjs";

// What is not drawn: the characters that render as nothing, DEL and the C1
// controls, the line and paragraph separators, every C0 control but the tab,
// the line feed and the carriage return, and a carriage return that no line
// feed follows, which moves the cursor where it is drawn.
const NOT_DRAWN = new RegExp(
  `\\r(?!\\n)|[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\x7f-\\x9f\\u2028\\u2029${INVISIBLE_CLASS}]`,
  "gu",
);

/** `c` as its escape, the form JSON writes: each of its UTF-16 units as
 *  `\uXXXX`, two of them for a code point past U+FFFF. */
export function escaped(c) {
  let out = "";
  for (let i = 0; i < c.length; i++) out += `\\u${c.charCodeAt(i).toString(16).padStart(4, "0")}`;
  return out;
}

/** `text` as a hook hands it to its host: each character that is not drawn as
 *  its escape; tabs, line feeds, a carriage return before a line feed and
 *  every other character as they are; "" for no text. An escape holds none of
 *  those characters, so a text written twice is the text written once. Nothing
 *  is cut. */
export function hostText(text) {
  return String(text ?? "").replace(NOT_DRAWN, escaped);
}

/** A copy of a hook's JSON `answer` with every string in it, at any depth,
 *  written as `hostText` writes it. What lies under `updatedInput` is copied
 *  as given: a replaced tool input is data the tool reads. */
export function hostAnswer(answer) {
  if (typeof answer === "string") return hostText(answer);
  if (Array.isArray(answer)) return answer.map(hostAnswer);
  if (!answer || typeof answer !== "object") return answer;
  return Object.fromEntries(
    Object.entries(answer).map(([key, value]) => [key, key === "updatedInput" ? value : hostAnswer(value)]),
  );
}
