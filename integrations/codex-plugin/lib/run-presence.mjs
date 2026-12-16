// Whether a session's run shares its presence: the narrow, free-text-free
// view of an active run that the server shows outside the run's namespace,
// by default to the maintainers of its repository. The server's
// `run_presence_scope` decides who sees it; the person decides whether their
// runs take part, with the plugin option `run_presence` (or
// LOOM_RUN_PRESENCE=off), and is told once, per server, namespace and
// repository, at a session start. Until that notice was shown for the
// audience the server names, a run begins with presence off, and a widened
// audience shows the notice again before any run shares with it.

import { noticeShown } from "./attention.mjs";
import { envSwitch } from "./loom-client.mjs";
import { readRunFlags } from "./run-flags.mjs";

/** What maintainers (or readers) of a repository see of a person's active
 *  runs on it: the notice, the plugin option's description and the docs
 *  name these in these words (tests/fixtures/presence_disclosure.json maps
 *  every field the server shows to one of them). */
export const PRESENCE_DISCLOSURE =
  "you, the agent, client and namespace, the branch, files and symbols, the state (working, waiting, stuck), " +
  "check results, the number of open questions and PR numbers; for runs linked to your PRs, also their start, " +
  "outcome and requirement ids. They never see goals, summaries, replies or commands.";

const AUDIENCE = {
  maintainers: (name) => `Maintainers of ${name} see your active Loom runs on it`,
  readers: (name) => `Everyone who reads ${name}'s code index sees your active Loom runs on it`,
};

/** The person's choice: on unless LOOM_RUN_PRESENCE, else the plugin option
 *  `run_presence`, turns it off. */
export function runPresenceOption(env = process.env) {
  return envSwitch("LOOM_RUN_PRESENCE", envSwitch("CLAUDE_PLUGIN_OPTION_RUN_PRESENCE", true, env), env);
}

/** The notice's marker key, per repository (its scope is the server and namespace). */
export const presenceNoticeKey = (repo) => `run-presence|${repo.canonical}`;

/** The notice's version for an audience: a wider one shows it again. */
export const presenceVersion = (scope) => (scope === "readers" ? 2 : 1);

/** The presence a run begun now asks for: `on` only when the session is on
 *  the record, the person's option is on, the checkout has a repository, the
 *  server names an audience and the notice for that audience was shown in
 *  this scope (`serverUrl`, the scope's org and namespace). Two small file
 *  reads, no request. */
export function presenceFor({ scope, serverUrl, env = process.env, view = null, tmp, durable }) {
  if (view?.off || !runPresenceOption(env) || !scope?.repo?.canonical) return "off";
  const flags = readRunFlags(serverUrl, tmp ? { tmp } : {}).presence;
  if (!flags.served || flags.scope === "off") return "off";
  const where = { scopeKey: `${serverUrl}|${scope.org}|${scope.namespace}`, ...(durable ? { durable } : {}) };
  return noticeShown(presenceNoticeKey(scope.repo), presenceVersion(flags.scope), where) ? "on" : "off";
}

/** The session start's once notice that the person's runs share their
 *  presence, or null: none unless the server's health answer names an
 *  audience, the checkout's repository is in the code index (`indexed`) and
 *  the person's option is on. `plugin`: the session's MCP entry is the
 *  plugin's own, whose option turns it off; elsewhere the variable does. */
export function presenceNotice({ health, repo, indexed, env = process.env, plugin = false }) {
  const scope = health?.run_presence_scope;
  if (!Object.hasOwn(AUDIENCE, scope) || !repo?.canonical || !indexed || !runPresenceOption(env)) return null;
  const off = plugin ? "the plugin option run_presence" : "LOOM_RUN_PRESENCE=off";
  return {
    priority: 3,
    key: presenceNoticeKey(repo),
    once: true,
    version: presenceVersion(scope),
    text:
      `${AUDIENCE[scope](repo.slug || repo.canonical)}: ${PRESENCE_DISCLOSURE} ` +
      `Turn this off with ${off}. This applies to runs you start from now on.`,
  };
}
