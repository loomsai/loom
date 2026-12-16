import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Alert } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { humanizeError } from "../lib/errorWords";

/** Confirms bringing an earlier text back, for a memory's version or a guide's revision: it
 *  shows the text that becomes current, and `description` says what the write does.
 *  `onSubmit` throws to keep the dialog open with the reason it failed. */
export function RestoreVersionDialog({
  title,
  description,
  text,
  onSubmit,
  onClose,
}: {
  /** What the dialog does, as its button reads ("Restore this version", "Restore revision 2"). */
  title: string;
  description: string;
  /** The text that becomes current. */
  text: string;
  onSubmit: () => Promise<void>;
  onClose: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await onSubmit();
      onClose();
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={title}
      description={description}
      className="w-full max-w-[640px]"
      layer="confirm"
    >
      <div className="space-y-4">
        <pre className="max-h-[40vh] overflow-auto whitespace-pre-wrap break-words rounded border border-border p-3 font-mono text-xs text-text">
          {text}
        </pre>
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        <Button type="primary" htmlType="button" disabled={busy} loading={busy} onClick={() => void submit()}>
          Restore
        </Button>
      </ModalFooter>
    </Modal>
  );
}
