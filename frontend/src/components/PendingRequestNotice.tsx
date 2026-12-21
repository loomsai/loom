import { useState } from "react";
import { Alert } from "./ui/Alert";
import { Button } from "@clickhouse/click-ui/Button";
import type { MyNamespaceEntry } from "../api";
import { invalidateShared } from "../lib/sharedReads";
import { toast, toastError } from "./Toast";
import { confirmAction } from "./ConfirmDialog";
import { IconButton } from "./IconButton";
import { relativeTime, sentenceCase } from "../lib/format";
import { roleWord } from "../lib/namespace";
import { claimStanding, withdrawWords } from "../lib/namespaceUpdate";
import { useStore } from "../lib/state";
import { withdrawRequest } from "../lib/membership";

/** The pending request `PendingRequestBanner` found on the namespace in use: who it waits on,
 *  so a refused call isn't mysterious, with Withdraw and Dismiss. */
export function PendingRequestNotice({
  org,
  entry,
  onWithdrawn,
}: {
  org: string;
  entry: MyNamespaceEntry;
  onWithdrawn: () => void;
}) {
  const [dismissed, setDismissed] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const whoami = useStore((s) => s.whoami);

  if (dismissed) return null;

  const word = (role: string) => roleWord(entry.kind, role);
  const requested = word(entry.pending_role || entry.role);
  const admin = word("admin");
  // A member's request waits beside the role they hold; a pending row is the request itself.
  const held = entry.status !== "pending";
  const { claimed, uncapped } = claimStanding(whoami, entry.namespace);
  // Access no row caps (`claimStanding`) may give more than a grant, or than nothing; and a
  // repository may be readable by its org, which this row cannot tell. The notice then says
  // only what the request leaves held, or nothing of access.
  const silent = uncapped || entry.kind === "code";
  const admins = entry.pending_admins || [];
  const since = entry.pending_since || entry.joined_at;

  const onCancel = async () => {
    if (
      !(await confirmAction({
        title: `Withdraw your ${requested} request on ${entry.namespace}?`,
        message: withdrawWords({ held, claimed, kind: entry.kind }),
        confirmLabel: "Withdraw",
      }))
    )
      return;
    setCancelling(true);
    try {
      await withdrawRequest(org, entry.namespace);
      toast(`Withdrew ${requested} request on ${entry.namespace}`, "ok");
      // The shared list_mine read still holds the request: a switch back would show it again.
      invalidateShared("mine:");
      onWithdrawn();
    } catch (e) {
      toastError("Cancel failed", e);
    } finally {
      setCancelling(false);
    }
  };

  return (
    <div className="px-6 xl:px-8 mt-4 relative">
      <Alert
        state="warning"
        size="medium"
        customIcon="clock"
        text={
          <div className="pr-8">
            <p>
              Your <strong>{requested}</strong> request on <span className="font-mono">{entry.namespace}</span> is
              awaiting approval.{" "}
              {held
                ? `You keep your ${uncapped ? "current" : word(entry.role)} access meanwhile.`
                : silent
                  ? null
                  : "The request itself gives no access until an admin approves it."}
            </p>
            {admins.length > 0 && (
              <p className="text-xs mt-1">
                {sentenceCase(`${admin}s`)} who can approve:{" "}
                {admins
                  .map((a) => (
                    <span key={a} className="font-mono">
                      {a}
                    </span>
                  ))
                  .reduce<React.ReactNode[]>((acc, el, i) => {
                    if (i > 0) acc.push(<span key={`sep-${i}`}>, </span>);
                    acc.push(el);
                    return acc;
                  }, [])}
                {since && <> · requested {relativeTime(since)}</>}
              </p>
            )}
            <div className="mt-2">
              <Button type="secondary" htmlType="button" onClick={onCancel} loading={cancelling}>
                Withdraw request
              </Button>
            </div>
          </div>
        }
      />
      <IconButton
        icon="cross"
        size="sm"
        label="Dismiss"
        onClick={() => setDismissed(true)}
        className="absolute top-2 right-8 xl:right-10"
      />
    </div>
  );
}
