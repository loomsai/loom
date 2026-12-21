import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Unavailable } from "../components/ui/Unavailable";
import { callReason } from "../lib/callReason";
import { useNamespaceRoleRead } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { useOpReason } from "../lib/useOpReason";
import type { ReportMissingProps, ReportProblemProps } from "./ReportProblemDialog";

// The dialog loads when a control first opens it: a list that is only read never fetches it.
const ReportProblemDialog = lazy(() =>
  import("./ReportProblemDialog").then((m) => ({ default: m.ReportProblemDialog })),
);

/** "Report a problem…" beside an item: it opens the report dialog for that item. It stays
 *  in view for a person who cannot write the namespace that holds the item, unavailable
 *  with the role a report needs there. `onClosed` hears the dialog close, for a list that
 *  shows the item's reports. `label` is the button's text where the host reports something
 *  narrower than the item, such as one result of its schema check. `placeName` words the
 *  namespace in that role's reason: a collection's title, its address otherwise. */
export function ReportProblemButton({
  onClosed,
  label = "Report a problem…",
  placeName,
  ...report
}: Omit<ReportProblemProps, "onClose"> & { onClosed?: () => void; label?: string; placeName?: string }) {
  const { target } = report;
  const read = useNamespaceRoleRead(report.place.namespace);
  const whoami = useStore((s) => s.whoami);
  const reason = callReason("knowledge.reports.submit", read, whoami, report.place.namespace, undefined, placeName);
  const [open, setOpen] = useState(false);
  return (
    <>
      <Unavailable reason={reason}>
        <Button type="empty" htmlType="button" onClick={() => setOpen(true)}>
          {label}
          <span className="sr-only">{`: ${report.name ?? (target.kind === "document" ? target.uri : target.key)}`}</span>
        </Button>
      </Unavailable>
      {open && (
        <Suspense fallback={null}>
          <ReportProblemDialog
            {...report}
            onClose={() => {
              setOpen(false);
              onClosed?.();
            }}
          />
        </Suspense>
      )}
    </>
  );
}

/** "Report missing knowledge…" beside a search's answer: it opens the report dialog with no
 *  item, for the namespace the search read. It stays in view for a person who cannot write
 *  that namespace, unavailable with the role a report needs. `unavailable` is a reason of
 *  the host's own, shown in place of the role's: a search that read several places. */
export function ReportMissingButton({
  unavailable,
  ...report
}: Omit<ReportMissingProps, "onClose"> & { unavailable?: string | null }) {
  const reason = useOpReason("knowledge.reports.submit", report.place.namespace);
  const [open, setOpen] = useState(false);
  return (
    <>
      <Unavailable reason={unavailable ?? reason}>
        <Button type="empty" htmlType="button" onClick={() => setOpen(true)}>
          Report missing knowledge…
        </Button>
      </Unavailable>
      {open && (
        <Suspense fallback={null}>
          <ReportProblemDialog {...report} onClose={() => setOpen(false)} />
        </Suspense>
      )}
    </>
  );
}
