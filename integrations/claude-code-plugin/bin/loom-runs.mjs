#!/usr/bin/env node
// The person's active runs and the questions agents asked that wait for them, read
// only. The loom-runs skill runs this from the agent's shell when the person asks;
// nothing here runs on its own, and nothing here writes.
//
//   loom-runs.mjs list [--all]
//       your active runs in this session's namespace, then the questions waiting for
//       you there; counts only for the other namespaces you read
//   loom-runs.mjs questions [--all]
//       the questions only
//   --all   every waiting question, not only yours and unaddressed ones (runs stay yours)
//
// The reads cover every namespace the person reads (lib/fleet.mjs), but only the rows of
// the session's namespace are printed: the agent shows the output in the conversation,
// which the session records in that namespace, and its readers may not read the
// person's other namespaces. Those are counted and never named. The capture hook does
// not observe a call of this script either (`runsPluginListing`, lib/after-tool.mjs).
//
// Exit codes: 0 printed; 1 Loom refused or did not answer; 2 bad input, nothing was sent.

import { byCodePoint, fleetNamespaces, fleetNote } from "../lib/fleet.mjs";
import { postBoundedResult, resolveScope, resolveServerUrl, resolveToken } from "../lib/loom-client.mjs";
import { EndpointError } from "../lib/mcp-endpoint.mjs";
import { useHooksServer } from "../lib/plugin-options.mjs";
import { agoText, msOf, plain } from "../lib/run-intent.mjs";
import { checksText, forWhom, shortRunIds, stateText, table, worktree } from "../lib/run-words.mjs";

/** Every op this script calls, each a read: `read` refuses any other. */
export const READ_OPS = Object.freeze(["namespace.list_mine", "run.active", "task.counts", "task.list"]);
// Names this script as the caller of every read, for the server's per-consumer figures.
const CONSUMER = "loom-runs";
const TIMEOUT_MS = 10_000;
// The most runs one read lists, question inboxes read, questions printed and characters
// of a question printed.
const RUNS_READ = 50;
const INBOXES_READ = 5;
const QUESTIONS_SHOWN = 20;
const TITLE_SHOWN = 120;
const QUESTION_FIELDS = ["task_id", "inbox", "namespace", "title", "created_at", "q_addressed_to"];
const RUN_HEADER = ["RUN", "WORKTREE", "STATE", "CLIENT", "BRANCH", "CHECKS"];
const QUESTION_HEADER = ["ID", "ASKED", "FOR", "INBOX", "QUESTION"];

export const USAGE = "usage: loom-runs.mjs list [--all] | questions [--all]";
const TEXT = {
  noToken: "No Loom token found (run the loom-status skill).",
  refused: "Loom refused the token (run the loom-status skill).",
  silent: "Loom did not answer; try again in a minute.",
  runsUnserved: "Runs: this Loom server does not list runs yet (it needs the next server release).",
  questionsUnserved:
    "Questions: this Loom server does not list agent questions yet (it needs the next server release).",
  otherRepos: "Other repositories",
  detailsHidden: "Details hidden",
  everyQuestion: "This Loom server lists every question.",
  forYou: "Questions for you and for anyone; --all lists every question.",
  answer:
    "Answer them in the Loom dashboard (Tasks) or with `loom questions answer <id> <option>` in your own terminal.",
};

/** Stops a listing with the one line it prints, exit 1. */
class Stop extends Error {}

const finish = (text, code) => ({ text, code });
const count = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const ignoredArgs = (body) => (Array.isArray(body?.ignored_args) ? body.ignored_args.map(String) : []);
const listOf = (value) => (Array.isArray(value) ? value.filter((row) => row && typeof row === "object") : []);

/** The one send of this script. A write op cannot be added by accident: any op outside
 *  READ_OPS throws before a request. */
export function read(ctx, op, body) {
  if (!READ_OPS.includes(op)) throw new Error(`loom-runs reads only: ${op}`);
  return postBoundedResult(
    op,
    { ...body, consumer: CONSUMER },
    { token: ctx.token, serverUrl: ctx.serverUrl, timeoutMs: TIMEOUT_MS },
  );
}

/** What an answer is: `answered`; `refused` (the token); `unserved`, the op a server older
 *  than the plugin does not serve (the framework's 404 for an unknown route, whose
 *  `detail` is a string, where a typed 404 carries an object); `gone`, any other 404;
 *  `silent`, no answer (status 0 is a timeout or a network error) or a 5xx. */
export function classify(res) {
  const { status, body } = res;
  if (status >= 200 && status < 300 && body && typeof body === "object") return "answered";
  if (status === 401 || status === 403) return "refused";
  if (status === 404) return body?.detail === "Not Found" ? "unserved" : "gone";
  return "silent";
}

/** Stop on a refused token or on an answer of a kind outside `tolerated`. */
function settle(results, tolerated = []) {
  const kinds = results.map(classify);
  if (kinds.includes("refused")) throw new Stop(TEXT.refused);
  if (kinds.some((kind) => kind !== "answered" && !tolerated.includes(kind))) throw new Stop(TEXT.silent);
}

// --- questions ---------------------------------------------------------------------

/** The question counts of `task.counts` (`questions`), or null from a server that does not
 *  count them. The session namespace's: how many wait (kept by `all` or `for_me`, and
 *  all of them) and the inboxes to read, those with the oldest question first. The other
 *  namespaces': how many wait in how many namespaces, never which. */
function questionCounts(counts, here, all) {
  if (!counts || !Array.isArray(counts.body.questions) || ignoredArgs(counts.body).includes("question_namespaces")) {
    return null;
  }
  const oldest = new Map();
  const others = new Set();
  const q = { kept: 0, every: 0, others: 0, othersIn: 0, inboxes: [] };
  for (const row of listOf(counts.body.questions)) {
    const n = Number(row.n) || 0;
    if (n <= 0) continue;
    const kept = all || row.for_me === true;
    if (row.namespace !== here) {
      if (kept) {
        q.others += n;
        others.add(row.namespace);
      }
      continue;
    }
    q.every += n;
    if (!kept) continue;
    q.kept += n;
    const inbox = String(row.inbox || "");
    const at = msOf(row.oldest);
    oldest.set(inbox, Math.min(oldest.get(inbox) ?? Infinity, Number.isFinite(at) ? at : Infinity));
  }
  q.othersIn = others.size;
  q.inboxes = [...oldest]
    .sort(([a, at], [b, bt]) => at - bt || byCodePoint(a, b))
    .slice(0, INBOXES_READ)
    .map(([inbox]) => inbox);
  return q;
}

/** The questions of the session's namespace in `inboxes`: one `task.list` an inbox, and
 *  with `all` a second with `for_me`, whose ids are the caller's (the server alone tells
 *  which questions are the caller's). The oldest QUESTIONS_SHOWN, and whom each is for.
 *  An inbox removed or no longer readable is left out. */
async function questionRows(ctx, inboxes, all) {
  const body = (inbox, forMe) => ({
    org: ctx.org,
    namespace: ctx.here,
    agent: ctx.agent,
    inbox,
    kinds: ["question"],
    statuses: ["blocked"],
    fields: QUESTION_FIELDS,
    limit: QUESTIONS_SHOWN,
    ...(forMe ? { for_me: true } : {}),
  });
  const reads = await Promise.all(
    inboxes.map((inbox) =>
      Promise.all(
        all
          ? [read(ctx, "task.list", body(inbox)), read(ctx, "task.list", body(inbox, true))]
          : [read(ctx, "task.list", body(inbox, true))],
      ),
    ),
  );
  settle(reads.flat(), ["unserved", "gone"]);
  const answered = (res) => res && classify(res) === "answered";
  const rows = [];
  const ids = new Set();
  let everyListed = false;
  for (const [list, mine] of reads) {
    if (!answered(list)) continue;
    // A server that did not apply `for_me` lists every question of the inbox.
    if (!all && ignoredArgs(list.body).includes("for_me")) everyListed = true;
    rows.push(...listOf(list.body.tasks).filter((row) => row.namespace === ctx.here));
    if (answered(mine) && !ignoredArgs(mine.body).includes("for_me")) {
      for (const row of listOf(mine.body.tasks)) ids.add(row.task_id);
    }
  }
  rows.sort((a, b) => msOf(a.created_at) - msOf(b.created_at) || byCodePoint(String(a.task_id), String(b.task_id)));
  return { rows: rows.slice(0, QUESTIONS_SHOWN), everyListed, forMe: all || everyListed ? ids : true };
}

function questionsBlock(q, listed, { hereText, all, now }) {
  if (!q) return [TEXT.questionsUnserved];
  const every = all || listed.everyListed;
  const { rows, forMe } = listed;
  const n = Math.max(every ? q.every : q.kept, rows.length);
  const lines = listed.everyListed ? [TEXT.everyQuestion] : [];
  if (n === 0) lines.push(every ? `No questions wait in ${hereText}.` : `No questions wait for you in ${hereText}.`);
  else lines.push(every ? `Questions in ${hereText} (${n}):` : `Questions for you in ${hereText} (${n}):`);
  if (rows.length) {
    lines.push(
      ...table(
        QUESTION_HEADER,
        rows.map((row) => {
          const asked = msOf(row.created_at);
          return [
            plain(row.task_id).slice(0, 8),
            Number.isFinite(asked) ? agoText(now - asked) : "-",
            plain(forWhom(row, { forMe })) || "-",
            plain(row.inbox),
            plain(row.title, TITLE_SHOWN),
          ];
        }),
      ),
    );
  }
  if (n > rows.length) lines.push(`${n - rows.length} more: the Tasks page of the Loom dashboard lists them all.`);
  if (q.others > 0) {
    const what = all
      ? count(q.others, "more question", "more questions")
      : `${count(q.others, "more question", "more questions")} for you`;
    lines.push(
      `${what} in ${count(q.othersIn, "other namespace", "other namespaces")} you read: the Tasks page of the Loom ` +
        "dashboard or `loom questions` in your own terminal lists them.",
    );
  }
  if (rows.length) {
    if (!every) lines.push(TEXT.forYou);
    lines.push(TEXT.answer);
  }
  return lines;
}

// --- runs --------------------------------------------------------------------------

function runCells(row, shorts, now) {
  const cells = [
    plain(shorts.get(String(row.run_id || ""))),
    row.presence_only ? TEXT.detailsHidden : plain(worktree(row)),
    plain(stateText(row, { own: row.own === true, now })),
    plain(row.client) || "-",
    plain(row.branch) || "-",
  ];
  // A run shown by its presence alone prints nothing past its branch.
  return [...cells, row.presence_only ? "-" : plain(checksText(row.checks)) || "-"];
}

function runsBlock(active, { here, hereText, now }) {
  if (classify(active) === "unserved") return [TEXT.runsUnserved];
  const ignored = ignoredArgs(active.body);
  if (ignored.length) {
    return [`Runs: this Loom server ignored ${plain(ignored.join(", "))}; it is older than the plugin.`];
  }
  const runs = listOf(active.body.runs);
  const shown = runs.filter((row) => row.namespace === here);
  const others = runs.filter((row) => row.namespace !== here);
  const lines = [];
  if (!shown.length) lines.push(`No active Loom runs of yours in ${hereText}.`);
  else {
    lines.push(`Your active Loom runs in ${hereText} (${shown.length}):`);
    // Each short id tells its run apart from every run read, a run not printed too:
    // `loom runs show` matches it against them all.
    const shorts = shortRunIds(runs.map((row) => String(row.run_id || "")));
    const byRepo = new Map();
    for (const row of shown) {
      const repo = String(row.repo || "");
      byRepo.set(repo, [...(byRepo.get(repo) || []), row]);
    }
    for (const [repo, group] of byRepo) {
      if (lines.length > 1) lines.push("");
      lines.push(repo ? plain(repo) : TEXT.otherRepos);
      lines.push(
        ...table(
          RUN_HEADER,
          group.map((row) => runCells(row, shorts, now)),
        ),
      );
    }
  }
  if (others.length) {
    const spread = new Set(others.map((row) => row.namespace)).size;
    lines.push(
      `${count(others.length, "more run", "more runs")} of yours in ${count(spread, "other namespace", "other namespaces")} ` +
        "you read: the Runs page of the Loom dashboard or `loom runs` in your own terminal lists them.",
    );
  }
  if (active.body.truncated === true || runs.length >= RUNS_READ) {
    lines.push(`Showing ${RUNS_READ} runs; the Runs page of the Loom dashboard lists them all.`);
  }
  return lines;
}

// --- main --------------------------------------------------------------------------

/** The fleet's names a served answer leaves out of the namespaces it read. */
function unread(names, res, key) {
  if (!res || classify(res) !== "answered" || !Array.isArray(res.body[key])) return [];
  const read = new Set(res.body[key]);
  return names.filter((name) => !read.has(name));
}

/** The lines of `list` (`runs`) or `questions`. */
async function listing(ctx, { runs, all }) {
  const { org, agent, here } = ctx;
  const hereText = plain(here);
  const now = Date.now();
  const mine = await read(ctx, "namespace.list_mine", { org });
  // No answer at all stops here: the reads below would get none either. Another failed
  // membership read reads the session's namespace alone, as the rule says.
  if (classify(mine) === "refused" || mine.status === 0) settle([mine]);
  const rows = classify(mine) === "answered" ? listOf(mine.body.rows) : [];
  const fleet = fleetNamespaces(rows, here);
  // A fleet the rule keeps none of reads the session's namespace, which the server reads
  // only where the caller may.
  const names = fleet.namespaces.length ? fleet.namespaces : [here];
  const [active, counts] = await Promise.all([
    runs
      ? read(ctx, "run.active", { org, namespace: names[0], namespaces: names, mine: true, limit: RUNS_READ })
      : null,
    read(ctx, "task.counts", { org, namespace: names[0], agent, question_namespaces: names }),
  ]);
  settle([active, counts].filter(Boolean), ["unserved"]);
  const q = questionCounts(classify(counts) === "answered" ? counts : null, here, all);
  const listed = q ? await questionRows(ctx, q.inboxes, all) : { rows: [], everyListed: false, forMe: true };
  const lines = runs ? [...runsBlock(active, { here, hereText, now }), ""] : [];
  lines.push(...questionsBlock(q, listed, { hereText, all, now }));
  const missing = new Set([
    ...unread(names, active, "namespaces_read"),
    ...(q ? unread(names, counts, "question_namespaces_read") : []),
  ]);
  if (missing.size) lines.push(`${missing.size} of your namespaces could not be read.`);
  if (fleetNote(fleet)) lines.push(fleetNote(fleet));
  return lines;
}

export async function run(argv) {
  const [command, ...flags] = argv;
  const all = flags.length === 1 && flags[0] === "--all";
  if (!["list", "questions"].includes(command) || (flags.length && !all)) return finish(USAGE, 2);
  // The server the hooks call: under Claude Code's plugin the endpoint the last
  // SessionStart saved, which this shell lacks.
  try {
    useHooksServer();
  } catch (error) {
    if (!(error instanceof EndpointError)) throw error;
    return finish(error.message, 2);
  }
  const token = resolveToken();
  if (!token) return finish(TEXT.noToken, 1);
  const scope = resolveScope(process.cwd());
  const ctx = {
    token,
    serverUrl: resolveServerUrl(),
    org: scope.org,
    agent: scope.agent || "-",
    here: scope.namespace,
  };
  try {
    return finish((await listing(ctx, { runs: command === "list", all })).join("\n"), 0);
  } catch (error) {
    if (error instanceof Stop) return finish(error.message, 1);
    throw error;
  }
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") {
  const { text, code } = await run(process.argv.slice(2));
  process.stdout.write(`${text}\n`);
  process.exitCode = code;
}
