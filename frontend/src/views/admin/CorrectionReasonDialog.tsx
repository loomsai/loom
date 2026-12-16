import { useId, useRef, useState, type FormEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { cancelCorrection, getCorrection } from "../../api/corrections";
import { Alert, fieldError, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { errorLine } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";

/** The op's bound on a stored reason. */
const REASON_MAX = 500;

export interface CorrectionReasonDialogProps {
  org: string;
  namespace: string;
  correctionId: string;
  title: string;
  description: string;
  /** The button that closes the dialog and sends nothing. */
  keepLabel: string;
  submitLabel: string;
  /** Why the dialog cannot be left while the write runs. */
  waitReason: string;
  /** Read the correction before the write and send nothing unless it is still open: on
   *  one that closed with a plan the same call rejects that plan. */
  openOnly?: boolean;
  onClose: () => void;
  /** The write ran, or `openOnly` found the correction closed: it is out of date. */
  onDone: () => void;
}

/**
 * A reason for `knowledge.corrections.cancel`, the one call that cancels an open
 * correction and rejects a plan. One write runs at a time, and nothing is sent again
 * without a press. A refusal is one alert in the dialog, in the server's words, and the
 * dialog stays open with what was typed.
 */
export function CorrectionReasonDialog({
  org,
  namespace,
  correctionId,
  title,
  description,
  keepLabel,
  submitLabel,
  waitReason,
  openOnly = false,
  onClose,
  onDone,
}: CorrectionReasonDialogProps) {
  const [reason, setReason] = useState("");
  // The field error shows from the first press on.
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [line, setLine] = useState<string | null>(null);
  // Set before the first render that shows `busy`: a second press in the same turn sends nothing.
  const inFlight = useRef(false);
  const mounted = useMounted();
  const id = useId();
  const typed = reason.trim();

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (inFlight.current) return;
    if (!typed) {
      setChecked(true);
      document.getElementById(`${id}reason`)?.focus();
      return;
    }
    inFlight.current = true;
    setBusy(true);
    setLine(null);
    let sent = false;
    try {
      // The server judges the correction as it is now.
      const now = openOnly ? await getCorrection({ org, namespace }, correctionId) : null;
      if (!now || (now.found && now.correction?.state === "open")) {
        sent = true;
        await cancelCorrection({ org, namespace }, correctionId, typed);
      }
      // Either way the detail and the list behind it read again.
      if (mounted.current) onDone();
    } catch (error) {
      // A failure of the read before the write left nothing behind.
      if (mounted.current) setLine(errorLine(error, { read: !sent }));
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      // Escape, Close and a press beside the dialog do nothing while the write runs.
      onOpenChange={(open) => !open && !busy && onClose()}
      title={title}
      description={description}
      className="w-full max-w-[520px]"
    >
      <form noValidate className="space-y-4" onSubmit={(e) => void submit(e)}>
        <TextAreaField
          id={`${id}reason`}
          label="Reason"
          value={reason}
          onChange={setReason}
          readOnly={busy}
          maxLength={REASON_MAX}
          rows={3}
          {...fieldError(`${id}error`, checked && !typed ? "Enter a reason." : null)}
        />
        {line && <Alert role="alert" state="danger" text={line} />}
        <ModalFooter>
          <Unavailable reason={busy ? waitReason : null}>
            <Button type="secondary" htmlType="button" onClick={onClose}>
              {keepLabel}
            </Button>
          </Unavailable>
          <BusyButton type="danger" htmlType="submit" busy={busy}>
            {submitLabel}
          </BusyButton>
        </ModalFooter>
      </form>
    </Modal>
  );
}
