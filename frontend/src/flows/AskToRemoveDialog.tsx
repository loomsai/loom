/**
 * Ask to remove… on a meeting transcript, a Slack thread or a decision from one: the
 * participant asks the namespace's admins to keep the item out of Loom or to remove their
 * words from it (`knowledge.reports.request_removal`, a viewer's op). The request reaches
 * the admins with the person's name and email, and the person follows it under Reports you
 * filed.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import type { Identity } from "../api";
import { NOTE_MAX, requestRemoval, type RemovalTarget, type RemoveWhat } from "../api/reports";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui/Alert";
import { ChoiceGroup, type ChoiceOption } from "../components/ui/ChoiceGroup";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { useMounted } from "../lib/hooks";
import {
  ASK_TO_REMOVE_TITLE,
  keepOutChoice,
  OPEN_REPORTS_FILED,
  REMOVE_MY_WORDS,
  REQUEST_GOES_TO,
  REQUEST_NOTE,
  REQUEST_SENT,
  SEND_REQUEST,
} from "../lib/reportWords";
import { useStore } from "../lib/state";

/** What the server answers for an item the caller cannot read, as for a missing one. */
const NOT_FOUND = "This item can't be read any more, so nothing was sent.";

export interface AskToRemoveProps {
  /** The namespace that holds the item: the request goes to its admins. */
  place: Pick<Identity, "org" | "namespace">;
  target: RemovalTarget;
  /** "meeting" or "thread": what the keep-out choice names. */
  noun: "meeting" | "thread";
  onClose: () => void;
}

/** Where the person follows their request: the Review queue's Reports tab, with its Filed
 *  by me filter on for an administrator. */
export function openReportsFiled(namespace: string) {
  useStore.getState().navigate("admin:review_queue", { query: { tab: "reports", filed: "me" }, namespace });
}

export function AskToRemoveDialog({ place, target, noun, onClose }: AskToRemoveProps) {
  const [what, setWhat] = useState<RemoveWhat>("my_words");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mounted = useMounted();
  const choices: readonly ChoiceOption<RemoveWhat>[] = [
    { value: "my_words", label: REMOVE_MY_WORDS },
    { value: "item", label: keepOutChoice(noun) },
  ];

  const send = async () => {
    setBusy(true);
    setError(null);
    try {
      const typed = note.trim();
      await requestRemoval(place, { target, remove_what: what, ...(typed ? { note: typed } : {}) });
      // Stays until it is used or dismissed: its action is where the person follows the request.
      toast(REQUEST_SENT, "ok", {
        stays: true,
        action: { label: OPEN_REPORTS_FILED, run: () => openReportsFiled(place.namespace) },
      });
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      setError(e instanceof ApiError && e.status === 404 ? NOT_FOUND : errorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={ASK_TO_REMOVE_TITLE}
      description={REQUEST_GOES_TO}
      className="w-full max-w-[560px]"
    >
      <div className="space-y-4">
        <ChoiceGroup label="What to remove" value={what} onChange={setWhat} options={choices} disabled={busy} />
        <TextAreaField
          label={REQUEST_NOTE}
          value={note}
          onChange={setNote}
          readOnly={busy}
          maxLength={NOTE_MAX}
          rows={3}
        />
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        <Button type="primary" htmlType="button" loading={busy} onClick={() => void send()}>
          {SEND_REQUEST}
        </Button>
      </ModalFooter>
    </Modal>
  );
}
