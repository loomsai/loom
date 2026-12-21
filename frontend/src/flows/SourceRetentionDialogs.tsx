/**
 * A source row's Cancel on a pending change, for a namespace admin: stop the deletion.
 * Loaded on first use, behind `lazy()`.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { setSourceRetention, setSourceRules } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { momentAhead } from "../lib/format";
import {
  isRuleChange,
  KEEP_PENDING,
  STOP_DELETION,
  STOP_DELETION_TITLE,
  stopDeletionBody,
  typedCounts,
  type PendingChange,
} from "../lib/knowledgeSources";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

/** Stops one pending change: nothing it would delete is deleted, and the values in force
 *  before it stay; an exclusion rule's change is stopped by removing its rule. The toast is
 *  the server's own sentence of what it kept. */
export function StopDeletionDialog({
  org,
  namespace,
  name,
  change,
  onClose,
  onDone,
}: {
  org: string;
  namespace: string;
  name: string;
  change: PendingChange;
  onClose: () => void;
  /** The server answered: the list is read again. */
  onDone: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const id = { org, namespace };
      const body = { cancel_pending: change.id };
      const said = isRuleChange(change)
        ? (await setSourceRules(id, name, body)).removed
        : (await setSourceRetention(id, name, body)).restored;
      toast(said || `Stopped the pending deletion of ${name}.`, "ok");
      onDone();
      onClose();
    } catch (e) {
      setError(humanizeError(e));
      // A change that applied or went in the meantime is no longer on the row.
      if (e instanceof ApiError && (e.code === "RESOURCE_NOT_FOUND" || e.detail.reason === "change_applied")) onDone();
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      width={460}
      title={STOP_DELETION_TITLE}
      description={stopDeletionBody(change)}
      footer={
        <>
          <CancelButton label={KEEP_PENDING} disabled={busy} />
          <Button type="primary" htmlType="button" loading={busy} onClick={() => void submit()}>
            {STOP_DELETION}
          </Button>
        </>
      }
    >
      <p className="text-sm">
        {typedCounts(change.by_type, change.documents)} from <span className="font-mono">{name}</span> would be deleted{" "}
        {momentAhead(change.deletes_at)}.
      </p>
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
