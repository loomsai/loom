// The one place the pages learn whether the picked namespace is a repository's trunk, the
// reason a write there gives and the caller's actor its member rule compares. Only pages
// load it: the shell's index chunk carries none of it, and makes no code.repos read.
import { useCallback, useEffect, useState } from "react";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import type { CodeRepoSummary } from "../api/code";
import { needsMaintainer } from "./callReason";
import { kindOf } from "./namespace";
import { useWriterReason } from "./namespaceRole";
import { sharedCodeRepos } from "./sharedReads";

/** A `code.repos` row's `repo` as `owner/name`: its last two `/`-separated parts, so a
 *  repository on another host reads as one on GitHub does. */
export function repoLabel(repo: string): string {
  return repo.split("/").slice(-2).join("/");
}

/** The repository whose trunk code namespace `namespace` is, as `owner/name`: the trunk's own
 *  `code.repos` row, which names itself as `primary_namespace` only when the caller reads it
 *  (a branch row names the trunk whether or not they do); "" for a branch namespace, a trunk
 *  the caller cannot read, or any other. */
export function trunkRepository(namespace: string, repos: readonly CodeRepoSummary[] | undefined): string {
  const row = namespace
    ? repos?.find((r) => r.namespace === namespace && r.primary_namespace === namespace)
    : undefined;
  return row ? repoLabel(row.repo) : "";
}

/** Whether `namespace` is a repository's trunk, and which: `repository` is its `owner/name`,
 *  "" when it is not one. `code.repos` (shared, cached 120 s) is read only when `wanted` and
 *  the namespace is a code namespace, and asked again at each one, so a page kept across a
 *  namespace switch follows the shared read; any other namespace answers at once, with no
 *  read. `loading` holds until the first read answers, and a failed read answers "not a
 *  trunk". */
export function useTrunkRepository(
  org: string,
  namespace: string,
  mine: readonly MyNamespaceEntry[] | null,
  wanted: boolean,
): { loading: boolean; repository: string } {
  const asks = wanted && kindOf(namespace, mine) === "code";
  // The rows code.repos answered for `org`.
  const [read, setRead] = useState<{ org: string; rows: CodeRepoSummary[] } | null>(null);
  useEffect(() => {
    if (!asks) return;
    let live = true;
    sharedCodeRepos(org)
      .then((rows) => live && setRead({ org, rows }))
      .catch(() => live && setRead({ org, rows: [] }));
    return () => {
      live = false;
    };
  }, [org, namespace, asks]);
  if (!asks) return { loading: false, repository: "" };
  if (read?.org !== org) return { loading: true, repository: "" };
  return { loading: false, repository: trunkRepository(namespace, read.rows) };
}

/** The caller as the server stamps the rows it writes (`trust.actor_for`), which the code
 *  member rule compares a row's `actor` with (`member_writes.assert_own_row`): a trunk's
 *  reader edits and deletes the rows it wrote. null with sign-in off or no subject, where no
 *  member rule applies. */
export function callerActor(whoami: WhoAmI | null): string | null {
  if (!whoami?.authenticated || !whoami.subject) return null;
  return `${whoami.is_service_account === true ? "process:" : "human:"}${whoami.subject}`;
}

/** `useWriterReason` beside a repository's trunk code namespace `trunk` (`repository` its
 *  `owner/name`). A repository grants no writer: a write on its trunk needs its maintainer,
 *  and one in another namespace keeps that namespace's reason. With `trunk` "" it is
 *  `useWriterReason`. */
export function useTrunkWriterReason(trunk: string, repository: string): (namespace: string) => string | null {
  const writerReason = useWriterReason();
  return useCallback(
    (ns: string) => {
      const r = writerReason(ns);
      return r !== null && trunk !== "" && ns === trunk ? needsMaintainer(repository) : r;
    },
    [writerReason, trunk, repository],
  );
}
