// Client state that must outlive $TMPDIR: one record per coding session (its
// off-the-record spans and lineage, lib/session-lineage.mjs) and one empty
// marker per Codex hook script (lib/hook-trust.mjs). Root: ~/.loom/state
// (`durableStateDir`), whose flat files stay the attention markers.
//
// A read tells a missing record from one it cannot read: a session whose
// record cannot be read is off the record (fail closed), and such a record is
// never overwritten. A write goes to a private temporary file and is renamed
// over the record, so no reader sees half of one.
//
// Imports only node: modules, tmp-state and attention: lib/loom-client.mjs
// imports the send gate, which reads these records.

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { durableStateDir } from "./attention.mjs";
import { OFF_RECORD_KEEP_MS, readPrivateFile, removeFile, writePrivateFile } from "./tmp-state.mjs";

const KINDS = new Set(["sessions", "hooks"]);
export const MAX_SPANS = 50;
const TMP_MAX_MS = 60 * 60 * 1000;
// A rename over a file another process holds open fails this way on Windows.
const RENAME_RETRY = new Set(["EPERM", "EBUSY", "EACCES"]);

/** `<root>/<kind>/<first 12 hex of sha1(lower(key))>`, `.json` for a session record. */
export function durablePath(kind, key, { env = process.env } = {}) {
  if (!KINDS.has(kind)) throw new Error(`unknown durable state kind ${kind}`);
  const name = crypto
    .createHash("sha1")
    .update(String(key ?? "").toLowerCase())
    .digest("hex")
    .slice(0, 12);
  return path.join(durableStateDir(env), kind, kind === "hooks" ? name : `${name}.json`);
}

const isInt = (n) => Number.isSafeInteger(n);
const isPairs = (v, second) =>
  Array.isArray(v) &&
  v.length <= MAX_SPANS &&
  v.every((p) => Array.isArray(p) && p.length === 2 && isInt(p[0]) && second(p[1]));

/** Whether `v` has the session record's shape. Unknown keys are kept and
 *  ignored, so a field a later plugin adds never makes a record unreadable;
 *  `closes` and `main_root` may be absent (an older plugin's record) but not
 *  of another type. `work` is not checked: a malformed binding reads as none
 *  (`workOf`), where a failed check would read the whole session off. */
function isSessionRecord(v) {
  if (!v || typeof v !== "object" || Array.isArray(v) || v.v !== 1) return false;
  const strings = ["session", "lineage", "parent", "client", "transcript", "carried"];
  const flags = ["off", "ever_off"];
  return (
    strings.every((k) => typeof v[k] === "string") &&
    flags.every((k) => typeof v[k] === "boolean") &&
    Number.isFinite(v.started_ms) &&
    Number.isFinite(v.inherited_before_ms) &&
    isPairs(v.spans, (end) => end === null || isInt(end)) &&
    v.spans.every((s, i) => i === 0 || v.spans[i - 1][0] <= s[0]) &&
    typeof v.no_recall?.turn === "string" &&
    Number.isFinite(v.no_recall.at_ms) &&
    (v.closes === undefined || isPairs(v.closes, (key) => typeof key === "string")) &&
    (v.main_root === undefined || typeof v.main_root === "string")
  );
}

/** `{state: "ok", value}`, `{state: "missing"}` (no such file or directory),
 *  or `{state: "unreadable", reason}` for anything else: no permission, a
 *  symlink, a hard link, another owner, torn JSON or a wrong shape. */
export function readDurable(file) {
  let text;
  try {
    text = readPrivateFile(file);
  } catch (e) {
    return e?.code === "ENOENT" ? { state: "missing" } : { state: "unreadable", reason: e?.code || String(e) };
  }
  let value;
  try {
    value = JSON.parse(text);
  } catch {
    return { state: "unreadable", reason: "not JSON" };
  }
  if (path.basename(path.dirname(file)) === "sessions" && !isSessionRecord(value)) {
    return { state: "unreadable", reason: "not a session record" };
  }
  return { state: "ok", value };
}

/** Write `value` whole: a private temporary file renamed over `file`. False
 *  when it could not be written, the record then as it was. */
export function writeDurable(file, value, { rename = fs.renameSync } = {}) {
  const tmp = `${file}.${process.pid}.${crypto.randomBytes(3).toString("hex")}.tmp`;
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
    writePrivateFile(tmp, JSON.stringify(value));
  } catch {
    removeFile(tmp);
    return false;
  }
  for (let attempt = 0; ; attempt++) {
    try {
      rename(tmp, file);
      return true;
    } catch (e) {
      if (attempt >= 3 || !RENAME_RETRY.has(e?.code)) {
        removeFile(tmp);
        return false;
      }
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 10);
    }
  }
}

/** Read, change and write `file`: `change(value or null)` gives the new
 *  value. An unreadable record is never written: `{ok: false, value: null}`.
 *  No lock, and the later of two overlapping writers wins: a session's
 *  writers (its prompt hook, the Stop scripts that note line spans) rarely
 *  overlap, and a line span lost that way is found again while its line is
 *  still in a window. */
export function updateDurable(file, change) {
  const got = readDurable(file);
  if (got.state === "unreadable") return { ok: false, value: null };
  const value = change(got.state === "ok" ? got.value : null);
  return { ok: writeDurable(file, value), value };
}

/** "unreadable" when the session records' directory cannot be listed; a
 *  root or directory that does not exist yet is "ok". */
export function durableRootState({ env = process.env } = {}) {
  try {
    fs.readdirSync(path.join(durableStateDir(env), "sessions"));
    return "ok";
  } catch (e) {
    return e?.code === "ENOENT" ? "ok" : "unreadable";
  }
}

/** Remove what no reader needs, at most `limit` entries per directory from a
 *  start that moves with `now`, so kept files never stall the rest: a
 *  temporary file over an hour old, and a session record untouched for
 *  OFF_RECORD_KEEP_MS whose session never went off. A record of a session that ever
 *  went off the record is kept whatever its age: an import of the session's
 *  notes needs its spans after its transcript is gone. One that cannot be
 *  read is kept too. Hook markers are never removed. */
export function sweepDurable({ env = process.env, now = Date.now(), limit = 500 } = {}) {
  let removed = 0;
  let kept = 0;
  for (const kind of KINDS) {
    const dir = path.join(durableStateDir(env), kind);
    let names;
    try {
      names = fs.readdirSync(dir);
    } catch {
      continue;
    }
    for (let k = 0; k < Math.min(limit, names.length); k++) {
      const file = path.join(dir, names[(now + k) % names.length]);
      let age;
      try {
        age = now - fs.lstatSync(file).mtimeMs;
      } catch {
        continue;
      }
      const stale = file.endsWith(".tmp")
        ? age > TMP_MAX_MS
        : kind === "sessions" && age > OFF_RECORD_KEEP_MS && neverOff(file);
      if (stale && removeFile(file)) removed += 1;
      else kept += 1;
    }
  }
  return { removed, kept };
}

/** Whether `file` reads as the record of a session that never went off. */
function neverOff(file) {
  const got = readDurable(file);
  return got.state === "ok" && !got.value.ever_off;
}
