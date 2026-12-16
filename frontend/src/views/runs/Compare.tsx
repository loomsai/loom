// Compare: two to four runs side by side, each read with run.get: the files each changed or
// declared, its checks, its commits and pull requests, and how it ended.
import { useRef, useState, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Table, type TableColumnConfigProps } from "@clickhouse/click-ui/Table";
import { getRun, type RunGetResponse } from "../../api";
import { ChecksLine, RunStateChip } from "../../components/RunBits";
import { SectionHeading } from "../../components/ui";
import { Modal } from "../../components/ui/Modal";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import {
  INTENTS_EXPIRED,
  NO_CHECKS,
  NO_CODE,
  NOT_REPORTED,
  prLabel,
  SECTION,
  whoName,
  whoOf,
} from "../../lib/runWords";
import { useStore } from "../../lib/state";
import { useShowMore, type ShowMoreRows } from "../../lib/useShowMore";
import { COMPARE_LETTERS, comparePaths, pathsKnown, type CompareRun, type PathRow } from "./compareRows";

export const COULD_NOT_LOAD = "Couldn't load this run";
export const NO_PATHS = "No edited or declared paths";
export const NO_KNOWN_PATHS = "No edited or declared paths in the runs that report them";
// The paths drawn before the first Show more.
const FIRST_PATHS = 200;
// The rows hold no control, so the last Show more hands the focus to their region.
const PATH_ROWS: ShowMoreRows<PathRow, HTMLElement> = { key: (r) => r.path, rows: () => [] };

interface Read {
  detail: RunGetResponse | null;
  error: unknown;
}

/** "3 commits · PR #812, PR #813"; NO_CODE for none, and NOT_REPORTED from a server that
 *  sends no `code`, where "none" would deny commits that exist. */
function codeLine(detail: RunGetResponse): string {
  if (detail.code === undefined) return NOT_REPORTED;
  const commits = detail.code.commits.length;
  const prs = detail.code.prs.map((p) => prLabel(p.pr_number));
  if (commits === 0 && prs.length === 0) return NO_CODE;
  const counted = `${commits} ${commits === 1 ? "commit" : "commits"}`;
  return prs.length > 0 ? `${counted} · ${prs.join(", ")}` : counted;
}

/** "A: cc-1234 · maya · feat/x": who and where, once its run.get answered. */
function headLine(run: CompareRun): string {
  const state = run.detail?.state;
  const parts = [`${run.letter}: ${run.runId}`];
  if (state) parts.push(whoName(whoOf(state.actor, run.detail?.own === true)));
  if (state?.branch) parts.push(state.branch);
  return parts.join(" · ");
}

/** Why a run's column holds no path it may have: its read failed, its server sends no intents,
 *  or its edited paths aged out. */
function pathsNote(run: CompareRun): string | null {
  if (!run.detail) return COULD_NOT_LOAD;
  if (run.detail.intents === undefined) return NOT_REPORTED;
  return run.detail.intents_expired ? INTENTS_EXPIRED : null;
}

/** "Couldn't load this run", with the failure's reason when the read had one. */
function loadFailure(run: CompareRun): string {
  return run.error ? `${COULD_NOT_LOAD}: ${errorLine(run.error, { read: true })}` : COULD_NOT_LOAD;
}

/** A run's checks; NO_CHECKS for none, and NOT_REPORTED from a server that sends no
 *  `checks`, where "none" would deny checks that ran. */
function checksCell(detail: RunGetResponse): ReactNode {
  if (detail.checks === undefined) return NOT_REPORTED;
  return detail.checks.length > 0 ? <ChecksLine checks={detail.checks} /> : NO_CHECKS;
}

/** One line per run under a section heading: its letter, then what `cell` draws of it. */
function PerRun({ runs, cell }: { runs: readonly CompareRun[]; cell: (detail: RunGetResponse) => ReactNode }) {
  return (
    <dl className="m-0 space-y-1 text-sm">
      {runs.map((r) => (
        <div key={r.key} className="flex flex-wrap items-center gap-2">
          <dt className="font-medium">{r.letter}</dt>
          <dd className="m-0">
            {r.detail ? cell(r.detail) : <span className="text-text-muted">{COULD_NOT_LOAD}</span>}
          </dd>
        </div>
      ))}
    </dl>
  );
}

function FilesTable({ runs }: { runs: readonly CompareRun[] }) {
  const rows = comparePaths(runs);
  const region = useRef<HTMLElement | null>(null);
  const { shown, moreLabel, showMore } = useShowMore(rows, FIRST_PATHS, PATH_ROWS, null, () => region.current);
  const headers: TableColumnConfigProps[] = [
    { label: "Path" },
    ...runs.map((r) => {
      const note = pathsNote(r);
      return {
        label: note ? (
          <span>
            {r.letter}
            <span className="block text-xs font-normal text-text-muted">{note}</span>
          </span>
        ) : (
          r.letter
        ),
      };
    }),
    { label: "Only in" },
  ];
  return (
    <>
      {/* A named, focusable region: the table scrolls inside it, never the page. */}
      <section
        ref={region}
        // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrolling region takes focus so its rows scroll from the keyboard
        tabIndex={0}
        aria-label="Files"
        className="max-h-[40vh] overflow-auto"
      >
        <Table
          aria-label="Files"
          size="sm"
          headers={headers}
          noDataMessage={runs.every(pathsKnown) ? NO_PATHS : NO_KNOWN_PATHS}
          rows={shown.map((r) => ({
            id: r.path,
            items: [
              { label: <span className="break-all font-mono">{r.path}</span>, overflowMode: "wrap" as const },
              ...r.cells.map((c) => ({ label: c })),
              { label: r.onlyIn ? <Badge size="sm" state="info" text={`only in ${r.onlyIn}`} /> : "" },
            ],
          }))}
        />
      </section>
      {moreLabel && (
        <Button type="secondary" htmlType="button" onClick={showMore} className="mt-2">
          {moreLabel}
        </Button>
      )}
    </>
  );
}

/** Mounted open; its owner unmounts it to close it. */
export function Compare(p: {
  onOpenChange: (v: boolean) => void;
  runs: { namespace: string; runId: string }[];
  taskNote?: string;
}) {
  const org = useStore((s) => s.identity?.org ?? "");
  const keyOf = (r: { namespace: string; runId: string }) => `${r.namespace}\n${r.runId}`;
  const readKey = p.runs.map(keyOf).join("\n\n");
  const [reads, setReads] = useState<{ key: string; byRun: Record<string, Read> }>({ key: "", byRun: {} });
  useAbortableEffect(
    async (_signal, live) => {
      if (p.runs.length === 0) return;
      const answers = await Promise.allSettled(p.runs.map((r) => getRun({ org, namespace: r.namespace }, r.runId)));
      if (!live()) return;
      const byRun: Record<string, Read> = {};
      answers.forEach((a, i) => {
        const found = a.status === "fulfilled" && a.value.run ? a.value : null;
        byRun[keyOf(p.runs[i])] = { detail: found, error: a.status === "rejected" ? a.reason : null };
      });
      setReads({ key: readKey, byRun });
    },
    [org, readKey],
  );
  const loaded = reads.key === readKey;
  const runs: CompareRun[] = p.runs.slice(0, COMPARE_LETTERS.length).map((r, i) => {
    const read = loaded ? reads.byRun[keyOf(r)] : undefined;
    return {
      key: keyOf(r),
      letter: COMPARE_LETTERS[i],
      namespace: r.namespace,
      runId: r.runId,
      detail: read?.detail ?? null,
      error: read?.error ?? null,
    };
  });
  return (
    <Modal
      open
      onOpenChange={p.onOpenChange}
      title="Compare runs"
      className="max-w-[1100px] w-full"
      initialFocus="dialog"
    >
      {p.taskNote && <p className="mb-2 text-sm text-text-muted">{p.taskNote}</p>}
      <ul className="mb-4 space-y-0.5 text-sm">
        {runs.map((r) => (
          <li key={r.key} className="font-mono break-all">
            {headLine(r)}
            {loaded && !r.detail && <span className="font-sans text-text-muted"> · {loadFailure(r)}</span>}
          </li>
        ))}
      </ul>
      {!loaded ? (
        <p className="text-sm text-text-muted" role="status">
          Loading the runs
        </p>
      ) : (
        <div className="space-y-4">
          {/* The table's own scrolling region is the landmark named Files. */}
          <div>
            <SectionHeading id="compare-files" label="Files" />
            <FilesTable runs={runs} />
          </div>
          <section aria-labelledby="compare-checks">
            <SectionHeading id="compare-checks" label={SECTION.checks} />
            <PerRun runs={runs} cell={checksCell} />
          </section>
          <section aria-labelledby="compare-code">
            <SectionHeading id="compare-code" label={SECTION.code} />
            <PerRun runs={runs} cell={codeLine} />
          </section>
          <section aria-labelledby="compare-outcome">
            <SectionHeading id="compare-outcome" label="Outcome" />
            <PerRun
              runs={runs}
              cell={(d) =>
                d.state ? (
                  <RunStateChip
                    state={d.state.state}
                    reason={d.state.reason}
                    stateSince={d.state.state_since}
                    lastActivityAt={d.state.last_activity_at}
                    startedAt={d.run?.started_at ?? null}
                    who={whoOf(d.state.actor, d.own === true)}
                    client={d.state.client}
                    checks={d.checks ?? []}
                  />
                ) : (
                  (d.run?.status ?? "")
                )
              }
            />
          </section>
        </div>
      )}
    </Modal>
  );
}
