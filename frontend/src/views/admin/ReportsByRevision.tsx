import { useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { foldReports, type ReportFilters, type ReportFold, type ReportTarget } from "../../api/reports";
import { AgentBadge, NameBadge } from "../../components/AgentBadge";
import { TableSkeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { noItemWords } from "../../lib/reportWords";
import { openButtonRows, useRowNav } from "../../lib/useRowNav";
import { MORE_SHOWN, useShowMore } from "../../lib/useShowMore";
import { reportedRevision } from "./ReportDrawer";

/** The most revisions one read folds, which is the most the server answers. */
const FOLDED = 200;

const HEADERS = [
  { label: "Item" },
  { label: "Revision" },
  { label: "Reports" },
  { label: "Reporters" },
  { label: "Runs" },
  { label: "Last report" },
];

/** A row of the answer and its place in it: two rows can share an item and a revision (two
 *  copies of a document, two rows with no address), so the place is what tells them apart. */
interface Placed {
  row: ReportTarget;
  at: string;
}
const ROWS = { key: (p: Placed) => p.at, rows: openButtonRows };

const NONE = <span className="text-text-muted">—</span>;

export interface ReportsByRevisionProps {
  org: string;
  namespace: string;
  /** The filters in force in the list: the fold counts what the list would show. */
  filters: Pick<ReportFilters, "states" | "kinds" | "targetKey" | "assignedToMe" | "filedByMe">;
  /** The person set a filter: no row is then "none match", not "none reported". */
  filtered: boolean;
  /** Bumped when "By revision" is chosen again: the fold is read again. */
  again: number;
  /** Whether the rows take the keys: not under a dialog or the memory drawer. */
  keys: boolean;
  /** Whether the panel took a failed read as the refusal of a filter, which it then turned
   *  off: the read that follows answers without it, and the failure is not drawn. */
  refused: (error: unknown) => boolean;
  /** Open the list of one row's reports. */
  onOpen: (row: ReportTarget) => void;
  onClear: () => void;
}

/**
 * By revision: the revisions the namespace's reports are about, one row each, with how many
 * reports name it, from how many reporters and runs, and when the newest was filed. A row
 * opens the list of its reports.
 *
 * The server groups, counts, orders and cuts (`knowledge.reports.list` with `group_by`),
 * under the filters in force in the list and its rule for whose reports a caller reads: the
 * view draws the rows it answers, in its order, and computes nothing. It reads when it
 * opens, when a filter changes, when "By revision" is chosen again and on Retry. A server
 * one release behind answers the list in the fold's place and says so, and the view then
 * draws nothing of that answer.
 */
export function ReportsByRevision({
  org,
  namespace,
  filters,
  filtered,
  again,
  keys,
  refused,
  onOpen,
  onClear,
}: ReportsByRevisionProps) {
  const { states, kinds, targetKey, assignedToMe, filedByMe } = filters;
  const [fold, setFold] = useState<ReportFold | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [retry, setRetry] = useState(0);
  // The read asked for and the one the rows answer: a new read keeps the rows, busy.
  const asked = `${states.join()}/${kinds.join()}/${assignedToMe === true}/${filedByMe === true}/${targetKey ?? ""}/${again}/${retry}`;
  const [answered, setAnswered] = useState<string | null>(null);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      foldReports({ org, namespace }, { states, kinds, targetKey, assignedToMe, filedByMe, limit: FOLDED, signal })
        .then((r) => {
          if (!live()) return;
          setFold(r);
          setAnswered(asked);
        })
        .catch((e: unknown) => {
          if (!live()) return;
          if (refused(e)) return;
          setError(e);
          setAnswered(asked);
        });
    },
    [org, namespace, asked],
  );

  const placed = useMemo<Placed[]>(() => (fold?.targets ?? []).map((row, i) => ({ row, at: String(i) })), [fold]);
  const { shown, list: box, moreLabel, showMore } = useShowMore<Placed, HTMLDivElement>(placed, MORE_SHOWN, ROWS);
  const nav = useRowNav({ enabled: keys && shown.length > 0 });

  // A failed read is said: never an empty state or a zero in its place.
  if (error)
    return <ListState kind="error" things="reports by revision" error={error} onRetry={() => setRetry((n) => n + 1)} />;
  // "None" is said only of an answer to the filters in force.
  if (fold === null || (answered !== asked && placed.length === 0))
    return <TableSkeleton label="Loading reports by revision" />;
  // The answer is the flat list of a server that did not read `group_by`: nothing of it is
  // drawn as a fold.
  if (fold.ignored_args?.includes("group_by"))
    return <p className="m-0 text-sm text-text-muted">Not available until the upgrade finishes</p>;
  if (placed.length === 0)
    return filtered ? (
      <ListState kind="filtered" things="reports" onClear={onClear} />
    ) : (
      <ListState
        kind="empty"
        icon="flag"
        title="No reported revisions"
        description="A report about a memory or a document is counted here. A report of missing knowledge names no item and is in the list."
      />
    );

  return (
    <>
      <div ref={nav}>
        <div ref={box}>
          <Table
            aria-label="Reports by revision"
            aria-busy={answered !== asked || undefined}
            size="sm"
            headers={HEADERS}
            rows={shown.map(({ row, at }) => {
              // A document whose address the server did not serve: its counts, and no list.
              const withheld = noItemWords(row);
              return {
                id: at,
                items: [
                  {
                    label:
                      withheld !== null ? (
                        withheld
                      ) : (
                        <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                          <Link
                            component="button"
                            type="button"
                            data-row-open=""
                            data-key={at}
                            data-focus-key={`revision:${at}`}
                            size="sm"
                            weight="mono"
                            className="min-w-0 max-w-full break-all text-left"
                            onClick={() => onOpen(row)}
                          >
                            {row.target_key}
                          </Link>
                          {/* The memory row the reports are about, as the server names it. */}
                          {row.target_agent && <AgentBadge agent={row.target_agent} quiet />}
                          {row.target_user_id && row.target_user_id !== "-" && (
                            <NameBadge name={`user ${row.target_user_id}`} quiet />
                          )}
                          {row.target_session_id && row.target_session_id !== "-" && (
                            <NameBadge name={`session ${row.target_session_id}`} quiet />
                          )}
                        </span>
                      ),
                    overflowMode: "wrap" as const,
                  },
                  {
                    label:
                      (withheld === null
                        ? reportedRevision(row.target_kind, row.target_version_text ?? "", true)
                        : null) ?? NONE,
                  },
                  { label: fmtInt(row.report_count) },
                  { label: fmtInt(row.reporter_count) },
                  { label: fmtInt(row.run_count) },
                  { label: <ListTime time={row.last_reported_at} quiet /> },
                ],
              };
            })}
          />
        </div>
      </div>
      {moreLabel && (
        <Button type="secondary" htmlType="button" onClick={showMore}>
          {moreLabel}
        </Button>
      )}
      {fold.truncated === true && (
        <p className="m-0 text-xs text-text-muted">
          Showing the {FOLDED} revisions reported most recently; narrow the filters to see the rest
        </p>
      )}
    </>
  );
}
