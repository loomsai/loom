#!/usr/bin/env node
// loom-subagent-recall — SubagentStart (Claude Code).
//
// A subagent starts with none of the session's context: the primer and the
// prompt's recall reach the main agent only. The event carries no task, so the
// query is the prompt of the parent's pending Agent call for the subagent's
// type, read from the tail of the parent's transcript (subagentQuery,
// lib/prompt-recall.mjs). The recall is the prompt's (hooks/loom-prompt-recall.mjs),
// under its switches and LOOM_PROMPT_RECALL_* bounds, with nothing taken as
// seen: the subagent has seen none of it. Under `first` a subagent's task is
// its own first prompt, so every start asks; `off` asks at none. A record given
// whole is held for the subagent, so its read of the record's file does not
// print it again (loom-file-context).

import { holdPromptRecords } from "../lib/file-context.mjs";
import {
  envSwitch,
  planeEnabled,
  postBounded,
  promptRecallMode,
  readStdinJson,
  repoHeader,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import {
  acceptedSections,
  heldCommits,
  recallBody,
  recallBoundMs,
  recallPayload,
  recallSettings,
  renderRecall,
  subagentQuery,
} from "../lib/prompt-recall.mjs";
import { noRecallNow, offView } from "../lib/session-switches.mjs";
import { parseLines, readTail } from "../lib/transcript.mjs";

async function recall() {
  if (!planeEnabled("memory") || promptRecallMode() === "off") return undefined;
  const token = resolveToken();
  if (!token) return undefined;
  const payload = await readStdinJson();
  // Off the record or under `loom: no-recall`: no request.
  const view = offView(payload);
  if (view.off || noRecallNow(payload, view, "SubagentStart")) return undefined;
  const query = subagentQuery(parseLines(readTail(payload.transcript_path)), String(payload.agent_type || ""));
  if (!query) return undefined;
  const cwd = payload.cwd || process.cwd();
  const scope = resolveScope(cwd);
  const { minConf, topK, budget, maxChars } = recallSettings();
  const bound = recallBoundMs();
  const res = await postBounded(
    "context.pack",
    recallBody(scope, payload, query, { budget, topK, deadlineMs: bound }),
    { token, serverUrl: resolveServerUrl(), timeoutMs: bound, headers: repoHeader(scope) },
  );
  const accepted = acceptedSections(res, minConf);
  if (!accepted.size) return undefined;
  const held = await heldCommits(res, cwd);
  const { text, whole } = renderRecall(res, [], { maxChars, holds: (commit) => held.has(commit), accepted });
  if (payload.agent_id && envSwitch("LOOM_FILE_CONTEXT", true))
    holdPromptRecords(payload.session_id, whole, { agentId: payload.agent_id });
  return text ? recallPayload(text, "SubagentStart") : undefined;
}

async function main() {
  try {
    return await recall();
  } finally {
    scheduleExit(0);
  }
}

runHookMain(main);
