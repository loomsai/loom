// Pure helpers for the loom-usage Stop hook (unit-tested; no I/O).
//
// Claude Code writes the session transcript as JSONL; every assistant message
// carries the Messages API `usage` block. The hook reads the tail on each Stop,
// turns the assistant lines it has not posted yet into cost.record_turns rows,
// and the SERVER prices them. Rules: dedupe by message.id (several JSONL lines
// repeat one usage block while a message streams), skip sidechains (subagent
// transcripts have their own sessions), and never estimate — a turn without a
// usage block is not a row, nor is one whose input or output count is missing,
// negative or not a whole number; a later line may carry it. Each turn names the
// prompt it answered when one is known, the id the hook's Loom calls of that prompt
// declare, so the server joins the turn with them.

import { hookClient } from "./hook-client.mjs";
import { validId } from "./prompt-context.mjs";
import { promptText } from "./session-switches.mjs";

function isCount(v) {
  return Number.isSafeInteger(v) && v >= 0;
}

// Cache counters are best effort: an unreadable one counts as 0.
function n(v) {
  const x = Number(v);
  return Number.isFinite(x) && x > 0 ? Math.floor(x) : 0;
}

// The prompt id the host records on a transcript row, when it records one.
const rowPromptId = (o) => validId(o.promptId ?? o.prompt_id);
// The person's prompt: not a subagent's, not text the client injected (a compaction
// summary included), not tool results.
const isPromptRow = (o) =>
  o?.type === "user" && !o.isSidechain && !o.isMeta && !o.isCompactSummary && promptText(o.message?.content) !== "";

/**
 * Assistant turns with usage, deduped by message id, sidechains skipped,
 * in transcript order. `seen` is a Set of message ids already posted; the
 * returned `next` is the updated Set (bounded). A turn carries `prompt_id`
 * when one is known: its row's own, else that of the prompt row before it,
 * else, after the tail's last prompt row only, `promptId` (the Stop
 * payload's): a turn before that row answered an earlier prompt, which an
 * earlier Stop failed to post.
 */
export function extractTurns(objs, seen = new Set(), { cap = 200, promptId = "" } = {}) {
  const rows = objs || [];
  const turns = [];
  const next = new Set(seen);
  const last = rows.findLastIndex(isPromptRow);
  const fallback = validId(promptId);
  let current = "";
  for (const [i, o] of rows.entries()) {
    if (isPromptRow(o)) {
      current = rowPromptId(o);
      continue;
    }
    if (!o || o.type !== "assistant" || o.isSidechain) continue;
    const msg = o.message || {};
    const u = msg.usage;
    const id = String(msg.id || "");
    if (!u || !id || next.has(id)) continue;
    if (!isCount(u.input_tokens) || !isCount(u.output_tokens)) continue;
    const model = String(msg.model || "");
    if (!model) continue;
    const cc = u.cache_creation || {};
    const cc1h = n(cc.ephemeral_1h_input_tokens);
    const ccTotal = n(u.cache_creation_input_tokens);
    // when the TTL split is absent, treat the whole write as 5-minute (the cheaper rate)
    const cc5m =
      cc.ephemeral_5m_input_tokens !== undefined ? n(cc.ephemeral_5m_input_tokens) : Math.max(0, ccTotal - cc1h);
    next.add(id);
    const prompt = rowPromptId(o) || current || (i > last ? fallback : "");
    turns.push({
      message_id: id,
      model,
      input_tokens: u.input_tokens,
      cache_read_tokens: n(u.cache_read_input_tokens),
      cache_creation_5m_tokens: cc5m,
      cache_creation_1h_tokens: cc1h,
      output_tokens: u.output_tokens,
      turn_at: typeof o.timestamp === "string" ? o.timestamp : "",
      ...(prompt ? { prompt_id: prompt } : {}),
    });
    if (turns.length >= cap) break;
  }
  // bound the memory: keep the most recent ids only
  while (next.size > 2000) next.delete(next.values().next().value);
  return { turns, next };
}

export function recordBody(scope, sessionId, turns, consumer = hookClient()) {
  return {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent || "-",
    user_id: scope.user_id || "-",
    session_id: String(sessionId || "nosession"),
    consumer,
    turns,
  };
}
