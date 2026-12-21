import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { listCorrections, type CorrectionRow } from "../../api/corrections";
import { PageLink } from "../../components/PageLink";
import { ListTime, Loading, SectionHeading } from "../../components/ui";
import { CORRECTIONS_ABSENT, distinctNames, outcomeWords } from "../../lib/corrections";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import {
  CORRECTIONS_HEADING,
  CORRECTIONS_UNREAD,
  LIST_ALL,
  newestShown,
  NO_CORRECTION,
  NONE_NEWEST,
  NO_CORRECTION_OF_MINE,
} from "../../lib/reportWords";
import { useOpReason } from "../../lib/useOpReason";

/** The corrections one read lists, the latest change first; a report with more links the rest. */
const LISTED = 20;

/** What the read of a report's corrections answered. `refused` sends nothing: the caller's
 *  role does not reach the list. `absent` is a server that does not serve corrections. */
export type ReportCorrectionsRead =
  | { at: "refused"; reason: string }
  | { at: "loading" }
  | { at: "read"; rows: CorrectionRow[]; more: boolean }
  | { at: "absent" }
  | { at: "failed" };

type Settled = Exclude<ReportCorrectionsRead, { at: "refused" | "loading" }>;

/**
 * The corrections opened on one report, as the server lists them under the caller's token:
 * the namespace's for an administrator, the caller's own for anyone else. It reads when a
 * report opens, when another opens in its place, on `retry` and when the caller's role
 * becomes known; an act on the report reads nothing again. An answer is held with the
 * report it is for, so another report's rows are never this one's.
 */
export function useReportCorrections(
  org: string,
  namespace: string,
  reportId: string,
): { read: ReportCorrectionsRead; retry: () => void } {
  const reason = useOpReason("knowledge.corrections.list", namespace);
  const place = `${org}/${namespace}/${reportId}`;
  const [answer, setAnswer] = useState<{ place: string; read: Settled } | null>(null);
  const [retries, setRetries] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      // What is held may be a failed read's, or another role's answer.
      setAnswer(null);
      if (reason) return;
      listCorrections({ org, namespace }, { ask: { report_id: reportId }, limit: LISTED, signal })
        .then((page) => {
          if (live()) setAnswer({ place, read: { at: "read", rows: page.items ?? [], more: !!page.next_cursor } });
        })
        .catch((e: unknown) => {
          if (live()) setAnswer({ place, read: isOpAbsent(e) ? { at: "absent" } : { at: "failed" } });
        });
    },
    [org, namespace, reportId, retries, reason],
  );

  const read: ReportCorrectionsRead = reason
    ? { at: "refused", reason }
    : answer?.place === place
      ? answer.read
      : { at: "loading" };
  return { read, retry: () => setRetries((n) => n + 1) };
}

const MUTED = "m-0 text-sm text-text-muted";

/** Each correction's link as the report's list names it: where it stands, with its attempt
 *  after the first, and the head of its id where two links would read the same. */
function correctionLinkNames(rows: CorrectionRow[]): string[] {
  return distinctNames(
    rows.map((r) => `Correction · ${outcomeWords(r)}${r.attempt > 1 ? `, attempt ${r.attempt}` : ""}`),
    rows.map((r) => r.correction_id),
  );
}

export interface ReportCorrectionsProps {
  namespace: string;
  reportId: string;
  read: ReportCorrectionsRead;
  onRetry: () => void;
}

/**
 * The Corrections section of an opened report: one line a correction, in the order served,
 * the link to it on the Corrections tab named by where it stands (`correctionLinkNames`), and
 * when it last changed. Every line is about the report the dialog shows. A list the server
 * cut says so beside the link to that tab filtered to the report, also when the stretch of
 * the list it read held none of the report's. A failed read says so with Retry and never
 * reads as none; a caller below the list's role reads the role it takes.
 */
export function ReportCorrections({ namespace, reportId, read, onRetry }: ReportCorrectionsProps) {
  const heading = useId();
  // A caller who may update reports administers the namespace and is listed its
  // corrections; anyone else is listed only their own.
  const administers = useOpReason("knowledge.reports.update", namespace) === null;
  const names = read.at === "read" ? correctionLinkNames(read.rows) : [];
  return (
    <section className="space-y-1">
      <SectionHeading label={CORRECTIONS_HEADING} level={3} id={heading} focusable />
      {read.at === "refused" ? (
        <p className={MUTED}>{read.reason}</p>
      ) : read.at === "loading" ? (
        <Loading label="Loading corrections" layout="inline" />
      ) : read.at === "absent" ? (
        <p className={MUTED}>{CORRECTIONS_ABSENT}</p>
      ) : read.at === "failed" ? (
        <div role="alert" className="space-y-3">
          <p className="m-0 text-sm">{CORRECTIONS_UNREAD}</p>
          <Button
            type="secondary"
            htmlType="button"
            onClick={() => {
              // The button leaves with the failure: the heading holds the focus meanwhile.
              document.getElementById(heading)?.focus();
              onRetry();
            }}
          >
            Retry
          </Button>
        </div>
      ) : read.rows.length === 0 && !read.more ? (
        <p className={MUTED}>{administers ? NO_CORRECTION : NO_CORRECTION_OF_MINE}</p>
      ) : (
        <>
          {read.rows.length > 0 && (
            <ul className="m-0 list-none space-y-1 p-0 text-sm">
              {read.rows.map((row, i) => (
                <li key={row.correction_id} className="flex flex-wrap items-baseline gap-x-2">
                  <PageLink
                    mono={false}
                    view="admin:review_queue"
                    query={{ tab: "corrections", correction: row.correction_id }}
                    namespace={namespace}
                  >
                    {names[i]}
                  </PageLink>
                  <ListTime time={row.updated_at} />
                </li>
              ))}
            </ul>
          )}
          {read.more && (
            <p className="m-0 flex flex-wrap items-baseline gap-x-2 text-xs text-text-muted">
              <span>{read.rows.length > 0 ? newestShown(read.rows.length) : NONE_NEWEST}</span>
              <PageLink
                mono={false}
                view="admin:review_queue"
                query={{ tab: "corrections", for_report: reportId }}
                namespace={namespace}
              >
                {LIST_ALL}
              </PageLink>
            </p>
          )}
        </>
      )}
    </section>
  );
}
