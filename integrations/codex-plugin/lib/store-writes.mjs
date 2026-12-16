// Which store a session saved to: Loom (the agent's Loom write tools), the
// client's native memory (the agent's file edits in its folder), and what the
// client wrote there itself (native files new or changed since the session
// started that no edit of this session's agent names: another session's edits
// to the same folder and the agent's shell writes count there too). The counts
// ride run.complete's metadata as `store_writes`; a session that ever went off
// the record sends none. Counting is local and sends nothing:
//
//   $TMPDIR/loom-native-snap-<12 hex>.json   the native files at the session's start
//   $TMPDIR/loom-store-writes-<12 hex>.log   `v1 <folder>` (the native folder, URI-encoded,
//                                            empty when not known), then one line per
//                                            counted call: `l` a Loom save, `r` any other
//                                            Loom tool, `n <rel>` a native file the agent edited
//
// A new session's start writes both, a fork's included; a resumed or
// compacted one counts on in them, and one that has none (it started before
// counting did, or went a day without a tool call and the stale-state sweep
// removed them) stays no data.
// Each tool call refreshes both files' times, as readRunState does the run's.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { isErrorEvent } from "./after-tool.mjs";
import { hookClient } from "./hook-client.mjs";
import { checkoutDir, extractFiles, inferActionType, pathUnder } from "./loom-client.mjs";
import { SCAN_CAP, nativeFiles, nativeState } from "./native-memory.mjs";
import { sessionView } from "./session-lineage.mjs";
import {
  readJsonFile,
  readPrivateFile,
  sessionStatePath,
  touchPrivateFile,
  writeJsonFile,
  writePrivateFile,
} from "./tmp-state.mjs";

const CLIENTS = new Set(["claude-code", "codex"]);
// The starts that continue a session: its counts go on in the files its first start wrote.
const CONTINUED = new Set(["resume", "compact"]);
const LOG_HEAD_RE = /^v1 (\S*)\n/;
// A longer log is not read: its counts are no data.
const LOG_MAX = 1024 * 1024;
// The server's bound on one count.
const COUNT_MAX = 10000;
// The Loom tools that save; `loom_op` saves when the op it names is one of them.
const SAVE_TOOL_RE = /(?:^|__)loom_(?:memory_(?:set|update|update_by_id|pin|bulk_set)|decision_record)$/;
const OP_TOOL_RE = /(?:^|__)loom_op$/;
const LOOM_TOOL_RE = /(?:^|__)loom_/;

const snapPath = (sessionId, tmp) => sessionStatePath("native-snap", sessionId, { tmp });
const logPath = (sessionId, tmp) => sessionStatePath("store-writes", sessionId, { ext: ".log", tmp });

/** A listing of `nativeFiles(…, {limit: SCAN_CAP + 1})` as the snapshot keeps
 *  it: {rel: [mtimeMs, size]}, and whether the folder holds more than the scan reads. */
function listing(files) {
  return {
    files: Object.fromEntries(files.slice(0, SCAN_CAP).map((f) => [f.rel, [f.mtimeMs, f.size]])),
    truncated: files.length > SCAN_CAP,
  };
}

/** At a new session's start: the native folder's files and the log's header
 *  naming the folder, each written only when the session has none yet.
 *  `forked` (startSession's) marks a fork, which a host may start as a resume. */
export function startStoreWrites(
  payload,
  { client = hookClient(), env = process.env, tmp = os.tmpdir(), forked = false } = {},
) {
  const sessionId = String(payload?.session_id || "");
  if (!sessionId || !CLIENTS.has(client) || (CONTINUED.has(payload.source) && !forked)) return;
  // One read of the folder, which session start's attention item shares (nativeState's memo).
  const state = nativeState(client, { start: checkoutDir(payload), env });
  const dir = state.known ? state.dir : "";
  const snap = snapPath(sessionId, tmp);
  if (!fs.existsSync(snap)) writeJsonFile(snap, { v: 1, ...listing(dir ? state.files : []) });
  const log = logPath(sessionId, tmp);
  if (!fs.existsSync(log)) {
    try {
      writePrivateFile(log, `v1 ${encodeURIComponent(dir)}\n`, { append: true });
    } catch {
      /* no header: the session's counts read as no data */
    }
  }
}

/** The session's log: its native folder ("" when not known) and the text
 *  after its header; null when it is missing, too long or was not started at
 *  the session's start. */
function readLog(sessionId, tmp) {
  try {
    const text = readPrivateFile(logPath(sessionId, tmp));
    const head = LOG_HEAD_RE.exec(text);
    if (!head || text.length > LOG_MAX) return null;
    return { dir: decodeURIComponent(head[1]), body: text.slice(head[0].length) };
  } catch {
    return null;
  }
}

/** The log lines a successful tool call in `payload` adds: `l` or `r` for a
 *  Loom tool, `n <rel>` for each native file an edit names, but MEMORY.md. */
function storeLines(payload, tmp) {
  const name = String(payload.tool_name || "");
  // An op is its tool's name with dots for underscores: `memory.set`, `loom_memory_set`.
  const op = `loom_${String(payload.tool_input?.op || "").replace(/\./g, "_")}`;
  if (SAVE_TOOL_RE.test(name) || (OP_TOOL_RE.test(name) && SAVE_TOOL_RE.test(op))) return ["l"];
  if (LOOM_TOOL_RE.test(name)) return ["r"];
  if (inferActionType(name, false) !== "file_edit") return [];
  const dir = readLog(payload.session_id, tmp)?.dir;
  if (!dir) return [];
  // A patch names its files relative to the session's directory.
  const cwd = checkoutDir(payload);
  return extractFiles(payload.tool_input)
    .map((p) => pathUnder(dir, path.resolve(cwd, p)))
    .filter((rel) => rel && rel !== "MEMORY.md")
    .map((rel) => `n ${encodeURIComponent(rel)}`);
}

/** After a tool call: both files' times refreshed, so the stale-state sweep
 *  keeps a session that is still working, and one append to the log when the
 *  call saved something or used a Loom tool. A failed call counts nothing, and
 *  neither does a session whose start wrote no log: its counts are no data. */
export function noteStoreWrite(payload, { tmp = os.tmpdir() } = {}) {
  if (!payload?.session_id) return;
  const log = logPath(payload.session_id, tmp);
  if (!touchPrivateFile(log)) return;
  touchPrivateFile(snapPath(payload.session_id, tmp));
  if (isErrorEvent("PostToolUse", payload)) return;
  const lines = storeLines(payload, tmp);
  if (!lines.length) return;
  try {
    writePrivateFile(log, `${lines.join("\n")}\n`, { append: true });
  } catch {
    /* uncounted: the counts come out low */
  }
}

/** Native files of `client`'s folder `dir` new or changed since the snapshot
 *  that no edit in `edited` (encoded as the log writes them) names; null when
 *  either listing is missing or cut short. */
function harnessWrites(snap, client, dir, edited) {
  if (!dir || snap?.v !== 1 || snap.truncated || !snap.files || typeof snap.files !== "object") return null;
  const now = listing(nativeFiles({ client, dir }, { limit: SCAN_CAP + 1 }));
  if (now.truncated) return null;
  return Object.entries(now.files).filter(([rel, [mtimeMs, size]]) => {
    const before = snap.files[rel];
    const same = Array.isArray(before) && before[0] === mtimeMs && before[1] === size;
    return !same && !edited.has(encodeURIComponent(rel));
  }).length;
}

/**
 * At the session's end: `{client, loom, native, harness}` for run.complete's
 * `store_writes`, each count an integer or null when it cannot be known; null
 * for a session that ever went off the record (`view`, else read here) and for
 * a client other than Claude Code or Codex. Codex's `loom` is known only once
 * its hooks saw a Loom tool.
 */
export function storeWritesAtEnd(
  payload,
  { client = hookClient(), env = process.env, tmp = os.tmpdir(), view = null } = {},
) {
  const sessionId = String(payload?.session_id || "");
  if (!sessionId || !CLIENTS.has(client)) return null;
  if ((view ?? sessionView(sessionId, { env, tmp })).everOff) return null;
  const log = readLog(sessionId, tmp);
  if (!log) return { client, loom: null, native: null, harness: null };
  const lines = log.body.split("\n").filter(Boolean);
  const saves = lines.filter((l) => l === "l").length;
  const edits = lines.filter((l) => l.startsWith("n ")).map((l) => l.slice(2));
  const sawLoom = client === "claude-code" || lines.some((l) => l === "l" || l === "r");
  return {
    client,
    loom: sawLoom ? Math.min(COUNT_MAX, saves) : null,
    native: log.dir ? Math.min(COUNT_MAX, edits.length) : null,
    harness: harnessWrites(readJsonFile(snapPath(sessionId, tmp), null), client, log.dir, new Set(edits)),
  };
}
