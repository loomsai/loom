#!/usr/bin/env node
// loom-namespace-health — the session's namespace audit, told at a Stop.
//
// Once per session, ask `namespace.audit` (one day, no samples) how the
// session's namespace is being used and, when it carries a critical finding,
// hand the agent ONE line naming the codes and /loom-optimize — as a
// block-once reason, the one channel a Stop hook has to the model. See
// lib/namespace-health.mjs for the rules.
//
//   UserPromptSubmit  → asks, and keeps the verdict in the session's state.
//                       Claude Code runs this in loom-record's detached
//                       process, so the prompt does not wait for the audit.
//                       It also reads the count of Loom's suggestions when
//                       one is due (lib/link-suggestions.mjs).
//   Stop              → tells a stored verdict once, with no call. A wiring
//                       that starts this script at Stop only (Codex, a
//                       hand-wired client) asks here, on the first Stop, as
//                       does a Stop that finds an ask older than twice the
//                       request bound with no verdict: its process died.
//
// The same Stop carries the session's one capture-review line
// (lib/capture-review.mjs): the offer of a review of the memories waiting for
// the developer's OK and of Loom's suggestions, or the line that offers to
// turn holding on or off. It goes out only at a boundary of the work and never
// beside a health line, and claims the session's one Loom question when it
// does. It needs no call but the suggestion count where no prompt read it.
//
// Fail-open everywhere: no token, no scope, server down or slower than the
// hook's bound, an audit the server refuses (a token narrowed to one user or
// session gets none), a healthy namespace, a stop this hook caused — the
// agent stops as normal and nothing is printed. LOOM_NAMESPACE_HEALTH=off
// disables the audit; the count and the capture-review line run wherever the
// memory plane does, and the count only where the offer can go out
// (`interactive`).

import {
  checkoutAt,
  envSwitch,
  planeEnabled,
  postBounded,
  readStdinJson,
  requestTimeoutMs,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { markQuestionAsked, questionAsked } from "../lib/attention.mjs";
import { entryKey, interactive, stopReviewLine } from "../lib/capture-review.mjs";
import { countAtStop, countIfDue } from "../lib/link-suggestions.mjs";
import { auditBody, decideAsk, decideAudit, healthPayload, renderHealth } from "../lib/namespace-health.mjs";
import { offView } from "../lib/session-switches.mjs";
import { readJsonFile, sessionStatePath, writeJsonFile } from "../lib/tmp-state.mjs";

const REVIEW = planeEnabled("memory");
const HEALTH = REVIEW && envSwitch("LOOM_NAMESPACE_HEALTH", true);
// The count serves only the Stop offer, which `claude -p`, CI and agent mode never get.
const COUNT = interactive();
const NO_COUNT = { waiting: 0, read_at: 0 };

/** The line for the session's namespace: "" when there is nothing to say. */
async function verdict(scopeOf, token) {
  const scope = scopeOf();
  if (!scope || !scope.namespace) return "";
  const report = await postBounded("namespace.audit", auditBody(scope), { token, serverUrl: resolveServerUrl() });
  return renderHealth(report, scope.namespace);
}

async function main() {
  if (!REVIEW) {
    scheduleExit(0);
    return;
  }
  const token = resolveToken();
  if (!token) {
    scheduleExit(0);
    return;
  }
  const payload = await readStdinJson();
  // Off the record: no audit and no count (Codex starts this hook itself).
  if (offView(payload).off) {
    scheduleExit(0);
    return;
  }
  const cp = sessionStatePath("nshealth", payload.session_id);
  // The session's scope, looked up once and only by a part that needs it: it runs git.
  const scopeOf = checkoutAt(String(payload.cwd || process.cwd())).scope;
  const counting = { sessionId: payload.session_id, scopeOf, token, serverUrl: resolveServerUrl() };

  if (process.argv[2] === "UserPromptSubmit") {
    await Promise.all([COUNT && countIfDue(counting), HEALTH && askAudit(cp, scopeOf, token)]);
    scheduleExit(0);
    return;
  }

  // A Stop fired by our own block (or another gate's) must never block again.
  if (payload.stop_hook_active) {
    scheduleExit(0);
    return;
  }
  // At once: on a Stop-only wiring's first Stop both ask, and the agent waits for this Stop.
  const [healthLine, count] = await Promise.all([
    HEALTH ? healthVerdict(scopeOf, token, cp) : "",
    COUNT ? countAtStop(counting) : NO_COUNT,
  ]);
  const reviewLine = captureReviewLine(payload, scopeOf, healthLine, count);
  scheduleExit(0);
  return healthPayload(healthLine || reviewLine);
}

/** At a prompt: ask the audit once a session and keep its verdict. */
async function askAudit(cp, scopeOf, token) {
  const decision = decideAsk(readJsonFile(cp));
  if (!decision.ask) return;
  writeJsonFile(cp, decision.state);
  const line = await verdict(scopeOf, token);
  // Read again: a Stop that found this ask overdue has asked in place and marked the session.
  writeJsonFile(cp, { ...readJsonFile(cp), line });
}

/** The audit's line at this Stop, "" for none. */
async function healthVerdict(scopeOf, token, cp) {
  const state = readJsonFile(cp);
  // Twice the bound: the copy stamps its ask, looks the checkout up, and then
  // its request alone may take the bound. A live copy is not asked over.
  const decision = decideAudit(state, 2 * requestTimeoutMs());
  if (decision.cache !== state) writeJsonFile(cp, decision.cache);
  return (decision.audit ? await verdict(scopeOf, token) : decision.line) || "";
}

/** The session's one capture-review line at this Stop, "" for none. A health
 *  line goes alone (one Loom ask a Stop), and the review line waits for a
 *  later Stop with the session's question still free. `count`: the
 *  suggestions this Stop may offer (`countAtStop`). */
function captureReviewLine(payload, scopeOf, healthLine, count) {
  return stopReviewLine({
    payload,
    // Resolved only for a session with something to offer (`stopReviewLine`).
    keyOf: () => {
      const scope = scopeOf();
      return scope && scope.namespace ? entryKey(resolveServerUrl(), scope.org, scope.namespace) : "";
    },
    healthLine: Boolean(healthLine),
    questionFree: () => !questionAsked(payload.session_id),
    claimQuestion: () => markQuestionAsked(payload.session_id),
    suggestions: count.waiting,
    suggestReadAt: count.read_at,
  });
}

runHookMain(main);
