// The line and actions under a deleted memory in Memories → Recently deleted. A decision
// the cascade deleted for good (its document was removed for privacy) offers nothing; one
// it retired with its document offers that document's restore, which brings the decision
// back with it, before a restore of the decision alone.
import { Button } from "@clickhouse/click-ui/Button";
import { useEffect, useState } from "react";
import { listKnowledge, type KnowledgeEntry, type MemoryListEntry, restoreKnowledge, restoreMemory } from "../../api";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { Unavailable } from "../../components/ui";
import { ListTime } from "../../components/ui/ListTime";
import {
  cascadeKind,
  documentsOfDecisions,
  labelOf,
  newerThanRestoreWindow,
  purgedText,
  restoreToast,
} from "../../lib/deletedDocuments";
import { restoreText, utcDate } from "../../lib/format";

type Place = { org: string; namespace: string; agent: string };

// The deleted documents one read asks for, and the reads at most: a decision of a deletion
// older than the restore window cannot come back, so the pages stop there.
const DELETED_READ = 500;
const DELETED_READS_MAX = 4;

export const PRIVACY_LINE = "Deleted for good because its source document was removed for privacy";
export const RETIRED_LINE = "Retired because its source document was deleted";
const DECISION_ONLY_CONFIRM = {
  title: "Restore this decision?",
  message:
    "Its source document is still deleted, so it will be kept as a decision a person chose to keep and marked 'Source gone'.",
  confirmLabel: "Restore",
};

/** The deleted document each restorable decision id maps to, read once while `enabled`
 *  (the person may restore and a cascade-retired decision is listed): null until read, and
 *  empty when the read failed or the server does not know `deleted_only`. */
export function useDocumentsOfDecisions(
  org: string,
  namespace: string,
  enabled: boolean,
  version: number,
): Map<string, KnowledgeEntry> | null {
  const [docs, setDocs] = useState<Map<string, KnowledgeEntry> | null>(null);
  useEffect(() => {
    if (!enabled) {
      setDocs(null);
      return;
    }
    const ctrl = new AbortController();
    void (async () => {
      const rows: KnowledgeEntry[] = [];
      let cursor: string | undefined;
      try {
        for (let read = 0; read < DELETED_READS_MAX; read++) {
          const r = await listKnowledge(
            { org, namespace },
            { deletedOnly: true, limit: DELETED_READ, cursor, signal: ctrl.signal },
          );
          if (r.ignored_args?.includes("deleted_only")) break;
          rows.push(...r.rows);
          if (!r.next_cursor || !newerThanRestoreWindow(rows)) break;
          cursor = r.next_cursor;
        }
      } catch {
        // Unread: every decision keeps the restore of the decision alone.
      }
      if (!ctrl.signal.aborted) setDocs(documentsOfDecisions(rows));
    })();
    return () => ctrl.abort();
  }, [org, namespace, enabled, version]);
  return docs;
}

export function DeletedMemoryFooter({
  entry,
  place,
  restoreReason,
  restores = true,
  docs,
  onRestored,
}: {
  entry: MemoryListEntry;
  place: Place;
  /** Why the person may not restore here; null when they may. */
  restoreReason: string | null;
  /** False on a repository's trunk, whose review restores nothing: the line alone. */
  restores?: boolean;
  /** The deleted document of each restorable decision id; null while unread. */
  docs: Map<string, KnowledgeEntry> | null;
  onRestored: () => void;
}) {
  const kind = cascadeKind(entry.source_trace);
  const doc = kind === "retired" && entry.memory_id ? (docs?.get(entry.memory_id) ?? null) : null;

  const restoreDecision = async (confirmFirst: boolean) => {
    if (confirmFirst && !(await confirmAction(DECISION_ONLY_CONFIRM))) return;
    // The place carries only (org, namespace, agent): user_id and session_id ride beside
    // the key.
    const r = await restoreMemory({ ...place, agent: entry.agent || "-" }, entry.memory_key, {
      user_id: entry.user_id || "-",
      session_id: entry.session_id || "-",
    });
    if (r.restored) {
      toast(`Restored ${entry.memory_key}`, "ok");
      onRestored();
    } else if (r.expired) {
      toast("Outside the 14-day grace window — can't restore", "error");
    } else {
      toast("Nothing to restore", "info");
    }
  };

  const restoreDocument = async (d: KnowledgeEntry) => {
    const label = labelOf(d);
    const ok = await confirmAction({
      title: `Restore ${label}?`,
      message:
        "The document comes back, and with it the decisions retired with it in the last 14 days, this one included.",
      confirmLabel: "Restore document",
    });
    if (!ok) return;
    try {
      const r = await restoreKnowledge({ org: place.org, namespace: place.namespace }, d.source_uri);
      if (r.restored) toast(restoreToast(label, r), "ok");
      else if (r.reason === "purged") toast(purgedText(label, r.purge_cause, r.purged_at), "info");
      else toast(`${label} was not restored.`, "info");
      onRestored();
    } catch (e) {
      toastError("Restore failed", e);
    }
  };

  if (kind === "privacy") {
    return (
      <div className="mt-1 py-1 text-xs text-text-muted" data-testid="deleted-for-privacy">
        {PRIVACY_LINE}
      </div>
    );
  }
  const line = doc
    ? `Retired because its source document ${labelOf(doc)} was deleted. Restoring the document${
        doc.decisions_restorable_until ? ` by ${utcDate(doc.decisions_restorable_until)}` : ""
      } brings this decision back with it.`
    : kind === "retired"
      ? RETIRED_LINE
      : null;
  return (
    <div className="mt-1 flex items-center justify-between gap-2 py-1 text-xs text-text-muted">
      <span>
        {line ?? (
          <>
            Deleted <ListTime time={entry.tombstoned_at} quiet /> · {restoreText(entry.tombstoned_at)}
          </>
        )}
      </span>
      {restores && (
        <span className="flex shrink-0 items-center gap-1">
          {doc && (
            <Unavailable reason={restoreReason}>
              <Button
                type="secondary"
                htmlType="button"
                className="list-row-control"
                onClick={(ev) => {
                  ev.stopPropagation();
                  void restoreDocument(doc);
                }}
              >
                Restore its document…
              </Button>
            </Unavailable>
          )}
          <Unavailable reason={restoreReason}>
            <Button
              type="empty"
              htmlType="button"
              className="list-row-control"
              onClick={(ev) => {
                ev.stopPropagation();
                void restoreDecision(kind === "retired");
              }}
            >
              {doc ? "Restore this decision only…" : kind === "retired" ? "Restore…" : "Restore"}
            </Button>
          </Unavailable>
        </span>
      )}
    </div>
  );
}
