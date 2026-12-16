// What a session start says of workstreams: the person binds a session to one
// with `loom: work <name>` (lib/switch-actions.mjs), and the binding lives in
// the session record (lib/session-lineage.mjs).
//
// - A new or cleared session on the record, bound to none, on a branch other
//   than the default, is pointed at the workstream saved from this repository
//   and branch: one session.brief_list beside the primer's other reads. It
//   points only when exactly one open workstream was saved from here in the
//   last 30 days and nothing was saved to the branch brief after it, and it
//   never binds one.
// - A resumed, compacted or forked session bound to a workstream is told
//   which, and a fork how to start separate work.
//
// Imported by the session-start hook only.

import { currentBranch } from "./line-of-work.mjs";
import { checkoutDir, git, planeEnabled, postBounded } from "./loom-client.mjs";
import { msOf } from "./run-intent.mjs";
import { autoBriefKey, briefBranch, spokenAge } from "./session-brief.mjs";
import { boundWorkName, sessionView } from "./session-lineage.mjs";

// How recent a workstream's save from this branch must be to point at it.
const POINTER_DAYS = 30;

/**
 * The start hook's attention provider for a new (`startup`) or cleared
 * (`clear`) session: at most one slot-6 item naming the workstream saved from
 * this repository and branch, worded for the person too. No request where
 * the memory plane is off, without a token, off the record, for a session
 * bound to a workstream, outside a repository with a remote, or on the
 * default branch or a detached HEAD. An older server, which names the
 * filters it does not read, and any failure point at none.
 * @returns {Promise<import("./attention.mjs").AttentionItem[]>}
 */
export async function workPointerProvider({
  scope,
  token,
  serverUrl,
  payload,
  post = postBounded,
  env = process.env,
  now = Date.now(),
}) {
  if (!["startup", "clear"].includes(payload.source) || !planeEnabled("memory", env) || !token) return [];
  const view = sessionView(payload.session_id, { env });
  if (view.off || view.work) return [];
  const cwd = checkoutDir(payload);
  // `currentBranch` only decides whether to look; the filters take the
  // branch as briefs store it.
  if (!scope.repo?.slug || !currentBranch(cwd, { git })) return [];
  const branch = briefBranch(cwd);
  const auto = autoBriefKey(scope.project, branch);
  const listed = await post(
    "session.brief_list",
    {
      org: scope.org,
      namespace: scope.namespace,
      agent: scope.agent,
      key_prefixes: ["work/", auto],
      repo: scope.repo.slug,
      branch,
      saved_within_days: POINTER_DAYS,
      state: "open",
      limit: 3,
    },
    { token, serverUrl },
  );
  if (!listed || listed.ignored_args?.length) return [];
  const items = listed.briefs ?? [];
  const work = items.filter((i) => String(i.brief_key).startsWith("work/"));
  if (work.length !== 1) return [];
  // Null where the server applied no branch filter.
  const savedAt = msOf(work[0].branch_saved_at);
  // The branch brief's key exactly: a prefix would also match `auto/<p>/<b>-x`.
  const branchBrief = items.find((i) => i.brief_key === auto);
  if (!Number.isFinite(savedAt) || (branchBrief && msOf(branchBrief.updated_at) > savedAt)) return [];
  const name = work[0].brief_key.slice(5);
  const age = spokenAge(now - savedAt);
  return [
    {
      slot: 6,
      // The person's notice of one key shows at most once a day; another workstream's is not held back.
      key: `work-pointer:${name}`,
      noun: "workstream",
      line: `Loom: workstream ${name} was saved from this branch; the user may type loom: work ${name} to continue it.`,
      person: `Workstream ${name} was saved from this branch ${age} ago. Type loom: work ${name} to continue it.`,
    },
  ];
}

/** The notice of a resumed, compacted or forked start (`source`) of a session
 *  bound to a workstream in `scope`, at every such start; null otherwise.
 *  `view` is startSession's, whose `forked` marks a fork's first start. */
export function workStartNotice(view, source, scope) {
  const name = boundWorkName(view, scope);
  if (!name || !["resume", "compact", "fork"].includes(source)) return null;
  return {
    priority: 3,
    key: "workstream",
    always: true,
    // The second <name> stays as typed: the bound name would be refused as one that exists.
    text: view.forked
      ? `This fork continues workstream ${name}; for separate work type loom: work new <name>.`
      : `This session continues workstream ${name}.`,
  };
}
