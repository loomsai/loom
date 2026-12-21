import { createContext, useState } from "react";
import { listReports } from "../../api/reports";
import { reportChip } from "../../lib/corrections";
import { useAbortableEffect } from "../../lib/hooks";
import { reportName } from "../../lib/reportWords";
import { useOpReason } from "../../lib/useOpReason";

/** The most reports the read lists, which is the most the server answers. */
const LISTED = 200;

/** The names the Corrections tab read (`useReportNames`), for the report links of the
 *  correction it opens; with none, the head of the id. */
export const ReportNames = createContext<(reportId: string) => string>(reportChip);

/**
 * Names reports by what they are about (`reportName`) where the Review queue links one by its
 * id: the correction and report answers carry the id alone. One read of the namespace's report
 * queue, every state and kind, the latest changed first, made once `wanted` holds and again
 * when `again` changes. A report that read does not list, a failed read and a caller below the
 * queue's role leave the head of the id (`reportChip`).
 */
export function useReportNames(
  org: string,
  namespace: string,
  wanted: boolean,
  again: unknown = 0,
): (reportId: string) => string {
  const reason = useOpReason("knowledge.reports.list", namespace);
  // Held with the namespace it names: another namespace's answer names none of these.
  const [answer, setAnswer] = useState<{ place: string; names: Map<string, string> } | null>(null);
  const place = `${org}/${namespace}`;
  const read = wanted && !reason;
  useAbortableEffect(
    (signal, live) => {
      if (!read) return;
      listReports({ org, namespace }, { states: [], kinds: [], limit: LISTED, signal })
        .then((list) => {
          if (live())
            setAnswer({ place, names: new Map((list.reports ?? []).map((r) => [r.report_id, reportName(r)])) });
        })
        .catch(() => {
          // The ids stand for the reports.
        });
    },
    [org, namespace, read, again],
  );
  const names = answer?.place === place ? answer.names : null;
  return (reportId) => names?.get(reportId) ?? reportChip(reportId);
}
