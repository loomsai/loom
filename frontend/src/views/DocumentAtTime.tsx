/**
 * A document as recorded at a past time, or one revision of it, inside the Library's
 * document panel: what happened to it since, its passages of then, and the list of its
 * revisions (`knowledge.get` with `known_as_of` or `revision`, `knowledge.inspect` of
 * the one document).
 */
import { useEffect, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Icon } from "@clickhouse/click-ui/Icon";
import { type DocumentRevision, documentRevisions, type Identity, type KnowledgeDocument } from "../api";
import { SINCE } from "../lib/pastTimeWords";
import { ListTime } from "../components/ui/ListTime";
import { humanizeError } from "../lib/errorWords";

/** Why the Library's writes are off while it shows a past time. */
export const PAST_READ_ONLY = 'The Documents page shows a past time. Clear "As recorded at" to change documents.';

/** Said for a list of revisions the server did not answer. */
export const REVISIONS_NOT_READ = "The revisions of this document could not be read.";

/** The mark of a document restored after the time asked with no recorded delete time. */
export const MAYBE_DELETED = "may have been deleted then";

/** The answer of a read at a time or of a revision: the marks, then the text of then. */
export function DocumentAtTime({ doc }: { doc: KnowledgeDocument }) {
  if (!doc.found) {
    return (
      <p className="rounded-lg bg-surface-2 p-4 text-sm text-text-muted">
        No document was recorded at this address then.
      </p>
    );
  }
  const since = doc.since ? SINCE[doc.since] : null;
  const passages = doc.passages ?? [];
  return (
    <section aria-label="Document as recorded then" className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
        {since && <Badge size="sm" state={since.state} text={since.text} />}
        {doc.restored_since && <Badge size="sm" state="warning" text={MAYBE_DELETED} />}
        {doc.recorded_at && (
          <span>
            Recorded <ListTime time={doc.recorded_at} quiet />
          </span>
        )}
        {doc.superseded_at && (
          <span>
            Replaced <ListTime time={doc.superseded_at} quiet />
          </span>
        )}
      </div>
      {doc.as_recorded === "identified" && doc.since !== "deleted" && (
        <p className="text-xs text-text-muted">
          The title and tags are today's; the passages are the ones recorded then.
        </p>
      )}
      <div className="max-h-[max(12rem,calc(75vh-18rem))] overflow-auto rounded-lg bg-surface-2 p-3">
        {doc.as_recorded === "exact" ? (
          <pre className="m-0 whitespace-pre-wrap break-words font-sans text-xs text-text">
            {doc.content || "(no extracted text)"}
          </pre>
        ) : (
          <ol className="space-y-3" aria-label="Passages recorded then">
            {passages.map((p) => (
              <li key={`${p.doc_version}:${p.chunk_idx}`}>
                <div className="text-xs text-text-muted">
                  Passage {p.chunk_idx + 1}
                  {p.revision ? ` · revision ${p.revision}` : ""}
                  {p.section_path?.length ? ` · ${p.section_path.join(" › ")}` : ""}
                </div>
                <pre className="m-0 whitespace-pre-wrap break-words font-sans text-xs text-text">{p.content}</pre>
              </li>
            ))}
          </ol>
        )}
      </div>
    </section>
  );
}

/** The document's ingestions, newest first; choosing one opens that revision. An
 *  ingestion that recorded no revision number cannot be asked for and is only listed.
 *  The list is read when it is opened, never with the panel: `knowledge.inspect` is
 *  charged to the namespace's write-shaped rate bucket. */
export function DocumentRevisions({
  place,
  sourceUri,
  shown,
  onChoose,
}: {
  place: Pick<Identity, "org" | "namespace">;
  sourceUri: string;
  /** The revision the panel shows, when it shows one. */
  shown: number | null;
  onChoose: (revision: number) => void;
}) {
  const [open, setOpen] = useState(false);
  const [rows, setRows] = useState<DocumentRevision[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const { org, namespace } = place;
  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    setRows(null);
    setError(null);
    documentRevisions({ org, namespace }, sourceUri, { signal: ctrl.signal })
      .then((found) => {
        if (ctrl.signal.aborted) return;
        // Null is a read that failed or a copy that keeps no history, never "none".
        if (found === null) setError(REVISIONS_NOT_READ);
        else setRows(found);
      })
      .catch((e: unknown) => {
        if (!ctrl.signal.aborted) setError(humanizeError(e, { read: true }));
      });
    return () => ctrl.abort();
  }, [open, org, namespace, sourceUri]);
  return (
    <section aria-label="Revisions" className="mt-4 border-t border-border">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center justify-between px-1 py-2.5 text-xs text-text-muted hover:text-text hover:bg-surface-2 transition-colors"
      >
        <span>Revisions</span>
        <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />
      </button>
      {open && error && (
        <p role="alert" className="px-1 pb-3 text-xs text-text-muted">
          {error}
        </p>
      )}
      {open && !error && rows === null && <p className="px-1 pb-3 text-xs text-text-muted">Reading the revisions…</p>}
      {open && rows?.length === 0 && <p className="px-1 pb-3 text-xs text-text-muted">No stored revision.</p>}
      {open && !!rows?.length && (
        <ul className="space-y-1 px-1 pb-3">
          {rows.map((r) => (
            <li key={r.doc_version} className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
              {r.revision > 0 ? (
                <button
                  type="button"
                  className="underline text-text"
                  aria-current={shown === r.revision || undefined}
                  onClick={() => onChoose(r.revision)}
                >
                  Revision {r.revision}
                </button>
              ) : (
                <span>No revision number</span>
              )}
              <span>
                recorded <ListTime time={r.recorded_at} quiet />
              </span>
              {r.retired_at ? (
                <span>
                  retired <ListTime time={r.retired_at} quiet />
                </span>
              ) : (
                <Badge size="sm" state="success" text="live" />
              )}
              <span>
                {r.passages} passage{r.passages === 1 ? "" : "s"}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
