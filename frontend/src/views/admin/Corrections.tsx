import { useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { listCorrections, type CorrectionAsk, type CorrectionRow } from "../../api/corrections";
import { REPORT_ID_MAX } from "../../api/reports";
import { NameBadge } from "../../components/AgentBadge";
import { TableSkeleton } from "../../components/Skeleton";
import { BusyButton } from "../../components/ui/BusyButton";
import { Chip } from "../../components/ui/Chip";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { ListToolbar } from "../../components/ui/ListToolbar";
import {
  CLOSED,
  correctionChip,
  CORRECTIONS_ABSENT,
  distinctNames,
  INTERRUPTED,
  NONE_ON_PAGE,
  planWords,
  REMOVE_REPORT_FILTER,
  resultWords,
  stateWords,
  usd,
} from "../../lib/corrections";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { focusViewHeading } from "../../lib/place";
import { setViewParam, urlParam, useIdentity, useStore } from "../../lib/state";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { useOpReason } from "../../lib/useOpReason";
import { useRowNav } from "../../lib/useRowNav";
import { useUrlParam } from "../../lib/useUrlParam";
import { CorrectionDetail } from "./CorrectionDetail";
import { ReportNames, useReportNames } from "./reportNames";

/** The rows of one read. */
const PAGE = 50;

const HEADERS = [
  { label: "Correction" },
  { label: "Changed", width: "120px" },
  { label: "State" },
  { label: "Result" },
  { label: "Plan" },
  { label: "Opened by" },
  { label: "Cost" },
];

/** The three questions a person has, beside the whole list: what waits for a decision, what
 *  stopped, and what is no longer open. Each is the filter the server takes for it. */
type Filter = "all" | "awaiting" | "interrupted" | "closed";
const FILTERS: { value: Filter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "awaiting", label: "Awaiting review" },
  { value: "interrupted", label: INTERRUPTED },
  { value: "closed", label: CLOSED },
];
const ASK: Record<Filter, CorrectionAsk> = {
  all: {},
  awaiting: { plan_states: ["awaiting_review", "partly_applied"] },
  interrupted: { states: ["open"], interrupted: true },
  // Every correction that is no longer open, whatever became of its plan.
  closed: { states: ["closed", "cancelled"] },
};

const NONE = <span className="text-text-muted">—</span>;

/** A correction as its row names it: the report it was opened on, and its attempt after the
 *  first; one opened on no report, by the head of its id. Two rows that would read the same
 *  (two first attempts on one report) take the head of their ids too (`distinctNames`). */
function correctionName(row: CorrectionRow, reportName: (id: string) => string): string {
  const [first, ...more] = row.report_ids ?? [];
  const on =
    first === undefined
      ? correctionChip(row.correction_id)
      : more.length > 0
        ? `${reportName(first)} and ${more.length} more`
        : reportName(first);
  return row.attempt > 1 ? `${on}, attempt ${row.attempt}` : on;
}

/**
 * Corrections: the namespace's corrections as the server lists them, the latest change
 * first, and one correction in place of the list when a row is opened. An administrator
 * reads the namespace's corrections and anyone else their own: the server decides, and the
 * panel names no opener and never adds, removes or orders a row.
 *
 * It reads when the tab opens, for a role that reaches the list, when the filter changes,
 * on Retry and after a cancel, and a page at a time past the first. A later page that
 * fails keeps the rows on hand. A page can hold no row and still go on, since the server
 * reads a bounded stretch of the list a page: the panel says so and offers the next. The
 * open correction is the address's (`correction`), so a link, a reload and Back reopen it.
 * The address also carries the report whose corrections are listed (`for_report`), which
 * an opened report links to: the server filters by it, under every preset and on every
 * page. A row and that filter name the report by what it is about (`useReportNames`): the
 * list answers its id alone.
 */
export function CorrectionsPanel() {
  const identity = useIdentity();
  const navSeq = useStore((s) => s.navSeq);
  const reason = useOpReason("knowledge.corrections.list", identity.namespace);
  const [filter, setFilter] = useState<Filter>("all");
  const [opened, setOpened] = useState(() => urlParam("correction"));
  // Cut at the op's bound: an address made up by hand names a report that matches nothing,
  // and is not refused.
  const forReport = (useUrlParam("for_report") ?? "").trim().slice(0, REPORT_ID_MAX);
  // Bumped when the panel moves the address without a navigation: it is drawn again from it.
  const [, setMoves] = useState(0);
  const [rows, setRows] = useState<CorrectionRow[] | null>(null);
  const [cursor, setCursor] = useState("");
  const [error, setError] = useState<unknown>(null);
  // The failure of a page past the first: the rows on hand stay.
  const [moreError, setMoreError] = useState<unknown>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [reload, setReload] = useState(0);
  // Counts the first-page reads: a later page that answers a list since replaced is dropped.
  const reads = useRef(0);
  // The correction that was open: its row takes the focus when the list comes back.
  const left = useRef<string | null>(null);
  const mounted = useMounted();
  const listBox = useRef<HTMLDivElement | null>(null);
  const nav = useRowNav({ enabled: opened === null && (rows?.length ?? 0) > 0 });
  const openers = () => [...(listBox.current?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])];
  const markShown = useLastPageFocus({
    loading: loadingMore,
    more: cursor !== "",
    rows: () => openers().map((el) => [el.dataset.key ?? "", el]),
    // A last page after a page with no match can hold none either: no row to land on.
    fallback: () => {
      focusViewHeading();
      return null;
    },
  });
  const scope = { org: identity.org, namespace: identity.namespace };
  const ask: CorrectionAsk = forReport ? { ...ASK[filter], report_id: forReport } : ASK[filter];
  const reportName = useReportNames(identity.org, identity.namespace, !reason, reload);
  const rowNames = distinctNames(
    (rows ?? []).map((r) => correctionName(r, reportName)),
    (rows ?? []).map((r) => r.correction_id),
  );

  // A link, Back and Forward change the address without remounting the panel.
  useEffect(() => {
    const sync = () => setOpened(urlParam("correction"));
    sync();
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, [navSeq]);

  useAbortableEffect(
    (signal, live) => {
      reads.current += 1;
      // What is held may be another role's answer, another filter's, or a failed read's.
      setRows(null);
      setCursor("");
      setError(null);
      setMoreError(null);
      if (reason) return;
      listCorrections(scope, { ask, limit: PAGE, signal })
        .then((page) => {
          if (!live()) return;
          setRows(page.items ?? []);
          setCursor(page.next_cursor ?? "");
        })
        .catch((e: unknown) => live() && setError(e));
    },
    [identity.org, identity.namespace, filter, forReport, reload, reason],
  );

  // The list is back in place of a correction: the focus goes to that correction's row,
  // else to the page's heading.
  useEffect(() => {
    if (opened !== null || left.current === null) return;
    const row = openers().find((el) => el.dataset.key === left.current);
    left.current = null;
    if (row) row.focus();
    else focusViewHeading();
  }, [opened]);

  const loadMore = async () => {
    if (!cursor || loadingMore || !rows) return;
    const read = reads.current;
    markShown(rows.map((row) => row.correction_id));
    setLoadingMore(true);
    setMoreError(null);
    try {
      const page = await listCorrections(scope, { ask, limit: PAGE, cursor });
      if (!mounted.current || read !== reads.current) return;
      setRows((held) => [...(held ?? []), ...(page.items ?? [])]);
      setCursor(page.next_cursor ?? "");
    } catch (e) {
      if (mounted.current && read === reads.current) setMoreError(e);
    } finally {
      if (mounted.current) setLoadingMore(false);
    }
  };

  if (reason) return <p className="m-0 text-sm text-text-muted">{reason}</p>;

  const open = (id: string | null) => {
    left.current = opened;
    setViewParam("correction", id);
    setOpened(id);
    // The row that was pressed leaves with the list.
    if (id !== null) focusViewHeading();
  };
  if (opened !== null)
    return (
      <ReportNames.Provider value={reportName}>
        <CorrectionDetail
          // Another correction is a new view: the one before it is not drawn under its id.
          key={opened}
          org={identity.org}
          namespace={identity.namespace}
          correctionId={opened}
          onBack={() => open(null)}
          onChanged={() => setReload((n) => n + 1)}
        />
      </ReportNames.Provider>
    );

  const dropReport = () => {
    setViewParam("for_report", null);
    setMoves((n) => n + 1);
  };

  return (
    <div className="space-y-3">
      <ListToolbar label="Correction filters" search={false}>
        <ButtonGroup
          aria-label="Show"
          options={FILTERS}
          selected={filter}
          onClick={(value) => setFilter(FILTERS.find((f) => f.value === value)?.value ?? "all")}
        />
        {forReport && (
          <span className="flex max-w-80 shrink-0">
            <Chip
              label={reportName(forReport)}
              onRemove={() => {
                dropReport();
                // The button pressed leaves with its chip.
                focusViewHeading();
              }}
              removeLabel={REMOVE_REPORT_FILTER}
            />
          </span>
        )}
      </ListToolbar>
      {error ? (
        isOpAbsent(error) ? (
          <p className="m-0 text-sm text-text-muted">{CORRECTIONS_ABSENT}</p>
        ) : (
          <ListState kind="error" things="corrections" error={error} onRetry={() => setReload((n) => n + 1)} />
        )
      ) : rows === null ? (
        <TableSkeleton label="Loading corrections" />
      ) : rows.length === 0 && !cursor && filter === "all" && !forReport ? (
        <ListState
          kind="empty"
          icon="pencil"
          title="No corrections"
          description="A host opens a correction when it investigates doubtful shared knowledge, and records each stage of its work on it."
        />
      ) : rows.length === 0 && !cursor ? (
        <ListState
          kind="filtered"
          things="corrections"
          onClear={() => {
            setFilter("all");
            dropReport();
          }}
        />
      ) : (
        <>
          {rows.length === 0 ? (
            <p className="m-0 text-sm text-text-muted">{NONE_ON_PAGE}</p>
          ) : (
            <div ref={nav}>
              <div ref={listBox}>
                <Table
                  aria-label="Corrections"
                  aria-busy={loadingMore || undefined}
                  size="sm"
                  headers={HEADERS}
                  rows={rows.map((r, i) => ({
                    id: r.correction_id,
                    items: [
                      {
                        label: (
                          <Link
                            component="button"
                            type="button"
                            data-row-open=""
                            data-key={r.correction_id}
                            size="sm"
                            className="min-w-0 max-w-full text-left [overflow-wrap:anywhere]"
                            onClick={() => open(r.correction_id)}
                          >
                            {rowNames[i]}
                          </Link>
                        ),
                        overflowMode: "wrap" as const,
                      },
                      { label: <ListTime time={r.updated_at} quiet /> },
                      {
                        label: (
                          <span className="flex flex-wrap items-center gap-1.5">
                            {stateWords(r.state)}
                            {r.interrupted && <Badge text={INTERRUPTED} state="warning" size="sm" />}
                          </span>
                        ),
                      },
                      { label: r.result ? resultWords(r.result) : NONE },
                      { label: r.plan_state ? planWords(r) : NONE },
                      { label: r.opened_by ? <NameBadge name={r.opened_by} quiet /> : NONE },
                      { label: <span className="tabular">{usd(r.cost_usd)}</span> },
                    ],
                  }))}
                />
              </div>
            </div>
          )}
          {/* Under the rows, which stay. The button asks for the page that failed again, and
              is one element through both labels, so it keeps the focus. */}
          {moreError !== null && (
            <p role="alert" className="m-0 break-words text-sm">
              Couldn't load more corrections: {errorLine(moreError, { read: true })}
            </p>
          )}
          {cursor && (
            <BusyButton type="secondary" htmlType="button" fillWidth busy={loadingMore} onClick={() => void loadMore()}>
              {moreError === null ? "Load more" : "Retry"}
            </BusyButton>
          )}
        </>
      )}
    </div>
  );
}
