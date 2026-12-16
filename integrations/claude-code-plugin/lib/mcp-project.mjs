// SessionStart knows the checkout; headersHelper runs in the plugin directory.
// Match their common process ancestor by PID and creation time, never shell text.
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { readJsonFile, removeFile, tmpStatePath, touchPrivateFile, writeJsonFile } from "./tmp-state.mjs";

const CHECK_AFTER_MS = 12 * 60 * 60 * 1000;

// Compared without a `.exe` suffix: WMI names a Windows process with it.
const SHELLS = new Set([
  "sh",
  "ash",
  "dash",
  "bash",
  "zsh",
  "ksh",
  "mksh",
  "fish",
  "busybox",
  "cmd",
  "powershell",
  "pwsh",
]);
const isShell = (name) =>
  SHELLS.has(
    String(name || "")
      .toLowerCase()
      .replace(/\.exe$/, ""),
  );
const MAX_ANCESTORS = 3;
export const CONTEXT_WAIT_MS = 1500;

/** One bounded OS query: the process's identity, `{pid, gone: true}` when the OS
 *  answers that no such process runs (Linux has no /proc entry, macOS `ps` exits
 *  1 with no output, the Windows helper exits 2), or null when the query fails
 *  otherwise. Neither of the last two has a `born`, so neither supplies a scope. */
export function processIdentity(
  pid,
  { platform = process.platform, run = execFileSync, read = fs.readFileSync, env = process.env } = {},
) {
  if (!Number.isSafeInteger(pid) || pid < 2) return null;
  try {
    if (platform === "linux") {
      let stat;
      try {
        stat = read(`/proc/${pid}/stat`, "utf8");
      } catch (error) {
        return error?.code === "ENOENT" ? { pid, gone: true } : null;
      }
      const fields = stat
        .slice(stat.lastIndexOf(") ") + 2)
        .trim()
        .split(/\s+/);
      const boot = read("/proc/sys/kernel/random/boot_id", "utf8").trim();
      if (!/^\d+$/.test(fields[1] || "") || !/^\d+$/.test(fields[19] || "") || !boot) return null;
      return {
        pid,
        parent: Number(fields[1]),
        born: `${boot}:${fields[19]}`,
        name: stat.slice(stat.indexOf("(") + 1, stat.lastIndexOf(") ")),
      };
    }
    const opts = {
      encoding: "utf8",
      timeout: 1000,
      windowsHide: true,
      maxBuffer: 16384,
      env: { ...env, LC_ALL: "C", TZ: "UTC" },
    };
    if (platform === "darwin") {
      const output = run("ps", ["-p", String(pid), "-o", "ppid=", "-o", "lstart=", "-o", "ucomm="], opts).trim();
      const match = /^(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(\S+)$/.exec(output);
      return match ? { pid, parent: Number(match[1]), born: match[2], name: match[3] } : null;
    }
    if (platform === "win32") {
      if (pid > 4294967295) return null;
      const root = env.SystemRoot;
      if (typeof root !== "string" || !/^[A-Za-z]:[\\/]/.test(root)) return null;
      const host = path.win32.join(root, "System32", "cscript.exe");
      const helper = fileURLToPath(new URL("../assets/mcp-project-win32.js", import.meta.url));
      const output = run(host, ["//nologo", "//E:JScript", "//B", helper, String(pid)], opts);
      const match = /^((?:[A-Za-z0-9_.!~*'()-]|%[0-9A-F]{2})+)\t(0|[1-9][0-9]{0,9})\t([1-9][0-9]{0,19})\r?\n?$/.exec(
        output,
      );
      if (!match || match[0] !== output) return null;
      const parent = Number(match[2]);
      if (!Number.isSafeInteger(parent) || parent > 4294967295) return null;
      const name = decodeURIComponent(match[1]);
      return name ? { pid, parent, born: match[3], name } : null;
    }
  } catch (error) {
    // Missing OS tooling or a timeout must not select another session.
    if (platform === "darwin" && error?.status === 1 && !String(error.stdout || "").trim()) return { pid, gone: true };
    if (platform === "win32" && error?.status === 2) return { pid, gone: true };
  }
  return null;
}

function contextPath(identity, tmp) {
  const owner = typeof process.getuid === "function" ? process.getuid() : os.homedir();
  return tmpStatePath("mcp-project", `${owner}|${identity.pid}|${identity.born}`, { tmp });
}

export function projectReceiptKey(project, endpoint) {
  if (!project?.identity || !project.session || !endpoint) return null;
  return JSON.stringify([project.identity.pid, project.identity.born, project.session, endpoint]);
}

/** Remove the context files whose client has exited. The stale-state sweep
 *  leaves these alone: a session can keep one MCP connection, and so never
 *  rerun its headers helper, for longer than the sweep's age. A file costs a
 *  process query only once it is older than CHECK_AFTER_MS, and a live one's
 *  time is then refreshed, so each is queried at most twice a day; one call
 *  queries at most `limit` files and leaves the rest to the next. */
export function removeExitedProjects({
  tmp = os.tmpdir(),
  identity = processIdentity,
  now = Date.now(),
  limit = 3,
} = {}) {
  let names = [];
  try {
    names = fs.readdirSync(tmp);
  } catch {
    return;
  }
  for (const name of names) {
    if (!/^loom-mcp-project-[0-9a-f]{12}\.json$/.test(name)) continue;
    const file = path.join(tmp, name);
    try {
      const st = fs.lstatSync(file);
      if (typeof process.getuid === "function" && st.uid !== process.getuid()) continue;
      if (now - st.mtimeMs < CHECK_AFTER_MS) continue;
    } catch {
      continue;
    }
    if (limit-- <= 0) return;
    const client = readJsonFile(file, null)?.identity;
    if (!Number.isSafeInteger(client?.pid) || !client.born) {
      removeFile(file);
      continue;
    }
    const answer = identity(client.pid);
    // Another creation marker is a reused PID, and `gone` the OS saying none
    // runs. A live client and a query that failed (null: a `ps` or WMI
    // timeout) both keep the file, checked again in CHECK_AFTER_MS.
    if (answer && answer.born !== client.born) removeFile(file);
    else touchPrivateFile(file);
  }
}

/** The client process above the hook or helper: the nearest ancestor that is
 *  not a known shell, at most MAX_ANCESTORS up; null when none is found. */
export function clientProcess({ pid = process.ppid, identity = processIdentity, deadline = Infinity } = {}) {
  for (let n = 0; n < MAX_ANCESTORS && pid > 1; n++) {
    const current = identity(pid);
    if (!current?.born || !Number.isSafeInteger(current.parent) || current.parent === current.pid) return null;
    if (!isShell(current.name)) return current;
    pid = current.parent;
    if (Date.now() >= deadline) return null;
  }
  return null;
}

/** `client`'s context file, {identity, cwd, session}, when it is that
 *  client's; null otherwise. */
export function hostContext(client, { tmp } = {}) {
  if (!client) return null;
  const context = readJsonFile(contextPath(client, tmp), null);
  return context?.identity?.born === client.born &&
    context.identity.pid === client.pid &&
    path.isAbsolute(String(context.cwd || "")) &&
    context.session
    ? context
    : null;
}

/** The client's context file: its checkout and session. Written before any
 *  network work. */
export function publishProject(
  payload,
  { pid = process.ppid, identity = processIdentity, client = clientProcess({ pid, identity }), tmp } = {},
) {
  if (!client?.born || !path.isAbsolute(String(payload.cwd || "")) || !payload.session_id) return null;
  const project = { identity: client, cwd: payload.cwd, session: payload.session_id };
  return writeJsonFile(contextPath(client, tmp), project) ? project : null;
}

/** A helper may sit below a shell. Only the nearest client above known shells can match.
 *  A lookup miss leaves the connection without an implicit checkout scope. A match
 *  refreshes the file's time, which puts off `removeExitedProjects`' check of
 *  its client. */
export async function sessionProject({
  pid = process.ppid,
  identity = processIdentity,
  tmp,
  waitMs = CONTEXT_WAIT_MS,
} = {}) {
  const deadline = Date.now() + waitMs;
  const client = clientProcess({ pid, identity, deadline: waitMs > 0 ? deadline : Infinity });
  if (!client) return null;
  do {
    const context = hostContext(client, { tmp });
    if (context) {
      touchPrivateFile(contextPath(client, tmp));
      return context;
    }
    if (Date.now() >= deadline) return null;
    await new Promise((resolve) => setTimeout(resolve, Math.min(25, deadline - Date.now())));
  } while (true);
}
