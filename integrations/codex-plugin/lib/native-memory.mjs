// Native memory beside Loom: Claude Code's auto memory and Codex's memories,
// read so that session start, loom-status and `loom doctor --client` say the
// same thing about them. Read only: nothing here writes a harness settings
// file or a native memory file (its one write is Loom's own marker under
// ~/.loom/state).
//
// Claude Code: whether auto memory is on in the start directory
// (`autoMemoryEnabled` over its settings files, then
// CLAUDE_CODE_DISABLE_AUTO_MEMORY), its folder (`autoMemoryDirectory`, else
// one per main checkout under the config directory's projects/) and the
// notes in it. Codex: `[features] memories` and `[memories]` in config.toml,
// and the rollout summaries its memory pass keeps for all projects.
// server/cli/native_memory.py is the Python twin; both read
// tests/fixtures/native-memory-wire.json.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { durableStateDir, writeDurableJson } from "./attention.mjs";
import { checkoutDir, loomConfig, realPath } from "./loom-client.mjs";
import { mainRootOf } from "./main-root.mjs";
import { readJsonFile, tmpStatePath } from "./tmp-state.mjs";

export const NO_NATIVE = Object.freeze({ items: [], notices: [] });
export const SCAN_CAP = 1000;
const HOWTO = "https://loom.clickhouse.com/docs/guides/use-loom-with-native-memory";
const ENV_SWITCH = "CLAUDE_CODE_DISABLE_AUTO_MEMORY";
// Where Claude Code reads its managed settings files (LOOM_CLAUDE_MANAGED_DIR
// replaces it in tests, as for skills/loom-status/scripts/ensure-node.sh).
const MANAGED_DIRS = {
  darwin: "/Library/Application Support/ClaudeCode",
  linux: "/etc/claude-code",
  win32: "C:/Program Files/ClaudeCode",
};
const CONTROL_KEYS = new Set(["managedSourcesBehavior", "wslInheritsWindowsSettings"]);
const NOUNS = {
  "claude-code": ["Claude Code auto memory note", "Claude Code auto memory notes"],
  codex: ["Codex memory summary", "Codex memory summaries"],
};
const AGENT_TAIL = "if asked where memories go, explain, but never change that setting.";
// CLAUDE_CODE_DISABLE_AUTO_MEMORY's words, as Claude Code reads them: a true
// one turns auto memory off, a false one forces it on over every file.
const ENV_DECIDES = new Map([
  ["1", false],
  ["true", false],
  ["yes", false],
  ["on", false],
  ["0", true],
  ["false", true],
  ["no", true],
  ["off", true],
]);
const VERSIONS = new Map([
  ["1", 1],
  ["2", 2],
  ["v1", 1],
  ["v2", 2],
]);

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

/** `p` with the home directory written `~`, as the lines print paths. */
export function tilde(p, home) {
  const rel = path.relative(home, p);
  return p && rel && !rel.startsWith("..") && !path.isAbsolute(rel) ? `~/${rel.split(path.sep).join("/")}` : p;
}

/** "both" when the person keeps native memory beside Loom on purpose:
 *  LOOM_NATIVE_MEMORY, else the plugin option, else ~/.loom/config.json's
 *  `native_memory`; the first one set decides. "" otherwise. */
export function nativeMemoryMode(env = process.env, config = loomConfig()) {
  const value = [env.LOOM_NATIVE_MEMORY, env.CLAUDE_PLUGIN_OPTION_NATIVE_MEMORY, config?.native_memory]
    .map((v) => (typeof v === "string" ? v.trim() : ""))
    .find(Boolean);
  return value?.toLowerCase() === "both" ? "both" : "";
}

/** A JSON settings file's object; {} when it is missing, unreadable or not an
 *  object, so it sets no key. */
function settingsDoc(file) {
  try {
    const doc = JSON.parse(fs.readFileSync(file, "utf8"));
    return doc && typeof doc === "object" && !Array.isArray(doc) ? doc : {};
  } catch {
    return {};
  }
}

const sameFile = (a, b) => realPath(a) === realPath(b);

/** The managed settings Claude Code applies, lowest first: of its admin
 *  sources (the server-managed settings cached in remote-settings.json, then
 *  managed-settings.json and the managed-settings.d/*.json after it) only the
 *  highest one that sets a policy key, or every one, a higher one winning,
 *  when the highest source that sets any key says managedSourcesBehavior
 *  "merge". Neither the macOS configuration profile (Node has no plist
 *  reader) nor the Windows registry policy: the doctor reads both. */
function managedDocs(configDir, env, platform) {
  const managed = env.LOOM_CLAUDE_MANAGED_DIR || MANAGED_DIRS[platform];
  let dropIns = [];
  if (managed) {
    try {
      const dir = path.join(managed, "managed-settings.d");
      dropIns = fs
        .readdirSync(dir)
        .filter((n) => n.endsWith(".json") && !n.startsWith("."))
        .sort()
        .map((n) => path.join(dir, n));
    } catch {
      /* no drop-ins */
    }
  }
  const docs = (files) => files.map((file) => ({ file, doc: settingsDoc(file), managed: true }));
  const admin = [
    docs([path.join(configDir, "remote-settings.json")]),
    managed ? docs([path.join(managed, "managed-settings.json"), ...dropIns]) : [],
  ];
  const keys = (source) => source.flatMap(({ doc }) => Object.keys(doc));
  const sources = admin.filter((source) => keys(source).length);
  const withPolicy = sources.filter((source) => keys(source).some((k) => !CONTROL_KEYS.has(k)));
  const behavior = (sources[0] || []).reduce((b, { doc }) => doc.managedSourcesBehavior ?? b, "");
  return (behavior === "merge" ? [...withPolicy].reverse() : withPolicy.slice(0, 1)).flat();
}

/** Claude Code's settings files in `start`, lowest first: the user's, the
 *  start directory's `.claude/settings.json` (`shared`: not the user's own)
 *  and `settings.local.json`, then the managed settings. Claude Code reads
 *  the project files from the start directory only, not from the main
 *  checkout of a worktree or a subdirectory. */
function claudeSettings({ start, configDir, env, platform }) {
  const user = path.join(configDir, "settings.json");
  const project = path.join(start, ".claude", "settings.json");
  const files = [{ file: user, managed: false }];
  if (!sameFile(project, user)) files.push({ file: project, managed: false, shared: true });
  files.push({ file: path.join(start, ".claude", "settings.local.json"), managed: false });
  return [...files.map((f) => ({ ...f, doc: settingsDoc(f.file) })), ...managedDocs(configDir, env, platform)];
}

/** On or off from CLAUDE_CODE_DISABLE_AUTO_MEMORY's value; undefined for any
 *  other value, which decides nothing. */
function envDecides(raw) {
  return ENV_DECIDES.get(String(raw).trim().toLowerCase());
}

/** The regular, non-hidden files under `state.dir` that count as notes:
 *  Claude Code's topic files (`*.md` but the MEMORY.md index), Codex's rollout
 *  summaries; `{rel, mtimeMs, size}` by name, at most `limit`. */
export function nativeFiles(state, { limit = SCAN_CAP } = {}) {
  if (!state.dir) return [];
  const sub = state.client === "codex" ? "rollout_summaries" : "";
  let names;
  try {
    names = fs
      .readdirSync(path.join(state.dir, sub), { withFileTypes: true })
      .filter((d) => d.isFile() && !d.name.startsWith(".") && d.name.endsWith(".md") && d.name !== "MEMORY.md")
      .map((d) => d.name)
      .sort();
  } catch {
    return [];
  }
  return names.slice(0, limit).flatMap((name) => {
    const rel = sub ? `${sub}/${name}` : name;
    try {
      const st = fs.lstatSync(path.join(state.dir, rel));
      return [{ rel, mtimeMs: Math.floor(st.mtimeMs), size: st.size }];
    } catch {
      return [];
    }
  });
}

/** The state with its notes counted from one listing, which `files` keeps
 *  with one note past the count's cap, so the store-write snapshot can tell a
 *  folder the scan cannot read whole without listing it again. */
function counted(state) {
  const files = nativeFiles(state, { limit: SCAN_CAP + 1 });
  const notes = files.slice(0, SCAN_CAP);
  return { ...state, files, count: notes.length, newestMs: Math.max(0, ...notes.map((f) => f.mtimeMs)) };
}

/**
 * Claude Code auto memory in `start`: {client, known, enabled, decidedBy:
 * {kind: "default" | "file" | "managed" | "env", label, file}, dir, files,
 * count, newestMs, global}. `known` is false only when its folder cannot be told
 * (a project path over 200 characters whose cut folder is not unique).
 * `decidedBy.file` is the settings file a person would change (the user's
 * by default, settings.local.json for the shared settings.json), "" for a
 * shell variable.
 */
export function claudeMemoryState({
  start,
  env = process.env,
  home = env.HOME || os.homedir(),
  platform = process.platform,
} = {}) {
  const configDir = env.CLAUDE_CONFIG_DIR || path.join(home, ".claude");
  const { root } = mainRootOf(start);
  const docs = claudeSettings({ start: String(start), configDir, env, platform });
  let enabled = true;
  let decidedBy = { kind: "default", label: "default", file: tilde(path.join(configDir, "settings.json"), home) };
  // The project's shared settings.json is committed: a person overrides it in
  // the start directory's settings.local.json, which applies after it.
  const own = (file, shared) => tilde(shared ? path.join(String(start), ".claude", "settings.local.json") : file, home);
  for (const { file, doc, managed, shared } of docs) {
    if (typeof doc.autoMemoryEnabled !== "boolean") continue;
    enabled = doc.autoMemoryEnabled;
    const shown = tilde(file, home);
    decidedBy = managed
      ? { kind: "managed", label: "managed settings", file: shown }
      : { kind: "file", label: shown, file: own(file, shared) };
  }
  // Claude Code copies the settings `env` into its hooks' environment, so a
  // settings block wins over what this process's environment holds.
  const block = docs.findLast(({ doc }) => typeof doc.env?.[ENV_SWITCH] === "string");
  const raw = block ? block.doc.env[ENV_SWITCH] : env[ENV_SWITCH];
  if (raw !== undefined && envDecides(raw) !== undefined) {
    enabled = envDecides(raw);
    const where = block ? tilde(block.file, home) : "";
    decidedBy = block?.managed
      ? { kind: "managed", label: "managed settings", file: where }
      : {
          kind: "env",
          label: `${ENV_SWITCH}=${raw}${where ? ` under env in ${where}` : ""}`,
          file: block ? own(block.file, block.shared) : "",
          value: raw,
        };
  }
  const dir = claudeFolder({ docs, root, home, configDir, env });
  const state = { client: "claude-code", known: dir !== null, enabled, decidedBy, dir: dir ?? "", global: false };
  return counted(state);
}

/** The auto memory folder: the highest `autoMemoryDirectory` that is
 *  absolute or under `~/` (never the shared project file's, which Claude Code
 *  does not accept), else the config directory's folder for the main
 *  checkout; null when a long path's cut folder is not unique. */
function claudeFolder({ docs, root, home, configDir, env }) {
  const custom = docs.findLast(
    ({ doc, shared }) =>
      !shared &&
      typeof doc.autoMemoryDirectory === "string" &&
      (path.isAbsolute(doc.autoMemoryDirectory) || doc.autoMemoryDirectory.startsWith("~/")),
  )?.doc.autoMemoryDirectory;
  if (custom) return path.resolve(custom.startsWith("~/") ? path.join(home, custom.slice(2)) : custom);
  const projects = path.join(configDir, "projects");
  const named = env.CLAUDE_CODE_PROJECT_DIR_NAME;
  if (env.CLAUDE_CONFIG_DIR && /^[A-Za-z0-9_-]{1,64}$/.test(named ?? "")) {
    return path.resolve(projects, named, "memory");
  }
  // Each UTF-16 unit that is not a letter or digit becomes "-".
  const slug = String(root).replace(/[^A-Za-z0-9]/g, "-");
  if (slug.length <= 200) return path.resolve(projects, slug, "memory");
  let matches = [];
  try {
    matches = fs.readdirSync(projects).filter((n) => n.startsWith(`${slug.slice(0, 200)}-`));
  } catch {
    /* none */
  }
  return matches.length === 1 ? path.resolve(projects, matches[0], "memory") : null;
}

/** Codex memories: the same shape, `global` true (one folder for all
 *  projects). `known` is false when config.toml holds a value this reader
 *  cannot parse for a key it needs. */
export function codexMemoryState({ start, env = process.env, home = env.HOME || os.homedir() } = {}) {
  const codexHome = env.CODEX_HOME || path.join(home, ".codex");
  const userFile = path.join(codexHome, "config.toml");
  const user = readToml(userFile);
  const { root } = mainRootOf(start);
  const layers = [[userFile, user]];
  // A project's own config.toml applies only where the person trusted it.
  if (tomlGet(user, ["projects", String(root), "trust_level"]) === "trusted") {
    const projectFile = path.join(root, ".codex", "config.toml");
    layers.push([projectFile, readToml(projectFile)]);
  }
  const unknown = { client: "codex", known: false, enabled: false, dir: "", count: 0, newestMs: 0, global: true };
  const last = (keys) => {
    let found;
    for (const [file, doc] of layers) {
      const value = tomlGet(doc, keys);
      if (value !== undefined) found = { file, value };
    }
    return found;
  };
  const flag = last(["features", "memories"]);
  const use = last(["memories", "use_memories"]);
  const version = last(["memories", "version"]);
  const dual = last(["memories", "dual_write"]);
  if ([flag, use, version, dual].some((f) => f?.value === UNKNOWN)) {
    return { ...unknown, decidedBy: { kind: "default", label: "default", file: tilde(userFile, home) } };
  }
  const enabled = flag?.value === true && use?.value !== false;
  const decider = !enabled && use?.value === false ? use : flag;
  const decidedBy =
    decider === undefined
      ? { kind: "default", label: "default", file: tilde(userFile, home) }
      : { kind: "file", label: tilde(decider.file, home), file: tilde(decider.file, home) };
  const v =
    version === undefined
      ? exists(path.join(codexHome, "memories")) || dual?.value === false
        ? 1
        : 2
      : versionOf(version.value);
  if (v === 0) return { ...unknown, decidedBy };
  const dir = path.resolve(codexHome, v === 1 ? "memories" : "memories_v2");
  return counted({ client: "codex", known: true, enabled, decidedBy, dir, global: true });
}

function versionOf(value) {
  return (typeof value === "number" || typeof value === "string" ? VERSIONS.get(String(value)) : undefined) ?? 0;
}

function exists(p) {
  try {
    fs.statSync(p);
    return true;
  } catch {
    return false;
  }
}

/** One memo per environment object: a hook process reads its folder once
 *  (session start's store-write snapshot and attention item share the read),
 *  and a test's fresh env starts empty. */
const memos = new WeakMap();

/** `client`'s native memory seen from `start` ("claude-code" or "codex"). */
export function nativeState(client, { start, env = process.env, home = env.HOME || os.homedir() } = {}) {
  if (!memos.has(env)) memos.set(env, new Map());
  const memo = memos.get(env);
  const key = `${client}\0${start}\0${home}`;
  if (!memo.has(key)) memo.set(key, (client === "codex" ? codexMemoryState : claudeMemoryState)({ start, env, home }));
  return memo.get(key);
}

/** The marker of `state`'s folder under ~/.loom/state: which on and off
 *  periods session start has seen, and when the folder was written while off. */
export function nativeMarkPath(state, { env = process.env, durable = durableStateDir(env) } = {}) {
  return tmpStatePath("native-memory", `${state.client}|${state.dir}`, { tmp: durable });
}

/** Whether the marker saw a note written in the off period it is in. */
export function writtenWhileOff(mark) {
  return Boolean(mark) && mark.enabled === false && Number(mark.written_off_ms) > Number(mark.off_seen_ms ?? Infinity);
}

/** The `native memory` row of loom-status and the doctor's check, in the
 *  same words; "" when Codex's config could not be read. */
export function nativeStatusLine(
  state,
  { home = process.env.HOME || os.homedir(), mark = null, mode = nativeMemoryMode() } = {},
) {
  if (state.client === "codex" && !state.known) return "";
  const src = `(decided by ${state.decidedBy.label})`;
  const dir = tilde(state.dir, home);
  let line;
  if (state.client === "codex") {
    if (!state.enabled) {
      line = `Codex memories are off ${src}${writtenWhileOff(mark) ? "; summaries were written after they were switched off" : ""}`;
    } else if (state.count) {
      line = `Codex memories are on for all projects: ${plural(state.count, "summary", "summaries")} in ${dir} ${src}; Loom works beside them`;
    } else {
      line = `Codex memories are on, with no summaries yet ${src}`;
    }
  } else if (!state.enabled) {
    line = `Claude Code auto memory is off for this project ${src}${writtenWhileOff(mark) ? "; notes were written after it was switched off" : ""}`;
  } else if (!state.known) {
    line = `Claude Code auto memory is on, but its folder for this project was not found ${src}`;
  } else if (state.count) {
    line = `Claude Code auto memory is on for this project: ${plural(state.count, "note", "notes")} in ${dir} ${src}; Loom works beside it`;
  } else {
    line = `Claude Code auto memory is on for this project, with no notes yet ${src}`;
  }
  return mode === "both" ? `${line}; native_memory=both keeps session start quiet about it` : line;
}

/** The agent's slot-6 line: what sits beside Loom, then the guard. */
function agentLine(state, writeOff) {
  const n = state.count;
  if (state.client === "codex") {
    if (writeOff) return `Codex memories were written although settings say off; ${AGENT_TAIL}`;
    return n === 1
      ? `1 Codex memory summary (all projects) sits beside Loom; ${AGENT_TAIL}`
      : `${n} Codex memory summaries (all projects) sit beside Loom; ${AGENT_TAIL}`;
  }
  if (writeOff) return `Claude Code auto memory was written although settings say off; ${AGENT_TAIL}`;
  return n === 1
    ? `1 Claude Code auto memory note for this project sits beside Loom; ${AGENT_TAIL}`
    : `${n} Claude Code auto memory notes for this project sit beside Loom; ${AGENT_TAIL}`;
}

/** How to switch native memory off, naming the settings scope that decides
 *  it. Never "unset": CLAUDE_CODE_DISABLE_AUTO_MEMORY=0 forces auto memory
 *  on, and without it the files decide, on by default. */
function offClause(state) {
  const { kind, file, value } = state.decidedBy;
  if (state.client === "codex") return ` To switch it off, set memories = false under [features] in ${file}.`;
  if (kind === "managed") return " Managed settings turn it on; whoever manages this machine can switch it off.";
  if (kind === "env") {
    return file
      ? ` To switch it off, set ${ENV_SWITCH} to "1" under env in ${file}.`
      : ` To switch it off, set ${ENV_SWITCH}=1 (now ${value}).`;
  }
  return ` To switch it off, set "autoMemoryEnabled": false in ${file}.`;
}

/** The person's notice: what sits beside Loom, how to switch native memory
 *  off, and the how-to. */
function personNotice(state, writeOff, home) {
  const n = state.count;
  if (writeOff) {
    // Whole heads, as LOOM_OUTPUT_RE matches them.
    const what =
      state.client === "codex" ? "Loom: Codex memories were written" : "Loom: Claude Code auto memory was written";
    return `${what} in ${tilde(state.dir, home)} although settings say off. How-to: ${HOWTO}`;
  }
  const head =
    state.client === "codex"
      ? `Loom: Codex memories keep ${plural(n, "summary", "summaries")} (all projects) beside Loom.`
      : `Loom: Claude Code auto memory keeps ${plural(n, "note", "notes")} for this project beside Loom.`;
  return `${head}${offClause(state)} How-to: ${HOWTO}`;
}

/**
 * Session start's slot-6 item and priority-4 notice for the native memory
 * beside Loom, or NO_NATIVE. The item shows weekly, again sooner when the
 * count rose; the notice once per folder on this machine, again only when
 * native memory is newly turned on or written while settings say off. Under
 * `both` there is no item, and the notice shows only for such a turn-on or
 * write after `both` was set.
 */
export function nativeAttention(
  payload,
  { client, env = process.env, now = Date.now(), durable = durableStateDir(env), mode = nativeMemoryMode(env) } = {},
) {
  if (!NOUNS[client]) return NO_NATIVE;
  const home = env.HOME || os.homedir();
  const state = nativeState(client, { start: checkoutDir(payload), env, home });
  if (!state.known) return NO_NATIVE;
  const file = nativeMarkPath(state, { durable });
  const read = readJsonFile(file, null);
  const before = read && typeof read === "object" && !Array.isArray(read) ? read : {};
  const mark = { ...before, v: 1 };
  if (state.enabled && mark.enabled !== true && mark.enabled !== undefined) mark.on_since_ms = now;
  // Each off period starts its own clock: files written while on never count.
  if (state.enabled) mark.off_seen_ms = null;
  else if (mark.off_seen_ms == null) mark.off_seen_ms = now;
  if (!state.enabled && state.newestMs > Math.max(mark.off_seen_ms, mark.written_off_ms ?? 0)) {
    mark.written_off_ms = state.newestMs;
  }
  mark.enabled = state.enabled;
  const version = Math.max(1, mark.on_since_ms ?? 0, mark.written_off_ms ?? 0);
  // `both` counts from when it was set: unset, it is forgotten.
  if (mode === "both") mark.silenced_ms ??= now;
  else delete mark.silenced_ms;
  // A failed write only means the notice shows again next start.
  if (JSON.stringify(mark) !== JSON.stringify(before)) writeDurableJson(file, mark, durable);
  const writeOff = !state.enabled && mark.written_off_ms > 0 && version === mark.written_off_ms;
  if (!(state.count > 0 && (state.enabled || writeOff))) return NO_NATIVE;
  const key = `native-memory:${client}:${state.dir}`;
  // `machine`: the folder is this machine's, whatever Loom scope the session has.
  const notice = { priority: 4, key, text: personNotice(state, writeOff, home), once: true, machine: true, version };
  if (mode === "both") return version <= mark.silenced_ms ? NO_NATIVE : { items: [], notices: [notice] };
  return {
    items: [{ slot: 6, key, line: agentLine(state, writeOff), noun: NOUNS[client], count: state.count, weekly: true }],
    notices: [notice],
  };
}

// --- config.toml ----------------------------------------------------------------
// Enough TOML for the keys Codex's memories use: `[table]` and
// `[projects."<path>"]` headers, dotted keys, and true, false, strings and
// integers. Any other value (an inline table, an array, a multi-line string)
// reads UNKNOWN, and a key below it too.

const UNKNOWN = Symbol("unknown");

/** `doc`'s value at `keys`; UNKNOWN when a value on the way could not be read. */
function tomlGet(doc, keys) {
  let node = doc;
  for (const key of keys) {
    if (node === UNKNOWN) return UNKNOWN;
    if (!node || typeof node !== "object" || !Object.hasOwn(node, key)) return undefined;
    node = node[key];
  }
  return node;
}

/** The file's tables as nested objects; {} when it cannot be read. */
export function readToml(file) {
  let text;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch {
    return {};
  }
  const doc = {};
  let table = doc;
  let open = 0; // brackets and braces of a value still open on later lines
  let fence = ""; // the closing quotes of a multi-line string
  for (const raw of text.split(/\r?\n/)) {
    if (fence) {
      if (raw.includes(fence)) fence = "";
      continue;
    }
    if (open > 0) {
      open += depth(raw);
      continue;
    }
    const line = stripComment(raw).trim();
    if (!line) continue;
    if (line.startsWith("[")) {
      const header = /^\[\s*([^[\]]+?)\s*\]$/.exec(line);
      // An array of tables, `[[name]]`, holds nothing this reader needs.
      table = header ? descend(doc, splitKey(header[1])) : {};
      continue;
    }
    const eq = keyEnd(line);
    if (eq < 0) continue;
    const keys = splitKey(line.slice(0, eq));
    const text = line.slice(eq + 1).trim();
    const value = tomlValue(text);
    if (value === UNKNOWN) {
      const triple = /^("""|''')/.exec(text);
      if (triple && !text.slice(3).includes(triple[1])) fence = triple[1];
      else open = depth(text);
    }
    if (keys.length) {
      const parent = descend(table, keys.slice(0, -1));
      if (parent !== UNKNOWN) parent[keys.at(-1)] = value;
    }
  }
  return doc;
}

/** The object at `keys` below `node`, made where missing; UNKNOWN through a value. */
function descend(node, keys) {
  for (const key of keys) {
    if (node === UNKNOWN) return UNKNOWN;
    if (!Object.hasOwn(node, key)) node[key] = {};
    const next = node[key];
    node = next && typeof next === "object" && !Array.isArray(next) ? next : UNKNOWN;
  }
  return node;
}

/** The `=` that ends a key, outside quotes; -1 for none. */
function keyEnd(line) {
  let quote = "";
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (quote) {
      if (c === quote && line[i - 1] !== "\\") quote = "";
    } else if (c === '"' || c === "'") quote = c;
    else if (c === "=") return i;
  }
  return -1;
}

/** A dotted key's parts: bare words and quoted strings; [] when it does not parse. */
function splitKey(text) {
  const parts = [];
  const re = /\s*(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([A-Za-z0-9_-]+))\s*(\.|$)/gy;
  let m;
  while ((m = re.exec(text)) !== null) {
    parts.push(m[1] !== undefined ? unescape(m[1]) : (m[2] ?? m[3]));
    if (m[4] === "") return re.lastIndex === text.length ? parts : [];
  }
  return [];
}

const unescape = (s) => s.replace(/\\(["\\])/g, "$1");

function tomlValue(text) {
  if (text === "true") return true;
  if (text === "false") return false;
  if (/^[+-]?\d[\d_]*$/.test(text)) return Number(text.replace(/_/g, ""));
  const basic = /^"((?:[^"\\]|\\["\\])*)"$/.exec(text);
  if (basic) return unescape(basic[1]);
  const literal = /^'([^']*)'$/.exec(text);
  if (literal && !text.startsWith("'''")) return literal[1];
  return UNKNOWN;
}

/** `line` without a `#` comment outside quotes. */
function stripComment(line) {
  let quote = "";
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (quote) {
      if (c === quote && line[i - 1] !== "\\") quote = "";
    } else if (c === '"' || c === "'") quote = c;
    else if (c === "#") return line.slice(0, i);
  }
  return line;
}

/** Opening minus closing brackets and braces outside quotes. */
function depth(text) {
  let d = 0;
  let quote = "";
  for (const c of stripComment(text)) {
    if (quote) {
      if (c === quote) quote = "";
    } else if (c === '"' || c === "'") quote = c;
    else if (c === "[" || c === "{") d += 1;
    else if (c === "]" || c === "}") d -= 1;
  }
  return d;
}
