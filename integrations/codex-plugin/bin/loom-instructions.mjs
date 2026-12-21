#!/usr/bin/env node
// Repository rules from the plugin: add the decided rules a person stated to
// the repository's AGENTS.md or CLAUDE.md, and record what a reviewer decided
// about them. The loom-promote skill runs this when the person asks; the CI
// workflow runs it with --ci. Nothing here commits.
//
//   loom-instructions plan [--memory <id | N>]... [--namespace <ns>]... [--limit N] [--target <path>]
//                          [--format text|pr-body|json] [--ci] [--dry-run]
//   loom-instructions target [--ci]                  print the file a plan edits
//   loom-instructions decline <N | loom:<12>.<8>>... [--namespace <ns>]... [--ci]
//   loom-instructions decline --branch <name> [--namespace <ns>]...   a rules PR closed unmerged
//   loom-instructions keep <N>...                    keep a line the last plan removed
//   loom-instructions undecline <N | loom:<12>.<8> | memory id>... [--namespace <ns>]... [--ci]
//   loom-instructions review <default-ref> <loom-tip> <end-ref> [--all-commits --declines-only] [--ci]
//   loom-instructions foreign-commits <default-ref> <tip>   a person's commits, one per line
//   loom-instructions sync [--ref <ref>] [--ci]
//   loom-instructions offer on|off
//   loom-instructions offer-refresh <job file>       internal: SessionStart's detached offer plan
//
// Exit codes: 0 done (nothing to change included); 2 configuration or a wrong
// request; 3 the target changed meanwhile or cannot be edited safely; 1
// anything else (no answer, a server error, and under --ci a plan that could
// not read the out-of-date check).

import { chmodSync, existsSync, mkdirSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";

import {
  MARKER_NAME,
  PATHSPECS,
  applyEdits,
  checkoutNamespaces,
  defaultRef,
  entryNamespaces,
  gitRun,
  isLoadedFile,
  isLoomCommit,
  lineWithMarker,
  markersAt,
  markersIn,
  maybeRefreshOffer,
  newLineOf,
  noteTargetEdited,
  offerShownAt,
  readFileText,
  readSavedPlan,
  redactedRootFiles,
  resolveTarget,
  savePlan,
  setOfferState,
  sha256,
  shortRef,
  syncFromDefaultBranch,
  syncGapLine,
  targetFile,
  textLines,
} from "../lib/instructions.mjs";
import { gitToplevel, postBoundedResult, redactSecrets, resolveScope, resolveToken } from "../lib/loom-client.mjs";
import { EndpointError } from "../lib/mcp-endpoint.mjs";
import { entryIsFixed, useHooksServer } from "../lib/plugin-options.mjs";
import { readJsonFile, removeFile } from "../lib/tmp-state.mjs";

const PLAN_TIMEOUT_MS = 20_000;
const CALL_TIMEOUT_MS = 15_000;
const GIT_TIMEOUT_MS = 15_000;
const NO_NAMESPACE = "Loom: this token has no namespace to read rules from; pass --namespace.";
const OLD_SERVER = "Loom: this server does not have repository rules yet; it needs an update.";
const TOO_MANY_NAMESPACES = "Loom: this token writes more than 16 namespaces; pass --namespace.";
const OUT_OF_DATE_UNREAD =
  "Loom: the out-of-date check could not be read, so this plan is incomplete; nothing was written. " +
  "Run the workflow again in a few minutes.";
const writerLine = (ns) =>
  `Loom: this token can read ${ns} but not write it; declines and syncs need writer access. ` +
  `Ask its admin, or in CI give LOOM_API_KEY writer on ${ns}.`;

/** Ends the run: `lines` printed, `code` the exit status. */
class Stop extends Error {
  constructor(code, lines) {
    super(lines.join("\n"));
    this.code = code;
    this.lines = lines;
  }
}
const stop = (code, ...lines) => new Stop(code, lines);

// --- words ----------------------------------------------------------------------

const plural = (n, one, many) => (n === 1 ? one : many);
const cut = (text, max) => (text.length <= max ? text : `${text.slice(0, max - 1)}…`);
/** "1", "1 and 2", "1, 2 and 4". */
const listed = (items) => (items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} and ${items.at(-1)}`);

/** `text` as a Markdown code span that renders as written: the backtick run
 *  one longer than the longest inside, padded with a space on each side. */
export function codeSpan(text) {
  const longest = Math.max(0, ...(String(text).match(/`+/g) || []).map((run) => run.length));
  const fence = "`".repeat(longest + 1);
  return `${fence} ${text} ${fence}`;
}

const REFUSAL_WORDS = {
  not_found: (c) => `no such memory in ${c.namespaces}`,
  not_tagged_for_repo: (c) => `not tagged for ${c.slug}`,
  said_by_assistant: () => "the assistant suggested it; no person stated it",
  undecided: () => "not decided yet",
  not_active: () => "not active in Loom",
  expired: () => "expired in Loom",
  declined: (c, r) => `declined in review at this wording; say "undecline ${r.memory_id}" to offer it again`,
  sensitive: () => "holds contact or secret details",
  another_user: () => "filed under another person",
  not_text: () => "not text",
  multi_line: () => "more than one line",
  too_long: () => "over 400 characters",
  has_html_comment: () => "holds an HTML comment",
  ambiguous_prefix: (c, r) => `several memories start with ${r.memory_id}; name the full memory id`,
  id_prefix_collision: (c) =>
    `another memory tagged for ${c.slug} starts with the same 12 characters, so a marker could not tell them apart`,
  past_32_kib: (c) => `Codex reads only the first 32 KiB of ${c.target}, and this rule would land past it`,
};

/** The `x` line of one refused memory. The server's `detail` replaces the
 *  reason's words, except for a procedure, whose detail is the command. */
export function refusalLine(refusal, context) {
  const detail = String(refusal.detail || "");
  let words;
  if (refusal.reason === "procedural") {
    words = detail ? `it is a procedure; save it as a skill with \`${detail}\`` : "it is a procedure";
  } else {
    words = detail || REFUSAL_WORDS[refusal.reason]?.(context, refusal) || String(refusal.reason);
  }
  return `  x Not added ${refusal.memory_id}: ${words}.`;
}

/** The line for a plan's `reason`; "" for none. */
export function reasonLine(out, { target, slug, canonical, ci = false }) {
  const scanned = out.scanned || {};
  const count = (key) => Number(scanned[key]) || 0;
  switch (out.reason) {
    case "no_namespace":
      return NO_NAMESPACE;
    case "not_readable": {
      const ns = out.refused_namespace;
      return ci
        ? `Loom: LOOM_API_KEY cannot read ${ns}; give it writer on ${ns}, which the workflow needs to plan and to record declines.`
        : `Loom: this token cannot read ${ns}; ask its admin for viewer access.`;
    }
    case "no_repo_tagged_memories":
      return (
        `Loom: 0 memories in ${(scanned.namespaces || []).join(", ")} are tagged for ${canonical} (${out.repo}). ` +
        "If your team's sessions run in this repository, check that their remote matches."
      );
    case "none_eligible": {
      const tagged = count("repo_tagged");
      const parts = [
        [count("said_by_assistant"), "were the assistant's ideas"],
        [count("undecided"), "undecided"],
        [count("declined"), "declined in review"],
        [count("other"), "for other reasons"],
      ]
        .filter(([n]) => n > 0)
        .map(([n, words]) => `${n} ${words}`);
      const none = count("other") > 0 ? "none can become a rule here" : "none is a decided rule a person stated";
      const why = parts.length ? ` (${parts.join(", ")})` : "";
      const waiting = count("waiting_review") > 0 ? ` ${count("waiting_review")} more wait for review.` : "";
      const are = plural(tagged, "memory is", "memories are");
      return `Loom: ${tagged} ${are} tagged for ${slug}; ${none}${why}.${waiting}`;
    }
    case "no_room":
      return `Loom: nothing added to ${target}; Codex reads only its first 32 KiB, and the next rule would land past it.`;
    case "only_close": {
      const n = (out.close || []).length;
      return `Loom: nothing added to ${target}; ${n} ${plural(n, "rule is", "rules are")} close to lines already there (see ? below).`;
    }
    case "all_stated": {
      const k = count("marked") + count("already_stated");
      return `Loom: nothing new for ${target}; ${k} ${plural(k, "rule", "rules")} from Loom ${plural(k, "is", "are")} already in it.`;
    }
    default:
      return "";
  }
}

// --- the plan's entries ------------------------------------------------------------

const list = (value) => (Array.isArray(value) ? value : []);

/** The plan's numbered lines in print order: added (+), applied rewrites
 *  (~), applied removals (-) and close matches (?). */
export function planEntries(out) {
  return [
    ...list(out.added).map((line) => ({ op: "+", line })),
    ...list(out.updated)
      .filter((line) => line.applied !== false)
      .map((line) => ({ op: "~", line })),
    ...list(out.removed)
      .filter((line) => line.applied !== false)
      .map((line) => ({ op: "-", line })),
    ...list(out.close).map((line) => ({ op: "?", line })),
  ];
}

/** What savePlan keeps of each entry: `old` is the real line before the
 *  plan, and `at` where a removed line goes back. */
function savedEntries(entries, current, edits) {
  const lines = textLines(current);
  return entries.map(({ op, line }) => {
    const saved = {
      op,
      marker: line.marker,
      memory_id: line.memory_id,
      namespace: line.namespace,
      text: cut(String(line.text || ""), 60),
      line: line.line,
    };
    if (op === "~" || op === "-") saved.old = lines[line.line - 1] ?? "";
    if (op === "-") saved.at = newLineOf(edits, line.line);
    return saved;
  });
}

/** Where a line is: `path:line`, or `path` for one known only from the default branch. */
const place = (line) => (line.line ? `${line.path}:${line.line}` : line.path);

/** The plan as the person reads it (`--format text`). `numbers[i]` is the
 *  number of `planEntries(out)[i]`; none with `dryRun`. `written`: the
 *  target now holds the edits. */
export function renderPlan(
  out,
  { target, slug, canonical, ci = false, numbers = [], dryRun = false, written, localMd },
) {
  const entries = planEntries(out);
  const num = (i) => (dryRun ? "" : String(numbers[i] ?? ""));
  const lead = (i) => `  ${num(i) ? `${num(i)} ` : ""}`;
  const firstOf = (op) => num(entries.findIndex((entry) => entry.op === op));
  const applied = (key) => list(out[key]).filter((line) => line.applied !== false).length;
  const edits = list(out.edits);
  const lines = [];

  const added = list(out.added).length;
  const nothingWritten = dryRun ? "; nothing was written." : ". Nothing is committed.";
  if (added) {
    const verb = dryRun ? "would add" : "added";
    lines.push(`Loom ${verb} ${added} ${plural(added, "rule", "rules")} to ${target} (${slug})${nothingWritten}`);
  } else if (edits.length) {
    const parts = [
      [applied("updated"), "rewritten"],
      [applied("removed"), "removed"],
      [applied("already_stated"), "marked"],
    ]
      .filter(([n]) => n > 0)
      .map(([n, words]) => `${n} ${words}`);
    const verb = dryRun ? "would change" : "changed";
    lines.push(`Loom ${verb} ${target} (${slug}): ${parts.join(", ")}${nothingWritten}`);
  } else {
    lines.push(reasonLine(out, { target, slug, canonical, ci }) || `Loom: nothing to change in ${target}.`);
  }

  const context = { namespaces: list(out.scanned?.namespaces).join(", "), slug, target };
  for (const refusal of list(out.refused)) lines.push(refusalLine(refusal, context));

  entries.forEach(({ op, line }, i) => {
    if (op !== "+") return;
    const notes = [];
    if (!line.own_namespace && line.namespace) notes.push(`from team namespace ${line.namespace}`);
    if (line.also_in) notes.push(`also in ${line.also_in}`);
    lines.push(`${lead(i)}+ ${line.text}${notes.length ? ` (${notes.join("; ")})` : ""}`);
  });
  entries.forEach(({ op, line }, i) => {
    if (op === "~") lines.push(`${lead(i)}~ Line ${line.line} rewritten: that memory changed since it was added.`);
  });
  for (const line of list(out.updated).filter((entry) => entry.applied === false)) {
    lines.push(`  ~ ${place(line)}: that memory changed; update the line by hand.`);
  }
  entries.forEach(({ op, line }, i) => {
    if (op === "-") lines.push(`${lead(i)}- Line ${line.line} removed: ${line.reason}.`);
  });
  for (const line of list(out.removed).filter((entry) => entry.applied === false)) {
    lines.push(`  - ${place(line)}: ${line.reason}; remove the line by hand.`);
  }
  for (const line of list(out.already_stated)) {
    if (!line.line) lines.push(`  = Already in ${line.path} on the default branch.`);
    else if (line.applied === false) {
      lines.push(
        `  = Already in ${place(line)}, "${cut(line.text, 60)}"; add <!-- ${line.marker} --> to that line by hand.`,
      );
    } else {
      lines.push(
        `  = Already in ${place(line)}, "${cut(line.text, 60)}": marked, so Loom stops repeating it once merged.`,
      );
    }
  }
  entries.forEach(({ op, line }, i) => {
    if (op !== "?") return;
    const ask = num(i) ? ` Same rule, or a conflict? Say "add ${num(i)} anyway".` : " Same rule, or a conflict?";
    lines.push(
      `${lead(i)}? Skipped "${cut(line.text, 40)}": close to ${place(line)} "${cut(line.line_text, 40)}".${ask}`,
    );
  });
  const privateRules = entries
    .map((entry, i) => [entry, i])
    .filter(([e]) => "+~".includes(e.op) && e.line.own_namespace);
  if (privateRules.length) {
    const n = privateRules.length;
    const numbered = !dryRun && numbers.length > 0;
    const who = numbered
      ? `${plural(n, "Rule", "Rules")} ${listed(privateRules.map(([, i]) => num(i)))} ${plural(n, "comes", "come")}`
      : `${n} ${plural(n, "rule comes", "rules come")}`;
    lines.push(
      `  ! ${who} from your private namespace; anyone who reads the repository will see ${plural(n, "it", "them")}.`,
    );
  }

  lines.push(...list(out.unavailable));
  const scanned = out.scanned || {};
  if (scanned.truncated) {
    lines.push(`Loom looked at the top ${scanned.looked_at} memories; run it again after merging for more.`);
  }
  if (scanned.more_ready > 0) {
    lines.push(
      `${scanned.more_ready} more ${plural(scanned.more_ready, "is", "are")} ready; run it again, or pass --limit.`,
    );
  }
  if (written) {
    lines.push(
      `${target} is now ${out.lines_after} lines. Review with \`git diff ${target}\`; commit on a branch when you're happy.`,
    );
  }
  const notes = list(out.notes);
  if (notes.includes("over_200_lines")) lines.push("Claude Code suggests keeping it under 200 lines.");
  if (notes.includes("over_32_kib")) lines.push("Codex reads only the first 32 KiB; the Loom section is at the end.");
  if (notes.includes("cut_at_32_kib") && out.reason !== "no_room") {
    lines.push(`Codex reads only the first 32 KiB of ${target}; more rules did not fit.`);
  }
  if (written && localMd) lines.push("CLAUDE.local.md exists, so Claude Code skips AGENTS.md here.");
  const hints = [];
  if (firstOf("~")) hints.push(`"decline ${firstOf("~")}" to refuse a rewrite`);
  if (firstOf("-")) hints.push(`"keep ${firstOf("-")}" to keep a removed line`);
  if (hints.length) lines.push(`Say ${hints.join(", or ")}.`);
  if (firstOf("+")) {
    lines.push(
      `To drop a rule for good, say "decline ${firstOf("+")}"; Loom removes it from ${target}. If you close the PR instead, say so.`,
    );
  }
  return `${lines.join("\n")}\n`;
}

/** The rules PR's body (`--format pr-body`): the changes in this PR only,
 *  with no namespace, actor or email. */
export function renderPrBody(out, { target }) {
  const lines = [`Rules from Loom for ${target}. Loom never commits to the default branch; review each line.`, ""];
  for (const line of list(out.added)) {
    const days = `served on ${line.served_days} of the last 14 days`;
    lines.push(`- Add, marker \`${line.marker}\`, ${days}: ${codeSpan(line.text)}`);
  }
  for (const line of list(out.updated).filter((entry) => entry.applied !== false)) {
    const why = "(that memory changed since it was added)";
    lines.push(`- Rewrite line ${line.line}, marker \`${line.marker}\` ${why}: ${codeSpan(line.text)}`);
  }
  for (const line of list(out.removed).filter((entry) => entry.applied !== false)) {
    lines.push(`- Remove line ${line.line}: ${line.reason}.`);
  }
  for (const line of list(out.already_stated).filter((entry) => entry.applied !== false && entry.line)) {
    lines.push(`- Already in ${target}:${line.line}: marked.`);
  }
  lines.push(
    "",
    "To drop a rule for good, delete it in this PR or close the PR. To keep a line Loom wants to remove, " +
      "restore it here or close the PR. Loom will not propose either again unless the memory changes.",
    "",
    "To see where a rule came from, paste its marker into the Memories search of your Loom dashboard.",
  );
  return `${lines.join("\n")}\n`;
}

// --- arguments ----------------------------------------------------------------------

const VALUE_FLAGS = { "--memory": "memory", "--namespace": "namespace" };
const ONE_VALUE_FLAGS = {
  "--limit": "limit",
  "--target": "target",
  "--format": "format",
  "--ref": "ref",
  "--branch": "branch",
};
const BOOLEAN_FLAGS = {
  "--ci": "ci",
  "--dry-run": "dryRun",
  "--all-commits": "allCommits",
  "--declines-only": "declinesOnly",
};

/** {cmd, args, memory, namespace, limit, target, format, ref, branch, ci,
 *  dryRun, allCommits, declinesOnly}. Throws Stop(2) for an unknown option
 *  or one without its value. */
export function parseArgs(argv) {
  const out = { cmd: argv[0] || "", args: [], memory: [], namespace: [], format: "text" };
  for (let i = 1; i < argv.length; i++) {
    const arg = argv[i];
    const many = VALUE_FLAGS[arg];
    const one = ONE_VALUE_FLAGS[arg];
    if (BOOLEAN_FLAGS[arg]) out[BOOLEAN_FLAGS[arg]] = true;
    else if (many || one) {
      const value = argv[++i];
      if (value === undefined || value === "") throw stop(2, `Loom: ${arg} needs a value.`);
      if (many) out[many].push(value);
      else out[one] = value;
    } else if (arg.startsWith("--")) throw stop(2, `Loom: unknown option ${arg}.`);
    else out.args.push(arg);
  }
  return out;
}

// --- shared steps ---------------------------------------------------------------------

/** {root, scope}: the checkout and its scope; Stop(2) without a remote that names a repository. */
function checkout() {
  const root = gitToplevel(process.cwd());
  if (!root) throw stop(2, "Loom: run this inside a git checkout.");
  const scope = resolveScope(process.cwd());
  if (!scope.repo) {
    throw stop(2, "Loom: this checkout has no git remote that names a repository; Loom files rules per repository.");
  }
  return { root, scope };
}

/** The client the file is for. In the agent's shell no hook event names it:
 *  Codex's plugin ships a fixed MCP entry, Claude Code's does not. */
const pickClient = (args) => (!args.ci && entryIsFixed() ? "codex" : "claude-code");

/** The repository-relative file a plan edits, its links resolved. */
async function pickTarget(root, args) {
  const named = args.target || (args.ci && process.env.LOOM_TARGET) || targetFile(root, pickClient(args));
  const resolved = await resolveTarget(root, named);
  if (resolved.outside) throw stop(2, `Loom: ${named} links outside the repository; pass --target.`);
  if (!isLoadedFile(resolved.path)) {
    throw stop(2, `Loom: ${resolved.path} is not a file Claude Code or Codex loads; pass --target.`);
  }
  return resolved.path;
}

/** What every call sends as its namespaces; Stop(2) with none (an empty
 *  LOOM_NAMESPACES under --ci). */
function namespacesFor(scope, root, args) {
  const ns = checkoutNamespaces(scope, root, { named: args.namespace, ci: args.ci });
  if (!ns.namespaces.length || !ns.namespaces[0]) throw stop(2, NO_NAMESPACE);
  return ns;
}

function requireToken() {
  if (!resolveToken()) throw stop(2, "Loom: no Loom token found; run the loom-status skill.");
}

/** The server's answer to `op`, or Stop: 2 for an unknown op or a refused
 *  request, 1 for no answer or any other status. */
async function call(op, body, timeoutMs) {
  const res = await postBoundedResult(op, body, { timeoutMs });
  if (res.status === 200 && res.body && typeof res.body === "object") return res.body;
  if (res.status === 404) throw stop(2, OLD_SERVER);
  if (!res.status) throw stop(1, "Loom: the server did not answer; run the loom-status skill.");
  const message = res.body?.error?.message || res.body?.detail;
  const why = typeof message === "string" && message ? `: ${cut(message, 300)}` : ".";
  throw stop(res.status === 400 || res.status === 422 ? 2 : 1, `Loom: the server answered HTTP ${res.status}${why}`);
}

/** Stop(2) with the line for a sync answer's `reason`, then `after`. */
function syncReasonStop(body, ...after) {
  const line = {
    no_namespace: NO_NAMESPACE,
    not_writable: writerLine(body.refused_namespace),
    too_many_namespaces: TOO_MANY_NAMESPACES,
  }[body.reason];
  return stop(2, line || `Loom: the server refused the request (${body.reason}).`, ...after);
}

/** Write `text` to `file` through a temp file in its folder and a rename,
 *  keeping the file's mode. `file` is already resolved: a rename onto a link
 *  would replace the link. */
function writeAtomic(file, text) {
  const temp = join(dirname(file), `.${basename(file)}.loom-${process.pid}.tmp`);
  try {
    mkdirSync(dirname(file), { recursive: true });
    const mode = existsSync(file) ? statSync(file).mode & 0o777 : null;
    writeFileSync(temp, text);
    if (mode !== null) chmodSync(temp, mode);
    renameSync(temp, file);
  } catch (error) {
    rmSync(temp, { force: true });
    throw stop(1, `Loom: could not write ${file}: ${error.message}`);
  }
}

/** The real text of the target, "" for a missing file; Stop(3) for a file
 *  Loom will not edit. */
function targetText(root, target) {
  const read = readFileText(join(root, target));
  if (read.why === "too_large") throw stop(3, `Loom: ${target} is over 256 KB; Loom will not edit it.`);
  if (read.why === "not_utf8") throw stop(3, `Loom: ${target} is not UTF-8 text; Loom will not edit it.`);
  return { text: read.text ?? "", exists: read.text !== undefined };
}

// --- plan -----------------------------------------------------------------------------

/** --memory values: a number of the saved plan names its `?` entry's memory. */
function namedMemories(args, saved, target) {
  return args.memory.map((value) => {
    if (!/^\d{1,4}$/.test(value)) return value;
    const entry = saved?.target === target ? saved.entries[String(Number(value))] : null;
    if (entry?.op !== "?") {
      throw stop(2, `Loom: ${value} is not a skipped rule of the last plan of ${target}; run the plan again.`);
    }
    return entry.memory_id;
  });
}

/** The plan request for `target`, checked before it is sent: the files go
 *  through redactSecrets, and a target Loom will not edit stops here. */
async function planBody(root, scope, target, args) {
  const { files, skipped, keyBlock } = await redactedRootFiles(root, target);
  if (keyBlock) throw stop(3, `Loom: ${target} holds a private key block; Loom will not edit it.`);
  // A target over 256 KiB or not UTF-8 was not sent: stop with its own line.
  if (skipped.some((file) => file.path === target)) targetText(root, target);
  const ns = namespacesFor(scope, root, args);
  const limit = args.limit === undefined ? undefined : Number(args.limit);
  if (limit !== undefined && !(Number.isInteger(limit) && limit >= 1 && limit <= 20)) {
    throw stop(2, "Loom: --limit takes a number from 1 to 20.");
  }
  if (!["text", "pr-body", "json"].includes(args.format)) throw stop(2, "Loom: --format is text, pr-body or json.");
  return {
    org: scope.org,
    ...ns,
    repo: `repo:${scope.repo.id}`,
    files,
    target_path: target,
    client: pickClient(args),
    memory_ids: namedMemories(args, readSavedPlan(scope.repo.id, root), target),
    ...(limit ? { limit } : {}),
    // When this repository's session-start offer last printed, so the ledger
    // can tell a plan that followed it. CI is never offered anything.
    offer_shown_at: args.ci ? 0 : offerShownAt(scope.repo.id),
  };
}

async function plan(args) {
  const { root, scope } = checkout();
  const target = await pickTarget(root, args);
  const body = await planBody(root, scope, target, args);
  requireToken();
  const out = await call("memory.instructions_plan", body, PLAN_TIMEOUT_MS);
  const words = { target, slug: scope.repo.slug, canonical: scope.repo.canonical, ci: args.ci };
  if (out.reason === "no_namespace" || out.reason === "not_readable") throw stop(2, reasonLine(out, words));
  // The plan left out a namespace's rules: in CI it would cut an open rules PR down
  // or close it, so nothing is written there. A local plan goes on and says so.
  if (args.ci && list(out.notes).includes("out_of_date_unread")) {
    throw stop(1, ...list(out.unavailable), OUT_OF_DATE_UNREAD);
  }

  const edits = list(out.edits);
  const current = targetText(root, target);
  const written = edits.length && !args.dryRun ? applyPlan(root, target, out, edits, current) : null;
  let numbers = [];
  if (!args.dryRun && !args.ci && args.format === "text") {
    numbers = savePlan(scope.repo.id, root, {
      target,
      beforeSha256: sha256(current.text),
      afterSha256: sha256(written ?? current.text),
      entries: savedEntries(planEntries(out), current.text, edits),
      edits,
    }).map((entry) => entry.n);
    try {
      setOfferState(scope.repo.id, { unanswered: 0, last: Date.now(), pending: null });
    } catch {
      /* the offer state is a courtesy: a plan never fails on it */
    }
  }
  if (args.format === "json") return void process.stdout.write(`${JSON.stringify(out)}\n`);
  if (args.format === "pr-body") return void process.stdout.write(renderPrBody(out, { target }));
  const localMd = target === "AGENTS.md" && existsSync(join(root, "CLAUDE.local.md"));
  const shown = { ...words, numbers, dryRun: args.dryRun, written: written !== null, localMd };
  process.stdout.write(renderPlan(out, shown));
}

/** Apply the plan's edits to `current`, the real text of the target, after
 *  checking that it is still the text the plan read and that this applier
 *  gives the server's text; returns the text written. Stop(3) otherwise, and
 *  nothing is written then. */
function applyPlan(root, target, out, edits, current) {
  const sent = redactSecrets(current.text);
  const unchanged = out.base_sha256 === "" ? !current.exists : current.exists && sha256(sent) === out.base_sha256;
  if (!unchanged) throw stop(3, `Loom: ${target} changed while Loom planned; nothing was written. Run it again.`);
  const real = applyEdits(current.text, edits);
  if (real === null || applyEdits(sent, edits) !== out.new_text) {
    throw stop(3, `Loom: could not apply the edits to ${target} exactly; nothing was written. Please report this.`);
  }
  writeAtomic(join(root, target), real);
  return real;
}

// --- decline, keep, undecline -----------------------------------------------------------

const NUMBER = /^\d{1,4}$/;
const id12Of = (value) =>
  MARKER_NAME.test(value) ? value.slice(5, 17) : String(value).replace(/-/g, "").toLowerCase().slice(0, 12);

/** One argument of decline, keep or undecline, checked before any request:
 *  {arg, entry?} (entry for a number of the saved plan). */
function resolveChange(cmd, arg, saved, target) {
  if (NUMBER.test(arg)) {
    const entry = saved?.target === target ? saved.entries[String(Number(arg))] : null;
    if (!entry) throw stop(2, `Loom: no rule ${arg} in the last plan of ${target}; run the plan again.`);
    if (cmd === "decline" && entry.op === "-")
      throw stop(2, `Loom: ${arg} is a removal; say "keep ${arg}" to keep the line.`);
    if (cmd === "decline" && entry.op === "?") throw stop(2, `Loom: rule ${arg} was not added; nothing to decline.`);
    if (cmd === "keep" && entry.op !== "-")
      throw stop(2, `Loom: ${arg} is not a removal of the last plan; nothing to keep.`);
    return { arg, entry };
  }
  if (cmd === "keep") throw stop(2, `Loom: ${arg} is not a removal of the last plan; nothing to keep.`);
  if (MARKER_NAME.test(arg)) return { arg };
  if (cmd === "undecline" && /^[0-9a-f]{12}$/.test(id12Of(arg))) return { arg };
  throw stop(2, `Loom: ${arg} is not a rule number or a loom: marker.`);
}

async function changeRules(cmd, args) {
  if (!args.args.length)
    throw stop(2, `Loom: name the rules to ${cmd}: a number from the last plan, or a loom: marker.`);
  const { root, scope } = checkout();
  const target = await pickTarget(root, args);
  const saved = readSavedPlan(scope.repo.id, root);
  const changes = args.args.map((arg) => resolveChange(cmd, arg, saved, target));
  const checkoutNs = changes.some((change) => !change.entry) ? namespacesFor(scope, root, args) : null;
  requireToken();
  for (const change of changes) {
    const ns = change.entry ? entryNamespaces(change.entry) : checkoutNs;
    process.stdout.write(await changeOne(cmd, change, { root, scope, target, ns }));
  }
}

/** Send one decline, keep or undecline; edit the target only after the
 *  server recorded it (a 200 with no reason and nothing unmatched). */
async function changeOne(cmd, { arg, entry }, { root, scope, target, ns }) {
  const field = { decline: "declined", keep: "kept", undecline: "undeclined" }[cmd];
  const marker = entry ? entry.marker : arg;
  const value = cmd === "undecline" ? id12Of(entry ? entry.memory_id || entry.marker : arg) : { marker };
  const body = { org: scope.org, repo: `repo:${scope.repo.id}`, repo_name: scope.repo.slug, [field]: [value], ...ns };
  const res = await call("memory.instructions_sync", body, CALL_TIMEOUT_MS);
  const unchanged = `Loom: nothing was recorded and ${target} was not changed.`;
  if (res.reason) throw syncReasonStop(res, unchanged);
  if (cmd === "undecline") {
    const name = entry ? `rule ${arg} ("${entry.text}")` : arg;
    if (Number(res.undeclined) > 0) return `Loom: ${name} can be offered again; run the plan to add it.\n`;
    // A number names one memory: nothing matched in its namespace means nothing to undo there.
    if (entry) return `Loom: rule ${arg} is not declined in ${entry.namespace}; nothing to undo.\n`;
    if (!Number(res.unmatched)) return `Loom: ${arg} is not declined; nothing to undo.\n`;
  }
  if (Number(res.unmatched) > 0) {
    if (entry) throw stop(1, `Loom: rule ${arg} no longer matches one active memory in ${entry.namespace}.`, unchanged);
    const unwritable = list(res.unwritable_namespaces);
    if (unwritable.length) throw stop(2, writerLine(unwritable[0]), unchanged);
    const tried = [...ns.namespaces, ...ns.optional_namespaces].join(", ");
    throw stop(
      2,
      `Loom: no rule this token can change matches ${arg} in ${tried}; for a team namespace, pass --namespace <ns> (writer access needed).`,
      unchanged,
    );
  }
  if (!entry) return `Loom: ${arg} is declined; Loom will not offer it again unless the memory changes.\n`;

  const { text, exists } = targetText(root, target);
  const at = exists ? lineWithMarker(text, entry.marker) : 0;
  const repoId = scope.repo.id;
  /** Write the target and keep the saved plan's hash and removed lines in step. */
  const edit = (edits, moved) => {
    const after = applyEdits(text, edits);
    writeAtomic(join(root, target), after);
    noteTargetEdited(repoId, root, text, after, moved);
  };
  if (cmd === "decline" && entry.op === "+") {
    if (at) edit([{ op: "remove", line: at }], { removedLine: at });
    return `Loom: rule ${arg} ("${entry.text}") is declined and removed from ${target}; say "undecline ${arg}" to undo.\n`;
  }
  if (cmd === "decline") {
    if (at) edit([{ op: "replace", line: at, lines: [entry.old] }]);
    return (
      `Loom: the rewrite of line ${entry.line} ("${entry.text}") is declined and the old line is back in ${target}; ` +
      `say "undecline ${arg}" to undo.\n`
    );
  }
  // keep: put the removed line back where it stood, unless the file moved on.
  // An earlier change of this run may have moved the line and the plan's hash on.
  const saved = readSavedPlan(repoId, root);
  const n = String(Number(arg));
  const back = !at && sha256(text) === saved?.after_sha256;
  if (back) edit([{ op: "insert", line: saved.entries[n]?.at ?? entry.at, lines: [entry.old] }], { keptNumber: n });
  if (at || back) {
    return `Loom: line ${arg} ("${entry.text}") is back in ${target} and kept; Loom will not propose removing it again unless the memory changes.\n`;
  }
  return `Loom: line ${arg} ("${entry.text}") is kept; ${target} changed since the plan, so put the line back with git checkout -p ${target}.\n`;
}

// --- review and foreign-commits ------------------------------------------------------------

/** A ref given on the command line; one that starts with "-" would be read as an option. */
function refArg(value, what) {
  if (!value) throw stop(2, `Loom: name the ${what}.`);
  if (value.startsWith("-")) throw stop(2, `Loom: ${value} is not a ref.`);
  return value;
}

async function gitOrStop(args, root, what) {
  const run = await gitRun(args, root, { timeoutMs: GIT_TIMEOUT_MS, maxBuffer: 64 << 20 });
  if (run.failed || run.code !== 0) throw stop(1, `Loom: git could not read ${what}.`);
  return run.stdout;
}

// One record per commit: sha, parents, author email, committer email, the
// Loom-Instructions trailers, tree; the patch (if asked) follows the last NUL.
const COMMIT_FORMAT =
  "--format=%x1e%H%x00%P%x00%ae%x00%ce%x00%(trailers:key=Loom-Instructions,separator=%x2c)%x00%T%x00";

function parseCommits(out) {
  return out
    .split("\x1e")
    .slice(1)
    .map((record) => {
      const [sha, parents, authorEmail, committerEmail, trailers, tree, patch = ""] = record.split("\0");
      return { sha, parents: parents.split(" ").filter(Boolean), authorEmail, committerEmail, trailers, tree, patch };
    });
}

/** {added, removed}: the markers on added and removed lines of `patch`
 *  (a `git log -p --unified=0`), hunk lines only. */
export function patchMarkers(patch) {
  const added = new Set();
  const removed = new Set();
  let inHunk = false;
  for (const line of patch.split("\n")) {
    if (line.startsWith("diff --git ")) inHunk = false;
    else if (line.startsWith("@@")) inHunk = true;
    else if (inHunk && line[0] === "+") for (const marker of markersIn(line)) added.add(marker);
    else if (inHunk && line[0] === "-") for (const marker of markersIn(line)) removed.add(marker);
  }
  return { added, removed };
}

/** {declined, kept}: what a person decided about the Loom commits of
 *  base..tip, read from the trees: a marker Loom added that `end` lacks is
 *  declined, one Loom removed that `end` holds is kept. A rewrite (one memory
 *  removed and added) is never kept. `allCommits` counts every commit. */
export async function reviewMarkers(root, def, tip, end, { allCommits = false } = {}) {
  const base = (await gitOrStop(["merge-base", def, tip], root, `${def} and ${tip}`)).trim();
  const log = await gitOrStop(
    [
      "log",
      "--no-merges",
      "--no-color",
      "--no-ext-diff",
      "-p",
      "--unified=0",
      COMMIT_FORMAT,
      `${base}..${tip}`,
      "--",
      ...PATHSPECS,
    ],
    root,
    tip,
  );
  const added = new Set();
  const removed = new Set();
  for (const commit of parseCommits(log)) {
    if (!allCommits && !isLoomCommit(commit)) continue;
    const markers = patchMarkers(commit.patch);
    for (const marker of markers.added) added.add(marker);
    for (const marker of markers.removed) removed.add(marker);
  }
  const addedIds = new Set([...added].map((marker) => marker.slice(5, 17)));
  for (const marker of removed) if (addedIds.has(marker.slice(5, 17))) removed.delete(marker);
  const found = await markersAt(root, end, { withLoadedBy: false });
  if (found.why === "too_many") throw stop(1, `Loom: ${end} has more than 2,000 Loom markers; nothing was sent.`);
  if (!found.ok) throw stop(1, `Loom: git could not read ${end}; nothing was sent.`);
  const atEnd = new Set(found.markers.map((entry) => entry.marker));
  return {
    declined: [...added].filter((marker) => !atEnd.has(marker)),
    kept: [...removed].filter((marker) => atEnd.has(marker)),
  };
}

/** Send what a review found; {declined, kept, unmatched} sent and answered. */
async function sendReview(scope, ns, { declined, kept }) {
  if (!declined.length && !kept.length) return { declined: 0, kept: 0, unmatched: 0 };
  // ponytail: one call, the server's 200 markers per list; a rules PR adds at most 20 a plan.
  const body = {
    org: scope.org,
    repo: `repo:${scope.repo.id}`,
    repo_name: scope.repo.slug,
    declined: declined.map((marker) => ({ marker })),
    kept: kept.map((marker) => ({ marker })),
    ...ns,
  };
  const res = await call("memory.instructions_sync", body, CALL_TIMEOUT_MS);
  if (res.reason) throw syncReasonStop(res);
  return { declined: declined.length, kept: kept.length, unmatched: Number(res.unmatched) || 0 };
}

async function review(args) {
  const [def, tip, end] = [args.args[0], args.args[1], args.args[2]].map((ref, i) =>
    refArg(ref, ["default-branch ref", "Loom branch tip", "end ref"][i]),
  );
  const { root, scope } = checkout();
  const ns = namespacesFor(scope, root, args);
  requireToken();
  const found = await reviewMarkers(root, def, tip, end, { allCommits: args.allCommits });
  if (args.declinesOnly) found.kept = [];
  const sent = await sendReview(scope, ns, found);
  process.stdout.write(`Loom: ${sent.declined} declined, ${sent.kept} kept, ${sent.unmatched} unmatched.\n`);
}

async function declineBranch(args) {
  if (args.ci) throw stop(2, "Loom: decline --branch runs in a checkout, not in CI; nothing was declined.");
  const name = refArg(args.branch, "branch");
  const { root, scope } = checkout();
  const def = await defaultRef(root, scope.repo.id);
  if (!def) throw stop(2, `Loom: no remote of this checkout is ${scope.repo.slug}; nothing was declined.`);
  const tip = await gitRun(["rev-parse", "--verify", "-q", `${name}^{commit}`], root, { timeoutMs: GIT_TIMEOUT_MS });
  if (tip.failed || tip.code !== 0) {
    throw stop(2, `Loom: no branch ${name} in this checkout; say "decline" with the rule numbers instead.`);
  }
  const ns = namespacesFor(scope, root, { ...args, ci: false });
  requireToken();
  const found = await reviewMarkers(root, def, tip.stdout.trim(), def, { allCommits: true });
  if (!found.declined.length) {
    return void process.stdout.write(
      `Loom: ${name} adds no Loom rule that ${shortRef(def)} lacks; nothing to decline.\n`,
    );
  }
  const sent = await sendReview(scope, ns, { declined: found.declined, kept: [] });
  const done = sent.declined - sent.unmatched;
  let line = `Loom: ${done} ${plural(done, "rule", "rules")} from ${name} ${plural(done, "is", "are")} declined; Loom will not offer them again unless a memory changes.`;
  if (sent.unmatched)
    line += ` ${sent.unmatched} ${plural(sent.unmatched, "is not a rule", "are not rules")} Loom can decline from this token.`;
  process.stdout.write(`${line}\n`);
}

/** The person's commits of merge-base..tip: one Loom did not write, or a
 *  merge other than an automatic one of its two parents. */
async function foreignCommits(args) {
  const def = refArg(args.args[0], "default-branch ref");
  const tip = refArg(args.args[1], "branch tip");
  const root = gitToplevel(process.cwd());
  if (!root) throw stop(2, "Loom: run this inside a git checkout.");
  const base = (await gitOrStop(["merge-base", def, tip], root, `${def} and ${tip}`)).trim();
  const commits = parseCommits(await gitOrStop(["log", COMMIT_FORMAT, `${base}..${tip}`], root, tip));
  for (const commit of commits) {
    if (await isPersons(root, commit)) process.stdout.write(`${commit.sha}\n`);
  }
}

async function isPersons(root, commit) {
  if (commit.parents.length < 2) return !isLoomCommit(commit);
  if (commit.parents.length > 2) return true;
  // What GitHub's "Update branch" makes: git's own merge of the two parents, tree for tree.
  const merged = await gitRun(["merge-tree", "--write-tree", ...commit.parents], root, { timeoutMs: GIT_TIMEOUT_MS });
  return merged.failed || merged.code !== 0 || merged.stdout.split("\n")[0] !== commit.tree;
}

// --- sync, target, offer ----------------------------------------------------------------------

async function sync(args) {
  const ref = args.ref === undefined ? "" : refArg(args.ref, "ref");
  const { root, scope } = checkout();
  const ns = namespacesFor(scope, root, args);
  requireToken();
  const result = await syncFromDefaultBranch(scope, root, { ref, force: true, ns, timeoutMs: CALL_TIMEOUT_MS });
  if (result.skipped === "no_remote") {
    throw stop(2, `Loom: no remote of this checkout is ${scope.repo.slug}; nothing to sync.`);
  }
  const at = shortRef(result.ref);
  if (result.skipped === "too_many") {
    throw stop(
      1,
      `Loom: ${scope.repo.slug} has more than 2,000 Loom markers, or markers in more than 500 folders, on ${at}; the sync was skipped.`,
    );
  }
  if (result.skipped) throw stop(1, `Loom: git could not read ${at}; the sync was skipped.`);
  const { outcome, body } = result;
  if (outcome.why === "old_server") throw stop(2, OLD_SERVER);
  if (outcome.why === "unreachable") throw stop(1, "Loom: the server did not answer; run the loom-status skill.");
  if (outcome.why.startsWith("http_")) throw stop(1, `Loom: the server answered HTTP ${outcome.why.slice(5)}.`);
  if (!outcome.ok) throw syncReasonStop(body);
  const sent = result.markers;
  const lines = [
    `Loom: synced ${sent} ${plural(sent, "marker", "markers")} from ${at} at ${result.commit.slice(0, 12)}: ` +
      `${Number(body.present) || 0} recorded as present, ${Number(body.unmatched) || 0} unmatched.`,
  ];
  const partial = syncGapLine(outcome);
  if (partial) lines.push(partial);
  process.stdout.write(`${lines.join("\n")}\n`);
}

async function printTarget(args) {
  const root = gitToplevel(process.cwd());
  if (!root) throw stop(2, "Loom: run this inside a git checkout.");
  process.stdout.write(`${await pickTarget(root, args)}\n`);
}

function offer(args) {
  const choice = args.args[0];
  if (choice !== "on" && choice !== "off") throw stop(2, "Loom: say offer on or offer off.");
  const { scope } = checkout();
  setOfferState(scope.repo.id, { off: choice === "off" });
  const slug = scope.repo.slug;
  process.stdout.write(
    choice === "off"
      ? `Loom will not suggest rules for ${slug} again; say "offer on" to undo.\n`
      : `Loom will suggest rules for ${slug} again; say "offer off" to stop.\n`,
  );
}

/** SessionStart's detached offer plan: the job file holds {root, client};
 *  it is read and removed first, then the count-only plan runs
 *  (lib/instructions.mjs maybeRefreshOffer). Nothing is printed: no one reads
 *  a detached process's output. */
async function offerRefresh(args) {
  const file = args.args[0];
  if (!file) throw stop(2, "Loom: name the offer job file.");
  const job = readJsonFile(file, null);
  removeFile(file);
  if (!job || typeof job.root !== "string") throw stop(2, `Loom: ${file} holds no offer job.`);
  await maybeRefreshOffer({ root: job.root, client: String(job.client || "claude-code") });
}

// --- main -------------------------------------------------------------------------------------

/** Run one command; resolves to its exit status. */
export async function run(argv) {
  try {
    const args = parseArgs(argv);
    const commands = {
      plan,
      target: printTarget,
      decline: (a) => (a.branch !== undefined ? declineBranch(a) : changeRules("decline", a)),
      keep: (a) => changeRules("keep", a),
      undecline: (a) => changeRules("undecline", a),
      review,
      "foreign-commits": foreignCommits,
      sync,
      offer,
      "offer-refresh": offerRefresh,
    };
    const command = commands[args.cmd];
    if (!command)
      throw stop(2, `Loom: unknown command ${args.cmd || "(none)"}; see the header of loom-instructions.mjs.`);
    // The skill runs this in the agent's shell, which under Claude Code's
    // plugin lacks the plugin's options: reach the server the last
    // SessionStart saved, as the hooks do. CI names its own server.
    if (!args.ci && args.cmd !== "target" && args.cmd !== "foreign-commits") {
      try {
        useHooksServer();
      } catch (error) {
        if (error instanceof EndpointError) throw stop(2, error.message);
        throw error;
      }
    }
    await command(args);
    return 0;
  } catch (error) {
    if (!(error instanceof Stop)) throw error;
    process.stdout.write(`${error.lines.join("\n")}\n`);
    return error.code;
  }
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") {
  run(process.argv.slice(2)).then(
    (code) => {
      process.exitCode = code;
    },
    (error) => {
      process.stdout.write(`loom-instructions failed: ${String(error?.message || error).slice(0, 200)}\n`);
      process.exitCode = 1;
    },
  );
}
