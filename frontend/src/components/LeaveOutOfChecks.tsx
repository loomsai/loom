/**
 * "Leave out of content checks": knowledge.update_metadata `check: false` on one document,
 * which keeps it out of the near-duplicate and size checks across later writes. Offered on
 * each place of a content finding and in the document preview.
 */
import { useState } from "react";
import { updateKnowledgeMetadata } from "../api";
import { docsText } from "../lib/docsText";
import { useMounted } from "../lib/hooks";
import { notApplied } from "../lib/notApplied";
import { toast, toastError } from "./Toast";
import { Unavailable } from "./ui";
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
    try {
      const answer = await updateKnowledgeMetadata({ org, namespace }, sourceUri, { check: false });
      // a server a release behind stores the call without `check` and names it ignored
      if (notApplied(answer, ["check"]).length > 0) {
        toast(docsText("ui.checks.leave_out_not_applied", { uri: sourceUri }), "error");
        return;
      }
      onLeft(sourceUri);
    } catch (e) {
      toastError(docsText("ui.checks.leave_out_failed", { uri: sourceUri }), e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <Unavailable reason={reason}>
      <BusyButton busy={busy} type="empty" htmlType="button" onClick={() => void leaveOut()}>
        {docsText("ui.checks.leave_out")}
      </BusyButton>
    </Unavailable>
  );
}
