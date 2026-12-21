import { type ReactNode, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import type { ConfirmIn, MarkOut } from "../../api/knowledge";
import { CONFIRM_NOTE_MAX, confirmSections } from "../../api/livingDocs";
import { decisionKindWords, decisionParts, type ReadablePart, rememberDecisionVersion } from "../../lib/decisionParts";
import { docsCount, docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { asSentence, errorLine } from "../../lib/errorWords";
import { type WriteConflict, conflictOf, overRevision } from "../../lib/guardedWrite";
import { NotAppliedError, requireApplied } from "../../lib/notApplied";
import { declaration, openParts, partLine } from "../../lib/trust";
import { toast } from "../Toast";
import { WriteConflictNotice } from "../WriteConflictNotice";
import { Alert } from "../ui";
import { BusyButton } from "../ui/BusyButton";
import { Modal, ModalFooter, type ModalProps } from "../ui/Modal";

/** The document a confirm is sent for, at the revision the person read. */
export interface ConfirmTarget {
  org: string;
  namespace: string;
  sourceUri: string;
  revision?: number;
}

/** What the dialog confirms: the mark's open parts (Still accurate), or only its missing
 *  anchors, which a confirm stops tracking (Ignore the missing anchors). */
export type ConfirmMode = "confirm" | "ignore";

/** A mark's confirm entries: its section at the commit read; for a built-from mark, each
 *  open source at its revision now (its last one, with `deleted`, for a deleted source),
 *  then the mark itself when a source is no longer available, which closes the parts that
 *  name none; for a decision mark, each open decision the person reads at its version now. */
export function confirmEntries(mark: MarkOut): ConfirmIn[] {
  switch (mark.cause) {
    case "code":
      return [{ section: mark.section, seen_commit: mark.latest_commit ?? "" }];
    case "source": {
      const parts = openParts(mark);
      const seen = parts.flatMap(({ source: s }) =>
        s?.readable && s.source_uri
          ? [
              {
                section: "",
                seen_source: {
                  namespace: s.namespace ?? "",
                  source_uri: s.source_uri,
                  revision: s.revision_now ?? 0,
                  deleted: s.state === "deleted",
                },
              },
            ]
          : [],
      );
      return parts.some((p) => p.state === "gone") ? [...seen, { section: "", mark_id: mark.mark_id }] : seen;
    }
    case "decision":
      return openParts(mark).flatMap(({ decision: d }) =>
        d?.readable && d.key
          ? [{ section: "", seen_decision: { namespace: d.namespace ?? "", key: d.key, version: d.version_now ?? 0 } }]
          : [],
      );
    default: {
      const never: never = mark.cause;
      throw new Error(`unknown mark cause: ${String(never)}`);
    }
  }
}

/** A readable decision part as the dialog lists it: its scenario and change, whole, then
 *  what a confirm keeps for a decision that left, naming the successor only when the reader
 *  reads it. `pageNs` prints the key as the notes do: bare in the document's namespace. */
function decisionLine({ decision: d }: ReadablePart, pageNs: string): ReactNode {
  const scenario = d.scenario ?? "";
  const key = d.namespace === pageNs ? (d.key ?? "") : `${d.namespace}/${d.key}`;
  const successor = d.successor_readable ? (d.successor_scenario ?? "") : "";
  const keeps =
    d.change_kind === "superseded"
      ? successor
        ? docsText("ui.still_accurate.decision_keeps_superseded", { scenario, key, successor })
        : docsText("ui.still_accurate.decision_keeps_superseded_none", { scenario, key })
      : d.change_kind === "retired"
        ? docsText("ui.still_accurate.decision_keeps_withdrawn", { scenario, key })
        : "";
  return (
    <>
      {scenario} {decisionKindWords(d)}
      {keeps && <span className="block text-text-muted">{keeps}</span>}
    </>
  );
}

/** The decision a 409 `decision_changed` names (its detail's `namespace`, `key` and
 *  `version_now`) with the server's line, or null for any other error. */
function changedDecision(e: unknown): { namespace: string; key: string; versionNow: number; line: string } | null {
  if (!(e instanceof ApiError) || e.status !== 409 || e.detail.reason !== "decision_changed") return null;
  const { namespace, key, version_now: versionNow } = e.detail;
  return typeof namespace === "string" && typeof key === "string" && typeof versionNow === "number"
    ? { namespace, key, versionNow, line: asSentence(e.serverMessage) }
    : null;
}

export interface StillAccurateDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  target: ConfirmTarget;
  mark: MarkOut;
  mode: ConfirmMode;
  /** The mark was closed: the view reads the document again. */
  onConfirmed: () => void;
  /** A conflict's Reload: the person reads the document again before confirming. After a
   *  409 `decision_changed`, every close calls it too, so the view reads the mark again. */
  onReload: () => void;
  /** Where the focus goes as the dialog closes, for a caller whose read after a confirm
   *  unmounts the opener (it prevents the default). */
  onCloseAutoFocus?: ModalProps["onCloseAutoFocus"];
}

/**
 * Still accurate, or Ignore the missing anchors: one confirm of the mark at what the person
 * read (`confirmEntries`), with a required note. A confirm closes every open part of the
 * mark, so the dialog lists each one first. A section whose code or source changed again
 * since is a conflict: nothing is written and the server's note says what changed. So is a
 * document written since the revision read, which the write-conflict notice shows. A
 * decision mark lists only the parts the person reads and counts the others; a decision
 * that changed again since the version read (409 `decision_changed`) shows the server's
 * line as sent, and the version it names is kept for the page view.
 */
export function StillAccurateDialog({
  open,
  onOpenChange,
  target,
  mark,
  mode,
  onConfirmed,
  onReload,
  onCloseAutoFocus,
}: StillAccurateDialogProps) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // A confirm an older server answered without applying: the note stays to send again.
  const [unapplied, setUnapplied] = useState("");
  // The server's note when the section's code changed again since the commit read.
  const [moved, setMoved] = useState<string | null>(null);
  const [conflict, setConflict] = useState<WriteConflict | null>(null);
  // A decision changed again since the version read: any close reads the mark again.
  const [refused, setRefused] = useState(false);
  const stopped = moved !== null || conflict !== null;
  const parts = openParts(mark);
  const decision = mark.cause === "decision";
  const { readable, unreadable, unread } = decisionParts(parts);
  const title = docsText(mode === "ignore" ? "ui.callout.ignore_missing" : "ui.callout.still_accurate");
  const close = () => (refused ? onReload() : onOpenChange(false));

  const submit = async () => {
    if (!note.trim()) {
      setError(docsText(mark.section ? "ui.still_accurate.note_required" : "ui.still_accurate.note_required_document"));
      return;
    }
    setBusy(true);
    setError("");
    setUnapplied("");
    try {
      const answer = await confirmSections(target, target.sourceUri, {
        confirm: confirmEntries(mark),
        note: note.trim(),
        ...overRevision(target.revision ?? 0),
      });
      requireApplied("knowledge.update_metadata", answer, ["confirm"], { labels: { confirm: title } });
      // Both conflicts answer `outcome: "conflict"`; only the code's names a confirm entry.
      if (answer.confirm_results?.some((r) => r.result === "conflict")) {
        setMoved(answer.note ?? "");
        return;
      }
      const conflicted = conflictOf(target.sourceUri, answer);
      if (conflicted) {
        setConflict(conflicted);
        return;
      }
      toast(docsText("ui.still_accurate.done"), "ok");
      onOpenChange(false);
      onConfirmed();
    } catch (e) {
      if (e instanceof NotAppliedError) {
        setUnapplied(e.message);
        return;
      }
      const changed = changedDecision(e);
      if (!changed) {
        setError(errorLine(e));
        return;
      }
      // The server's line as sent: no request id, which reads as a failure to report.
      rememberDecisionVersion(target.org, changed.namespace, changed.key, changed.versionNow);
      setRefused(true);
      setMoved(changed.line);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onOpenChange={(o) => (o ? onOpenChange(true) : close())}
      title={title}
      description={mark.section || undefined}
      onCloseAutoFocus={onCloseAutoFocus}
    >
      <div className="space-y-3 text-sm">
        {mode === "ignore" ? (
          <p className="m-0">{docsText("ui.ignore.text")}</p>
        ) : (
          <>
            <p className="m-0">{docsText(decision ? "ui.still_accurate.decision_body" : "ui.still_accurate.text")}</p>
            <p className="m-0">
              {docsText(
                decision && readable.length < parts.length
                  ? "ui.still_accurate.decision_parts_some"
                  : "ui.still_accurate.parts",
              )}
            </p>
          </>
        )}
        <ul className="m-0 list-disc space-y-1 pl-5 text-xs">
          {decision
            ? readable.map((p) => <li key={p.key}>{decisionLine(p, target.namespace)}</li>)
            : parts.map((p) => (
                <li key={p.key}>{mode === "ignore" ? <code>{declaration(p)}</code> : partLine(p, target.namespace)}</li>
              ))}
        </ul>
        {decision && unreadable.length > 0 && (
          <p className="m-0 text-xs">
            {docsCount("ui.still_accurate.decision_unreadable_parts", unreadable.length)}
            {unread.length === 0 && mark.cannot_check_note ? ` ${mark.cannot_check_note}` : ""}
          </p>
        )}
        {decision && unread.length > 0 && (
          <p className="m-0 text-xs">{docsCount("ui.still_accurate.decision_unread_parts", unread.length)}</p>
        )}
        <TextAreaField
          id={`still-accurate-note-${mark.mark_id}`}
          label={docsText("ui.still_accurate.note")}
          value={note}
          onChange={setNote}
          rows={3}
          maxLength={CONFIRM_NOTE_MAX}
          disabled={busy || stopped}
        />
        {moved !== null && (
          <Alert
            role="alert"
            state="warning"
            text={
              <span className="flex flex-wrap items-center gap-2">
                <span>{moved}</span>
                <Button type="secondary" htmlType="button" onClick={onReload}>
                  {docsText("ui.still_accurate.reload")}
                </Button>
              </span>
            }
          />
        )}
        {conflict && <WriteConflictNotice act="edit" conflict={conflict} onReload={onReload} />}
        {unapplied && <Alert role="status" state="warning" text={unapplied} />}
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={close}>
          {docsText("ui.dialog.cancel")}
        </Button>
        {!stopped && (
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={submit}>
            {title}
          </BusyButton>
        )}
      </ModalFooter>
    </Modal>
  );
}
