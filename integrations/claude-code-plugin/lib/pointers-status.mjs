// pointers-status — why a prompt in this checkout does or does not get code
// pointers. The status script's `pointers` check: the setting, what the
// hooks' server answers about the checkout's repository, and one search of
// the index the prompts would be searched in. It names the checkout's
// remotes and asks one fixed question; no prompt is read or sent. Where the
// pointers are off, or the server holds no index a prompt would be searched
// in, it sends no search.
import { postBounded } from "./loom-client.mjs";
import { searchBody } from "./prompt-pack.mjs";
import { indexStanding, lookupIndexedRepo, ownIndexed } from "./repo-scope.mjs";
import { refusalWords, stageWords } from "./session-start.mjs";

const CONSUMER = "claude-code-status";
/** The question the test search asks every index. Its risk says whether the
 *  index answers at all and how it labels an answer; a fixed question about
 *  no repository in particular can read `medium` in a healthy index. */
export const TEST_QUERY = "Where does the program start and read its configuration?";
const LOOKUP_TIMEOUT_MS = 8000;
const SEARCH_TIMEOUT_MS = 10000;

const NOTHING_SENT = "prompts here get no code pointers and none of their text is sent to code search";

/** How the index matched, in words. `originAt` is the origin remote's
 *  `host/path` as the plugin read it, so a host it could not match (an alias
 *  of the SSH configuration, a remote with no host) is seen. */
function matchWords(entry, originAt) {
  const via = String(entry.matchedVia || "");
  if (via === "origin") {
    const read = originAt ? `reads as ${originAt}` : "names no host";
    return `a repository of the same name on another host than this checkout's origin, which ${read}`;
  }
  if (via === "configured") return "the configured `code_repo`";
  if (via === "fork_of") return "the repository this checkout's origin is a fork of";
  return `the ${via.startsWith("remote:") ? via.slice(7) : via} remote`;
}

/** One search of `entry`'s index with the request a prompt sends: {risk,
 *  results, ms}, or null when the server did not answer it. */
async function testSearch(entry, { serverUrl, token }) {
  const started = Date.now();
  const body = { ...searchBody(entry, TEST_QUERY, { token }), consumer: CONSUMER };
  const res = await postBounded("code.search", body, { token, serverUrl, timeoutMs: SEARCH_TIMEOUT_MS });
  if (!res) return null;
  return {
    risk: res.abstain ? "abstained" : String(res.retrieval_risk || "unlabelled"),
    results: Array.isArray(res.results) ? res.results.length : 0,
    ms: Date.now() - started,
  };
}

/** The sentence and grade for an index a prompt is searched in. */
function searchedIn(entry, standing, search) {
  const where = `prompts here are searched in ${entry.namespace} (${entry.repo})`;
  if (!search) return ["WARN", `${where}, and the test search did not answer`];
  const read = `a test search answered in ${search.ms} ms and read ${search.risk} risk`;
  if (standing === "error") return ["WARN", `${where}, whose first index stopped on an error; ${read}`];
  if (standing === "building") {
    const stage = stageWords(entry);
    return ["WARN", `${where}, which is still being indexed${stage ? ` (${stage})` : ""}; ${read}`];
  }
  return [
    "PASS",
    `${where}; ${read}; with \`LOOM_PROMPT_PACK_MIN_CONF\` unset a prompt gets pointers when its own answer reads low, a bug report also when the server's pick words its answer high or medium`,
  ];
}

/**
 * The `pointers` check: {grade, detail, section}. `setting` is `prompt_pack`
 * as set (`auto`, `on`, `off`), `contextOn` whether `prompt_context` is on,
 * `codePlane` whether the install's mode has the code plane, `root` the
 * checkout's root ("" outside one), `serverUrl` and `token` the hooks'.
 * `section` holds the same facts by name: `mode` (what the hook does:
 * `setting`, or `off` when the context or the plane rules it out), `option`,
 * `prompt_context`, `repository`, `own_remote_indexed`, `matched_via`,
 * `namespace`, `read_access`, `stage`, `search`.
 * WARN where something keeps pointers from prompts that the person can
 * change or wait for; PASS where they arrive, and where the setting or the
 * server's index says they are not meant to.
 */
export async function pointersStatus({ setting, contextOn = true, codePlane = true, root, serverUrl, token, tmp }) {
  const mode = codePlane && contextOn ? setting : "off";
  const section = { mode, option: setting, prompt_context: contextOn };
  const done = (grade, detail, more = {}) => ({ grade, detail, section: { ...section, ...more } });
  if (!codePlane) return done("PASS", "off: this install runs in memory mode, which leaves the code index out");
  if (!contextOn) return done("PASS", "off: `prompt_context` is off, which stops everything added to a prompt");
  if (setting === "off") return done("PASS", "off: `prompt_pack` is off");
  if (!root) return done("PASS", "no pointers here: this folder is not inside a git checkout");
  if (!token) return done("WARN", "not checked: the server, token and auth checks above must pass first");

  // The shell may lack the `code_repo` option the hooks have, so this lookup
  // leaves the entry the hooks share as they wrote it.
  const asked = { token, serverUrl, consumer: CONSUMER, timeoutMs: LOOKUP_TIMEOUT_MS, tmp, cache: false };
  const { entry, remotes } = await lookupIndexedRepo(root, asked);
  const origin = remotes.find((r) => r.via === "origin");
  const repository = origin?.name || "";
  if (!remotes.length) {
    return done("PASS", "no pointers here: this checkout has no git remote that names a repository");
  }
  if (entry.unresolved) {
    return done("WARN", `${serverUrl} did not answer the repository lookup, so ${NOTHING_SENT} until it does`, {
      repository,
    });
  }
  if (!entry.indexed) {
    const refused = entry.unreadable;
    const facts = { repository, own_remote_indexed: false, read_access: refused?.reason || "" };
    if (!refused) {
      return done("PASS", `${repository || remotes[0].name} is not in this Loom's code index: ${NOTHING_SENT}`, facts);
    }
    const held = `${refused.repo} is indexed here as ${refused.namespace}, and ${refusalWords(refused)}`;
    return done("WARN", `${held}: ${NOTHING_SENT}`, { ...facts, namespace: refused.namespace });
  }

  const own = ownIndexed(entry);
  const standing = indexStanding(entry);
  const facts = {
    repository,
    own_remote_indexed: own,
    matched_via: entry.matchedVia,
    namespace: entry.namespace,
    read_access: "reader",
    stage: entry.stage || standing,
  };
  if (mode === "auto" && !own && entry.matchedVia === "origin" && !entry.keyed && entry.source !== "registry") {
    // An operator's entry is named freely, and this server does not say its host.
    return done(
      "WARN",
      `this Loom holds ${entry.repo} as ${entry.namespace}, and its server does not say which host that repository is on, so under \`auto\` ${NOTHING_SENT}; a newer server says it, and \`prompt_pack\` \`on\` searches that index`,
      facts,
    );
  }
  if (mode === "auto" && !own) {
    const other = `this Loom holds ${entry.repo} as ${entry.namespace}, matched through ${matchWords(entry, origin?.at)}`;
    return done(
      "WARN",
      `${other}, and not this checkout's own repository: under \`auto\` ${NOTHING_SENT}; \`prompt_pack\` \`on\` searches that index`,
      facts,
    );
  }
  const search = await testSearch(entry, { serverUrl, token });
  const [grade, detail] = searchedIn(entry, standing, search);
  return done(grade, detail, { ...facts, search });
}
