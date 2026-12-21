/**
 * Releasing or purging one held value, from a source's Held panel. It shows the item and
 * asks once, with no typing, then sends the call with `confirm` set to the item id.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { knowledgeSourceHeld } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ListTime } from "../components/ui";
import { ApiError } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { heldDoneWords, type HeldAnswer, type HeldItem } from "../lib/knowledgeSources";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

/** The refusal of a value that cannot be opened: no resend passes it. */
export const SEALING_UNAVAILABLE =
  "Held values can't be opened on this server: the secret they were sealed under is not set. An operator fixes this in the deployment's settings.";

export function HeldItemDialog({
  org,
  namespace,
  name,
  item,
  action,
  onClose,
  onDone,
}: {
  org: string;
  namespace: string;
  /** The source's name. */
  name: string;
  item: HeldItem;
  action: "release" | "purge";
  onClose: () => void;
  /** The server answered the release or the purge. */
  onDone: (out: HeldAnswer) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A value that cannot be opened: no resend passes until an operator fixes the deployment.
  const [blocked, setBlocked] = useState(false);
  const purge = action === "purge";
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await knowledgeSourceHeld({ org, namespace }, name, {
        action,
        item_id: item.item_id,
        confirm: item.item_id,
      });
      toast(heldDoneWords(out), "ok");
      onDone(out);
    } catch (e) {
      const sealed = e instanceof ApiError && e.detail.reason === "sealing_unavailable";
      setBlocked(sealed);
      setError(sealed ? SEALING_UNAVAILABLE : humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open
      layer="confirm"
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      title={purge ? "Purge this held value?" : "Release this held value?"}
      description={
        purge
          ? "Its placeholder becomes a mask, and the value is deleted for good."
          : "The value goes back into the document's text, where search finds it."
      }
      footer={
        <>
          <CancelButton disabled={busy} />
          {!blocked && (
            <Button type={purge ? "danger" : "primary"} htmlType="button" loading={busy} onClick={() => void submit()}>
              {purge ? "Purge" : "Release"}
            </Button>
          )}
        </>
      }
    >
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
        <dt className="text-text-muted">Document</dt>
        <dd className="min-w-0 break-words">{item.title || item.source_uri}</dd>
        <dt className="text-text-muted">Kind</dt>
        <dd className="font-mono">{item.kind}</dd>
        <dt className="text-text-muted">Held</dt>
        <dd>
          <ListTime time={item.held_at} />
        </dd>
      </dl>
      <p className="whitespace-pre-wrap break-words font-mono text-xs text-text-muted">{item.preview}</p>
      {purge && <p className="text-sm">Deletes earlier versions of this document.</p>}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
