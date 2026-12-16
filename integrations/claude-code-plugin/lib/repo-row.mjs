// The one memory row a repository has of a kind, as a session reads it at a
// bug report and revises it at its end: what a test run costs
// (lib/test-cost.mjs), the command conventions (lib/command-flags.mjs) and
// what a slow shell call costs (lib/command-cost.mjs).
//
// The session keeps the row it read, a miss too, in its private state. A
// later prompt in the checkout sends no read, and the session's end knows
// the value it replaces.

import { hookClient } from "./hook-client.mjs";
import { postBounded } from "./loom-client.mjs";
import { readSessionState, writeSessionState } from "./tmp-state.mjs";

/**
 * The repository's row as the session keeps it in its state `kind`, for the
 * checkout at `root`: `{ read, root, repo, asked, row }`, with the
 * repository's id and the identity the read named, which the session's end
 * writes to. `row` is null for a miss, else what `parse(repo, value)` reads
 * of the value, with the row's `sha` and the `agent` that wrote it. null
 * where the row is not read.
 *
 * The state keeps one row, the one read last, and a prompt in its checkout
 * sends no read: a session whose folder moved to another checkout reads that
 * one's row in its place. `fresh` is set where this call read the row. The
 * read is one `memory.get` by the key `keyOf(scope)` ("" for a checkout that
 * has no row), bounded by `options.timeoutMs`. It names the scope's agent and
 * finds another agent's row too. `scopeOf()` is asked only for that read,
 * before it is sent: where the process has not resolved the checkout's scope
 * yet, its git calls run then, in the caller's thread. An answer that does
 * not come and an error keep nothing, and a later prompt asks again.
 */
export async function heldRow(kind, sessionId, root, scopeOf, keyOf, parse, options) {
  const kept = readSessionState(kind, sessionId);
  if (kept.read && kept.root === root) return kept;
  const scope = scopeOf();
  const memory_key = keyOf(scope);
  if (!memory_key) return null;
  const asked = { org: scope.org, namespace: scope.namespace, agent: scope.agent, memory_key };
  const res = await postBounded("memory.get", { ...asked, fields: ["value", "content_sha256", "agent"] }, options);
  if (!res) return null;
  const repo = scope.repo.id;
  const found = { sha: String(res.content_sha256 || ""), agent: String(res.agent || "") };
  const held = { read: true, root, repo, asked, row: res.found ? { ...parse(repo, res.value), ...found } : null };
  writeSessionState(kind, sessionId, held);
  return { ...held, fresh: true };
}

/**
 * The flusher's post that stores `value` as the row `held` is a copy of
 * (`heldRow`): one `memory.set` under the key and the repository of that
 * read. It is a revision of the row as read (`if_match_sha256`, under the
 * agent that wrote the row), else a first row (`absent`): a row another
 * session wrote since refuses it. The value names no file to the server
 * (`files: []`), its class says a tool measured it, and `tag` names its kind.
 * `entities` are the names the value was composed of: a row stored with none
 * has a model asked for them at every version.
 */
export function rowPost(held, value, tag, entities) {
  const body = {
    ...held.asked,
    agent: held.row?.agent || held.asked.agent,
    value,
    tags: [`repo:${held.repo}`, `source:${hookClient()}`, tag],
    files: [],
    entities,
    source_class: "external",
    if_match_sha256: held.row?.sha || "absent",
  };
  return { op: "memory.set", body };
}
