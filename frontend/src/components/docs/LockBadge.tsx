import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import type { KnowledgeEntry } from "../../api";
import { docsText } from "../../lib/docsText";
import { shortDay } from "../../lib/format";
import { writerLabel } from "../../lib/guardedWrite";

/** The tag a repository's mirrored document carries (`repo_documents.KIND_TAG`). */
const REPO_FILE_TAG = "source-kind:repo_file";

/** A document's protection as a list row and the document view carry it. */
export interface Protection {
  protected_by?: string | null;
  protected_at?: string | null;
  protected_prefix?: string | null;
}

/** What protects the document, in words: its own protection first, its protector named as
 *  the server's notes name a writer, else the prefix of its place that covers it; "" for
 *  neither. */
export function protectionWords(p: Protection): string {
  if (p.protected_by) {
    const name = writerLabel(p.protected_by);
    const day = shortDay(p.protected_at);
    return day ? docsText("ui.review.protected_by_day", { name, day }) : docsText("ui.review.protected_by", { name });
  }
  if (p.protected_prefix == null) return "";
  return p.protected_prefix === ""
    ? docsText("ui.review.protected_all")
    : docsText("ui.review.protected_under", { prefix: p.protected_prefix });
}

/** A repository's document is read-only in Loom except to its mirror: it is protected in
 *  the repository, not here. */
export function isRepositoryDocument(r: Pick<KnowledgeEntry, "source_uri" | "tags">): boolean {
  return r.source_uri.startsWith("repo-doc:") && (r.tags ?? []).includes(REPO_FILE_TAG);
}

/** The lock a protected document shows: who protected it and when, or the prefix that
 *  covers it. With `onRemove`, a document protected one by one offers Remove protection
 *  (its setter or an admin of its place may; the server decides). */
export function LockBadge({
  protection,
  onRemove,
  removing = false,
  compact = false,
}: {
  protection: Protection;
  onRemove?: () => void;
  removing?: boolean;
  /** A list row's form: the lock alone, its words for assistive technology and on hover. */
  compact?: boolean;
}) {
  const words = protectionWords(protection);
  if (!words) return null;
  if (compact) {
    return (
      <span className="inline-flex shrink-0 items-center text-text-muted" title={words} data-testid="lock-badge">
        <Icon name="lock" size="xs" aria-hidden="true" />
        <span className="sr-only">{words}</span>
      </span>
    );
  }
  return (
    <span className="inline-flex flex-wrap items-center gap-2 text-xs text-text-muted" data-testid="lock-badge">
      <span className="inline-flex items-center gap-1">
        <Icon name="lock" size="xs" aria-hidden="true" />
        {words}
      </span>
      {onRemove && protection.protected_by && (
        <Button type="secondary" htmlType="button" onClick={onRemove} loading={removing} disabled={removing}>
          {docsText("ui.review.remove_protection")}
        </Button>
      )}
    </span>
  );
}
