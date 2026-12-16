// The directory Claude Code started in, whose `.claude/settings*.json` it
// applies. Its Bash tool keeps a `cd` between calls, so a script the agent
// runs may sit below that directory or outside it. server/cli/doctor_client.py's
// `_claude_start_dir` is the Python twin.
//
// Imports only node: modules and lib/transcript.mjs:
// skills/loom-status/scripts/ensure-node.sh loads it on its own.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { parseLines, readRange } from "./transcript.mjs";

// The transcript's head the doctor reads for working directories.
const HEAD_BYTES = 1 << 20;

/**
 * The directory this session's transcript folder is named for (each UTF-16
 * unit of its path other than a letter or digit as `-`): `here` or one above
 * it, else a working directory the transcript's first megabyte records. The
 * folder is the one under the config directory's projects/ that holds
 * `${CLAUDE_CODE_SESSION_ID}.jsonl`. `here` without a session or a match.
 */
export function claudeStartDir(env = process.env, here = process.cwd()) {
  const id = env.CLAUDE_CODE_SESSION_ID ?? "";
  if (!/^[\w-]+$/.test(id)) return here;
  const projects = path.join(env.CLAUDE_CONFIG_DIR || path.join(env.HOME || os.homedir(), ".claude"), "projects");
  let folder;
  try {
    folder = fs.readdirSync(projects).find((dir) => fs.existsSync(path.join(projects, dir, `${id}.jsonl`)));
  } catch {
    return here;
  }
  if (folder === undefined) return here;
  const named = (dir) => dir.replace(/[^A-Za-z0-9]/g, "-") === folder;
  for (let dir = here; ; dir = path.dirname(dir)) {
    if (named(dir)) return dir;
    if (path.dirname(dir) === dir) break;
  }
  const head = readRange(path.join(projects, folder, `${id}.jsonl`), 0, HEAD_BYTES).toString("utf8");
  const cwds = parseLines(head).flatMap((row) => (typeof row?.cwd === "string" && row.cwd ? [row.cwd] : []));
  return cwds.find(named) ?? here;
}
