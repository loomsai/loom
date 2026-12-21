/**
 * A repository's Markdown files as documents, on its card while the option is on: each file
 * with its trust line and its anchor and decision warnings, opening the document view (the
 * text is read only here: Fix in opens the file). Above them, what was checked of the
 * repository (the server's line), its 30-day trend of open marks, and its possibly stale
 * sections by commit, by decision and by source.
 */
import { lazy, Suspense, useState } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import {
  type CheckStateOut,
  getKnowledge,
  type KnowledgeDocument,
  type KnowledgeEntry,
  listKnowledge,
  type RepoAnchorTotals,
} from "../api";
import { repositoryChecks } from "../api/livingDocs";
import { CheckStateLine } from "../components/docs/CheckStateLine";
import { JumpList, jumpToCallout, MarkedText } from "../components/docs/DocumentText";
import { MarkTrend } from "../components/docs/MarkTrend";
import { useLinkTemplates } from "../components/docs/MarkCallout";
import { TrustLine } from "../components/docs/TrustLine";
import { Loading } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal } from "../components/ui/Modal";
import { docsText } from "../lib/docsText";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { mergeChecks, trustWord } from "../lib/trust";
import { useTrunkWriterReason } from "../lib/trunkRepository";
import { RepoStaleByCommit } from "./RepoStaleByCommit";

const DocumentPanels = lazy(() =>
  import("../components/docs/DocumentPanels").then((m) => ({ default: m.DocumentPanels })),
);

const PAGE = 50;
// What the ingest pass tags a document it made from one of the repository's files.
const FILE_TAGS = ["source-kind:repo_file"];
// The fields a row draws; the living-documents fields ride without being named.
const FIELDS = ["source_uri", "title", "ingested_at"];

/** The repository's own entry of the namespace's repositories: the one checked in this
 *  code namespace. */
const ownEntry = (entries: readonly RepoAnchorTotals[], namespace: string) =>
  entries.find((e) => e.checked.code_namespace === namespace) ?? null;

function FileDialog({
  org,
  namespace,
  entry,
  checks,
  writerReason,
  onClose,
  onChanged,
}: {
  org: string;
  namespace: string;
  entry: KnowledgeEntry;
  checks: readonly CheckStateOut[];
  writerReason: (namespace: string) => string | null;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [doc, setDoc] = useState<KnowledgeDocument | { error: unknown } | null>(null);
  const [nonce, setNonce] = useState(0);
  const templateOf = useLinkTemplates(org, checks);
  const writeReason = writerReason(namespace);
  const place = { org, namespace };
  useAbortableEffect(
    async (signal, live) => {
      try {
        const d = await getKnowledge(place, entry.source_uri, { signal });
        if (live()) setDoc(d);
      } catch (error) {
        if (live()) setDoc({ error });
      }
    },
    [org, namespace, entry.source_uri, nonce],
  );
  // Both keep `doc` until the new answer. A Retry after a failed decision read writes
  // nothing, so it reads the document alone; a write reads the list and the checks too.
  const reread = () => setNonce((n) => n + 1);
  const reload = () => {
    reread();
    onChanged();
  };
  const marks = doc && "found" in doc ? (doc.stale_sections ?? []) : [];
  return (
    <Modal
      open
      onOpenChange={(open) => !open && onClose()}
      title={entry.title || entry.source_uri}
      description={entry.source_uri}
      className="w-full max-w-[900px]"
      initialFocus="dialog"
    >
      {doc === null && <Loading label={entry.title || entry.source_uri} className="h-24" />}
      {doc && "error" in doc && <p className="m-0 text-xs text-danger">{errorLine(doc.error)}</p>}
      {doc && "found" in doc && (
        <>
          <JumpList marks={marks} onJump={(m) => jumpToCallout(m, () => undefined)} />
          <MarkedText
            text={doc.content ?? ""}
            marks={marks}
            templateOf={templateOf}
            target={{ org, namespace, sourceUri: entry.source_uri, revision: doc.revision ?? 0 }}
            owner={doc.text_owner}
            writeReason={writeReason}
            onConfirmed={reload}
            onReload={reload}
            onRetry={reread}
          />
          <Suspense fallback={null}>
            <DocumentPanels
              place={place}
              sourceUri={entry.source_uri}
              revision={doc.revision ?? 0}
              writeReason={writeReason}
              onReload={reload}
              derivedFrom={doc.derived_from}
              properties={doc.properties}
              restsOn={doc.rests_on}
              owner={doc.text_owner}
              onShowDecisionMark={() => {
                const m = marks.find((x) => x.cause === "decision");
                if (m) jumpToCallout(m, () => undefined);
              }}
              onReread={reread}
            />
          </Suspense>
        </>
      )}
    </Modal>
  );
}

type Files = { rows: KnowledgeEntry[]; cursor: string | null; checked: CheckStateOut[] } | { error: unknown } | null;

/** The repository's Markdown files as documents, on its trunk code namespace `namespace`;
 *  `repository` is its `owner/name`. */
export function RepoDocumentsPanel({
  org,
  namespace,
  repository,
}: {
  org: string;
  namespace: string;
  repository: string;
}) {
  const trunkWhy = useTrunkWriterReason(namespace, repository);
  const [files, setFiles] = useState<Files>(null);
  const [repo, setRepo] = useState<RepoAnchorTotals | null>(null);
  const [more, setMore] = useState(false);
  const [open, setOpen] = useState<KnowledgeEntry | null>(null);
  const [nonce, setNonce] = useState(0);
  const page = (cursor: string | undefined, signal?: AbortSignal) =>
    listKnowledge({ org, namespace }, { tags: FILE_TAGS, fields: FIELDS, limit: PAGE, cursor, signal });

  // The files show as soon as the list answers: the namespace report is a far slower read.
  useAbortableEffect(
    async (signal, live) => {
      try {
        const list = await page(undefined, signal);
        if (live()) setFiles({ rows: list.rows, cursor: list.next_cursor, checked: list.checked ?? [] });
      } catch (error) {
        if (live()) setFiles({ error });
      }
    },
    [org, namespace, nonce],
  );
  useAbortableEffect(
    async (signal, live) => {
      try {
        const entries = await repositoryChecks({ org, namespace }, { signal });
        if (live()) setRepo(ownEntry(entries, namespace));
      } catch {
        // A server that serves no check state shows none.
        if (live()) setRepo(null);
      }
    },
    [org, namespace, nonce],
  );

  const loadMore = async () => {
    if (!files || "error" in files || !files.cursor) return;
    setMore(true);
    try {
      const answer = await page(files.cursor);
      setFiles({
        rows: [...files.rows, ...answer.rows],
        cursor: answer.next_cursor,
        checked: mergeChecks(files.checked, answer.checked ?? []),
      });
    } catch (error) {
      setFiles({ error });
    } finally {
      setMore(false);
    }
  };

  const checks = files && !("error" in files) ? files.checked : [];
  return (
    <section aria-label={docsText("ui.repo.documents")} className="space-y-2">
      {repo && <CheckStateLine checks={[repo.checked]} />}
      {repo?.trend && <MarkTrend days={repo.trend} />}
      {files === null && <Loading label={docsText("ui.repo.documents")} className="h-12" />}
      {files && "error" in files && (
        <p className="m-0 text-xs text-text-muted" role="status">
          {errorLine(files.error)}
        </p>
      )}
      {files && "rows" in files && files.rows.length === 0 && (
        <p className="m-0 text-xs text-text-muted">{docsText("ui.repo.no_documents")}</p>
      )}
      {files && "rows" in files && files.rows.length > 0 && (
        <ul className="m-0 list-none space-y-1 p-0" aria-label={docsText("ui.repo.documents")}>
          {files.rows.map((f) => (
            <li key={f.source_uri} className="flex flex-wrap items-center gap-2 text-sm">
              <Link component="button" type="button" size="md" onClick={() => setOpen(f)} className="text-left">
                {f.title || f.source_uri}
              </Link>
              <TrustLine parts={trustWord(f, checks, null)} />
              {(f.anchor_warnings ?? 0) > 0 && (
                <span className="text-xs text-text-muted">
                  {docsText("ui.repo.anchor_warnings", { n: String(f.anchor_warnings) })}
                </span>
              )}
              {(f.decision_warnings ?? 0) > 0 && (
                <span className="text-xs text-text-muted">
                  {docsText("ui.repo.decision_warnings", { n: String(f.decision_warnings) })}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
      {files && "rows" in files && files.cursor && (
        <BusyButton type="secondary" htmlType="button" busy={more} onClick={loadMore}>
          {docsText("ui.dialog.load_more")}
        </BusyButton>
      )}
      {repo && <RepoStaleByCommit org={org} namespace={namespace} repoId={repo.repo} writerReason={trunkWhy} />}
      {open && (
        <FileDialog
          org={org}
          namespace={namespace}
          entry={open}
          checks={checks}
          writerReason={trunkWhy}
          onClose={() => setOpen(null)}
          onChanged={() => setNonce((n) => n + 1)}
        />
      )}
    </section>
  );
}
