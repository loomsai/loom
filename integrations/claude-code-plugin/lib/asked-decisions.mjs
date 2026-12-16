// The answers a person gives in the session to the agent's own questions
// (Claude Code's AskUserQuestion), recorded as team decisions: one
// `decision.record` per answered question, `answered_via: "in_session"` with
// the session's run, from which the server makes the decision the run's
// person's, made by them and for them. Every reader of the namespace sees it,
// also while the namespace records no conversation, and a user erasure leaves
// it as it leaves every team decision.
//
// The capture has its own switch (the plugin option `capture_asked_decisions`
// or LOOM_CAPTURE_ASKED_DECISIONS), runs only with the memory plane and never
// off the record. While the namespace's Record conversations switch last read
// off, or was never read, it waits until a session start told the person once
// in this scope (`askedDecisionsNotice`): the capture is sent by a detached
// copy that prints nothing, so it cannot tell them itself. Where it may send,
// the session start tells the agent so (`askedDecisionsLine`), which would
// otherwise record the same choice again.

import { noticeShown } from "./attention.mjs";
import { envSwitch, planeEnabled, redactHead } from "./loom-client.mjs";
import { readRecording } from "./recording.mjs";
import { sessionRunId } from "./run-hook.mjs";

export const CAPTURE_NOTICE_KEY = "asked-decisions-capture";
export const SCENARIO_MAX = 1000;
export const OUTCOME_MAX = 1000;
export const ALTERNATIVE_MAX = 300;
export const ALTERNATIVES_MAX = 9;
export const QUESTIONS_MAX = 4;
const REASONING_MAX = 1000;
// The decision's reasoning when the chosen option gives none.
export const CHOSEN_WHEN_ASKED = "The person chose it when asked in the session.";

/** The person's choice: on unless LOOM_CAPTURE_ASKED_DECISIONS, else the
 *  plugin option `capture_asked_decisions`, turns it off. */
export function captureAskedOn(env = process.env) {
  return envSwitch(
    "LOOM_CAPTURE_ASKED_DECISIONS",
    envSwitch("CLAUDE_PLUGIN_OPTION_CAPTURE_ASKED_DECISIONS", true, env),
    env,
  );
}

/** Whether a capture may be sent in this scope now: while the namespace's
 *  recording switch last read on, or once the notice was shown here. The
 *  switch as last cached, at any age: a stale "on" is a choice the person
 *  made, a stale "off" or none waits for the notice. Two small file reads. */
export function captureAllowed({ serverUrl, scope, tmp, durable }) {
  const on = readRecording(serverUrl, scope.org, scope.namespace, { ttlMs: Infinity, ...(tmp ? { tmp } : {}) });
  if (on === true) return true;
  const where = { scopeKey: `${serverUrl}|${scope.org}|${scope.namespace}`, ...(durable ? { durable } : {}) };
  return noticeShown(CAPTURE_NOTICE_KEY, 1, where);
}

/** Whether this session's after-tool reports can carry the capture: only
 *  where the host asks questions in the session (Claude Code), with the
 *  capture, the memory plane and the run ledger on (the capture rides the
 *  ledger's after-tool report). */
const captureRuns = ({ client, memory, ledger, env }) =>
  client === "claude-code" && memory && ledger && captureAskedOn(env);

/** The session start's once notice that answers given in the session become
 *  decisions every reader of the namespace sees, or null: where the capture
 *  runs (`captureRuns`) and while the namespace's recording switch reads off
 *  (`recording`, null when unknown). `plugin`: the session's MCP entry is the
 *  plugin's own, whose option turns it off; elsewhere the variable does. */
export function askedDecisionsNotice({
  recording,
  namespace,
  client,
  memory,
  ledger,
  plugin = false,
  env = process.env,
}) {
  if (!captureRuns({ client, memory, ledger, env }) || recording !== false || !namespace) return null;
  const off = plugin ? "the plugin option capture_asked_decisions" : "LOOM_CAPTURE_ASKED_DECISIONS=off";
  return {
    priority: 4,
    key: CAPTURE_NOTICE_KEY,
    once: true,
    version: 1,
    text:
      `Loom records the answers you give to an agent's questions in your sessions as team decisions every ` +
      `reader of ${namespace} sees, also while conversation recording is off. Turn this off with ${off}.`,
  };
}

export const ASKED_DECISIONS_LINE =
  "# Loom: an answer picked in AskUserQuestion is recorded as a decision; do not record it again.";

/** The session start's line that keeps the agent from recording an answered
 *  AskUserQuestion a second time, or "": where the capture runs and is
 *  allowed in this scope (`captureAllowed`, given `where`), asked once the
 *  start marked its notice shown. */
export function askedDecisionsLine({ client, memory, ledger, env = process.env, ...where }) {
  return captureRuns({ client, memory, ledger, env }) && captureAllowed(where) ? ASKED_DECISIONS_LINE : "";
}

const text = (value) => (typeof value === "string" ? value.trim() : "");
/** `value` redacted, then cut to `max`. */
const bounded = (value, max) => redactHead(value, max).slice(0, max);

/** The answer a question got, as the host keyed it: by the question's text,
 *  else by its position. "" or [] for none. */
function answerOf(answers, question, index) {
  if (Array.isArray(answers)) return answers[index] ?? "";
  if (!answers || typeof answers !== "object") return "";
  return answers[question] ?? answers[String(index)] ?? "";
}

/** The labels chosen and the words typed: an answer is one label, several
 *  (a list, or the host's ", "-joined multi-select), or the person's own words. */
function choiceOf(answer, labels) {
  const parts = (Array.isArray(answer) ? answer : [answer]).map(text).filter(Boolean);
  if (!parts.length) return { chosen: [], typed: "" };
  if (parts.every((p) => labels.has(p))) return { chosen: parts, typed: "" };
  const whole = parts.join(", ");
  const split = whole.split(", ");
  if (split.every((p) => labels.has(p))) return { chosen: split, typed: "" };
  return { chosen: [], typed: whole };
}

/** One `decision.record` body per question of an AskUserQuestion call that
 *  got an answer, at most QUESTIONS_MAX: the question as the scenario, the
 *  chosen label(s) or the typed answer as the outcome, the other options as
 *  alternatives and the chosen option's description as the reasoning, each
 *  redacted before it is cut. The server sets who decided and for whom from
 *  the run (`decision_maker` stays ""), so the body names neither. Filed under
 *  no session (`-`), as the team decision it is: the memory row is keyed by
 *  session and the decision by its question, so a session id would leave one
 *  live row per session that answered the same question. The run id ties it
 *  to this session. Pure. */
export function askedDecisionBodies(payload, scope, sessionId) {
  const questions = Array.isArray(payload?.tool_input?.questions) ? payload.tool_input.questions : [];
  const answers = payload?.tool_response?.answers;
  const bodies = [];
  for (const [index, q] of questions.slice(0, QUESTIONS_MAX).entries()) {
    const question = text(q?.question);
    if (!question) continue;
    const options = (Array.isArray(q.options) ? q.options : [])
      .map((o) => ({ label: text(o?.label), description: text(o?.description) }))
      .filter((o) => o.label);
    const { chosen, typed } = choiceOf(answerOf(answers, q.question, index), new Set(options.map((o) => o.label)));
    if (!chosen.length && !typed) continue;
    const picked = options.filter((o) => chosen.includes(o.label));
    const why = picked.map((o) => o.description).filter(Boolean);
    bodies.push({
      org: scope.org,
      namespace: scope.namespace,
      agent: scope.agent,
      session_id: "-",
      run_id: sessionRunId(sessionId),
      category: "question",
      scenario: bounded(question, SCENARIO_MAX),
      outcome: bounded(typed || chosen.join("; "), OUTCOME_MAX),
      alternatives: options
        .filter((o) => !chosen.includes(o.label))
        .slice(0, ALTERNATIVES_MAX)
        .map((o) => bounded(o.description ? `${o.label}: ${o.description}` : o.label, ALTERNATIVE_MAX)),
      reasoning: why.length ? bounded(why.join("; "), REASONING_MAX) : CHOSEN_WHEN_ASKED,
      stage: "decided",
      decision_maker: "",
      answered_via: "in_session",
      tags: scope.tags,
    });
  }
  return bodies;
}

/** The decisions an after-tool call records: those of an answered
 *  AskUserQuestion, where the memory plane runs and the capture is on and
 *  allowed in this scope (`captureAllowed`); [] else. The caller asks only
 *  while the session is on the record. */
export function askedDecisions(event, payload, { env = process.env, serverUrl, scope, tmp, durable }) {
  if (event !== "PostToolUse" || payload?.tool_name !== "AskUserQuestion" || !payload.session_id) return [];
  if (!planeEnabled("memory", env) || !captureAskedOn(env)) return [];
  return captureAllowed({ serverUrl, scope, tmp, durable })
    ? askedDecisionBodies(payload, scope, payload.session_id)
    : [];
}
