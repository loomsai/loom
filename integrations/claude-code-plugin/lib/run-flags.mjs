// What the server says of run coordination in its GET /v1/health answer,
// kept per server so that a hook reads it with one small file read and no
// request: whether the coding plugins call run.intent before the first edit
// of a file (`run_intent_hook`) and who sees a run's presence outside its
// namespace (`run_presence_scope`). The session-start hook writes it from the
// health answer it already reads.
//
// A server that advertises neither key (a release without run intents) reads
// as every flag off, and so does a missing or day-old file: no run.intent is
// sent and presence stays off, so an older server costs no edit a round trip.

import os from "node:os";
import { readJsonFile, tmpStatePath, writeJsonFile } from "./tmp-state.mjs";

export const RUN_FLAGS_TTL_MS = 24 * 3600 * 1000;
const SCOPES = new Set(["maintainers", "readers", "off"]);

const flagsPath = (serverUrl, tmp) => tmpStatePath("run-flags", String(serverUrl || ""), { tmp });

/** Keep the run flags of `body`, the server's health answer; false when
 *  nothing was written (no answer, or not an object). */
export function writeRunFlags(serverUrl, body, { now = Date.now(), tmp = os.tmpdir() } = {}) {
  if (!body || typeof body !== "object" || Array.isArray(body)) return false;
  const kept = { at: now };
  if (typeof body.run_intent_hook === "boolean") kept.run_intent_hook = body.run_intent_hook;
  if (typeof body.run_presence_scope === "string") kept.run_presence_scope = body.run_presence_scope;
  return writeJsonFile(flagsPath(serverUrl, tmp), kept);
}

/** The server's run flags as last kept: `intent.served` when it advertises
 *  the switch, `intent.on` when the switch is on; `presence.served` when it
 *  advertises a scope, `presence.scope` that scope (an unknown one reads
 *  `off`). Every flag is off without a kept answer younger than a day. */
export function readRunFlags(serverUrl, { now = Date.now(), tmp = os.tmpdir() } = {}) {
  const kept = readJsonFile(flagsPath(serverUrl, tmp), null);
  const at = Number(kept?.at);
  const b = kept && Number.isFinite(at) && now - at >= 0 && now - at < RUN_FLAGS_TTL_MS ? kept : {};
  return {
    intent: { served: typeof b.run_intent_hook === "boolean", on: b.run_intent_hook === true },
    presence: {
      served: typeof b.run_presence_scope === "string",
      scope: SCOPES.has(b.run_presence_scope) ? b.run_presence_scope : "off",
    },
  };
}
