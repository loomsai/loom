import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import type { MarkOut } from "../../api/knowledge";
import { CONFIRM_MAX, CONFIRM_NOTE_MAX, confirmSections } from "../../api/livingDocs";
import { inTurn } from "../../lib/inTurn";
import { docsText } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { requireApplied } from "../../lib/notApplied";
import { toast } from "../Toast";
import { Alert, Unavailable } from "../ui";
import { BusyButton } from "../ui/BusyButton";
import { Modal, ModalFooter } from "../ui/Modal";
import { sectionName } from "./MarkCallout";

/** One marked section of a group, in its document. */
export interface GroupItem {
  org: string;
  namespace: string;
  sourceUri: string;
  title: string;
  mark: MarkOut;
}

/** How many documents a group confirms at once: each call takes its document's claim. */
const DOCUMENTS_AT_ONCE = 4;

/** The items of the documents in namespaces the caller is not known to lack writer on: the
 *  ones a group counts and sends. */
export const writableItems = (items: readonly GroupItem[], writerReason: (namespace: string) => string | null) =>
  items.filter((it) => writerReason(it.namespace) === null);

/** The items by document. */
function byDocument(items: readonly GroupItem[]): GroupItem[][] {
  const docs = new Map<string, GroupItem[]>();
  for (const it of items) {
    const key = `${it.namespace}\n${it.sourceUri}`;
    docs.set(key, [...(docs.get(key) ?? []), it]);
  }
  return [...docs.values()];
}

/** Why one call did not close its sections' marks, or "" when it did. `action` is the
 *  dialog's words, which name the confirm a server a release behind did not apply. */
async function confirmCall(calls: GroupItem[], note: string, action: string): Promise<string> {
  const { org, namespace, sourceUri } = calls[0];
  try {
    const answer = await confirmSections({ org, namespace }, sourceUri, {
      confirm: calls.map((it) => ({ section: it.mark.section, seen_commit: it.mark.latest_commit ?? "" })),
      note,
    });
    requireApplied("knowledge.update_metadata", answer, ["confirm"], { labels: { confirm: action } });
    if (answer.confirm_results?.some((r) => r.result === "conflict")) return answer.note || sourceUri;
    return "";
  } catch (e) {
    return errorLine(e);
  }
}

/** Why one document's confirm did not close its marks, or "" when it did: its sections at
 *  most `CONFIRM_MAX` to a call, one call after another, each entry with the commit of its
 *  own mark. */
async function confirmDocument(doc: GroupItem[], note: string, action: string): Promise<string> {
  for (let i = 0; i < doc.length; i += CONFIRM_MAX) {
    const failed = await confirmCall(doc.slice(i, i + CONFIRM_MAX), note, action);
    if (failed) return failed;
  }
  return "";
}

export interface GroupConfirmDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The action's words, which title the dialog and its button. */
  title: string;
  items: readonly GroupItem[];
  /** Why the caller may not write `namespace` (`needsRole("writer", ns)` for a known viewer,
   *  the maintainer on a repository's trunk), else null. */
  writerReason: (namespace: string) => string | null;
  onDone: () => void;
}

/**
 * A group confirm: the marked sections it closes, listed first, then one
 * `knowledge.update_metadata` per document (a few documents at a time) with each section's
 * own commit as its `seen_commit`. Only documents the caller may write are sent; the others
 * are named as left out, under each reason they share. A required note goes with every
 * document.
 */
export function GroupConfirmDialog({
  open,
  onOpenChange,
  title,
  items,
  writerReason,
  onDone,
}: GroupConfirmDialogProps) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const writable = writableItems(items, writerReason);
  // The documents left out, by why: a repository's trunk needs its maintainer, another
  // namespace its writer.
  const leftOut = new Map<string, Set<string>>();
  for (const it of items) {
    const reason = writerReason(it.namespace);
    if (reason !== null) leftOut.set(reason, (leftOut.get(reason) ?? new Set()).add(it.title));
  }

  const submit = async () => {
    if (!note.trim()) {
      setError(docsText("ui.still_accurate.note_required"));
      return;
    }
    setBusy(true);
    setError("");
    const docs = byDocument(writable);
    const failures = (await inTurn(docs, DOCUMENTS_AT_ONCE, (d) => confirmDocument(d, note.trim(), title))).filter(
      Boolean,
    );
    setBusy(false);
    const done = docs.length - failures.length;
    if (done) toast(docsText("ui.still_accurate.done_many", { n: String(done) }), "ok");
    if (failures.length) {
      setError(docsText("ui.still_accurate.failed_some", { n: String(failures.length), reason: failures[0] }));
      if (done) onDone();
      return;
    }
    onOpenChange(false);
    onDone();
  };

  return (
    <Modal open={open} onOpenChange={onOpenChange} title={title}>
      <div className="space-y-3 text-sm">
        <p className="m-0">{docsText("ui.still_accurate.text")}</p>
        <p className="m-0">{docsText("ui.still_accurate.sections")}</p>
        <ul className="m-0 list-disc space-y-1 pl-5 text-xs">
          {writable.map((it) => (
            <li key={`${it.namespace}\n${it.sourceUri}\n${it.mark.mark_id}`}>
              <span className="text-text-muted">{it.title}</span> <span>{sectionName(it.mark)}</span>
            </li>
          ))}
        </ul>
        {[...leftOut].map(([reason, names]) => (
          <p key={reason} className="m-0 text-xs text-text-muted">
            {docsText("ui.repo.left_out", { names: [...names].join(", "), reason })}
          </p>
        ))}
        <TextAreaField
          id="group-confirm-note"
          label={docsText("ui.still_accurate.note")}
          value={note}
          onChange={setNote}
          rows={3}
          maxLength={CONFIRM_NOTE_MAX}
          disabled={busy}
        />
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={() => onOpenChange(false)}>
          {docsText("ui.dialog.cancel")}
        </Button>
        <Unavailable reason={writable.length ? null : docsText("ui.repo.none_writable")}>
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={submit}>
            {title}
          </BusyButton>
        </Unavailable>
      </ModalFooter>
    </Modal>
  );
}
