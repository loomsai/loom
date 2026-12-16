import {
  forwardRef,
  type HTMLAttributes,
  type MouseEventHandler,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Icon } from "@clickhouse/click-ui/Icon";
import {
  ApiError,
  compareRevisions,
  type CompareRevisionsResponse,
  type CompareRevisionsSide,
  type CompareRevisionsSuite,
  type CompareRevisionsSuiteCounts,
  type CompareRevisionsTaskSet,
  getRevisionRuns,
  REVISION_RUNS_MAX_LIMIT,
  type RevisionRunsKind,
  type RevisionRunsListedRun,
  type RevisionRunsResponse,
  type RevisionRunsRevision,
} from "../api";
import { dayBound, dayOf } from "../components/DateRange";
import { PageLink } from "../components/PageLink";
import { Chip, ExternalLink, ListTime, Loading, SectionHeading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { docsUrl } from "../lib/docsLinks";
import { fmtDuration } from "../lib/duration";
import { errorLine } from "../lib/errorWords";
import { useFold } from "../lib/folds";
import { fmtInt } from "../lib/format";
import { oneOf } from "../lib/oneOf";
import { isOpAbsent } from "../lib/opAbsent";
import { runNamespaces } from "../lib/runNamespaces";
import * as words from "../lib/runsWords";
import { useIdentity, useStore } from "../lib/state";
import { useLastPageFocus } from "../lib/useLastPageFocus";
import { useOpReason } from "../lib/useOpReason";
import { usd } from "../lib/usd";

const TITLE = "Served revisions";
/** The windows the control offers, in days; the section opens on the middle one. */
const WINDOWS = [7, 30, 90] as const;
const FIRST_WINDOW = 30;
const DAY_MS = 86_400_000;
/** The revisions the first read lists, and how many more each Show more revisions asks for. */
const LIMIT_STEP = 10;
const KINDS = ["memory", "document", "skill"] as const;
const NONE: readonly string[] = [];
/** What the server's refusal of the run rows over their ceiling names as the way to ask for less. */
const FEWER_RUN_NAMESPACES = "fewer run namespaces";
const SELECT_TWO = "Select two revisions to compare.";
const TWO_SELECTED = "Two revisions are selected. Clear one to pick another.";
const NOT_COMPARABLE = "This revision has no recorded version, so it cannot be compared.";
const SHARED_VERSIONS = "Another revision in this window holds each version of this one, so it cannot be compared.";
/** The run-row fields a comparison filters on, in the server's order, under their chips' labels. */
const TASK_SET_FIELDS = [
  ["agent", "Agent"],
  ["environment", "Environment"],
  ["model", "Model"],
  ["consumer", "Client"],
] as const;
type TaskSetField = keyof CompareRevisionsTaskSet;
const NO_FILTER: CompareRevisionsTaskSet = { agent: [], environment: [], model: [], consumer: [] };

type Load =
  | { at: "loading" }
  | { at: "absent" }
  // `again`: reading once more can answer; a refusal of the read as it was asked cannot.
  | { at: "failed"; line: string; again: boolean }
  // `dropped`: the read named other namespaces, the server refused it, and this answer is
  // the read of the item's namespace alone, with how many it dropped and the server's words.
  // `read`: the other namespaces the answer was read with, none once it dropped them.
  // `limit`: the most revisions the answer was asked for.
  | {
      at: "ready";
      answer: RevisionRunsResponse;
      dropped: { names: number; message: string } | null;
      read: readonly string[];
      limit: number;
    };

/** Whether the window holds more revisions than the answer lists: by the server's count,
 *  or, when it sent none, by a page that came back full. */
const moreLeft = (answer: RevisionRunsResponse, limit: number) =>
  answer.revisions_total != null ? answer.revisions_total > answer.revisions.length : answer.revisions.length >= limit;

/** The row an answer ties a report to: the one whose list holds the report's id, else the
 *  only row that holds `version`. -1 when no row holds the id and none or several hold the
 *  version: a mark stands only where the answer names one row. */
function tiedRow(
  revisions: readonly RevisionRunsRevision[],
  ids: (revision: RevisionRunsRevision) => readonly string[] | null | undefined,
  id: string,
  version: string,
): number {
  const listed = revisions.findIndex((revision) => (ids(revision) ?? NONE).includes(id));
  if (listed >= 0 || !version) return listed;
  const holders = revisions.flatMap((revision, i) => (revision.versions.includes(version) ? [i] : []));
  return holders.length === 1 ? holders[0] : -1;
}

/** The rows marked for the report an answer names: the revision it reported and the one
 *  that resolved it, each -1 for none. */
function reportMarks(answer: RevisionRunsResponse): { reported: number; resolved: number } {
  const report = answer.report;
  if (!report) return { reported: -1, resolved: -1 };
  return {
    reported: tiedRow(answer.revisions, (r) => r.reports?.ids, report.report_id, report.target_version),
    resolved: tiedRow(answer.revisions, (r) => r.resolved_reports, report.report_id, report.resolution_revision),
  };
}

/** Whether an answer leaves an earlier end date as the only way on: the largest page still
 *  leaves revisions out, or the version a report names is not among those listed. */
const needsEarlierEnd = (answer: RevisionRunsResponse, limit: number) =>
  (limit >= REVISION_RUNS_MAX_LIMIT && moreLeft(answer, limit)) ||
  (!!answer.report?.target_version && reportMarks(answer).reported < 0);

/** Today as the local day a date field holds. */
function today(): string {
  const now = new Date();
  const two = (n: number) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())}`;
}

/** The version a comparison names each revision of a listing by; a revision none names is absent. */
type Names = ReadonlyMap<RevisionRunsRevision, string>;

/** One side of a comparison: the revision, and the version that names it. */
type Side = { revision: RevisionRunsRevision; version: string };

/** The two revisions Compare was pressed on. `press` makes every press a read of its own. */
type Pair = { baseline: Side; compared: Side; press: number };

/** The rows' checkboxes: the versions ticked, the version that names each row's revision,
 *  and what a press of one does. */
type Selection = { picked: readonly string[]; names: Names; onPick: (version: string) => void };

/** The server refused a read because of the run namespaces it named: it may not read one of
 *  them, or their run rows are more than one request reads. */
function refusedRunNamespaces(e: unknown): e is ApiError {
  if (!(e instanceof ApiError)) return false;
  return e.status === 403 || (e.status === 422 && e.serverMessage.includes(FEWER_RUN_NAMESPACES));
}

const namespaces = (n: number) => (n === 1 ? "namespace" : "namespaces");

/** Whether a comparison can name the revision: the record holds a version of it. */
const comparable = (revision: RevisionRunsRevision) =>
  revision.revision_recorded && revision.comparable && revision.versions.length > 0;

/** What a comparison names each revision of a listing by: its lowest version that no other
 *  revision of the listing holds, as the text the listing gave. The record can hold one
 *  version under two contents, and the server refuses a version that two revisions hold.
 *  A revision with no version, or whose every version another holds, has no name. */
function comparisonNames(revisions: readonly RevisionRunsRevision[]): Names {
  const holders = new Map<string, number>();
  for (const revision of revisions) {
    for (const version of revision.versions) holders.set(version, (holders.get(version) ?? 0) + 1);
  }
  const names = new Map<RevisionRunsRevision, string>();
  for (const revision of revisions) {
    if (!comparable(revision)) continue;
    // The versions are ascending: the first one held once is the lowest.
    const name = revision.versions.find((version) => holders.get(version) === 1);
    if (name !== undefined) names.set(revision, name);
  }
  return names;
}

/**
 * The revisions of one memory, document or skill that reads were served, with the runs
 * behind each: the answer of `run.revision_runs`, read when the section mounts and when
 * its window changes. Every count, flag and sentence about the record is the server's; the
 * section's own words are its states, the standing line and the two lines on namespaces.
 * The read names the other namespaces the signed-in person can read, so the runs stored
 * there are graded too; refused for them, it is made again for the item's namespace alone.
 * `note` is a line under the table. `onAbsent` runs when the server does not know the
 * read: the section then draws nothing. Two revisions with a version can be ticked and
 * compared: the answer of `run.compare_revisions` opens under the table, read for the
 * window and the namespaces the listing was read with. It writes nothing.
 *
 * A read lists ten revisions; "Show more revisions" asks for ten more, up to the op's
 * bound, with the rows kept on screen. Past the bound, "Served before" moves the window to
 * end at an earlier day. With `reportId` in place of a kind and a key, the read names a
 * problem report: the server finds the item it is about, the kind and the key are the
 * answer's, and the revision the report names and the one that resolved it are marked
 * where the answer ties each to one row.
 */
export function ServedRevisions({
  namespace,
  kind: namedKind,
  itemKey,
  reportId,
  note,
  onAbsent,
}: { namespace: string; note?: string; onAbsent?: () => void } & (
  | { kind: RevisionRunsKind; itemKey: string; reportId?: undefined }
  | { reportId: string; kind?: undefined; itemKey?: undefined }
)) {
  const { org } = useIdentity();
  const reason = useOpReason("run.revision_runs", namespace);
  const compareReason = useOpReason("run.compare_revisions", namespace);
  const [days, setDays] = useState<number>(FIRST_WINDOW);
  const [limit, setLimit] = useState(LIMIT_STEP);
  // The day "Served before" holds, as typed; `day` is the one a read sends.
  const [before, setBefore] = useState("");
  // The date field was offered: it stays, so a date that led nowhere can be changed.
  const [dated, setDated] = useState(false);
  // A "Show more revisions" read is in flight: the rows stay and the button is busy.
  const [raising, setRaising] = useState(false);
  const keepRows = useRef(raising);
  keepRows.current = raising;
  const root = useRef<HTMLDivElement>(null);
  const [load, setLoad] = useState<Load>({ at: "loading" });
  // The first answer or refusal has landed: the window control stays from then on.
  const [answered, setAnswered] = useState(false);
  const [attempt, setAttempt] = useState(0);
  // The version that names each revision ticked for a comparison: two at most.
  const [picked, setPicked] = useState<readonly string[]>(NONE);
  // The comparison under the table; null while none is open.
  const [pair, setPair] = useState<Pair | null>(null);
  // The server does not know the comparison: its controls are not drawn again.
  const [cannotCompare, setCannotCompare] = useState(false);
  const mine = useStore((s) => s.myNamespaces);
  const { names, leftOut } = useMemo(() => runNamespaces(mine, namespace), [mine, namespace]);
  // One read for each set of names: the rows reload with the same names more often than not.
  const sent = names.join("\n");
  const absent = useRef(onAbsent);
  absent.current = onAbsent;
  // An empty field or a day after today is no date.
  const sentDay = (text: string) => (text <= today() ? dayOf(text) : "");
  const day = sentDay(before);
  // `attempt` is a dependency so that Try again reads once more.
  useEffect(() => {
    if (reason) return;
    let live = true;
    if (!keepRows.current) setLoad({ at: "loading" });
    // An open comparison was read for the listing this read replaces.
    setPair(null);
    // The window keeps its length and ends at the day's start: the op's `until` is exclusive.
    const until = dayBound(day);
    const since = new Date((until ? new Date(until).getTime() : Date.now()) - days * DAY_MS).toISOString();
    const named = sent ? sent.split("\n") : NONE;
    const item = reportId !== undefined ? { reportId } : { kind: namedKind, key: itemKey };
    const read = (runNamespaces: readonly string[]) =>
      getRevisionRuns({ org, namespace }, { ...item, since, ...(until ? { until } : {}), limit, runNamespaces });
    let dropped: { names: number; message: string } | null = null;
    read(named)
      .catch((e: unknown) => {
        if (named.length === 0 || !refusedRunNamespaces(e)) throw e;
        dropped = { names: named.length, message: e.serverMessage || errorLine(e, { read: true }) };
        return read(NONE);
      })
      .then((answer) => {
        if (!live) return;
        setLoad({ at: "ready", answer, dropped, read: dropped ? NONE : named, limit });
        setRaising(false);
        if (needsEarlierEnd(answer, limit)) setDated(true);
        // A ticked revision stays ticked while its version still names a row of this listing.
        const held = new Set(comparisonNames(answer.revisions).values());
        setPicked((was) => (was.every((v) => held.has(v)) ? was : was.filter((v) => held.has(v))));
        setAnswered(true);
      })
      .catch((e: unknown) => {
        if (!live) return;
        setRaising(false);
        if (isOpAbsent(e)) {
          setLoad({ at: "absent" });
          absent.current?.();
          return;
        }
        // The server's own words for a read it will not make as asked: they say how to narrow it.
        const refusal = e instanceof ApiError && e.status === 422 ? e.serverMessage : "";
        setLoad({ at: "failed", line: refusal || errorLine(e, { read: true }), again: !refusal });
        setAnswered(true);
      });
    return () => {
      live = false;
    };
  }, [org, namespace, namedKind, itemKey, reportId, days, day, limit, sent, attempt, reason]);

  const answer = load.at === "ready" ? load.answer : null;
  // Show more revisions stands while the window holds more than the answer was asked for
  // and a larger page can be asked, and through its own read.
  const canRaise =
    load.at === "ready" && (raising || (load.limit < REVISION_RUNS_MAX_LIMIT && moreLeft(load.answer, load.limit)));
  // The button leaves with the last page or with a failed read: focus goes to the first
  // row the read added, else to what the failed state offers.
  const markRows = useLastPageFocus({
    loading: raising,
    more: canRaise,
    rows: () =>
      [...(root.current?.querySelectorAll<HTMLElement>("[data-revision-row]") ?? [])].map((cell) => [
        cell.dataset.revisionRow ?? "",
        cell,
      ]),
    fallback: () =>
      root.current?.querySelector<HTMLElement>("[data-served-again] button") ??
      root.current?.querySelector<HTMLElement>('[aria-label="Window"] [aria-pressed="true"]') ??
      null,
  });

  if (reason) return <p className="m-0 text-xs text-text-muted">{reason}</p>;
  // A server a release behind: no line stands where the section would be.
  if (load.at === "absent") return null;
  const revisions = answer?.revisions ?? [];
  // A report's item is the answer's: the server found it from the report.
  const kind = namedKind ?? oneOf(KINDS, answer?.kind ?? null);
  const key = itemKey ?? answer?.key ?? "";
  // A new window or end date starts again from the first page.
  const restart = () => {
    setLimit(LIMIT_STEP);
    setRaising(false);
  };
  const raise = () => {
    markRows(revisions.map((_, i) => String(i)));
    setRaising(true);
    setLimit((n) => Math.min(n + LIMIT_STEP, REVISION_RUNS_MAX_LIMIT));
  };
  const namedBy = comparisonNames(revisions);
  // The checkboxes and the button are drawn for a listing of two revisions with a version.
  // A report's answer that names no item, or one of a kind this build does not know, draws
  // no rows: nothing stands there to compare.
  const comparing = !cannotCompare && kind !== null && revisions.filter(comparable).length >= 2;
  const pick = (version: string) =>
    setPicked((was) =>
      was.includes(version) ? was.filter((v) => v !== version) : was.length < 2 ? [...was, version] : was,
    );
  const compare = () => {
    const sides: Side[] = [...namedBy].map(([revision, version]) => ({ revision, version }));
    const [first, second] = picked.map((version) => sides.find((side) => side.version === version));
    if (!first || !second) return;
    // The older revision is the baseline: the one the lower version names. A memory version
    // is above 2^53, where a number rounds two versions to one: they are compared as
    // integers of any size.
    const older = BigInt(first.version) < BigInt(second.version);
    setPair((was) => ({
      baseline: older ? first : second,
      compared: older ? second : first,
      press: (was?.press ?? 0) + 1,
    }));
  };
  return (
    <div ref={root} className="space-y-2 text-sm">
      {answered && (
        <div className="flex flex-wrap items-center gap-2">
          <ButtonGroup
            aria-label="Window"
            selected={String(days)}
            onClick={(value) => {
              setDays(Number(value));
              restart();
            }}
            options={WINDOWS.map((d) => ({ value: String(d), label: `${d} days` }))}
          />
          {dated && (
            <label className="flex items-center gap-1.5 text-sm">
              <span className="text-text-muted">{words.SERVED_BEFORE}</span>
              <input
                type="date"
                value={before}
                max={today()}
                onChange={(e) => {
                  // Typing that changes no day a read sends keeps the rows on screen.
                  if (sentDay(e.target.value) !== day) restart();
                  setBefore(e.target.value);
                }}
              />
            </label>
          )}
          {comparing && (
            <Unavailable reason={compareReason ?? (picked.length < 2 ? SELECT_TWO : null)}>
              <Button type="secondary" htmlType="button" onClick={compare}>
                Compare
              </Button>
            </Unavailable>
          )}
        </div>
      )}
      {load.at === "loading" && <Loading layout="inline" label="Loading served revisions" />}
      {load.at === "failed" && (
        <div className="space-y-2">
          <div role="alert" className="text-xs text-text-muted wrap-anywhere">
            {load.again ? `Couldn't load served revisions: ${load.line}` : load.line}
          </div>
          {load.again && (
            <span data-served-again>
              <Button type="secondary" htmlType="button" onClick={() => setAttempt((n) => n + 1)}>
                Try again
              </Button>
            </span>
          )}
        </div>
      )}
      {load.at === "ready" && (
        <Answer
          answer={load.answer}
          kind={kind}
          namespace={namespace}
          days={days}
          dated={day !== ""}
          limit={load.limit}
          raise={canRaise ? { busy: raising, onRaise: raise } : null}
          dropped={load.dropped}
          leftOut={leftOut}
          note={note}
          selection={comparing ? { picked, names: namedBy, onPick: pick } : null}
        />
      )}
      {load.at === "ready" && kind !== null && !comparing && !cannotCompare && (
        <p className="m-0 text-xs text-text-muted">A comparison needs two revisions with a recorded version.</p>
      )}
      {cannotCompare && (
        // A status: the line stands where a press of Compare withdrew the controls.
        <p role="status" className="m-0 text-xs text-text-muted">
          This server cannot compare revisions.
        </p>
      )}
      {load.at === "ready" && comparing && pair && kind && (
        <Comparison
          key={pair.press}
          namespace={namespace}
          kind={kind}
          itemKey={key}
          baseline={pair.baseline}
          compared={pair.compared}
          runNamespaces={load.read}
          since={load.answer.since}
          until={load.answer.until}
          onAbsent={() => setCannotCompare(true)}
        />
      )}
    </div>
  );
}

function Answer({
  answer,
  kind,
  namespace,
  days,
  dated,
  limit,
  raise,
  dropped,
  leftOut,
  note,
  selection,
}: {
  answer: RevisionRunsResponse;
  /** Null for a report's answer that names no item: it lists no revision. */
  kind: RevisionRunsKind | null;
  namespace: string;
  days: number;
  /** The read named an end date: the server's statement says the window it read. */
  dated: boolean;
  /** The most revisions the answer was asked for. */
  limit: number;
  /** "Show more revisions", while the window holds more and a larger page can be asked. */
  raise: { busy: boolean; onRaise: () => void } | null;
  dropped: { names: number; message: string } | null;
  leftOut: number;
  note?: string;
  selection: Selection | null;
}) {
  const listed = answer.revisions.length;
  const memory = kind === "memory";
  const skill = kind === "skill";
  const columns = (skill ? 3 : memory ? 8 : 6) + (selection ? 1 : 0);
  const marks = reportMarks(answer);
  const counted = answer.revisions_total != null && answer.revisions_total > listed;
  return (
    <div className="space-y-2">
      {answer.statement && <p className="m-0 wrap-anywhere">{answer.statement}</p>}
      {!answer.found && !dated && !answer.reason && (
        <p className="m-0">{`No served read recorded in the last ${days} days.`}</p>
      )}
      {skill && answer.found && (
        <p className="m-0 text-xs text-text-muted">
          The fetch counts above come from the skill's own fetch record; this table comes from the read record, so the
          two can differ.
        </p>
      )}
      {answer.found && kind && (
        <div className="rounded-lg border border-border overflow-x-auto">
          <table className="native-table text-sm">
            <caption className="sr-only">{TITLE}</caption>
            <thead>
              <tr>
                {selection && <th scope="col">Compare</th>}
                <th scope="col">Versions</th>
                {memory && <th scope="col">Written</th>}
                {!skill && <th scope="col">First served</th>}
                {!skill && <th scope="col">Last served</th>}
                <th scope="col">Runs</th>
                <th scope="col">Grades</th>
                {memory && <th scope="col">Reliance</th>}
                {!skill && <th scope="col">Readers</th>}
              </tr>
            </thead>
            <tbody>
              {answer.revisions.map((revision, i) => (
                // The list never reorders: a revision has no id of its own on the wire.
                <RevisionRows
                  key={i}
                  index={i}
                  revision={revision}
                  kind={kind}
                  namespace={namespace}
                  columns={columns}
                  selection={selection}
                  reported={marks.reported === i}
                  resolved={marks.resolved === i}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {answer.truncated && answer.revisions_total == null && (
        <p className="m-0 text-xs text-text-muted">{words.VERSIONS_CUT}</p>
      )}
      {kind && (counted || raise) && (
        <div className="flex flex-wrap items-center gap-2">
          {counted && (
            <p className="m-0 text-xs text-text-muted">
              {`Showing the ${fmtInt(listed)} most recently served of ${fmtInt(answer.revisions_total ?? 0)} revisions.`}
            </p>
          )}
          {raise && (
            <BusyButton type="empty" htmlType="button" busy={raise.busy} onClick={raise.onRaise}>
              {words.SHOW_MORE_REVISIONS}
            </BusyButton>
          )}
        </div>
      )}
      {kind && limit >= REVISION_RUNS_MAX_LIMIT && moreLeft(answer, limit) && (
        <p className="m-0 text-xs text-text-muted">{words.EARLIER_END_DATE}</p>
      )}
      {dropped && (
        <p className="m-0 text-xs text-text-muted wrap-anywhere">
          {`Runs stored in ${fmtInt(dropped.names)} other ${namespaces(dropped.names)} were not read: ${dropped.message}`}
        </p>
      )}
      {leftOut > 0 && (
        <p className="m-0 text-xs text-text-muted">
          {`Runs stored in ${fmtInt(leftOut)} more ${namespaces(leftOut)} you can read were not looked for.`}
        </p>
      )}
      <p className="m-0 text-xs text-text-muted">A read with no record here may still have happened.</p>
      {note && <p className="m-0 text-xs text-text-muted">{note}</p>}
    </div>
  );
}

/** Counts under their labels, as the server sent them: a dash for one it sent none of. */
function Counts({ of }: { of: [string, number | null | undefined][] }) {
  return (
    <span className="flex flex-wrap gap-x-3 tabular-nums">
      {of.map(([label, n]) => (
        <span key={label} className="whitespace-nowrap">
          {label} {n == null ? "—" : fmtInt(n)}
        </span>
      ))}
    </span>
  );
}

/** What names a revision in its row: its versions, or why it has none. */
function revisionName(revision: RevisionRunsRevision): { text: string; mono: boolean; hint?: string } {
  if (!revision.revision_recorded) return { text: "Revision not recorded", mono: false };
  if (revision.versions.length > 0) return { text: revision.versions.join(", "), mono: true };
  return { text: "No version recorded", mono: false, hint: "It cannot be named in a comparison." };
}

/** What a row's checkbox is called: the revision it selects, by its versions. */
function compareName(revision: RevisionRunsRevision): string {
  if (!revision.revision_recorded) return "Compare the reads with no recorded revision";
  if (revision.versions.length === 0) return "Compare the revision with no recorded version";
  return `Compare the revision at ${revision.versions.join(", ")}`;
}

/**
 * A row's checkbox, as the child `ui/Unavailable` takes. Click UI's Checkbox hands its
 * button no ref, so the tooltip is anchored on a box around it, which also takes the
 * tooltip's hover and focus handlers; the unavailable mark and its description go on the
 * checkbox, with Click UI's own disabled look (`data-disabled`) and not a button's.
 */
const CompareBox = forwardRef<
  HTMLDivElement,
  Omit<HTMLAttributes<HTMLDivElement>, "onClick"> & {
    name: string;
    checked: boolean;
    onPick: () => void;
    onClick?: MouseEventHandler<HTMLButtonElement>;
    "data-unavailable"?: string;
  }
>(function CompareBox(
  {
    name,
    checked,
    onPick,
    onClick,
    "aria-disabled": unavailable,
    "aria-describedby": describedBy,
    "data-unavailable": _buttonLook,
    ...anchor
  },
  ref,
) {
  return (
    <div ref={ref} {...anchor} className="inline-flex">
      <Checkbox
        aria-label={name}
        checked={checked}
        aria-disabled={unavailable}
        aria-describedby={describedBy}
        {...(unavailable && { "data-disabled": "" })}
        onClick={onClick}
        onCheckedChange={onPick}
      />
    </div>
  );
});

/** One revision: its counts, then the server's sentence and flags under them. A revision
 *  with runs or problem reports to list unfolds to them. With a `selection`, the row leads
 *  with the checkbox that ticks it for a comparison. Its header cell takes the focus when a
 *  larger page added the row. `reported` and `resolved` mark the revision the panel's
 *  report names and the one that resolved it; the reported one starts unfolded. */
function RevisionRows({
  index,
  revision,
  kind,
  namespace,
  columns,
  selection,
  reported,
  resolved,
}: {
  index: number;
  revision: RevisionRunsRevision;
  kind: RevisionRunsKind;
  namespace: string;
  columns: number;
  selection: Selection | null;
  reported: boolean;
  resolved: boolean;
}) {
  const [open, setOpen] = useState(reported);
  const details = useId();
  const memory = kind === "memory";
  const skill = kind === "skill";
  const name = revisionName(revision);
  const elsewhere = revision.runs > 0 && revision.runs_readable === 0;
  const unfolds = revision.runs_listed.length > 0 || elsewhere || !!revision.reports;
  const label = <span className={name.mono ? "font-mono break-all" : ""}>{name.text}</span>;
  const version = selection?.names.get(revision);
  const ticked = !!selection && version !== undefined && selection.picked.includes(version);
  return (
    <>
      <tr>
        {selection && (
          <td>
            <Unavailable
              reason={
                !comparable(revision)
                  ? NOT_COMPARABLE
                  : version === undefined
                    ? SHARED_VERSIONS
                    : !ticked && selection.picked.length >= 2
                      ? TWO_SELECTED
                      : null
              }
            >
              <CompareBox
                name={compareName(revision)}
                checked={ticked}
                onPick={() => version !== undefined && selection.onPick(version)}
              />
            </Unavailable>
          </td>
        )}
        <th scope="row" className="font-normal" tabIndex={-1} data-revision-row={index}>
          <span className="inline-flex flex-wrap items-center gap-1.5">
            {unfolds ? (
              <button
                type="button"
                aria-expanded={open}
                aria-controls={details}
                onClick={() => setOpen(!open)}
                className="inline-flex items-center gap-1 text-left cursor-pointer"
              >
                <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />
                {label}
              </button>
            ) : (
              label
            )}
            {reported && <Badge size="sm" state="info" text={words.REPORTED} ellipsisContent={false} />}
            {resolved && <Badge size="sm" state="neutral" text={words.RESOLVED_HERE} ellipsisContent={false} />}
          </span>
          {name.hint && <div className="text-xs text-text-muted">{name.hint}</div>}
        </th>
        {memory && <td>{revision.written_at ? <ListTime time={revision.written_at} quiet /> : "—"}</td>}
        {!skill && (
          <td>
            <ListTime time={revision.first_served_at} quiet />
          </td>
        )}
        {!skill && (
          <td>
            <ListTime time={revision.last_served_at} quiet />
          </td>
        )}
        <td className="tabular-nums">{fmtInt(revision.runs)}</td>
        <td>
          <Counts
            of={[
              ["Pass", revision.grades.pass],
              ["Fail", revision.grades.fail],
              ["Ungraded", revision.grades.ungraded],
            ]}
          />
        </td>
        {memory && (
          <td>
            <Counts
              of={[
                ["Reported", revision.reported],
                ["Retrieved only", revision.retrieved_only],
                ["Unknown", revision.reliance_unknown],
              ]}
            />
          </td>
        )}
        {!skill && <td className="tabular-nums">{fmtInt(revision.readers)}</td>}
      </tr>
      <tr>
        <td colSpan={columns} className="border-b border-border">
          <div className="space-y-1.5 text-xs">
            <p className="m-0 text-text-muted wrap-anywhere">{revision.statement}</p>
            {revision.flags.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {revision.flags.map((flag) => (
                  <Chip key={flag.code} label={flag.title} />
                ))}
              </div>
            )}
            {open && (
              <div id={details} className="space-y-2 pt-1">
                {elsewhere && (
                  // A div: Click UI's link draws its icon in one, which a paragraph cannot hold.
                  <div>
                    The runs of this revision are stored where this read did not look.{" "}
                    <ExternalLink
                      href={docsUrl("features/runs.md", "runs-stored-where-the-call-did-not-read")}
                      size="sm"
                    >
                      Runs stored where the call did not read
                    </ExternalLink>
                  </div>
                )}
                {revision.runs_listed.length > 0 && (
                  <ul aria-label="Runs" className="m-0 list-none space-y-1 p-0">
                    {revision.runs_listed.map((run) => (
                      <ListedRun key={`${run.namespace}/${run.run_id}`} run={run} home={namespace} memory={memory} />
                    ))}
                  </ul>
                )}
                {revision.reports && (
                  <Reports
                    reports={revision.reports}
                    resolved={revision.resolved_reports ?? NONE}
                    namespace={namespace}
                  />
                )}
              </div>
            )}
          </div>
        </td>
      </tr>
    </>
  );
}

/** One readable run: its id as the link to it on the Runs page, where it is stored when
 *  that is not the item's namespace, then its status, grade and duration. For a memory,
 *  whether the run reported the key, under the Reliance column's labels. */
function ListedRun({ run, home, memory }: { run: RevisionRunsListedRun; home: string; memory: boolean }) {
  return (
    <li className="flex flex-wrap items-baseline gap-x-2 wrap-anywhere">
      <PageLink view="runs" query={{ run: run.run_id }} namespace={run.namespace}>
        {run.run_id}
      </PageLink>
      {run.namespace !== home && <span className="font-mono text-text-muted">{run.namespace}</span>}
      <span>{run.status}</span>
      {run.grade ? (
        <span className="inline-flex flex-wrap items-baseline gap-x-1">
          <span>{`${run.grade} by ${run.grade_source}`}</span>
          <ListTime time={run.graded_at} quiet />
        </span>
      ) : (
        <span className="text-text-muted">Ungraded</span>
      )}
      <span className="tabular-nums">{fmtDuration(run.duration_ms)}</span>
      {memory && (
        <span className="text-text-muted">
          {run.reported == null ? "Unknown" : run.reported ? "Reported" : "Retrieved only"}
        </span>
      )}
    </li>
  );
}

/** The problem reports that name a revision and those it resolved, each id as the link to
 *  the report in the Review queue's Reports tab. Drawn only where the server sent them. */
function Reports({
  reports,
  resolved,
  namespace,
}: {
  reports: { open: number; closed: number; ids: string[] };
  resolved: readonly string[];
  namespace: string;
}) {
  const links = (ids: readonly string[], label: string) => (
    <ul aria-label={label} className="m-0 flex list-none flex-wrap gap-x-3 gap-y-1 p-0">
      {ids.map((id) => (
        <li key={id}>
          <PageLink view="admin:review_queue" query={{ tab: "reports", report: id }} namespace={namespace}>
            {id}
          </PageLink>
        </li>
      ))}
    </ul>
  );
  return (
    <div className="space-y-1">
      <p className="m-0">{`Problem reports: ${fmtInt(reports.open)} open, ${fmtInt(reports.closed)} closed`}</p>
      {reports.ids.length > 0 && links(reports.ids, "Problem reports")}
      {resolved.length > 0 && (
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span>Resolved by this revision:</span>
          {links(resolved, "Resolved by this revision")}
        </div>
      )}
    </div>
  );
}

type Compared =
  | { at: "loading" }
  | { at: "failed"; line: string }
  // The server's words for a comparison it will not read as asked: they say how to narrow it.
  | { at: "refused"; message: string }
  | { at: "ready"; answer: CompareRevisionsResponse };

const filtering = (taskSet: CompareRevisionsTaskSet) => TASK_SET_FIELDS.some(([field]) => taskSet[field].length > 0);

/**
 * Two revisions of the item compared by the runs each was served: the answer of
 * `run.compare_revisions`, read when the panel opens and when a filter changes. Every
 * count, share, interval and sentence is the server's: the panel formats numbers, adds its
 * states, names no winner and draws no difference between the sides. The chips are the
 * values of the answer read with no filter, so a filtered answer never removes the chip
 * that undoes it. `onAbsent` runs when the server does not know the read.
 */
function Comparison({
  namespace,
  kind,
  itemKey,
  baseline,
  compared,
  runNamespaces,
  since,
  until,
  onAbsent,
}: {
  namespace: string;
  kind: RevisionRunsKind;
  itemKey: string;
  baseline: Side;
  compared: Side;
  runNamespaces: readonly string[];
  since: string;
  until: string;
  onAbsent: () => void;
}) {
  const { org } = useIdentity();
  const [taskSet, setTaskSet] = useState(NO_FILTER);
  const [load, setLoad] = useState<Compared>({ at: "loading" });
  const [unfiltered, setUnfiltered] = useState<CompareRevisionsResponse | null>(null);
  const [attempt, setAttempt] = useState(0);
  const heading = useId();
  const absent = useRef(onAbsent);
  absent.current = onAbsent;
  const from = baseline.version;
  const to = compared.version;
  // `attempt` is a dependency so that Try again reads once more.
  useEffect(() => {
    let live = true;
    setLoad({ at: "loading" });
    compareRevisions(
      { org, namespace },
      { kind, key: itemKey, baseline: from, compared: to, taskSet, runNamespaces, since, until },
    )
      .then((answer) => {
        if (!live) return;
        if (!filtering(taskSet)) setUnfiltered(answer);
        setLoad({ at: "ready", answer });
      })
      .catch((e: unknown) => {
        if (!live) return;
        if (isOpAbsent(e)) {
          absent.current();
          return;
        }
        const refusal = e instanceof ApiError && e.status === 422 ? e.serverMessage : "";
        setLoad(refusal ? { at: "refused", message: refusal } : { at: "failed", line: errorLine(e, { read: true }) });
      });
    return () => {
      live = false;
    };
  }, [org, namespace, kind, itemKey, from, to, taskSet, runNamespaces, since, until, attempt]);

  const answer = load.at === "ready" ? load.answer : null;
  const toggle = (field: TaskSetField, value: string) =>
    setTaskSet((was) => ({
      ...was,
      [field]: was[field].includes(value) ? was[field].filter((v) => v !== value) : [...was[field], value],
    }));
  const clear = () => {
    // The button leaves with the filters: the focus goes to the panel's heading.
    document.getElementById(heading)?.focus();
    setTaskSet(NO_FILTER);
  };
  return (
    <section aria-labelledby={heading} className="space-y-2 border-t border-border pt-2">
      <SectionHeading id={heading} level={4} label="Comparison" focusable />
      <div className="flex flex-wrap gap-x-4 gap-y-1">
        <SideName label="Baseline:" revision={baseline.revision} />
        <SideName label="Compared:" revision={compared.revision} />
      </div>
      {answer?.found && <p className="m-0 text-xs text-text-muted wrap-anywhere">{answer.note}</p>}
      {unfiltered && (
        <Filters
          unfiltered={unfiltered}
          differs={answer?.differs ?? NONE}
          taskSet={taskSet}
          onToggle={toggle}
          onClear={clear}
        />
      )}
      {load.at === "loading" && <Loading layout="inline" label="Loading the comparison" />}
      {load.at === "refused" && (
        <div role="alert" className="text-xs text-text-muted wrap-anywhere">
          {load.message}
        </div>
      )}
      {load.at === "failed" && (
        <div className="space-y-2">
          <div role="alert" className="text-xs text-text-muted wrap-anywhere">
            {`Couldn't load the comparison: ${load.line}`}
          </div>
          <Button type="secondary" htmlType="button" onClick={() => setAttempt((n) => n + 1)}>
            Try again
          </Button>
        </div>
      )}
      {answer &&
        !answer.found &&
        answer.missing.map((side) => (
          <p key={side} className="m-0">
            {side === "baseline"
              ? "The record holds no read of the baseline revision in this window."
              : "The record holds no read of the compared revision in this window."}
          </p>
        ))}
      {answer?.baseline && answer.compared && (
        <>
          <Figures kind={kind} baseline={answer.baseline} compared={answer.compared} />
          <p className="m-0 wrap-anywhere">{answer.statement}</p>
          <div className="space-y-0.5 text-xs text-text-muted">
            <p className="m-0">{`Runs served both revisions: ${fmtInt(answer.served_both)}`}</p>
            <p className="m-0">{`Runs outside the filters: ${fmtInt(answer.outside_task_set)}`}</p>
            <p className="m-0 wrap-anywhere">{`Not in the cost: ${answer.cost_not_included.join(", ")}`}</p>
            <p className="m-0 wrap-anywhere">{`Shared preparation: ${answer.shared_preparation}`}</p>
          </div>
          {answer.suites && (
            <Suites
              suites={answer.suites}
              note={answer.suites_note}
              truncated={answer.suites_truncated}
              namespace={namespace}
            />
          )}
        </>
      )}
    </section>
  );
}

/** One side of the comparison, named as the section names a revision: by its versions. */
function SideName({ label, revision }: { label: string; revision: RevisionRunsRevision }) {
  return (
    <span>
      <span className="text-text-muted">{label}</span>{" "}
      <span className="font-mono break-all">{revision.versions.join(", ")}</span>
    </span>
  );
}

type FieldValue = { value: string; baseline: number | null; compared: number | null };

/** One task-set field's values: the baseline's in the server's order, then those only the
 *  compared side lists, each with the runs the server gave a side, null where that side's
 *  list does not hold the value. */
function fieldValues(answer: CompareRevisionsResponse, field: TaskSetField): FieldValue[] {
  const baseline = answer.baseline?.values[field].top ?? [];
  const compared = answer.compared?.values[field].top ?? [];
  const runsOf = (side: typeof baseline, value: string) => side.find((v) => v.value === value)?.runs ?? null;
  return [
    ...baseline.map((v) => ({ value: v.value, baseline: v.runs, compared: runsOf(compared, v.value) })),
    ...compared
      .filter((v) => runsOf(baseline, v.value) === null)
      .map((v) => ({ value: v.value, baseline: null, compared: v.runs })),
  ];
}

/** A count as the server sent it: a dash for one it sent none of. */
const count = (n: number | null | undefined) => (n == null ? "—" : fmtInt(n));

/** The task-set filters: a group of toggle chips for each field that holds a value on
 *  either side. A field whose values differ between the sides of the answer shown carries
 *  a badge; the runs past the values listed are text after the chips. */
function Filters({
  unfiltered,
  differs,
  taskSet,
  onToggle,
  onClear,
}: {
  unfiltered: CompareRevisionsResponse;
  differs: readonly string[];
  taskSet: CompareRevisionsTaskSet;
  onToggle: (field: TaskSetField, value: string) => void;
  onClear: () => void;
}) {
  const labels = useId();
  const groups = TASK_SET_FIELDS.map(([field, label]) => ({
    field,
    label,
    values: fieldValues(unfiltered, field),
    other: [unfiltered.baseline?.values[field].other ?? 0, unfiltered.compared?.values[field].other ?? 0],
  })).filter((group) => group.values.length > 0);
  if (groups.length === 0) return null;
  return (
    <div className="space-y-1.5">
      {groups.map(({ field, label, values, other }) => (
        // biome-ignore lint/a11y/useSemanticElements: a labelled cluster of toggle chips, not form fields
        <div
          key={field}
          role="group"
          aria-labelledby={`${labels}-${field}`}
          className="flex flex-wrap items-center gap-1.5"
        >
          <span id={`${labels}-${field}`} className="text-xs text-text-muted">
            {label}
          </span>
          {differs.includes(field) && <Badge size="sm" state="neutral" text="Differs between the sides" />}
          {values.map((v) => (
            <Chip
              key={v.value}
              label={`${v.value || "No value recorded"} · Baseline ${count(v.baseline)} · Compared ${count(v.compared)}`}
              selected={taskSet[field].includes(v.value)}
              onClick={() => onToggle(field, v.value)}
            />
          ))}
          {(other[0] > 0 || other[1] > 0) && (
            <span className="text-xs text-text-muted">
              {`Other values: Baseline ${fmtInt(other[0])}, Compared ${fmtInt(other[1])}`}
            </span>
          )}
        </div>
      ))}
      {filtering(taskSet) && (
        <Button type="empty" htmlType="button" onClick={onClear}>
          Clear filters
        </Button>
      )}
    </div>
  );
}

/** A share the server rounded to 4 places, as a percentage. */
const percent = (share: number) => share.toLocaleString("en-US", { style: "percent", maximumFractionDigits: 2 });

function passShare(side: CompareRevisionsSide): string {
  if (side.pass_share == null) return "no graded run";
  const interval = side.pass_share_interval;
  return interval
    ? `${percent(side.pass_share)} (${percent(interval.low)} to ${percent(interval.high)})`
    : percent(side.pass_share);
}

const duration = (ms: number | null) => (ms == null ? "no duration recorded" : fmtDuration(ms));

/** One row of the comparison: its label, and what it prints for a side. */
type Figure = [string, (side: CompareRevisionsSide) => string];

/** The figures of the two sides, one row each, every cell the server's number. A share, a
 *  duration and a cost the server sent none of are said in words, never as zero. */
function Figures({
  kind,
  baseline,
  compared,
}: {
  kind: RevisionRunsKind;
  baseline: CompareRevisionsSide;
  compared: CompareRevisionsSide;
}) {
  // The server answers the reliance of a memory alone.
  const reliance: Figure[] = [
    ["Reported as relied on", (side) => count(side.reported)],
    ["Retrieved only", (side) => count(side.retrieved_only)],
    ["Reliance unknown", (side) => count(side.reliance_unknown)],
  ];
  const rows: Figure[] = [
    ["Runs", (side) => fmtInt(side.runs)],
    ["Passed", (side) => count(side.grades.pass)],
    ["Failed", (side) => count(side.grades.fail)],
    ["Ungraded", (side) => count(side.grades.ungraded)],
    ["Pass share", passShare],
    ...(kind === "memory" ? reliance : []),
    ["Median duration", (side) => duration(side.duration_ms_p50)],
    ["90th percentile duration", (side) => duration(side.duration_ms_p90)],
    ["Runs with no duration", (side) => fmtInt(side.runs_without_duration)],
    [
      "Agent execution cost",
      (side) => (side.cost.agent_execution_usd == null ? "unknown" : usd(side.cost.agent_execution_usd)),
    ],
    ["Turns", (side) => fmtInt(side.cost.turns)],
    ["Runs with a cost", (side) => fmtInt(side.cost.runs_with_cost)],
    ["Runs with unknown cost", (side) => fmtInt(side.cost.runs_cost_unknown)],
  ];
  return (
    <div className="rounded-lg border border-border overflow-x-auto">
      <table className="native-table text-sm">
        <caption className="sr-only">Comparison</caption>
        <thead>
          <tr>
            <td />
            <th scope="col">Baseline</th>
            <th scope="col">Compared</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([label, cell]) => (
            <tr key={label}>
              <th scope="row" className="font-normal">
                {label}
              </th>
              <td className="tabular-nums">{cell(baseline)}</td>
              <td className="tabular-nums">{cell(compared)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** The result sets the regression suites hold for the two contents, as the server sent
 *  them to this caller: each suite's name links to its page. `truncated`: more suite
 *  revisions hold a set than the server listed. */
function Suites({
  suites,
  note,
  truncated,
  namespace,
}: {
  suites: readonly CompareRevisionsSuite[];
  note: string;
  truncated: boolean;
  namespace: string;
}) {
  const sets = (side: CompareRevisionsSuiteCounts | null) =>
    side ? (
      <Counts
        of={[
          ["Sets", side.sets],
          ["Passed", side.passed],
          ["Failed", side.failed],
          ["Unavailable", side.unavailable],
        ]}
      />
    ) : (
      "no set under this revision's stored hash"
    );
  return (
    <div className="space-y-2">
      <SectionHeading level={4} label="Regression suites" />
      {note && <p className="m-0 text-xs text-text-muted wrap-anywhere">{note}</p>}
      {suites.length === 0 ? (
        <p className="m-0">No suite has a result set for either revision.</p>
      ) : (
        <div className="rounded-lg border border-border overflow-x-auto">
          <table className="native-table text-sm">
            <caption className="sr-only">Regression suites</caption>
            <thead>
              <tr>
                <th scope="col">Suite</th>
                <th scope="col">Suite revision</th>
                <th scope="col">Baseline</th>
                <th scope="col">Compared</th>
              </tr>
            </thead>
            <tbody>
              {suites.map((suite) => (
                <tr key={`${suite.suite}/${suite.revision}`}>
                  <th scope="row" className="font-normal">
                    <PageLink
                      view="admin:suites"
                      query={{ suite: suite.suite, revision: String(suite.revision) }}
                      namespace={namespace}
                    >
                      {suite.suite}
                    </PageLink>
                  </th>
                  <td className="tabular-nums">{fmtInt(suite.revision)}</td>
                  <td>{sets(suite.baseline)}</td>
                  <td>{sets(suite.compared)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {truncated && (
        <p className="m-0 text-xs text-text-muted">More suite revisions hold a result set than are listed here.</p>
      )}
    </div>
  );
}

/**
 * "Served revisions" as a section of a page: a heading folded until a person opens it,
 * remembered by the browser. The read is made when the fold first opens, and nothing is
 * drawn once the server has answered that it does not know the read.
 */
export function ServedRevisionsSection({
  namespace,
  kind,
  itemKey,
  note,
}: {
  namespace: string;
  kind: RevisionRunsKind;
  itemKey: string;
  note?: string;
}) {
  const [open, toggle] = useFold("served_revisions");
  // The body stays mounted once opened: folding the section again keeps its answer.
  const [opened, setOpened] = useState(open);
  const [absent, setAbsent] = useState(false);
  const heading = useId();
  const body = useId();
  if (absent) return null;
  return (
    <section aria-labelledby={heading} className="border-t border-border pt-2">
      <SectionHeading
        id={heading}
        level={3}
        label={TITLE}
        fold={{
          open,
          onToggle: () => {
            setOpened(true);
            toggle();
          },
          controls: body,
        }}
      />
      <div id={body} hidden={!open}>
        {opened && (
          <ServedRevisions
            namespace={namespace}
            kind={kind}
            itemKey={itemKey}
            note={note}
            onAbsent={() => setAbsent(true)}
          />
        )}
      </div>
    </section>
  );
}
