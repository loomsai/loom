import { useEffect, useState } from "react";
import { type CodeRepoDocuments, type CodeRepoSummary, type CheckStateOut, setCodeRepoDocuments } from "../../api";
import { docsText } from "../../lib/docsText";
import { sharedCodeRepos } from "../../lib/sharedReads";
import { confirmAction } from "../ConfirmDialog";
import { toastError } from "../Toast";

/** What turning the repository's documents on does, as the server words it: "" from a server
 *  that words none, and for a repository whose files would have no address (`repo_id` ""),
 *  which `code.repo.set_documents` refuses to turn on. */
export function enableEffects(entry: Pick<CodeRepoDocuments, "repo_id" | "enable_effects">): string {
  return entry.repo_id ? (entry.enable_effects ?? "") : "";
}

/** Turn on Markdown files as documents for a repository whose documents are off, once the
 *  person has read `effects`, what that does. The stored paths and link template are kept.
 *  Answers the stored option, or null when the person cancelled. */
export async function turnOnDocuments(
  org: string,
  namespace: string,
  entry: Pick<CodeRepoDocuments, "paths" | "link_template">,
  effects: string,
) {
  const ok = await confirmAction({
    title: docsText("ui.repo.enable"),
    message: effects,
    confirmLabel: docsText("ui.repo.enable"),
  });
  if (!ok) return null;
  return setCodeRepoDocuments(org, namespace, {
    enabled: true,
    paths: entry.paths,
    link_template: entry.link_template,
  });
}

/** Turn on repository documents from a check whose repository has them off: offered where
 *  `code.repos` says the caller may (`can_enable`, the op's own gate, which also admits an
 *  admin by token and anyone on a server with auth off) and `enableEffects` words what that
 *  does, read only while such a check is shown; null otherwise. */
export function useEnableDocuments(
  org: string,
  checks: readonly CheckStateOut[],
  onDone: () => void,
): (check: CheckStateOut) => (() => void) | null {
  const off = checks.some((c) => c.documents_off);
  const [rows, setRows] = useState<CodeRepoSummary[]>([]);
  useEffect(() => {
    if (!off) return;
    let live = true;
    sharedCodeRepos(org)
      .then((r) => live && setRows(r))
      .catch(() => live && setRows([]));
    return () => {
      live = false;
    };
  }, [org, off]);
  return (check) => {
    const row = rows.find((r) => r.namespace === check.code_namespace);
    const entry = row?.documents;
    const effects = entry?.can_enable ? enableEffects(entry) : "";
    if (!row || !entry || !effects) return null;
    return () =>
      void turnOnDocuments(org, row.namespace, entry, effects).then(
        (out) => out && onDone(),
        (e) => toastError(docsText("ui.repo.enable"), e),
      );
  };
}
