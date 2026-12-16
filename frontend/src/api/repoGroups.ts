// The repository groups client: an org's groups as the caller sees them, the set that
// creates a group or replaces its members, and the delete. Imported by path, so it loads
// with the page that uses it and not at boot.
import { post } from "../api";
import type { RequestOpts } from "../api";

/** The server's bounds on a group (server/code/domain/repo_groups.py): its name pattern
 *  (`GROUP_NAME_RE`), its member count and its description length.
 *  tests/unit/test_repo_groups_domain.py keeps them equal. */
export const GROUP_NAME_PATTERN = "^[a-z0-9][a-z0-9-]{0,62}$";
export const MIN_GROUP_MEMBERS = 2;
export const MAX_GROUP_MEMBERS = 16;
export const GROUP_DESCRIPTION_MAX = 280;

/** A repository group as one caller sees it. Not `RepoGroup`, which views/Code.tsx uses
 *  for a repository with its branches. */
export interface RepositoryGroup {
  repo_group: string;
  /** The members the caller can read or request access to, in stored order. */
  members: string[];
  description: string;
  /** The caller reads every member that is still indexed. */
  readable: boolean;
  /** The caller administers every member: it may set and delete the group. */
  maintainer: boolean;
  /** Members the caller can request access to. */
  unreadable: string[];
  /** Members the caller cannot see: counted, never named. */
  hidden_members: number;
  /** Members no longer indexed; every op skips them. */
  not_indexed: number;
  /** The stored version: send it as `if_version` to replace this version only. */
  version: number;
  /** When the group last changed (ISO-8601 UTC). */
  updated_at: string;
}

export interface RepoGroupSetAnswer {
  group: RepositoryGroup;
  /** True when no live group had the name (a deleted group's name counts as free). */
  created: boolean;
  added: string[];
  removed: string[];
}

export interface RepoGroupDeleteAnswer {
  repo_group: string;
  deleted: boolean;
  /** The members the group held, in stored order. */
  members: string[];
}

/** POST /v1/code.repo_group.list: the org's groups with a member the caller reads, by name. */
export async function listRepoGroups(org: string, opts: RequestOpts = {}): Promise<RepositoryGroup[]> {
  const r = await post<{ groups: RepositoryGroup[] }>("/v1/code.repo_group.list", { org }, opts.signal);
  return r.groups;
}

/** POST /v1/code.repo_group.set: create the group or replace its members and description.
 *  `if_version` is the version the page read, 0 to create only; the server answers 409 when
 *  the group is at another version. */
export async function setRepoGroup(
  org: string,
  g: { repo_group: string; members: string[]; description: string; if_version: number },
): Promise<RepoGroupSetAnswer> {
  return post<RepoGroupSetAnswer>("/v1/code.repo_group.set", { org, ...g });
}

/** POST /v1/code.repo_group.delete. */
export async function deleteRepoGroup(org: string, repo_group: string): Promise<RepoGroupDeleteAnswer> {
  return post<RepoGroupDeleteAnswer>("/v1/code.repo_group.delete", { org, repo_group });
}
