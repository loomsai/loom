// The line of work a hook serves: the checkout's repository and branch and the
// session's lineage (the session it continues across resume, compaction and
// fork, lib/session-lineage.mjs). The hooks send it as request headers, so the
// server serves a session or branch note only on its own line, and a capture
// sends it as tags, so a fact the user tied to this session or branch is
// stored with what it applies to.
//
// No branch is named on the default branch (`refs/remotes/<remote>/HEAD`, else
// `main` or `master`) or on a detached HEAD: a branch note there holds for the
// session. Imports nothing; the git, scope and lineage readers are passed in.

export const BRANCH_RE = /^[a-z0-9._/+-]{1,200}$/;
// As the server parses `X-Loom-Lineage` (`request_repo._LINEAGE`).
export const LINEAGE_RE = /^[a-z0-9][a-z0-9_.:-]{0,127}$/;

/** A branch name as the server reads it: trimmed and lowercased, "" when it
 *  does not fit BRANCH_RE (`fact_scope.normalize_branch`). */
export function normalizeBranch(raw) {
  const branch = String(raw ?? "")
    .trim()
    .toLowerCase();
  return BRANCH_RE.test(branch) ? branch : "";
}

/** The checkout's branch at `cwd`: "" on a detached HEAD, outside a
 *  repository, and on the default branch (the remote's HEAD of `upstream` or
 *  `origin`, else `main` and `master`). At most two git calls. */
export function currentBranch(cwd, { git }) {
  const head = git(["symbolic-ref", "-q", "--short", "HEAD"], cwd, { timeoutMs: 1000 });
  if (!head) return "";
  const refs = git(
    ["for-each-ref", "--format=%(symref:short)", "refs/remotes/upstream/HEAD", "refs/remotes/origin/HEAD"],
    cwd,
    { timeoutMs: 1000 },
  );
  // `origin/main` names the default branch `main`.
  const named = String(refs || "")
    .split("\n")
    .map((r) => r.trim().replace(/^[^/]+\//, ""))
    .filter(Boolean);
  const defaults = new Set((named.length ? named : ["main", "master"]).map(normalizeBranch));
  const branch = normalizeBranch(head);
  return defaults.has(branch) ? "" : branch;
}

/** The line of `payload`'s session and checkout:
 *  `{ repo: "repo:<id>" | "", branch, lineage, session }`, each "" when
 *  unknown. A branch is read only in a repository. */
export function lineOf(payload, { git, resolveScope, lineageOf, env = process.env }) {
  const session = String(payload?.session_id ?? "")
    .trim()
    .toLowerCase();
  const cwd = payload?.cwd;
  let repo = "";
  try {
    const scope = resolveScope(cwd);
    repo = scope?.repo?.id ? `repo:${scope.repo.id}` : "";
  } catch {
    repo = "";
  }
  const branch = repo ? currentBranch(cwd, { git }) : "";
  let lineage = "";
  if (session) {
    try {
      lineage = String(lineageOf(session, { env }) || session).toLowerCase();
    } catch {
      lineage = session;
    }
  }
  return { repo, branch, lineage: LINEAGE_RE.test(lineage) ? lineage : "", session };
}

/** The request headers of `line`: `X-Loom-Repo`, `X-Loom-Branch` and
 *  `X-Loom-Lineage`, each only when known (a branch only beside a repository)
 *  and when `redact` leaves it as it is. Spelled as `repoHeader` spells them,
 *  so a caller's own header replaces one. */
export function lineHeaders(line, redact = (s) => s) {
  const headers = {};
  const put = (name, value) => {
    if (value && redact(value) === value) headers[name] = value;
  };
  put("X-Loom-Repo", line?.repo || "");
  if (line?.repo) put("X-Loom-Branch", normalizeBranch(line.branch));
  if (LINEAGE_RE.test(String(line?.lineage ?? ""))) put("X-Loom-Lineage", line.lineage);
  return headers;
}

/** The tags a capture of `line` carries beside its scope's: `branch:<b>` on a
 *  branch, and `lineage:<id>` when the session continues another (its own id
 *  is the capture's `session_id` already), each only when `redact` leaves it
 *  as it is, as `lineHeaders` sends them. */
export function lineTags(line, redact = (s) => s) {
  const tags = [];
  const put = (prefix, value) => {
    if (value && redact(value) === value) tags.push(prefix + value);
  };
  put("branch:", line?.repo ? normalizeBranch(line.branch) : "");
  const lineage = String(line?.lineage ?? "");
  if (LINEAGE_RE.test(lineage) && lineage !== String(line?.session ?? "").toLowerCase()) {
    put("lineage:", lineage);
  }
  return tags;
}
