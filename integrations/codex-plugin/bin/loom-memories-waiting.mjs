#!/usr/bin/env node
// The memories Loom learned from the developer's sessions and holds for their
// OK (capture review, lib/capture-review.mjs). The loom-memory skill's
// "Review" section runs this from the agent's shell; nothing here runs on its
// own.
//
//   loom-memories-waiting.mjs list [--json]
//       at most 10 waiting memories, oldest first, as JSON; saves the list
//       the next `apply` decides
//   loom-memories-waiting.mjs apply < decisions.json
//       keep, drop and edit listed memories (`apply --help` prints the shape);
//       prints one line to relay
//   loom-memories-waiting.mjs undo
//       brings back the last round's drops
//   loom-memories-waiting.mjs on | off
//       holds new memories on this machine, or stops holding them
//
// Exit codes: 0 done; 1 Loom refused or did not answer, or LOOM_CAPTURE_REVIEW
// overrides the switch; 2 bad input, and nothing was sent.

import { readFileSync } from "node:fs";

import {
  PHRASE,
  UNSUPPORTED,
  cachedOwn,
  captureReviewOn,
  captureReviewSource,
  entryKey,
  foundOwn,
  gapText,
  memories,
  offPatch,
  offeredBefore,
  otherOwn,
  ownPatch,
  ownShaped,
  readEntry,
  supports,
  updateEntry,
  verb,
} from "../lib/capture-review.mjs";
import {
  envSwitch,
  loomConfigPath,
  postBoundedResult,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  tokenId,
  writeConfigMerged,
} from "../lib/loom-client.mjs";
import { EndpointError } from "../lib/mcp-endpoint.mjs";
import { captureReviewEnv, useHooksServer } from "../lib/plugin-options.mjs";

const TIMEOUT_MS = 30000;
const LIST_ASKED = 20; // a page large enough that sensitive rows take no shown row's place
const ROWS_SHOWN = 10;
const TEXT_SHOWN = 160;
const QUOTE_LEN = 24;
const REPLACED_TEXT_SHOWN = 120;
const REPLACED_SHOWN = 3;
const LIST_TTL_MS = 2 * 3600 * 1000;
const EDIT_MAX = 2000;
const SENSITIVE_NAMED = 3;
const RELAY_QUOTES = 3;
const CONSUMER = "loom-memories-waiting";
const SIBLING_SUFFIX = /_r[0-9a-f]{6}$/; // a capture over a held key waits under <key>_r<6 hex>

export const APPLY_HELP =
  'apply reads JSON on stdin: {"keep":[ref],"drop":[ref],"edit":{"<ref>":"<text>"},' +
  '"suggested":{"keep":[ref],"drop":[ref],"edit":[ref]}}\n' +
  "refs are the `ref` of each row of the last list; `suggested` is the decision you proposed.\n";

const EMPTY = "No Loom memories are waiting for review.";
const SILENT = "Loom did not answer; try again in a minute.";

// --- small helpers --------------------------------------------------------------

/** What a command prints and its exit code. */
const finish = (text, code) => ({ text, code });

const ok = (res) => res.status >= 200 && res.status < 300 && Boolean(res.body) && typeof res.body === "object";
const cut = (text, max) => (text.length > max ? `${text.slice(0, max - 1)}…` : text);
const plural = (n, one, many) => (n === 1 ? one : many);
const capitalize = (text) => text.charAt(0).toUpperCase() + text.slice(1);
/** The key a capture over a held key replaces: its sibling suffix removed. */
export const baseKey = (key) => key.replace(SIBLING_SUFFIX, "");

/** Rows split so that each key appears once a group: a decide names one row per key. */
function oneKeyEach(rows) {
  const groups = [];
  for (const row of rows) {
    const group = groups.find((g) => !g.some((other) => other.key === row.key));
    if (group) group.push(row);
    else groups.push([row]);
  }
  return groups;
}

// --- list -------------------------------------------------------------------------

/** T9: the list's header. */
function header(waiting, shown) {
  if (waiting === 1) return "1 memory from your recent sessions is waiting for review:";
  const showing = waiting > shown ? `, showing ${shown}` : "";
  return `${waiting} memories from your recent sessions are waiting for review (oldest first${showing}):`;
}

/** The CLI command that shows a sensitive memory whole: the session never lists one. */
const showCommand = (key, namespace) => `loom proposals show ${key} --namespace ${namespace}`;

/** T11: the sensitive memories on the page, which are never rows. */
function sensitiveLine(keys, ttl, namespace) {
  if (!keys.length) return "";
  if (keys.length === 1) {
    return (
      `1 sensitive memory (${keys[0]}) is not shown here — review it with ${showCommand(keys[0], namespace)} ` +
      `or in the dashboard, or leave it: it is dropped once it has been offered to you and is ${ttl} days old.`
    );
  }
  const named = keys.slice(0, SENSITIVE_NAMED).join(", ") + (keys.length > SENSITIVE_NAMED ? "…" : "");
  return (
    `${keys.length} sensitive memories (${named}) are not shown here — review each with ${showCommand("<key>", namespace)} ` +
    `or in the dashboard, or leave them: they are dropped once offered to you and ${ttl} days old.`
  );
}

/** T10's first part: what keeping the row replaces. */
function replacesPart(proposal) {
  const replaced = proposal.replaces || [];
  if (!replaced.length) return "";
  const shown = replaced
    .slice(0, REPLACED_SHOWN)
    .map((r) =>
      r.content_sha256 ? `"${cut(String(r.value_preview || ""), REPLACED_TEXT_SHOWN)}"` : "a sensitive memory",
    );
  const more = Math.max(Number(proposal.replaces_total) || 0, replaced.length) - shown.length;
  return `replaces: ${shown.join(", ")}${more > 0 ? ` +${more} more` : ""}`;
}

/** The words of the label the server serves, `(undecided, said=assistant)`,
 *  without its own parentheses: the row's note is already one parenthetical. */
const labelWords = (label) => String(label || "").replace(/^\((.*)\)$/s, "$1");

/** T10: the row's one parenthetical, its parts joined by "; ". */
function note(proposal, row, rows) {
  const ids = new Set(row.replaces.map((r) => r.id));
  const twin = rows.find((other) => other !== row && other.replaces.some((r) => ids.has(r.id)));
  return [
    replacesPart(proposal),
    twin ? `replaces the same memory as ${twin.n}` : "",
    labelWords(proposal.label),
    proposal.seen_count >= 2 ? `seen ${proposal.seen_count} times` : "",
    proposal.expiring ? "dropped in 3 days" : "",
  ]
    .filter(Boolean)
    .join("; ");
}

/** The saved row the next `apply` decides: its key, the hash a keep binds,
 *  the tags an edit writes, whether a keep records the user's decision (the
 *  assistant alone said it, or nobody decided it) and what it replaces. */
function savedRow(proposal, n, ref) {
  return {
    n,
    ref,
    key: proposal.memory_key,
    sha: proposal.content_sha256,
    id: proposal.memory_id,
    kept_tags: proposal.kept_tags || [],
    records_decision: proposal.said_by === "assistant" || proposal.stage === "undecided",
    quote: String(proposal.value_preview || "").slice(0, QUOTE_LEN),
    replaces: (proposal.replaces || []).map((r) => ({
      id: r.memory_id,
      sha: r.content_sha256 || "",
      by_edit: r.by_edit === true,
      kept_tags: r.kept_tags || [],
    })),
  };
}

/** `list --json`'s answer and the list it saves, from a `memory.proposals`
 *  page of `namespace`. A row's `content_sha256` is the stored hash of its whole
 *  value, which an accept binds, however much of it the preview shows. */
export function buildList(page, namespace) {
  const out = { header: "", waiting: 0, shown: 0, rows: [], legend: "", sensitive: "", empty: "", unavailable: "" };
  if (!supports(page)) return { out: { ...out, unavailable: UNSUPPORTED }, saved: null };
  const proposals = Array.isArray(page.proposals) ? page.proposals : [];
  const shown = proposals.filter((p) => p.content_sha256).slice(0, ROWS_SHOWN);
  const sensitive = proposals.filter((p) => !p.content_sha256).map((p) => p.memory_key);
  const waiting = Number(page.total) || 0;
  if (!shown.length && !sensitive.length) return { out: { ...out, empty: EMPTY }, saved: null };
  const keyCounts = new Map();
  for (const p of shown) keyCounts.set(p.memory_key, (keyCounts.get(p.memory_key) || 0) + 1);
  const rows = shown.map((p, i) => {
    const ref = keyCounts.get(p.memory_key) > 1 ? `${p.memory_key}#${p.content_sha256.slice(0, 8)}` : p.memory_key;
    return savedRow(p, i + 1, ref);
  });
  out.rows = shown.map((p, i) => {
    const said = note(p, rows[i], rows);
    return { n: i + 1, ref: rows[i].ref, text: cut(String(p.value_preview || ""), TEXT_SHOWN), note: said };
  });
  Object.assign(out, {
    header: rows.length ? header(waiting, rows.length) : "", // only sensitive rows: their line speaks alone
    waiting,
    shown: rows.length,
    // The server's legend covers its whole page; print it only above a shown row's label.
    legend: shown.some((p) => p.label) && typeof page.legend === "string" ? page.legend : "",
    sensitive: sensitiveLine(sensitive, Number(page.capture_ttl_days) || 0, namespace),
  });
  return { out, saved: { rows, sensitive } };
}

async function list(ctx) {
  const on = captureReviewOn(ctx.env);
  const before = offeredBefore(ctx.entry, { sessionId: "", startedAt: Date.now(), on });
  const res = await ctx.post("memory.proposals", {
    ...ctx.where,
    mine: true,
    order: "oldest",
    limit: LIST_ASKED,
    ...(before ? { offered_before: before } : {}),
  });
  if (!ok(res)) return finish(SILENT, 1);
  const { out, saved } = buildList(res.body, ctx.scope.namespace);
  const now = Date.now();
  updateEntry(ctx.key, { listed_at: now, last_list: saved ? { at: now, ...saved } : null });
  return finish(JSON.stringify(out, null, 2), 0);
}

// --- apply: validation ---------------------------------------------------------------

const isRefs = (value) => Array.isArray(value) && value.every((ref) => typeof ref === "string");

/** The decisions as given, or null when stdin is not the shape `apply --help` names. */
export function parseDecisions(text) {
  let input;
  try {
    input = JSON.parse(text);
  } catch {
    return null;
  }
  if (!input || typeof input !== "object" || Array.isArray(input)) return null;
  const { keep = [], drop = [], edit = {}, suggested } = input;
  const edits = edit && typeof edit === "object" && !Array.isArray(edit) ? edit : null;
  if (!isRefs(keep) || !isRefs(drop) || !edits || !Object.values(edits).every((t) => typeof t === "string")) {
    return null;
  }
  if (suggested !== undefined) {
    const s = suggested;
    const fine =
      s && typeof s === "object" && ["keep", "drop", "edit"].every((k) => s[k] === undefined || isRefs(s[k]));
    if (!fine) return null;
  }
  return { keep: [...new Set(keep)], drop: [...new Set(drop)], edit: edits, suggested };
}

/** The line of the first problem that stops an apply before anything is sent
 *  (E1–E7), or "" when the decisions can be applied to `list`, which was listed
 *  in `namespace`. */
export function refusal(decisions, list, namespace, now = Date.now()) {
  if (!list || !Array.isArray(list.rows) || !(now - (list.at || 0) < LIST_TTL_MS)) {
    return "Not applied: no list from the last 2 hours; run list again and show it.";
  }
  const byRef = new Map(list.rows.map((row) => [row.ref, row]));
  const sensitive = new Set(list.sensitive || []);
  const s = decisions.suggested || {};
  const kinds = { kept: decisions.keep, dropped: decisions.drop, edited: Object.keys(decisions.edit) };
  const every = [...Object.values(kinds).flat(), ...(s.keep || []), ...(s.drop || []), ...(s.edit || [])];
  for (const ref of every) {
    if (byRef.has(ref)) continue; // a shown row's key may also be a sensitive row's
    if (sensitive.has(ref)) {
      return `Not applied: ${ref} is sensitive; review it with ${showCommand(ref, namespace)} or in the dashboard.`;
    }
    return `Not applied: ${ref} was not in the last list; run list again.`;
  }
  const kindsOf = new Map();
  for (const [kind, refs] of Object.entries(kinds)) {
    for (const ref of refs) kindsOf.set(ref, [...(kindsOf.get(ref) || []), kind]);
  }
  for (const [ref, named] of kindsOf) {
    if (named.length > 1) {
      return `Not applied: ${byRef.get(ref).n} is both ${named[0]} and ${named[1]}; ask the user which they meant.`;
    }
  }
  const keepers = [...kinds.kept, ...kinds.edited].map((ref) => byRef.get(ref));
  const replacedBy = new Map();
  for (const row of keepers) {
    for (const r of row.replaces) {
      const first = replacedBy.get(r.id);
      if (first && first !== row) {
        return `Not applied: ${first.n} and ${row.n} replace the same memory; ask the user which one to keep, or for one merged text.`;
      }
      replacedBy.set(r.id, row);
    }
  }
  for (const [ref, text] of Object.entries(decisions.edit)) {
    const n = byRef.get(ref).n;
    if (!text.trim()) return `Not applied: the text for ${n} is empty.`;
    if (text.length > EDIT_MAX) return `Not applied: the text for ${n} is over 2,000 characters.`;
  }
  const revised = [
    ...kinds.edited.map((ref) => byRef.get(ref).replaces[0]),
    ...kinds.kept.map((ref) => byRef.get(ref).replaces.find((r) => r.by_edit)),
  ];
  const unhashed = [...kinds.edited, ...kinds.kept].find((ref, i) => revised[i] && !revised[i].sha);
  if (unhashed) return `Not applied: ${byRef.get(unhashed).n} replaces a sensitive memory; review it in the dashboard.`;
  return "";
}

/** Whether the decisions equal the agent's suggestion, kind by kind, as sets. */
export function followsSuggestion(decisions) {
  const s = decisions.suggested;
  if (!s) return false;
  const same = (a = [], b = []) => {
    const x = new Set(a);
    return x.size === new Set(b).size && b.every((ref) => x.has(ref));
  };
  return same(decisions.keep, s.keep) && same(decisions.drop, s.drop) && same(Object.keys(decisions.edit), s.edit);
}

// --- apply: the calls ------------------------------------------------------------------

const WHY = {
  absent: "not in your reply",
  changed: "changed since the list; run list again",
  locked: "the memory it replaces is locked",
  held: "an edit waits for an administrator's review",
};

/** What a round did: rows kept, edited and dropped, the keeps whose revision
 *  of the row they replace landed (`revised`), the rows left waiting with
 *  why, whether anything landed, and whether a call failed (`stopped`: the
 *  line to print). */
function newRound() {
  return { kept: [], edited: [], dropped: [], revised: [], waiting: [], landed: false, stopped: "" };
}

/** A write's refusal of its one row (gone, changed or locked): the row stays
 *  waiting and the round goes on. */
const ROW_REFUSALS = new Set([404, 409, 412, 423]);

/** The line that ends a round on a failed call, or "" when the answer is a
 *  row's own refusal (it stays waiting). */
function failed(round, res, ns) {
  if (res.status === 403 && !round.landed) {
    return `Nothing was applied: Loom refused the decision — ${ns} may no longer be yours alone, or a server is mid-upgrade; the memories still wait.`;
  }
  return ROW_REFUSALS.has(res.status) ? "" : unanswered(round);
}

/** E11 once something landed, else the line that nothing was applied. */
function unanswered(round) {
  if (!round.landed) return "Nothing was applied: Loom did not answer; the memories still wait. Try again in a minute.";
  // A keep whose revision landed is kept, whether or not its capture was decided yet.
  const kept = round.kept.length + round.revised.filter((row) => !round.kept.includes(row)).length;
  const done = [
    round.edited.length ? `saved ${round.edited.length} ${plural(round.edited.length, "edit", "edits")}` : "",
    kept ? `kept ${kept}` : "",
    round.dropped.length ? `dropped ${round.dropped.length}` : "",
  ].filter(Boolean);
  return `${capitalize(done.join(" and "))}; the rest were not applied and still wait (Loom did not answer).`;
}

/** One call of a round: its answer, or null when the round stops on it. */
async function call(ctx, round, op, body, consumer) {
  const res = await ctx.post(op, body, consumer);
  round.stopped = ok(res) ? "" : failed(round, res, ctx.scope.namespace);
  return round.stopped ? null : res;
}

/** A refused write's reason for the row to stay waiting. */
const refusedWhy = (res) => (res.status === 423 ? WHY.locked : WHY.changed);

/** Each edit, written first: a revision of the row it replaces, or a memory
 *  at the base key. Returns the rows whose write landed. */
async function writeEdits(ctx, round, decisions, byRef) {
  const written = [];
  for (const [ref, text] of Object.entries(decisions.edit)) {
    const row = byRef.get(ref);
    const replaced = row.replaces[0];
    const res = replaced
      ? await call(ctx, round, "memory.update_by_id", {
          org: ctx.scope.org,
          memory_id: replaced.id,
          value: text,
          tags: replaced.kept_tags,
          if_match_sha256: replaced.sha,
        })
      : await call(ctx, round, "memory.set", {
          ...ctx.where,
          agent: ctx.scope.agent,
          memory_key: baseKey(row.key),
          value: text,
          tags: row.kept_tags,
        });
    if (round.stopped) return written;
    if (!ok(res)) {
      round.waiting.push({ row, why: refusedWhy(res) });
      continue;
    }
    round.landed = true;
    round.edited.push(row);
    written.push(row);
    if (res.body.status === "proposed") round.waiting.push({ row, why: WHY.held });
  }
  return written;
}

/** A keep over a row a keep cannot supersede (pinned, locked or a
 *  definition): that row is revised with the capture's whole value. True when
 *  it landed; the capture then joins the "edited" rejections. */
async function keepByEdit(ctx, round, row, target) {
  const read = await call(ctx, round, "memory.get_by_id", { org: ctx.scope.org, memory_id: row.id });
  if (round.stopped) return false;
  if (!ok(read) || !read.body.found || read.body.content_sha256 !== row.sha) {
    round.waiting.push({ row, why: WHY.changed });
    return false;
  }
  const res = await call(ctx, round, "memory.update_by_id", {
    org: ctx.scope.org,
    memory_id: target.id,
    value: read.body.value,
    tags: target.kept_tags,
    if_match_sha256: target.sha,
  });
  if (round.stopped) return false;
  if (!ok(res)) {
    round.waiting.push({ row, why: refusedWhy(res) });
    return false;
  }
  round.landed = true;
  return true;
}

/** One decision over `rows`, in calls where each key appears once; each row
 *  decided is pushed to `decided` as its call lands, which is returned. A row
 *  left undecided stays waiting. */
async function decide(ctx, round, rows, decision, reason, consumer, decided = []) {
  for (const group of oneKeyEach(rows)) {
    const res = await call(
      ctx,
      round,
      "memory.proposal_decide",
      {
        ...ctx.where,
        memory_keys: group.map((row) => row.key),
        decision,
        approved_sha256: Object.fromEntries(group.map((row) => [row.key, row.sha])),
        ...(reason ? { reason } : {}),
      },
      consumer,
    );
    if (round.stopped) return decided;
    if (!ok(res)) {
      // A decide answers each key's refusal inside a 200: any other answer failed.
      round.stopped = unanswered(round);
      return decided;
    }
    const results = new Map((res.body.results || []).map((r) => [r.memory_key, r]));
    for (const row of group) {
      if (results.get(row.key)?.decided) {
        decided.push(row);
        round.landed = true;
      } else {
        round.waiting.push({ row, why: WHY.changed });
      }
    }
  }
  return decided;
}

/** The rows' quotes, at most RELAY_QUOTES, then how many more. */
function quotes(rows) {
  const shown = rows.slice(0, RELAY_QUOTES).map((row) => `"${row.quote}…"`);
  const more = rows.length - shown.length;
  return `${shown.join(", ")}${more > 0 ? `, and ${more} more` : ""}`;
}

/** T15's keep part for the kept rows nobody had decided before: their text is
 *  now recorded as the user's decision. */
function decisionPart(kept) {
  const decided = kept.filter((row) => row.records_decision);
  if (!decided.length) return "";
  const verb = plural(decided.length, "is now recorded as your decision", "are now recorded as your decisions");
  return `${quotes(decided)} ${verb}`;
}

/** T15: the line the agent relays after a round. */
export function relayLine(round, { replacing, leftServedKept, leftServedEdited }) {
  const parts = [];
  if (round.kept.length) {
    const said = [
      decisionPart(round.kept),
      replacing ? `${replacing} ${plural(replacing, "replaces", "replace")} an older memory` : "",
      leftServedKept ? `${leftServedKept} ${plural(leftServedKept, "leaves", "leave")} an older memory served` : "",
    ].filter(Boolean);
    parts.push(`kept ${round.kept.length}${said.length ? ` (${said.join("; ")})` : ""}`);
  }
  if (round.edited.length) {
    const said = leftServedEdited
      ? ` (${leftServedEdited} ${plural(leftServedEdited, "leaves", "leave")} an older memory served)`
      : "";
    parts.push(`edited ${round.edited.length}${said}`);
  }
  if (round.dropped.length) parts.push(`dropped ${round.dropped.length} (${quotes(round.dropped)})`);
  const sentences = [parts.length ? `${capitalize(parts.join(", "))}.` : "Nothing was applied."];
  if (round.waiting.length) {
    const whys = [...new Set(round.waiting.map((w) => w.why))];
    const n = round.waiting.length;
    sentences.push(`${n} ${plural(n, "stays", "stay")} waiting (${whys.join("; ")}).`);
  }
  if (round.dropped.length) {
    sentences.push(`Say "undo" to bring back the dropped ones${round.edited.length ? "; edits stay saved" : ""}.`);
  }
  return sentences.join(" ");
}

async function apply(ctx, stdinText) {
  const decisions = parseDecisions(stdinText);
  if (!decisions) return finish("Not applied: the input is not what apply reads; see apply --help.", 2);
  const list = ctx.entry.last_list;
  const refused = refusal(decisions, list, ctx.scope.namespace);
  if (refused) return finish(refused, 2);
  const byRef = new Map(list.rows.map((row) => [row.ref, row]));
  const named = new Set([...decisions.keep, ...decisions.drop, ...Object.keys(decisions.edit)]);
  const round = newRound();
  const edited = await writeEdits(ctx, round, decisions, byRef);
  // A keep over a row a keep cannot supersede revises that row instead.
  const plainKeeps = [];
  for (const ref of decisions.keep) {
    if (round.stopped) break;
    const row = byRef.get(ref);
    const target = row.replaces.find((r) => r.by_edit);
    if (!target) plainKeeps.push(row);
    else if (await keepByEdit(ctx, round, row, target)) round.revised.push(row);
  }
  const consumer = followsSuggestion(decisions) ? `${CONSUMER}:ok` : CONSUMER;
  const drops = decisions.drop.map((ref) => byRef.get(ref));
  if (!round.stopped) await decide(ctx, round, plainKeeps, "accept", "", consumer, round.kept);
  if (!round.stopped) await decide(ctx, round, drops, "reject", "dropped in review", consumer, round.dropped);
  if (!round.stopped) {
    const done = await decide(ctx, round, [...edited, ...round.revised], "reject", "edited", consumer);
    round.kept.push(...round.revised.filter((row) => done.includes(row)));
  }
  const decidedAny = round.kept.length || round.dropped.length || round.edited.length;
  // A round that stopped before anything landed keeps its list for a retry.
  if (!round.stopped || round.landed) {
    updateEntry(ctx.key, {
      ...(decidedAny ? { applied_at: Date.now() } : {}),
      last_drops: round.dropped.map((row) => ({ key: row.key, sha: row.sha })),
      last_list: null,
    });
  }
  if (round.stopped) return finish(round.stopped, 1);
  for (const row of list.rows) if (!named.has(row.ref)) round.waiting.push({ row, why: WHY.absent });
  const servedBeside = (row) => row.replaces.length > 1;
  return finish(
    relayLine(round, {
      replacing: round.kept.filter((row) => row.replaces.length).length,
      leftServedKept: round.revised.filter((row) => round.kept.includes(row) && servedBeside(row)).length,
      leftServedEdited: round.edited.filter((row) => servedBeside(row)).length,
    }),
    0,
  );
}

// --- undo -------------------------------------------------------------------------------

async function undo(ctx) {
  const drops = (ctx.entry.last_drops || []).filter((d) => d && d.key && d.sha);
  if (!drops.length) return finish("Nothing to bring back: the last round dropped nothing.", 0);
  const round = newRound();
  const back = await decide(ctx, round, drops, "reopen", "", CONSUMER);
  if (round.stopped && !back.length) {
    return finish("Nothing was brought back: Loom did not answer or refused; try again in a minute.", 1);
  }
  const left = drops.filter((d) => !back.includes(d));
  updateEntry(ctx.key, { last_drops: left });
  const n = back.length;
  const line =
    n === 1
      ? "Brought back 1 memory; it waits for review again."
      : `Brought back ${n} memories; they wait for review again.`;
  return finish(line, round.stopped ? 1 : 0);
}

// --- on and off ---------------------------------------------------------------------------

/** T20, when LOOM_CAPTURE_REVIEW overrides what was just written. */
const overridden = (env) =>
  `Not changed: LOOM_CAPTURE_REVIEW=${env.LOOM_CAPTURE_REVIEW} is set in this shell and wins; remove it to use this switch.`;

/** Whether the namespace is own to this token: the cached answer, else one
 *  `namespace.get`, cached as SessionStart caches it. */
async function ownership(ctx) {
  const own = cachedOwn(ctx.entry, ctx.digest);
  if (own !== null) return { own, shaped: Boolean(ctx.entry.own_shaped) };
  const res = await ctx.post("namespace.get", ctx.where);
  if (!ok(res) || !foundOwn(res.body)) return { own: null, shaped: false };
  updateEntry(ctx.key, ownPatch(res.body, ctx.digest, Date.now()));
  return { own: res.body.own, shaped: ownShaped(res.body) };
}

/** Write the switch (and, for `off`, its time) to ~/.loom/config.json in one
 *  write, and read it back from what was written: the process's cached
 *  config predates the write. True when the switch now says `on`. */
function writeSwitch(ctx, patch) {
  const written = writeConfigMerged(loomConfigPath(), patch);
  return captureReviewSource(ctx.env, written).on;
}

async function switchOn(ctx) {
  if (!writeSwitch(ctx, { capture_review: true })) return finish(overridden(ctx.env), 1);
  const { own, shaped } = await ownership(ctx);
  const count = await ctx.post("memory.proposals", { ...ctx.where, count_only: true, mine: true }, `${CONSUMER}:on`);
  const supported = ok(count) && supports(count.body);
  const ns = ctx.scope.namespace;
  if (own === true && supported) {
    const ttl = Number(count.body.capture_ttl_days) || 0;
    return finish(
      `Capture review is on for this machine. In ${ns}, which is yours alone under this token, memories Loom ` +
        "learns from your sessions are not used until you keep them (what your agent saves on purpose is not held); " +
        `ones offered to you and left for ${ttl} days are dropped. Turn it off with "${PHRASE.stop}".`,
      0,
    );
  }
  const general =
    "Capture review is on for this machine; it applies only in namespaces that are yours alone, under a token " +
    'that acts as you (a sign-in, a "My coding agent" token, or loom mint-token --user-token).';
  const unsupported = ok(count) && !supports(count.body);
  const why = own === false ? gapText(ns, shaped, { full: true }) : unsupported ? UNSUPPORTED : "";
  return finish(why ? `${general}\n${why}` : general, 0);
}

/** T19's sentence about what still waits in this namespace. */
function stillWaiting(ns, n, expiring, ttl, env) {
  const waits = `${memories(n, true)} still ${plural(n, "waits", "wait")} in ${ns}`;
  if (!envSwitch("LOOM_SESSION_MEMORY", true, env)) {
    return (
      ` ${waits} — say "${PHRASE.review}" to go through them; until then they are not used. ` +
      "While LOOM_SESSION_MEMORY=off, Loom does not drop them or mention them again; loom-status shows them."
    );
  }
  const soon = expiring > 0 ? ` (${expiring} ${verb(expiring)} dropped in 3 days)` : "";
  return (
    ` ${waits}${soon} — say "${PHRASE.review}" to go through them; until then they are not used, ` +
    `and each is dropped once it has waited ${ttl} days.`
  );
}

async function switchOff(ctx) {
  const now = Date.now();
  if (writeSwitch(ctx, { capture_review: false, capture_review_off_at: now })) return finish(overridden(ctx.env), 1);
  const { own } = await ownership(ctx);
  let waiting = "";
  if (own === true) {
    // offered_before = now: the sentence names every memory still waiting.
    const count = await ctx.post(
      "memory.proposals",
      { ...ctx.where, count_only: true, mine: true, offered_before: new Date(now).toISOString() },
      `${CONSUMER}:off`,
    );
    if (ok(count) && supports(count.body)) {
      const n = Number(count.body.total) || 0;
      updateEntry(ctx.key, offPatch(n, now, now));
      const expiring = Number(count.body.expiring_3d) || 0;
      if (n > 0)
        waiting = stillWaiting(ctx.scope.namespace, n, expiring, Number(count.body.capture_ttl_days) || 0, ctx.env);
    }
  }
  const others = otherOwn(ctx.key)
    ? " Memories held in your other namespaces are counted the next time you work in each, and follow the same rule from then."
    : "";
  return finish(
    `Capture review is off for this machine: new memories from your sessions are saved and used right away.${waiting}${others}`,
    0,
  );
}

// --- main -----------------------------------------------------------------------------------

/** The context every command shares: the scope, this namespace's entry and
 *  one way to call Loom, which names this script as the caller. */
function context(env) {
  const token = resolveToken();
  const serverUrl = resolveServerUrl();
  const scope = resolveScope(process.cwd());
  const key = entryKey(serverUrl, scope.org, scope.namespace);
  return {
    env,
    scope,
    key,
    entry: readEntry(key),
    digest: tokenId(token),
    where: { org: scope.org, namespace: scope.namespace },
    post: (op, body, consumer = CONSUMER) =>
      postBoundedResult(op, { ...body, consumer }, { token, serverUrl, timeoutMs: TIMEOUT_MS }),
  };
}

const COMMANDS = { list, undo, on: switchOn, off: switchOff };

export async function run(argv) {
  const [command, flag] = argv;
  if (command === "apply" && flag === "--help") return finish(APPLY_HELP.trimEnd(), 0);
  if (command !== "apply" && !COMMANDS[command]) {
    return finish("usage: loom-memories-waiting.mjs list [--json] | apply [--help] | undo | on | off", 2);
  }
  // The server the hooks wrote this namespace's entry for: under Claude Code's
  // plugin the endpoint the last SessionStart saved, which this shell lacks.
  try {
    useHooksServer();
  } catch (error) {
    if (!(error instanceof EndpointError)) throw error;
    return finish(error.message, 2);
  }
  if (!resolveToken()) return finish("No Loom token found (run the loom-status skill).", 1);
  const ctx = context(captureReviewEnv());
  if (command === "apply") return apply(ctx, readFileSync(0, "utf8"));
  return COMMANDS[command](ctx);
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") {
  const { text, code } = await run(process.argv.slice(2));
  process.stdout.write(`${text}\n`);
  process.exitCode = code;
}
