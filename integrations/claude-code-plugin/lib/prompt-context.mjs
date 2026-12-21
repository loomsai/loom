import { realpathSync } from "node:fs";
import { basename, dirname } from "node:path";
import { CLIENT_IDS, ID_RE } from "./code-contract.mjs";
import { hookClient } from "./hook-client.mjs";

/** `value` when it is an id the server stores (ID_RE), else "". */
export const validId = (value) => (typeof value === "string" && ID_RE.test(value) ? value : "");
// Every hook request declares its origin, even when the host supplies no prompt identity.
const HOOK_CALL = { "x-loom-call-origin": "hook", "x-loom-caller-type": "plugin" };

/** The prompt a hook payload belongs to: `prompt_id`, else `turn_id`; "" when
 *  the two disagree or neither is set. */
export function promptIdOf(payload) {
  const { prompt_id: prompt, turn_id: turn } = payload;
  return prompt && turn && prompt !== turn ? "" : prompt || turn || "";
}

/** The client a hook request names: the payload's `client` (the code hook's
 *  call) when the server knows it, else the hook's own (hookClient) when it
 *  does; "" for neither. */
export function clientOf(payload) {
  if (CLIENT_IDS.includes(payload.client)) return payload.client;
  const own = hookClient();
  return CLIENT_IDS.includes(own) ? own : "";
}

/** The headers a hook request declares for `payload`: its origin, client,
 *  session, prompt, tool call and hook event, each only when the server
 *  stores it. */
export function promptHeaders(payload = {}) {
  const headers = { ...HOOK_CALL };
  const client = clientOf(payload);
  // Spelled as repoHeader spells it, so the one request's two never add up to a list.
  if (client) headers["X-Loom-Client"] = client;
  const prompt = promptIdOf(payload);
  if (validId(payload.session_id)) headers["x-loom-conversation-id"] = payload.session_id;
  if (validId(prompt)) headers["x-loom-prompt-id"] = prompt;
  if (validId(payload.tool_use_id)) headers["x-loom-tool-call-id"] = payload.tool_use_id;
  if (validId(payload.hook_event_name)) headers["x-loom-hook-event"] = payload.hook_event_name;
  return headers;
}

/** Headers naming hook script `file` (`loom-capture.mjs`); none for another name. */
export function hookNameHeaders(file) {
  const name = basename(String(file || ""), ".mjs");
  return /^loom-[a-z-]+$/.test(name) ? { ...HOOK_CALL, "x-loom-hook-name": name } : {};
}

/** The hook headers for a process started as `entrypoint`, when that is a
 *  script in `hookDirectory`. Paths are compared resolved, so a symlinked
 *  install still matches. */
export function entrypointHeaders(entrypoint, hookDirectory) {
  try {
    if (dirname(realpathSync(entrypoint)) !== realpathSync(hookDirectory)) return {};
  } catch {
    return {};
  }
  return hookNameHeaders(entrypoint);
}
