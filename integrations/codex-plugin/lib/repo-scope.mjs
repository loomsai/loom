// repo-scope — which indexed repository is this checkout? One resolver for
// the code shunt (PreToolUse), the session-start primer and the MCP headers
// helper, so the three agree on the namespace and share one cache file:
// $TMPDIR/loom-shunt-<hash>.json, the hash being of the checkout's root, the
// server asked and the token it was asked with (`shuntCachePath`). What a
// server lists depends on all three, so a session that talks to another
// server, or as another principal, keeps its own file.
//
// Entry shape: {ts, indexed:false} | {ts, indexed:false, unreadable} |
// {ts, indexed:false, unresolved:true, by, boundMs} | {ts, indexed:true, org, namespace,
// repo, branch, defaultBranch, remoteName, prefixes, asOf, fetchedAt,
// matchedVia, own, keyed, source, stage, searchable, coverage, status}. `unreadable` is the row of an index
// that holds a candidate and that this caller may not read (`refusedRow`);
// `own` says the hit is the repository at the checkout's `origin`
// (`ownRepository`).
// A definite answer is trusted CACHE_TTL_MS; an unresolved one (the server
// did not answer) UNRESOLVED_TTL_MS, then the next caller retries. Within it,
// an unresolved entry stands only for a caller whose bound is no longer than
// the lookup's (`boundMs`, `standsFor`).
//
// lib/repo-due.mjs reads the cache, without loading this resolver.
//
// One process asks at a time (`lookupIndexedRepo`): a session's first hook
// and its MCP headers helper start in the same instant with nothing cached,
// and the second takes the first's answer from the cache.
import fs from "node:fs";
import os from "node:os";
import {
  askedStatePath,
  checkoutStatePath,
  decodeTokenClaims,
  git,
  postBounded,
  resolveCodeRepo,
  resolveToken,
  shuntCachePath,
} from "./loom-client.mjs";
import { identityParts, readReference, repoSlug } from "./code-shunt.mjs";
import { withoutTrailingSlashes } from "./end-strip.mjs";
import { resolveTimeoutMs } from "./hook-bounds.mjs";
import { checkoutDir, readCache } from "./repo-due.mjs";
import { readJsonFile, removeFile, writeJsonFile } from "./tmp-state.mjs";

/** Does the fresh `entry` answer a caller whose lookup would wait
 *  `timeoutMs`? A definite one does. An unresolved one does only when its own
 *  lookup had as long (`boundMs`): one cut short by a lower bound, the code
 *  hook's 2 s or the file context's 1 s, leaves a hook that would wait longer
 *  to ask for itself. */
export function standsFor(entry, timeoutMs) {
  return !entry.unresolved || entry.boundMs >= timeoutMs;
}

/** The name a row of a `code.repos` answer and a candidate's slug are compared
 *  by here: the last two segments of the value split at `:` and `/`,
 *  lower-cased, without a trailing `/` or `.git`. An index of a host other
 *  than GitHub is named `host/owner/name`, and the checkout's `owner/name`
 *  finds it. "" for a name of one segment. */
export function nameSlug(repo) {
  const parts = withoutTrailingSlashes(String(repo || "").trim())
    .replace(/\.git$/, "")
    .split(/[:/]/)
    .filter(Boolean);
  return parts.length >= 2 ? `${parts.at(-2)}/${parts.at(-1)}`.toLowerCase() : "";
}

// Hosts that serve one host's repositories under another name, as the server
// folds them (`_HOST_ALIASES` in server/code/domain/index/remote.py).
const HOST_ALIASES = {
  "www.github.com": "github.com",
  "ssh.github.com": "github.com",
  "www.gitlab.com": "gitlab.com",
  "altssh.gitlab.com": "gitlab.com",
  "www.bitbucket.org": "bitbucket.org",
  "altssh.bitbucket.org": "bitbucket.org",
};

/** `host/path` of a git remote's URL, lower-cased, without scheme, user, port
 *  or `.git`: `git@host:owner/name.git`, `ssh://git@host:7999/owner/name` and
 *  `https://host/owner/name` give one answer: the key the server gives the
 *  repository's index entry (`repo_key` in server/code/domain/index/remote.py)
 *  without the port that key keeps, which `ownRepository` drops from the key
 *  before it compares the two. The remote is read by `readReference`, as
 *  every other field of a candidate is. The host is the one the URL
 *  spells: an alias of the SSH configuration is not resolved. "" for a local
 *  path, for anything that names no host, for a remote longer than a
 *  reference may be, and for a path that holds an `@`: a remote that is a
 *  candidate has none in its path (`identityParts`), so the text before the
 *  `:` is no host. */
export function remoteAt(remoteUrl) {
  const url = readReference(remoteUrl);
  // `[user@]host:path`; a host of one letter is a Windows drive.
  const scp = url.includes("://") ? null : url.match(/^(?:[^@/\s]+@)?([^:/@\s]{2,}):([^\s]+)$/);
  let host = scp ? scp[1] : "";
  let at = scp ? scp[2] : "";
  if (!scp) {
    try {
      const parsed = new URL(url);
      host = parsed.hostname;
      at = parsed.pathname;
    } catch {
      return "";
    }
  }
  host = host.toLowerCase().replace(/\.$/, "");
  at = withoutTrailingSlashes(at.replace(/^\/+/, ""))
    .replace(/\.git$/i, "")
    .toLowerCase();
  return host && at && !at.includes("@") ? `${HOST_ALIASES[host] || host}/${at}` : "";
}

/** Whether the index entry named `repo` is the repository at `at`
 *  (`remoteAt`), host included. An index names a GitHub repository
 *  `owner/name` and one of any other host `host/owner/name`
 *  (server/code/domain/index/remote.py), so a name of two segments is the
 *  repository only for a remote on GitHub: `team/app` on another host is
 *  another repository with the same name. */
export function namesRemote(repo, at) {
  const name = plainName(repo);
  if (!name || !at) return false;
  return at === name || (name.split("/").length === 2 && at === `github.com/${name}`);
}

/** An index entry's name as written, lower-cased, without a trailing `/` or
 *  `.git`; the host of a name that has one is folded as a remote's is. */
function plainName(repo) {
  const name = withoutTrailingSlashes(String(repo || "").trim())
    .replace(/\.git$/i, "")
    .toLowerCase();
  const [host, ...rest] = name.split("/");
  return rest.length > 1 && HOST_ALIASES[host] ? `${HOST_ALIASES[host]}/${rest.join("/")}` : name;
}

/** Whether the listed row `hit` is the repository at `at` (`remoteAt`), host
 *  included. A server that sends the entry's key (`repo_key`: the host and
 *  path of its remote) is taken at its word. One that sends none leaves the
 *  name: an entry added by its remote (`source` registry) is named by rule
 *  (`namesRemote`), and an operator's entry is named freely, so its
 *  `owner/name` may be on any host and it is not taken for the checkout's. */
export function ownRepository(hit, at) {
  if (!at || !hit) return false;
  // The key keeps a port the remote's `host/path` drops.
  const key = String(hit.repo_key || "")
    .toLowerCase()
    .replace(/^([^/]+):\d+\//, "$1/");
  if (key) return key === at;
  return hit.source === "registry" && namesRemote(hit.repo, at);
}

/** Whether the index entry named `repo` names a host, and another one than
 *  the remote at `at` (`remoteAt`): `git.example.com/team/app` is not the
 *  `team/app` of another host. A name of two segments names no host, and a
 *  candidate with no remote (`at` "": the configured repository) is matched
 *  on its name alone. */
function onAnotherHost(repo, at) {
  const name = plainName(repo);
  return Boolean(at) && name.split("/").length > 2 && name !== at;
}

/** What a `code.repos` answer says about `slug` (lowercase owner/name):
 *  `{ unresolved: true }` when the call did not answer (null, no `repos`
 *  array) — the caller must not treat that as "not indexed";
 *  `{ hit }` for a readable entry whose repo is the slug by the plugins'
 *  own rule (`nameSlug`), and is not on another host than the candidate's
 *  remote (`at`, when it has one); where an entry names that remote's own
 *  repository, only such entries are picked among. Of those, the checkout's
 *  `branch` picks its own index; a branch with none reads the repository's
 *  default branch, as the server names it (`default_branch`, its mirror's
 *  HEAD) or else as the checkout's remote does (`localDefault`), then main,
 *  then master, then the first readable row.
 *  `{ indexed: false }` when the listing answered and holds no such entry. */
export function repoLookupOutcome(repos, slug, branch = "", at = "", localDefault = "") {
  if (repos == null || !Array.isArray(repos.repos)) return { unresolved: true };
  const readable = repos.repos.filter((r) => r && r.readable !== false);
  const want = slug.includes("/") ? nameSlug(slug) : slug;
  let mine = readable.filter((r) => nameSlug(r.repo) === want && !onAnotherHost(r.repo, at));
  // `team/app` and `host/team/app` both listed: the remote's own repository, not its namesake.
  const own = mine.filter((r) => ownRepository(r, at) || namesRemote(r.repo, at));
  if (own.length) mine = own;
  if (!mine.length && !slug.includes("/")) {
    // A bare name (`loom`) matches the one readable repository of that name;
    // two owners with the name match neither — say owner/name then.
    mine = readable.filter(
      (r) =>
        String(r.repo || "")
          .toLowerCase()
          .split("/")
          .pop() === slug,
    );
    if (new Set(mine.map((r) => String(r.repo).toLowerCase())).size !== 1) mine = [];
  }
  if (mine.length === 0) return { indexed: false };
  const b = String(branch || "").toLowerCase();
  const def = String(mine.find((r) => r.default_branch)?.default_branch || localDefault || "").toLowerCase();
  const byBranch = (name) => mine.find((r) => String(r.branch || "").toLowerCase() === name);
  return { hit: (b && byBranch(b)) || (def && byBranch(def)) || byBranch("main") || byBranch("master") || mine[0] };
}

/** The git remote a candidate's `via` names: `origin`, `upstream` or the
 *  `<name>` of `remote:<name>`; "" for a fork's parent and a configured
 *  repository, which no one remote names. */
export function remoteNameOf(via) {
  const v = String(via || "");
  if (v === "origin" || v === "upstream") return v;
  return v.startsWith("remote:") ? v.slice("remote:".length) : "";
}

/** What a `code.repos` answer to the checkout's candidate
 *  list says. `remotes` is `checkoutRemotes()`'s [{slug, via}]. The first
 *  candidate with a readable entry wins (`via` = its remote: origin |
 *  upstream | remote:<name> | override); else a row the server matched as
 *  `fork_of` a candidate names the upstream (`via: "fork_of"`). The hit's
 *  branch is picked exactly as `repoLookupOutcome` does, with the default
 *  branch of the candidate's remote (`localDefaults`, {remote: branch}; the
 *  upstream's, else origin's, for a fork's parent), so a fork's feature
 *  branch reads the upstream's default-branch index.
 *  Returns `{ unresolved }`, `{ indexed: false }`, or
 *  `{ hit, via, checkoutSlug, matchedSlug }`. A miss carries `unreadable`
 *  when the answer lists a candidate's index that the caller may not read;
 *  `delegated` says the caller's token acts by the grants of the account that
 *  created it. */
export function candidateLookupOutcome(repos, remotes, branch = "", delegated = false, localDefaults = {}) {
  if (repos == null || !Array.isArray(repos.repos)) return { unresolved: true };
  for (const r of remotes || []) {
    const o = repoLookupOutcome(repos, r.slug, branch, r.at, localDefaults[remoteNameOf(r.via)]);
    if (o.hit) return { hit: o.hit, via: r.via, checkoutSlug: r.slug, matchedSlug: r.slug };
  }
  const fork = repos.repos.find((r) => r && r.matched_via === "fork_of" && r.readable !== false);
  const up = fork ? String(fork.repo || "").toLowerCase() : "";
  // The parent is the row the server marked, on its own host: GitHub for a name without one.
  const upAt = up.split("/").length > 2 ? plainName(up) : `github.com/${up}`;
  const upDefault = localDefaults.upstream || localDefaults.origin;
  const o = up ? repoLookupOutcome(repos, up, branch, upAt, upDefault) : { indexed: false };
  if (o.hit) return { hit: o.hit, via: "fork_of", checkoutSlug: String(fork.checkout_slug || ""), matchedSlug: up };
  // A bare configured name is the last segment of an entry's name.
  const named = (r, c) => (c.slug.includes("/") ? nameSlug(r.repo) : plainName(r.repo).split("/").pop()) === c.slug;
  const refused = (remotes || [])
    .map((c) => repos.repos.find((r) => r && r.readable === false && named(r, c) && !onAnotherHost(r.repo, c.at)))
    .find(Boolean);
  return refused ? { indexed: false, unreadable: refusedRow(refused, delegated) } : { indexed: false };
}

/** What the entry keeps of a row the caller may not read: the repository and
 *  its namespace, why the server refused (`not_member`, `token_scope`,
 *  `closed`, or none where a grant read failed), how the namespace is joined, where the caller stands, and whether
 *  its token is delegated: such a token's standing is its own rows, while the
 *  server refuses it by the grants of the account that created it. */
function refusedRow(row, delegated) {
  const word = (v) => String(v || "").slice(0, 200);
  return {
    repo: word(row.repo),
    namespace: word(row.namespace),
    reason: word(row.unreadable_reason),
    joinPolicy: word(row.join_policy),
    standing: word(row.my_status),
    delegated: Boolean(delegated),
  };
}

/** The least time `code.index_status` gets when `code.repos` used most of
 *  the lookup's budget; a hit without a status keeps the listing's commit. */
const MIN_STATUS_MS = 500;
/** The header the MCP connection carries: `org/namespace`. */
export const SCOPE_HEADER = "X-Loom-Code-Scope";

/** The parts of the configured repository as it is read (`identityParts`), []
 *  for one that is no candidate: a value with no repository identity, and a
 *  name of two parts with an `@` in its first and no `:` before its `/`. The
 *  key of `code.repos` (`repo_slug` in server/code/app/repos.py) reads such a
 *  name as a path whose owner holds the `@`, so the two parts after the `@`
 *  are the key of another repository. */
function configuredParts(read) {
  const parts = identityParts(read);
  return parts.length === 2 && /^[^/:]*@[^/:]*\//.test(read) ? [] : parts;
}

/** The cache key for a session: the checkout's root, or — outside a checkout
 *  — the named repository (`resolveCodeRepo`) as it is read (`readReference`),
 *  so the hooks and the MCP headers helper still share one entry. null when
 *  neither exists, and for a named value that is no candidate
 *  (`configuredParts`): nothing is asked or kept for it. */
export function scopeKey(root, env = process.env) {
  if (root) return root;
  const read = readReference(resolveCodeRepo(env));
  return configuredParts(read).length ? `code-repo:${read.toLowerCase()}` : null;
}

/** The cache file of `root` for the server and token of `asked`
 *  ({serverUrl, token}; unset, this process's own). */
export function cachePathFor(root, tmp = os.tmpdir(), asked = {}) {
  return shuntCachePath(root, tmp, asked);
}

/** True when the shared cache holds a fresh, definite answer that the
 *  checkout around `cwd` (`checkoutDir`) is not indexed. Where git would name
 *  another root, or nothing has looked the checkout up yet, there is no entry
 *  and the answer is false. */
export function cachedUnindexed(cwd, { now = Date.now(), tmp = os.tmpdir(), asked = {} } = {}) {
  const dir = checkoutDir(cwd);
  const entry = dir && readCache(dir, now, tmp, asked);
  return Boolean(entry && !entry.indexed && !entry.unresolved);
}

/** The last lookup's entry for the checkout at `root` (`scopeKey`) at any
 *  age, so no request; null where nothing has looked the checkout up. */
export function lastLookup(root, tmp = os.tmpdir(), asked = {}) {
  return root ? readJsonFile(cachePathFor(root, tmp, asked), null) : null;
}

/** Whether `entry` says the server holds the checkout's own repository in an
 *  index this caller reads: a hit on the `origin` remote whose host and path
 *  are the entry's (`own`, by `ownRepository`). A hit through `upstream`, another remote, a
 *  fork's parent or the configured `code_repo`, and a name that matches on
 *  another host, are other repositories' indexes. The prompt's code pointers
 *  under `auto`, and with them whether setup writes the instruction block,
 *  follow this. */
export function ownIndexed(entry) {
  return Boolean(entry && entry.indexed === true && entry.own === true);
}

// A first index that is not finished: the stages `code.repos` names before `ready`.
const BUILDING_STAGES = new Set(["queued", "cloning", "indexing", "embedding"]);

/** Where the index of a hit stands for a search: `building` while its first
 *  index is being built or its vector leg does not answer yet (`searchable`
 *  false, as the server judges it), `error` when the first index stopped,
 *  else `ready`. */
export function indexStanding(entry) {
  if (entry.stage === "error") return "error";
  return BUILDING_STAGES.has(entry.stage) || entry.searchable === false ? "building" : "ready";
}

export function writeCache(root, entry, tmp = os.tmpdir(), asked = {}) {
  writeJsonFile(cachePathFor(root, tmp, asked), entry); // tmp not writable: fine
}

/** The MCP header for an indexed entry, {} otherwise. */
export function scopeHeader(entry) {
  if (!entry || !entry.indexed || !entry.org || !entry.namespace) return {};
  return { [SCOPE_HEADER]: `${entry.org}/${entry.namespace}` };
}

// --- what the connection carries ------------------------------------------------
// The headers helper notes, under the session's receipt (`projectReceiptKey`),
// the scope it gave the connection, and the SessionStart hook, which cannot see
// the connection, reads the note to tell whether its session has to be told
// the namespace. No note reads as no scope.

/** A note older than this is another session's connection. */
export const HEADER_NOTE_MS = 15 * 1000;
/** How long the hook waits for the note: the helper takes the hook's answer
 *  from the cache within one poll of a shared lookup, and notes it at once. */
const HEADER_NOTE_WAIT_MS = 3 * 20;

function headerNotePath(key, tmp) {
  return checkoutStatePath("mcp-scope", key, tmp);
}

/** Note that the connection `key` names (a session's receipt,
 *  `projectReceiptKey`) was given `entry`'s scope. */
export function noteHeaderScope(key, entry, { tmp = os.tmpdir(), now = Date.now() } = {}) {
  writeJsonFile(headerNotePath(key, tmp), { scope: scopeHeader(entry)[SCOPE_HEADER] || "", at: now });
}

/** Whether a connection made in the last HEADER_NOTE_MS carries `entry`'s
 *  scope: the helper's note for the checkout says so. */
export function headerCarries(key, entry, { tmp = os.tmpdir(), now = Date.now() } = {}) {
  const scope = scopeHeader(entry)[SCOPE_HEADER];
  const note = readJsonFile(headerNotePath(key, tmp), {});
  const age = now - Number(note.at);
  return Boolean(scope) && note.scope === scope && age >= 0 && age < HEADER_NOTE_MS;
}

/** `headerCarries`, waited for a moment: a helper that takes this process's
 *  answer from the cache notes it a poll later. */
export async function awaitHeaderCarries(key, entry, { tmp = os.tmpdir() } = {}) {
  const deadline = Date.now() + HEADER_NOTE_WAIT_MS;
  for (;;) {
    if (headerCarries(key, entry, { tmp })) return true;
    if (Date.now() >= deadline) return false;
    await new Promise((r) => setTimeout(r, 10));
  }
}

/** One `git remote -v` line's name and fetch URL. */
function remoteLines(root) {
  const out = [];
  for (const line of git(["remote", "-v"], root).split("\n")) {
    const m = line.match(/^(\S+)\s+(\S+)\s+\(fetch\)$/);
    if (m && !out.some((r) => r.name === m[1])) out.push({ name: m[1], url: m[2] });
  }
  return out;
}

/** `slug` as the remote or the configured value spells it (the primer prints
 *  it): the end of the reference, without a trailing `/` or `.git`, where it
 *  is the slug in another letter case, else the slug. The name holds the
 *  slug's characters alone, so no part of the reference the reduction drops. */
function spelledSlug(reference, slug) {
  const spelled = withoutTrailingSlashes(readReference(reference))
    .replace(/\.git$/i, "")
    .slice(-slug.length);
  return spelled.toLowerCase() === slug ? spelled : slug;
}

/** A remote on github.com whose path is the owner and the name, with or
 *  without a trailing `/`: a URL or `[user@]github.com:owner/name`. The host
 *  may be `ssh.github.com` or `www.github.com`, which the server reads as
 *  github.com too. */
const GITHUB_REMOTE =
  /^(?:(?:https?|ssh|git|git\+ssh):\/\/(?:[^@/]+@)?(?:ssh\.|www\.)?github\.com(?::\d+)?\/|(?:[^@/:]+@)?(?:ssh\.|www\.)?github\.com:)[^/:]+\/[^/]+\/*$/i;

/** The candidate as `code.repos` is told it. A remote on github.com is named
 *  with its host (`github.com/owner/name`), which lets the server ask GitHub
 *  whether it is a fork; any other is the slug alone, and the server names
 *  that to no code host. */
function statedCandidate(remoteUrl, slug) {
  return GITHUB_REMOTE.test(readReference(remoteUrl)) ? `github.com/${slug}` : slug;
}

// What one `code.repos` lookup takes (`CodeReposInput` in
// server/code/api/models_repos.py): the entries of its `repos`, and the
// characters of one, counted as the server counts them. The server refuses a
// lookup over either whole, which reads as no answer.
export const LOOKUP_ENTRIES_MAX = 8;
export const LOOKUP_ENTRY_CHARS_MAX = 256;

/**
 * The checkout's repository candidates, in match order, as
 * [{slug, stated, via, name, at}]: `origin`, then `upstream`, then every other
 * remote in `git remote` order (via "remote:<name>"), then the configured repository
 * (`resolveCodeRepo`: LOOM_CODE_REPO, the `code_repo` option or config key;
 * via "configured"). The first readable candidate wins, so a checkout's own
 * index comes first and the configured repository serves a session outside
 * any checkout, or one whose checkout has no index. A slug is the last two
 * parts of the reference's reduction (`repoSlug`), lower-case owner/name, or
 * the one part of a bare configured name (`loom`); `stated` is what the
 * lookup sends for the candidate (`statedCandidate`) and `name` the slug as
 * the reference spells it (`spelledSlug`); `at` is a remote's `host/path`
 * (`candidateAt`), absent for the configured repository; de-duplicated; one
 * bounded git call, none outside a checkout. A remote and the configured
 * repository are read as repository references (`readReference`) and a
 * candidate's `slug`, `stated` and `name` are taken from the reduction of the
 * value read (`identityParts`), so none of the three holds a user info or a
 * login, and one longer than a reference may be is no candidate. Neither is a
 * remote or a configured repository with no repository identity: a path on
 * the machine, or an `@`, a `?` or a `#`, written or percent-encoded, or a
 * `\` in a part of its reduction. Nor is a configured name of two parts with
 * an `@` in its first and no `:` before its `/` (`configuredParts`).
 * The answer is what one lookup takes (`withinLookup`), so every caller names
 * the candidates that are asked about.
 */
export function checkoutRemotes(root, env = process.env) {
  const out = root ? gitRemotes(root) : [];
  const read = readReference(resolveCodeRepo(env));
  // The last two parts, or the one part of a bare name; null for no candidate.
  const slug = configuredParts(read).slice(-2).join("/") || null;
  if (slug && !out.some((c) => c.slug === slug)) {
    out.push({ slug, stated: statedCandidate(read, slug), via: "configured", name: spelledSlug(read, slug) });
  }
  return withinLookup(out, slug);
}

/** `candidates` as one lookup takes them, in their order: none whose `stated`
 *  is longer than LOOKUP_ENTRY_CHARS_MAX characters, and at most
 *  LOOKUP_ENTRIES_MAX. Of more, `origin`, `upstream` and the configured
 *  repository (`configured`, its slug, null for none: a remote that names it
 *  is listed once, as the remote) are kept and the other remotes fill the
 *  rest in their order. */
function withinLookup(candidates, configured) {
  // A `stated` is a reduction of a reference: its characters are counted whole.
  const sendable = candidates.filter((c) => [...c.stated].length <= LOOKUP_ENTRY_CHARS_MAX);
  if (sendable.length <= LOOKUP_ENTRIES_MAX) return sendable;
  const kept = (c) => c.via === "origin" || c.via === "upstream" || c.slug === configured;
  let room = LOOKUP_ENTRIES_MAX - sendable.filter(kept).length;
  return sendable.filter((c) => kept(c) || room-- > 0);
}

/** A candidate's `host/path`: its remote's as `remoteAt` reads it, else every
 *  part of the remote's reduction (`identityParts`), the host folded as
 *  `remoteAt` folds it. The reduction names a host in forms `remoteAt` reads
 *  none from, among them: after a login that holds an `@`, after a
 *  remote-helper prefix, in `login@host/path` written with no `:`, after a
 *  user info written with no scheme, and in `host/owner/name` written with no
 *  scheme. A candidate with no host is matched on its name on any host, so
 *  the rows of such a remote are compared with the host its id is derived
 *  from. "" for a reduction of two parts whose remote holds no `:` and no
 *  `@`: an owner and a name written alone name no host. */
function candidateAt(remoteUrl) {
  const at = remoteAt(remoteUrl);
  if (at) return at;
  const [host, ...path] = identityParts(remoteUrl);
  const hosted = path.length > 1 || (path.length === 1 && /[:@]/.test(readReference(remoteUrl)));
  return hosted ? `${HOST_ALIASES[host] || host}/${path.join("/")}` : "";
}

/** The checkout's own remotes as candidates (see `checkoutRemotes`). */
function gitRemotes(root) {
  const lines = remoteLines(root);
  const rank = (n) => (n === "origin" ? 0 : n === "upstream" ? 1 : 2);
  const ordered = lines.map((r, i) => ({ ...r, i })).sort((a, b) => rank(a.name) - rank(b.name) || a.i - b.i);
  const out = [];
  for (const r of ordered) {
    const slug = repoSlug(r.url);
    if (!slug || out.some((c) => c.slug === slug)) continue;
    const via = r.name === "origin" || r.name === "upstream" ? r.name : `remote:${r.name}`;
    out.push({
      slug,
      stated: statedCandidate(r.url, slug),
      via,
      name: spelledSlug(r.url, slug),
      at: candidateAt(r.url),
    });
  }
  return out;
}

/** The candidate slugs alone (see `checkoutRemotes`). */
export function checkoutRepoSlugs(root, env = process.env) {
  return checkoutRemotes(root, env).map((r) => r.slug);
}

/** Each remote's default branch as the checkout knows it
 *  (`refs/remotes/<remote>/HEAD`), {remote: branch}: one git call. */
function remoteDefaults(root) {
  const out = {};
  for (const line of git(["for-each-ref", "--format=%(refname) %(symref)", "refs/remotes/*/HEAD"], root).split("\n")) {
    const m = line.match(/^refs\/remotes\/([^/]+)\/HEAD refs\/remotes\/\1\/(.+)$/);
    if (m) out[m[1]] = m[2];
  }
  return out;
}

/** The cache entry for a resolved hit, with how it matched. `originAt` is
 *  the `origin` remote's `host/path`. */
function hitEntry(ts, match, st, originAt) {
  const hit = match.hit;
  return {
    ts,
    indexed: true,
    org: hit.org,
    namespace: hit.namespace,
    repo: hit.repo || "",
    branch: hit.branch || "",
    // The repository's default branch as the server names it, and the remote
    // the hit was matched through: the code hook's unchanged check takes its
    // base commit from that remote's copy of `branch`.
    defaultBranch: String(hit.default_branch || ""),
    remoteName: remoteNameOf(match.via),
    prefixes: st?.path_prefixes || [],
    asOf: st?.git_head || hit.git_head || "",
    fetchedAt: st?.clone_fetched_at || "",
    matchedVia: match.via || "",
    checkoutSlug: match.checkoutSlug || "",
    own: match.via === "origin" && ownRepository(hit, originAt),
    // Whether the server said which host the repository is on (`repo_key`),
    // and where the entry came from: what the status check explains `own` by.
    keyed: Boolean(hit.repo_key),
    source: String(hit.source || ""),
    // A first index still being built (`queued`, `cloning`, `indexing`,
    // `embedding`, `error`; "" for an operator's entry and `ready`), and
    // whether the vector leg answers yet.
    stage: String(hit.stage || ""),
    searchable: hit.searchable !== false,
    coverage: typeof hit.embedding_coverage === "number" ? hit.embedding_coverage : 1,
    primaryNamespace: primaryNamespaceOf(hit),
    // While the repository's own Markdown files are not documents: what turning
    // them on does and who can, worded for the person, which `/loom-setup`
    // relays as it is; "" while they are, and from a server that says nothing.
    documentsNotice: typeof hit.documents?.notice === "string" ? hit.documents.notice : "",
    // Whether memories naming the repository's PRs and issues are checked for
    // being out of date (`code.index_status`'s `event_coverage`), for the
    // client status check; null from a server that answers none.
    eventCoverage: st?.event_coverage
      ? { state: String(st.event_coverage.state || ""), line: String(st.event_coverage.line || "") }
      : null,
    // What the primer reads of the status answer, kept for a process that
    // takes this entry from the cache; null when the server did not answer it.
    status: st
      ? {
          repo: typeof st.repo === "string" ? st.repo : "",
          git_head: st.git_head || "",
          clone_fetched_at: st.clone_fetched_at || "",
          fetch_overdue: st.fetch_overdue === true,
          // The repository groups holding the namespace; an older server names none.
          groups: Array.isArray(st.groups) ? st.groups.filter((g) => typeof g === "string") : [],
        }
      : null,
  };
}

// --- one lookup at a time -------------------------------------------------------
// A claim is a file that says which process is asking about a checkout, and
// until when. It is taken with an exclusive create, so of two processes that
// start together one asks and the other waits for the cache entry.
const CLAIM_POLL_MS = 20;
/** Past the asker's own bound: its last request may still be answered. */
const CLAIM_GRACE_MS = 500;
/** No lookup is given longer, so a claim that says more is not one of ours. */
const CLAIM_MAX_MS = 60 * 1000;
/** A hit this young is the session's own: its headers helper and its first
 *  hook start together, and the one that asks second takes the first's
 *  answer even when the first has already finished. A miss is asked again. */
const RECENT_HIT_MS = 5000;

function claimPath(key, tmp, asked) {
  return askedStatePath("lookup", key, tmp, asked);
}

/** Whether the claim at `file` is held: its time has not passed and its
 *  process is still running. */
function claimHeld(file) {
  const claim = readJsonFile(file, {});
  const left = Number(claim.until) - Date.now();
  if (!(left > 0 && left <= CLAIM_MAX_MS)) return false;
  try {
    process.kill(Number(claim.pid), 0);
    return true;
  } catch {
    // No such process, or one of another user under a reused id: the asker is gone.
    return false;
  }
}

/**
 * Remove the claim of `key` if it is still `dead`, the claim this process
 * read there as left by one that died. Two processes can read the same dead
 * claim, and the second would remove the live one the first has created
 * since. So the file is moved aside, which one process alone can do to it,
 * and anything but that dead claim goes back, unless a third process has
 * taken the lookup meanwhile.
 */
export function dropClaim(key, dead, tmp = os.tmpdir(), asked = {}) {
  const file = claimPath(key, tmp, asked);
  const aside = checkoutStatePath(`lookup-aside-${process.pid}`, key, tmp);
  try {
    fs.renameSync(file, aside);
    const moved = readJsonFile(aside, null);
    if (!moved || moved.pid !== dead.pid || moved.until !== dead.until) fs.linkSync(aside, file);
  } catch {
    // Gone already, or taken again: the exclusive create decides.
  }
  removeFile(aside);
}

/** Take the lookup of `key` for `ms`: true when this process holds it. */
function takeClaim(key, ms, tmp, asked) {
  const file = claimPath(key, tmp, asked);
  if (claimHeld(file)) return false;
  // A claim that reads as one and is not held was left by a process that
  // died: it is replaced. A file that does not read (a claim being written,
  // a file that is not ours) is left, and the create below fails on it.
  const dead = readJsonFile(file, null);
  if (dead) dropClaim(key, dead, tmp, asked);
  try {
    // An exclusive create follows no link and replaces no file.
    const until = Date.now() + Math.min(ms, CLAIM_MAX_MS - CLAIM_GRACE_MS) + CLAIM_GRACE_MS;
    fs.writeFileSync(file, JSON.stringify({ pid: process.pid, until }), { flag: "wx", mode: 0o600 });
    return true;
  } catch {
    // Another process took it in between, or tmp cannot be written.
    return false;
  }
}

/** The entry another process's lookup of `key` writes, waited for while that
 *  process holds its claim and until `deadline`: an entry written since
 *  `since`, so not one an earlier lookup left. null when no definite answer
 *  came, and this process asks for itself. The claim is read after the first
 *  wait: one being written in this instant does not read as held yet. */
async function awaitedEntry(key, { since, deadline, tmp, asked }) {
  const file = claimPath(key, tmp, asked);
  for (let waited = false; ; waited = true) {
    const entry = readCache(key, Date.now(), tmp, asked);
    if (entry && !entry.unresolved && entry.ts >= since) return entry;
    if (Date.now() >= deadline || (waited && !claimHeld(file))) return null;
    await new Promise((r) => setTimeout(r, CLAIM_POLL_MS));
  }
}

/**
 * One lookup for the checkout at `root`: one `code.repos` naming the
 * checkout's candidates, then one `code.index_status` for the hit. Writes
 * the shared cache. Returns {entry, status, remotes}; `status` is what the
 * entry keeps of the status answer.
 *
 * It takes no entry cached before the call, except a hit of the last few
 * seconds (RECENT_HIT_MS). While another process is asking about the same
 * checkout it waits for that answer instead of asking again, no longer than
 * its own bound, and asks when none came. `cache: false` asks the server and
 * neither reads nor writes the shared cache: for a caller whose candidates
 * may differ from the hooks' (the status script, whose shell lacks the
 * `code_repo` option).
 */
export async function lookupIndexedRepo(root, opts = {}) {
  const { env = process.env, tmp = os.tmpdir() } = opts;
  const remotes = checkoutRemotes(root, env);
  const key = scopeKey(root, env);
  const bearer = opts.token === undefined ? resolveToken() : opts.token;
  const asked = { serverUrl: opts.serverUrl, token: bearer };
  // Without a candidate or a token nothing is asked, so there is nothing to share.
  if (!key || !remotes.length || !bearer || opts.cache === false) return askIndexedRepo(root, remotes, bearer, opts);
  const since = Date.now();
  const recent = readCache(key, since, tmp, asked);
  if (recent?.indexed && since - recent.ts < RECENT_HIT_MS) {
    return { entry: recent, status: recent.status || null, remotes };
  }
  const budget = opts.timeoutMs ?? resolveTimeoutMs(env);
  let mine = takeClaim(key, budget, tmp, asked);
  if (!mine) {
    const entry = await awaitedEntry(key, { since, deadline: since + budget, tmp, asked });
    if (entry) return { entry, status: entry.status || null, remotes };
    mine = takeClaim(key, budget, tmp, asked);
  }
  try {
    const timeoutMs = Math.max(MIN_STATUS_MS, since + budget - Date.now());
    return await askIndexedRepo(root, remotes, bearer, { ...opts, timeoutMs, boundMs: budget });
  } finally {
    if (mine) removeFile(claimPath(key, tmp, asked));
  }
}

/** The lookup's requests, and its cache write. `timeoutMs` bounds the
 *  requests; `boundMs`, the whole lookup's bound (unset, the requests'), is
 *  what an unresolved entry keeps. */
async function askIndexedRepo(
  root,
  remotes,
  bearer,
  {
    env = process.env,
    now = Date.now,
    tmp = os.tmpdir(),
    consumer = "claude-code-shunt",
    serverUrl = undefined,
    post = postBounded,
    timeoutMs = undefined,
    boundMs = undefined,
    cache = true,
  } = {},
) {
  const slugs = remotes.map((r) => r.slug);
  const branch = root ? git(["rev-parse", "--abbrev-ref", "HEAD"], root) : "";
  const localDefaults = root ? remoteDefaults(root) : {};
  const started = now();
  let entry = { ts: started, indexed: false };
  if (slugs.length && bearer) {
    // Name the repository so the server answers with that
    // entry alone, give the once-per-window lookup its own bound, and never
    // record a lookup that did not answer as "not indexed" — that entry is
    // `unresolved` and retried on the next call, not in ten minutes.
    // Both calls share one deadline, so a server that stalls costs the
    // caller one bound, not two.
    const budget = timeoutMs ?? resolveTimeoutMs(env);
    const deadline = Date.now() + budget;
    const full = remotes.filter((r) => r.slug.includes("/")).map((r) => r.stated);
    // Read from the token itself, unverified: it only picks the refusal's words. A token
    // minted for its creator's own subject has one set of rows, as `code.repos` reads it.
    const { sub, creator } = decodeTokenClaims(bearer);
    const delegated = Boolean(creator) && creator !== sub;
    let repos = await post("code.repos", { consumer, repos: full }, { token: bearer, serverUrl, timeoutMs: budget });
    let match = candidateLookupOutcome(repos, remotes, branch, delegated, localDefaults);
    if (!match.hit && !match.unresolved && full.length < slugs.length && full.length) {
      // A bare configured name needs the whole readable listing to match on.
      const left = Math.max(MIN_STATUS_MS, deadline - Date.now());
      repos = await post("code.repos", { consumer, repos: [] }, { token: bearer, serverUrl, timeoutMs: left });
      match = candidateLookupOutcome(repos, remotes, branch, delegated, localDefaults);
    }
    if (match.unresolved) {
      // `by` names the hook whose lookup went unanswered: the prompt hook asks
      // again after one a session made as it started. `boundMs` is how long
      // it had: a hook with a longer bound asks again (`standsFor`).
      entry = { ts: now(), indexed: false, unresolved: true, by: consumer, boundMs: boundMs ?? budget };
    } else if (match.hit) {
      const left = Math.max(MIN_STATUS_MS, deadline - Date.now());
      const status = await post(
        "code.index_status",
        { org: match.hit.org, namespace: match.hit.namespace, consumer },
        { token: bearer, serverUrl, timeoutMs: left },
      );
      entry = hitEntry(now(), match, status, remotes.find((r) => r.via === "origin")?.at || "");
    } else {
      // Stamped when it is answered, as a hit is: a process waiting for this
      // lookup takes an entry written since it began to wait.
      entry = { ts: now(), indexed: false, ...(match.unreadable ? { unreadable: match.unreadable } : {}) };
    }
  }
  const key = scopeKey(root, env);
  const asked = { serverUrl, token: bearer };
  if (key && cache) {
    // A lookup that timed out does not replace an answer another process
    // wrote while it asked (the hook beside a slower headers helper): it takes
    // it. An answer from before the lookup began is not one.
    const current = entry.unresolved ? readCache(key, now(), tmp, asked) : null;
    if (current && !current.unresolved && current.ts >= started)
      return { entry: current, status: current.status || null, remotes };
    writeCache(key, entry, tmp, asked);
  }
  return { entry, status: entry.status || null, remotes };
}

/**
 * Resolve (and cache) the indexed repository for the checkout at `root`:
 * the shared cache where its entry stands for this caller's bound
 * (`standsFor`), else `lookupIndexedRepo`. Every hook that needs the
 * checkout's index (shunt, MCP headers, primer, blast radius, prompt pack,
 * test gate) goes through here, so they agree.
 * `post` and `token` are injectable for tests.
 */
export async function resolveIndexedRepo(root, opts = {}) {
  const key = scopeKey(root, opts.env || process.env);
  if (!key) return { ts: Date.now(), indexed: false };
  const asked = { serverUrl: opts.serverUrl, token: opts.token };
  const cached = readCache(key, (opts.now || Date.now)(), opts.tmp || os.tmpdir(), asked);
  if (cached && standsFor(cached, opts.timeoutMs ?? resolveTimeoutMs(opts.env || process.env))) return cached;
  return (await lookupIndexedRepo(root, opts)).entry;
}

/** The repository's primary code namespace, where its team file rules live. */
export function primaryNamespaceOf(hit) {
  return String((hit && hit.primary_namespace) || "");
}
