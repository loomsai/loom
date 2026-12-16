// Test environments that mean the same on every OS. A test names a home
// and a temp directory with HOME and TMPDIR; Node on Windows reads
// USERPROFILE for os.homedir() and TEMP/TMP for os.tmpdir(), and a Windows
// process needs SystemRoot to open a socket.
import assert from "node:assert/strict";
import fs from "node:fs";

const WINDOWS = process.platform === "win32";

/** `env` plus the Windows names for its HOME and TMPDIR, and SystemRoot. */
export function hostEnv(env) {
  if (!WINDOWS) return env;
  const out = { SystemRoot: process.env.SystemRoot, ...env };
  if (env.HOME !== undefined) out.USERPROFILE = env.HOME;
  if (env.TMPDIR !== undefined) {
    out.TEMP = env.TMPDIR;
    out.TMP = env.TMPDIR;
  }
  return out;
}

/** Run `fn` with this process's environment variables set as `vars` names
 *  them (`undefined` unsets one); the old values are back once `fn` (or the
 *  promise it returns) settles. */
export function withEnv(vars, fn) {
  const put = (values) => {
    for (const [k, v] of Object.entries(values)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  };
  const saved = Object.fromEntries(Object.keys(vars).map((k) => [k, process.env[k]]));
  const restore = () => put(saved);
  put(vars);
  let result;
  try {
    result = fn();
  } catch (e) {
    restore();
    throw e;
  }
  if (result && typeof result.then === "function") return result.finally(restore);
  restore();
  return result;
}

/** Run `fn` with this process's temp directory at `tmp`, for helpers that
 *  read os.tmpdir() in process. */
export function withTmpdir(tmp, fn) {
  const names = WINDOWS ? ["TMPDIR", "TEMP", "TMP"] : ["TMPDIR"];
  return withEnv(Object.fromEntries(names.map((n) => [n, tmp])), fn);
}

/** Assert `file`'s permission bits are `mode`, where there are any: NTFS has
 *  no mode bits beyond read-only, and a file under the user's profile or temp
 *  directory is private by the ACL it inherits. */
export function assertMode(file, mode) {
  if (!WINDOWS) assert.equal(fs.statSync(file).mode & 0o777, mode, `${file} mode`);
}
