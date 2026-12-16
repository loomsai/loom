// The repository cache as a hook's lookup leaves it. Its file is keyed by
// the checkout, the server asked and the token (lib/repo-scope.mjs), and a
// test learns its stub server's URL after it has prepared the checkout. So
// `seedCache` remembers an entry for a temp directory, and `placeCache`,
// called where a hook is started, writes each remembered entry once for
// that hook's server and token: the hook finds what a lookup of its own
// server would have left, and a hook of another server finds nothing.
import fs from "node:fs";
import { cachePathFor } from "../lib/repo-scope.mjs";

const seeds = new Map();
const placed = new Set();

/** Remember `entry` as the lookup of `root` for hooks that use `tmp`. */
export function seedCache(root, tmp, entry) {
  seeds.set(tmp, [...(seeds.get(tmp) || []).filter((s) => s.root !== root), { root, entry }]);
  for (const key of [...placed]) if (key.startsWith(`${tmp}\n${root}\n`)) placed.delete(key);
}

/** Write the entries remembered for `tmp` as lookups `serverUrl` answered
 *  `token`; one already written for them is left as the hooks changed it. */
export function placeCache(tmp, serverUrl, token) {
  for (const { root, entry } of seeds.get(tmp) || []) {
    const key = `${tmp}\n${root}\n${serverUrl}\n${token}`;
    if (placed.has(key)) continue;
    placed.add(key);
    fs.writeFileSync(cachePathFor(root, tmp, { serverUrl, token }), JSON.stringify(entry));
  }
}
