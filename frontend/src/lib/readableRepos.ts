/** The repositories a person may name as the one documents describe (a namespace's
 *  `document_repo`, a source's `repo`): the code repositories they read, one per repository. */
import { useEffect, useState } from "react";
import type { CodeRepoSummary } from "../api/code";
import { sharedCodeRepos } from "./sharedReads";

/** A Select's value for no repository: a Select takes no empty value, and a repository's key
 *  always holds a slash. */
export const NO_REPO = "none";

/** The value a repository is chosen by, and sent as: its key with its host, else its name. */
export const repoValue = (r: CodeRepoSummary) => r.repo_key || r.repo;

/** The repositories the caller reads, one per repository (a branch row each), by name. */
export function readableRepos(rows: readonly CodeRepoSummary[]): CodeRepoSummary[] {
  const seen = new Map<string, CodeRepoSummary>();
  for (const r of rows) if (r.readable !== false && !seen.has(repoValue(r))) seen.set(repoValue(r), r);
  return [...seen.values()].sort((a, b) => a.repo.localeCompare(b.repo));
}

/** The readable repositories of `org`, read only while `wanted`; none when the read fails. */
export function useReadableRepos(org: string, wanted: boolean): CodeRepoSummary[] {
  const [repos, setRepos] = useState<CodeRepoSummary[]>([]);
  useEffect(() => {
    if (!wanted) return;
    let live = true;
    sharedCodeRepos(org)
      .then((rows) => live && setRepos(readableRepos(rows)))
      .catch(() => live && setRepos([]));
    return () => {
      live = false;
    };
  }, [org, wanted]);
  return repos;
}
