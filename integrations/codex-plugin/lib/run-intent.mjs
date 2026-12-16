// The files a session's run is changing, as run.intent records them, and what
// the agent hears of other active runs on the same code.
//
// Before the first edit of a file in a run, loom-file-context sends the
// file's path and waits at most FIRST_EDIT_CAP_MS for the answer
// (`firstEditIntent`), only while the server's run_intent_hook is on. After
// an edit in an indexed checkout loom-blast-radius sends the edit's diff
// outline, from which the server also records the symbols it touches and
// their callers, and answers the runs that change the same symbols, which a
// path alone cannot find (`radiusWarning`); never in a session that went off
// the record, since the file's diff can hold a change made while it was off.
// After a tool call the run's report step sends the files no earlier call
// recorded, and those a `git mv` or `git rm` moved (`pendingIntent`): with
// the switch off, or after a first-edit call that timed out, that is how the
// run records them. Such an edit in an indexed checkout is sent twice, by
// loom-blast-radius and by the report step, which both read the state before
// either writes it: the server merges a repeated report into its row, so the
// cost is one request. A checkout with no remote names no repository, so
// nothing is sent for it.
//
// Each overlap an answer names reaches the agent once per run, as one
// sentence (`renderOverlaps`): naming the other run where the server shows
// it, and nothing of it where the server hides it. A warning is advice: the
// hook never refuses an edit, and says nothing on an error or a timeout.
//
// The session's state (`run-intent`): the files handled (recorded, or outside
// a checkout with a repository), by their absolute path, so the launcher
// tells an unrecorded edit on the host path with no git call; the overlaps
// warned; the first-edit calls that timed out since the last answer (two end
// them for the session) and the answers that named no run (three end every
// call of the session).

import os from "node:os";
import path from "node:path";

import {
  FILE_TOOLS,
  checkoutAt,
  checkoutDir,
  extractFiles,
  patchFiles,
  patchText,
  pathUnder,
  postBoundedResult,
  resolveScope,
  resolveServerUrl,
} from "./loom-client.mjs";
import { readRunFlags } from "./run-flags.mjs";
import { readRunState, sessionRunId, subagentOf } from "./run-hook.mjs";
import { normalizeToolName } from "./shell-command.mjs";
import { readSessionState, removeFile, sessionStatePath, writeSessionState } from "./tmp-state.mjs";

export const FIRST_EDIT_CAP_MS = 800;
export const MAX_WARNINGS = 3;
// The server's bounds on one call: paths, and the characters of one path.
export const INTENT_PATHS = 200;
const PATH_CHARS = 512;
// What a server value may take in a warning.
const TEXT_MAX = 200;
const SENT_MAX = 500;
const WARNED_MAX = 300;
// First-edit calls that timed out, and answers that named no run, after which
// the session stops them.
const SLOW_STOP = 2;
const FAILS_STOP = 3;
const STATE = "run-intent";
// The answers that recorded the call's files; any other cause (a run closed,
// off the record or with no repository) recorded none.
const RECORDED = new Set(["", "repo_not_indexed"]);
// The overlaps only a diff outline can answer: a pre-edit call names paths
// alone, so the server has no symbol of this run to match there.
const AFTER_EDIT = new Set(["same_symbol", "radius"]);
const ACTOR_KIND = /^(?:human|agent|process):/;
const HIDDEN_RUN = "Another active run on this repository";

/** The files an edit tool call changes, each once by its absolute path
 *  (resolved against `cwd`), at most INTENT_PATHS: every file the call names,
 *  an apply_patch's added, deleted, updated and moved-to files included. No
 *  git: the launcher asks it on the host path. */
export function editedFiles(payload, cwd = checkoutDir(payload)) {
  if (!FILE_TOOLS.has(normalizeToolName(payload?.tool_name || ""))) return [];
  const input = payload.tool_input && typeof payload.tool_input === "object" ? payload.tool_input : {};
  const named = new Set(extractFiles(input));
  for (const p of patchFiles(patchText(input), { moves: true, max: INTENT_PATHS })) named.add(p);
  const files = [...named].filter(Boolean).map((p) => path.resolve(cwd, p));
  return [...new Set(files)].slice(0, INTENT_PATHS);
}

/** `files` (absolute) that lie in the checkout at `root`, each `{abs, rel}`
 *  with `rel` repository-relative; a file outside it, or with a path longer
 *  than the server takes, is left out. */
export function inCheckout(files, root) {
  const out = [];
  for (const abs of files) {
    const rel = root ? pathUnder(root, abs) : null;
    if (rel && rel.length <= PATH_CHARS) out.push({ abs, rel });
  }
  return out;
}

/** A run.intent body for the session's run: the checkout's repository as
 *  run.begin names it (`host/owner/name`), never a branch, which the server
 *  takes from the run's last report. */
export function intentBody(scope, sessionId, { paths = [], diff = "", source = "edited", subagent = "" } = {}) {
  return {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    session_id: String(sessionId),
    run_id: sessionRunId(sessionId),
    paths,
    source,
    ...(scope.repo?.canonical ? { repo: scope.repo.canonical } : {}),
    ...(diff ? { diff } : {}),
    ...(subagent ? { subagent } : {}),
  };
}

const countOf = (v) => (Number.isSafeInteger(v) && v > 0 ? v : 0);
const mapOf = (v) => (v && typeof v === "object" && !Array.isArray(v) ? { ...v } : {});
const newest = (map, max) =>
  Object.fromEntries(
    Object.entries(map)
      .sort((a, b) => b[1] - a[1])
      .slice(0, max),
  );

/** The session's intent state: `sent` {abs: ms} the files handled, `warned`
 *  {key: ms} the overlaps told, `slow` the first-edit calls that timed out
 *  since the last answer, `fails` the 404 answers. */
export function readIntentState(sessionId, { tmp = os.tmpdir() } = {}) {
  const s = readSessionState(STATE, sessionId, { tmp });
  return { sent: mapOf(s.sent), warned: mapOf(s.warned), slow: countOf(s.slow), fails: countOf(s.fails) };
}

/** Keep `s`, the newest SENT_MAX files and WARNED_MAX overlaps of it. */
export function writeIntentState(sessionId, s, { tmp = os.tmpdir() } = {}) {
  const kept = { sent: newest(s.sent, SENT_MAX), warned: newest(s.warned, WARNED_MAX), slow: s.slow, fails: s.fails };
  return writeSessionState(STATE, sessionId, kept, { tmp });
}

/** `change` applied to the state as it is now (another hook of the session
 *  may have written it since this one read it), then kept; a change that
 *  returns false keeps nothing. */
function updateIntentState(sessionId, change, { tmp = os.tmpdir() } = {}) {
  const s = readIntentState(sessionId, { tmp });
  if (change(s) !== false) writeIntentState(sessionId, s, { tmp });
}

/** Remove the session's intent state at its end. */
export function endIntentState(sessionId, { tmp = os.tmpdir() } = {}) {
  removeFile(sessionStatePath(STATE, sessionId, { tmp }));
}

const mark = (map, keys, now) => {
  for (const key of keys) map[key] = now;
};
const answered = (res) => res.status >= 200 && res.status < 300 && res.body && typeof res.body === "object";
const overlapsOf = (body) => (Array.isArray(body?.overlaps) ? body.overlaps : []);

/** An overlap's key: the other run (one for every hidden run), the kind and
 *  direction, and the symbol, else the path, it is on. */
const warnKey = (o) => `${o.hidden ? "hidden" : o.run_id}|${o.kind}|${o.direction || ""}|${o.symbol || o.path}`;

/** The overlaps of `overlaps` not told this run yet, in their order, marked
 *  told in `state` (its `warned`) at `now`. */
export function unwarned(overlaps, state, now = Date.now()) {
  const fresh = [];
  for (const o of overlaps) {
    if (!o || typeof o !== "object") continue;
    const key = warnKey(o);
    if (Object.hasOwn(state.warned, key)) continue;
    state.warned[key] = now;
    fresh.push(o);
  }
  return fresh;
}

/** Before the first edit of a file in the session's run: the warning of the
 *  overlaps run.intent names for the files the edit changes that no earlier
 *  call recorded, "" for none. The answer is waited for at most
 *  FIRST_EDIT_CAP_MS. Nothing is asked while the server does not serve the
 *  call or has its pre-edit switch off, before the run's begin was answered,
 *  after two calls timed out with no answer between them (the report step
 *  records the files then) or after three 404s. A file outside the checkout,
 *  or in one with no repository, counts as handled with no call; the others
 *  count once an answer recorded them, so an answer that recorded nothing
 *  leaves them to the report step. `checkout`: the checkout at `cwd`
 *  (checkoutAt; the hook passes its hookCheckout, which its other part and
 *  the request's line share), whose root and scope are read only past the
 *  checks above. */
export async function firstEditIntent(
  payload,
  {
    token,
    serverUrl = resolveServerUrl(),
    cwd = checkoutDir(payload),
    checkout = checkoutAt(cwd),
    now = Date.now(),
    tmp = os.tmpdir(),
  } = {},
) {
  const sid = payload.session_id;
  if (!sid) return "";
  const flags = readRunFlags(serverUrl, { now, tmp }).intent;
  if (!flags.served || !flags.on || !readRunState(sid, tmp).begun) return "";
  const s = readIntentState(sid, { tmp });
  if (s.slow >= SLOW_STOP || s.fails >= FAILS_STOP) return "";
  const files = editedFiles(payload, cwd).filter((abs) => !Object.hasOwn(s.sent, abs));
  if (!files.length) return "";
  const kept = inCheckout(files, checkout.root());
  const scope = kept.length ? checkout.scope() : null;
  if (!scope?.repo) {
    updateIntentState(sid, (st) => mark(st.sent, files, now), { tmp });
    return "";
  }
  const outside = files.filter((abs) => !kept.some((f) => f.abs === abs));
  const body = intentBody(scope, sid, { paths: kept.map((f) => f.rel), subagent: subagentOf(payload.agent_id) });
  const res = await postBoundedResult("run.intent", body, { token, serverUrl, timeoutMs: FIRST_EDIT_CAP_MS });
  let fresh = [];
  updateIntentState(
    sid,
    (st) => {
      mark(st.sent, outside, now);
      if (answered(res)) {
        st.slow = 0;
        if (RECORDED.has(String(res.body.cause ?? "")))
          mark(
            st.sent,
            kept.map((f) => f.abs),
            now,
          );
        fresh = unwarned(overlapsOf(res.body), st, now);
      } else if (res.status === 0) st.slow += 1;
      else if (res.status === 404) st.fails += 1;
    },
    { tmp },
  );
  return renderOverlaps(fresh, { now, scope });
}

/** After an edit of `file` (`rel` in the checkout at `root`) in an indexed
 *  checkout: the warning of the overlaps run.intent names for the edit's
 *  diff `outline` that the call before the edit could not (another run
 *  changes a symbol this edit changes, or one this file calls, or edits a
 *  file that calls a symbol this edit changes), "" for none. Sent while the
 *  server serves the call, whatever its pre-edit switch says, once the run's
 *  begin was answered; waited for at most FIRST_EDIT_CAP_MS. The same-file
 *  overlaps were told before the edit. */
export async function radiusWarning(
  payload,
  { file, rel, outline, root, token, serverUrl = resolveServerUrl(), now = Date.now(), tmp = os.tmpdir() } = {},
) {
  const sid = payload.session_id;
  if (!sid || !readRunFlags(serverUrl, { now, tmp }).intent.served || !readRunState(sid, tmp).begun) return "";
  if (readIntentState(sid, { tmp }).fails >= FAILS_STOP) return "";
  const cwd = checkoutDir(payload);
  const scope = resolveScope(cwd, { top: root });
  const body = intentBody(scope, sid, { paths: [rel], diff: outline, subagent: subagentOf(payload.agent_id) });
  const res = await postBoundedResult("run.intent", body, { token, serverUrl, timeoutMs: FIRST_EDIT_CAP_MS });
  let fresh = [];
  updateIntentState(
    sid,
    (st) => {
      if (!answered(res)) {
        if (res.status !== 404) return false;
        st.fails += 1;
        return true;
      }
      if (RECORDED.has(String(res.body.cause ?? ""))) st.sent[path.resolve(cwd, file)] = now;
      fresh = unwarned(
        overlapsOf(res.body).filter((o) => AFTER_EDIT.has(o?.kind)),
        st,
        now,
      );
    },
    { tmp },
  );
  return renderOverlaps(fresh, { now, scope });
}

/** Whether a tool call has files for run.intent that no earlier call of the
 *  run recorded: an edit tool's, or those it moved (`moved`, a successful
 *  `git mv` or `git rm`). One or two small file reads and no git, for the
 *  launcher's host path; none while the server does not serve the call. */
export function intentDue(payload, { moved = false, serverUrl, now = Date.now(), tmp = os.tmpdir() } = {}) {
  if (!payload?.session_id) return false;
  const files = editedFiles(payload);
  if (!files.length && !moved) return false;
  if (!readRunFlags(serverUrl ?? resolveServerUrl(), { now, tmp }).intent.served) return false;
  const s = readIntentState(payload.session_id, { tmp });
  return s.fails < FAILS_STOP && (moved || files.some((abs) => !Object.hasOwn(s.sent, abs)));
}

/** The run.intent a report step sends for `files` (absolute: an edit's, or
 *  what a shell call moved), or null: the first INTENT_PATHS of those no
 *  earlier call recorded that lie in the checkout at `root`, when it has a
 *  repository (`scope.repo`). Those sent, and those no call can send, count
 *  as handled from here, since nothing reads the answer; the rest wait for a
 *  later call that names them, such as their first edit. */
export function pendingIntent(payload, files, { root, scope, now = Date.now(), tmp = os.tmpdir() }) {
  const sid = payload.session_id;
  let body = null;
  updateIntentState(
    sid,
    (st) => {
      const fresh = st.fails < FAILS_STOP ? files.filter((abs) => !Object.hasOwn(st.sent, abs)) : [];
      if (!fresh.length) return false;
      const kept = scope?.repo ? inCheckout(fresh, root) : [];
      const later = new Set(kept.slice(INTENT_PATHS).map((f) => f.abs));
      mark(
        st.sent,
        fresh.filter((abs) => !later.has(abs)),
        now,
      );
      if (kept.length) {
        const paths = kept.slice(0, INTENT_PATHS).map((f) => f.rel);
        body = intentBody(scope, sid, { paths, subagent: subagentOf(payload.agent_id) });
      }
    },
    { tmp },
  );
  return body;
}

/** `s` as a server value may stand in a warning: backticks and control
 *  characters (line breaks among them) removed, cut to `max`. */
export function plain(s, max = TEXT_MAX) {
  return String(s ?? "")
    .replace(/`/g, "")
    .replace(/[\u0000-\u001f\u007f\u2028\u2029]+/g, " ")
    .trim()
    .slice(0, max);
}

/** How long ago `ms` milliseconds is, as a person reads it: "just now" under
 *  a minute, then whole units rounded down ("5 min ago", "3 h ago", "1 d
 *  ago"). */
export function agoText(ms) {
  const s = Math.max(0, Number(ms) || 0) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

/** The last segment of a qualified name (`billing.Invoice.total` → `total`). */
const shortName = (symbol) =>
  symbol
    .split(/::|[.#/]/)
    .filter(Boolean)
    .at(-1) || symbol;

/** The epoch ms of a server time, ISO or ClickHouse's "YYYY-MM-DD HH:MM:SS",
 *  read as UTC where it names no zone; NaN for none. */
export function msOf(at) {
  const s = typeof at === "string" ? at.trim().replace(" ", "T") : "";
  return s ? Date.parse(/(?:[zZ]|[+-]\d\d:?\d\d)$/.test(s) ? s : `${s}Z`) : Number.NaN;
}

/** Who a shown overlap's run is: "alice's claude-code run on branch x
 *  (active 5 min ago)", or "your other … run" for one of the person's own. */
function whoOf(o, now) {
  const client = plain(o.client);
  const branch = plain(o.branch);
  const run = `${client ? `${client} ` : ""}run${branch ? ` on branch ${branch}` : ""}`;
  const at = msOf(o.last_activity_at);
  const active = Number.isFinite(at) ? ` (active ${agoText(now - at)})` : "";
  if (o.own === true) return `your other ${run}${active}`;
  const person = plain(String(o.actor || "").replace(ACTOR_KIND, "")) || "another person";
  return `${person}'s ${run}${active}`;
}

/** One overlap's warning; "" for a kind this plugin does not know. A hidden
 *  overlap names only the session's own file or symbol and ends with who can
 *  see the run; a shown one names the run, and quotes its declared intent
 *  only when the run is in the session's namespace (`scope`), whose readers
 *  the agent's relay of the warning reaches. The intent is another agent's
 *  text: its double quotes become single ones, so it cannot end the quote.
 *  A `same_symbol` overlap comes only after an edit, since only a diff names
 *  the symbols this run changes: the change is made, so it asks the agent to
 *  tell its person rather than to decide whether to go on. */
function overlapLine(o, { now, scope }) {
  const hidden = o.hidden === true;
  const who = hidden ? HIDDEN_RUN : whoOf(o, now);
  const details = hidden ? " (details hidden)" : "";
  const tell = (what) =>
    hidden ? `tell your person first that another run ${what}.` : "tell your person first and name that run.";
  const symbol = plain(o.symbol);
  const short = shortName(symbol);
  let text;
  if (o.kind === "same_path") {
    text =
      `Loom: ${who} is editing \`${plain(o.path)}\`${details}. Keep going if your change is separate from theirs. ` +
      `If you change the same function or type, ${tell("is editing this file")}`;
  } else if (o.kind === "same_symbol") {
    const told = hidden ? `that another run is changing \`${short}\`` : "and name that run";
    text =
      `Loom: ${who} is also changing \`${symbol}\`, which your changes to this file touch${details}. ` +
      `Tell your person ${told}.`;
  } else if (o.kind === "radius" && o.direction === "calls") {
    text =
      `Loom: ${who} is changing \`${symbol}\`, which this file calls${details}. ` +
      `Keep going unless your edit changes \`${short}\`'s signature or how this file calls it. ` +
      `If it does, ${tell(`is changing \`${short}\``)}`;
  } else if (o.kind === "radius" && o.direction === "called_by") {
    const file = hidden ? "a file that calls" : `\`${plain(o.their_paths?.[0])}\`, which calls`;
    text =
      `Loom: ${who} is editing ${file} \`${symbol}\`${details}. ` +
      `If your edit changes \`${short}\`'s signature, ${tell("depends on it")} ` +
      `A change inside \`${short}\` that keeps its signature needs nothing.`;
  } else {
    return "";
  }
  if (hidden) return `${text} Maintainers of ${plain(scope.repo?.slug) || "this repository"} can see which run.`;
  const quoted = !o.presence_only && o.summary && o.namespace === scope.namespace;
  return quoted ? `${text} Its declared intent: "${plain(o.summary).replace(/"/g, "'")}".` : text;
}

/** The warning for `overlaps` (fresh ones, ranked by the server): one line
 *  each for the first MAX_WARNINGS, then how many more; "" for none. `scope`:
 *  the session's, for its namespace and repository. */
export function renderOverlaps(overlaps, { now = Date.now(), scope = {} } = {}) {
  const lines = overlaps.map((o) => overlapLine(o, { now, scope })).filter(Boolean);
  const more = lines.length - MAX_WARNINGS;
  const shown = lines.slice(0, MAX_WARNINGS);
  if (more > 0) shown.push(`Loom: ${more} more overlap${more === 1 ? "" : "s"} on this edit.`);
  return shown.join("\n");
}
