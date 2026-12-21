/**
 * "Leave out of content checks": knowledge.update_metadata `check: false` on one document,
 * which keeps it out of the near-duplicate and size checks across later writes. Offered on
 * each place of a content finding and in the document preview.
 */
import { useState } from "react";
import { updateKnowledgeMetadata } from "../api";
import { docsText } from "../lib/docsText";
import { useMounted } from "../lib/hooks";
import { NotAppliedError, requireApplied } from "../lib/notApplied";
import { toastError } from "./Toast";
import { Alert, Unavailable } from "./ui";
import { BusyButton } from "./ui/BusyButton";

export function LeaveOutOfChecks({
  org,
  namespace,
  sourceUri,
  reason,
  left,
  onLeft,
}: {
  org: string;
  namespace: string;
  sourceUri: string;
  /** Why the caller cannot write the document, or null. */
  reason: string | null;
  /** The document was left out here already. */
  left: boolean;
  onLeft: (sourceUri: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  // A server a release behind stored the call without `check`: the document stays in.
  const [unapplied, setUnapplied] = useState("");
  const mounted = useMounted();
  if (left) {
    return (
      <span className="text-xs text-text-muted" role="status">
        {docsText("ui.checks.left_out")}
      </span>
    );
  }
  const leaveOut = async () => {
    setBusy(true);
    setUnapplied("");
    try {
      const answer = await updateKnowledgeMetadata({ org, namespace }, sourceUri, { check: false });
      requireApplied("knowledge.update_metadata", answer, ["check"], {
        labels: { check: docsText("ui.checks.leave_out") },
      });
      onLeft(sourceUri);
    } catch (e) {
      if (!(e instanceof NotAppliedError)) toastError(docsText("ui.checks.leave_out_failed", { uri: sourceUri }), e);
      else if (mounted.current) setUnapplied(e.message);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <>
      <Unavailable reason={reason}>
        <BusyButton busy={busy} type="empty" htmlType="button" onClick={() => void leaveOut()}>
          {docsText("ui.checks.leave_out")}
        </BusyButton>
      </Unavailable>
      {unapplied && <Alert role="status" state="warning" size="small" text={unapplied} />}
    </>
  );
}
