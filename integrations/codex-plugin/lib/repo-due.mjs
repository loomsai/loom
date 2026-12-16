// Whether a checkout's repository lookup is due, read from the shared cache
// lib/repo-scope.mjs writes ($TMPDIR/loom-shunt-<hash>.json) without loading
// the resolver or the code hook's policy: Codex starts the code hook before
// every shell command, and a command that reads and searches nothing asks
// only this.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { shuntCachePath } from "./loom-client.mjs";
import { readPrivateFile } from "./tmp-state.mjs";

export const CACHE_TTL_MS = 10 * 60 * 1000;
/** How long a cache entry that records "the lookup did not answer" is trusted
 *  before the next tool call retries. Seconds, not the ten minutes a definite
 *  answer gets: a lookup that ran out of time must not be cached as "not
 *  indexed" for ten minutes, or every read passes on a false premise. */
export const UNRESOLVED_TTL_MS = 60 * 1000;

/** Is a cached repository entry still current at `now`? An `unresolved`
 *  entry ages out after `unresolvedTtlMs`; a definite one after `ttlMs`. */
export function cacheIsFresh(entry, now, ttlMs, unresolvedTtlMs = UNRESOLVED_TTL_MS) {
  if (!entry || typeof entry.ts !== "number") return false;
  return now - entry.ts < (entry.unresolved ? unresolvedTtlMs : ttlMs);
}

/** The cached entry for `root` when it is still fresh at `now`, else null.
 *  `asked` ({serverUrl, token}; unset, this process's own) names the cache
 *  file (`shuntCachePath`). */
export function readCache(root, now = Date.now(), tmp = os.tmpdir(), asked = {}) {
  try {
    const c = JSON.parse(readPrivateFile(shuntCachePath(root, tmp, asked)));
    return cacheIsFresh(c, now, CACHE_TTL_MS) ? c : null;
  } catch {
    return null;
  }
}

/** The nearest directory above `cwd` with a `.git` entry, found without
 *  starting git: the checkout's root for a hook that runs on every shell
 *  command. null outside a checkout. */
export function checkoutDir(cwd) {
  for (let dir = path.resolve(String(cwd || ".")); ; dir = path.dirname(dir)) {
    if (fs.existsSync(path.join(dir, ".git"))) return dir;
    if (dir === path.dirname(dir)) return null;
  }
}

/** True when the checkout around `cwd` (`checkoutDir`) has no fresh entry in
 *  the shared cache, so its next lookup asks the server. False outside a
 *  checkout, which has nothing to look up. */
export function lookupDue(cwd, { now = Date.now(), tmp = os.tmpdir() } = {}) {
  const dir = checkoutDir(cwd);
  return Boolean(dir) && !readCache(dir, now, tmp);
}
