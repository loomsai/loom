import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Unavailable } from "../components/ui/Unavailable";
import { ASK_TO_REMOVE } from "../lib/reportWords";
import { useOpReason } from "../lib/useOpReason";
import type { AskToRemoveProps } from "./AskToRemoveDialog";

// The dialog loads when the button first opens it: a page that is only read never fetches it.
const AskToRemoveDialog = lazy(() => import("./AskToRemoveDialog").then((m) => ({ default: m.AskToRemoveDialog })));

/** "Ask to remove…" beside a meeting, a thread or a decision from one: it opens the dialog
 *  that asks the namespace's admins to remove it. It stays in view, unavailable with its
 *  reason, for a caller the namespace's role refuses. */
export function AskToRemoveButton(props: Omit<AskToRemoveProps, "onClose">) {
  const reason = useOpReason("knowledge.reports.request_removal", props.place.namespace);
  const [open, setOpen] = useState(false);
  return (
    <>
      <Unavailable reason={reason}>
        <Button type="empty" htmlType="button" onClick={() => setOpen(true)}>
          {ASK_TO_REMOVE}
        </Button>
      </Unavailable>
      {open && (
        <Suspense fallback={null}>
          <AskToRemoveDialog {...props} onClose={() => setOpen(false)} />
        </Suspense>
      )}
    </>
  );
}
