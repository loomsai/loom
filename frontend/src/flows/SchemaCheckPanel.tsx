import { lazy, Suspense, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Icon } from "@clickhouse/click-ui/Icon";
import type { Identity } from "../api";
import {
  detachSchemaCheck,
  getSchemaCheck,
  runSchemaCheck,
  setSchemaCheck,
  type SchemaCheckFinding,
  type SchemaCheckItem,
  type SchemaCheckResult,
} from "../api/schemaChecks";
import type { ItemTarget, ReviewedWrite } from "../api/stewardship";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { Alert, Loading, MetaList, MetaRow, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListState } from "../components/ui/ListState";
import { ListTime } from "../components/ui/ListTime";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isOpAbsentNotMissing } from "../lib/opAbsent";
import {
  ABSENT,
  ATTACHED,
  ATTACHED_BY,
  DECLARED_COLUMNS,
  DECLARES,
  declaredCount,
  detachConfirm,
  FINDING_LABEL,
  judged,
  KEEP_REFUSED,
  NO_CHECK,
  NO_HASH,
  okLine,
  REPORT_RESULT,
  RUN_OUT_OF_DATE,
  runAgainIn,
  STATE_NOTE,
  stateTone,
  stateWords,
} from "../lib/schemaChecks";
import { stewardName } from "../lib/stewardship";
import { useLastPageFocus } from "../lib/useLastPageFocus";
import { useOpReason } from "../lib/useOpReason";
import { ReportProblemButton } from "./ReportProblemButton";

export interface SchemaCheckProps {
  /** The namespace the item was read in: the check is read there, with the caller's role. */
  place: Pick<Identity, "org" | "namespace">;
  target: ItemTarget;
  /** What the host read: the content hash on screen, and what names that write, which is
   *  the write a report of the newest result names. The check is read again when the hash
   *  changes. */
  read: { sha: string | null; write: ReviewedWrite };
}

// The dialog loads when a control first opens it: a panel that is only read never fetches it.
const SchemaCheckDialog = lazy(() => import("./SchemaCheckDialog").then((m) => ({ default: m.SchemaCheckDialog })));

// The results of one page of history, and the wait when a refused run names none.
const PAGE = 20;
const DEFAULT_WAIT_S = 10;

type View =
  | { kind: "loading" }
  | { kind: "absent" }
  | { kind: "error"; error: unknown }
  | { kind: "none" }
  | { kind: "check"; item: SchemaCheckItem; results: SchemaCheckResult[]; nextBefore: string | null };

/** The account that ran a check, as a person reads it: without the kind the server prefixes,
 *  and an account an erasure removed without its name. */
const runner = (checkedBy: string) => stewardName(checkedBy.replace(/^(human|process):/, ""));

/** `more` after `first`, without a result `first` holds: a read and a run, or two reads,
 *  can each answer the same result. */
function joined(first: SchemaCheckResult[], more: SchemaCheckResult[]): SchemaCheckResult[] {
  const held = new Set(first.map((r) => r.result_id));
  return [...first, ...more.filter((r) => !held.has(r.result_id))];
}

// Names and types are the source's text: printed as text, never as markup.
function FindingLine({ finding }: { finding: SchemaCheckFinding }) {
  return (
    <>
      <span className="font-mono break-all">{`${finding.database}.${finding.table}.${finding.column}`}</span>
      {": "}
      {FINDING_LABEL[finding.finding] ?? finding.finding}
      {finding.finding === "type_changed" && (
        <>
          {" (declared "}
          <span className="font-mono break-all">{finding.expected}</span>
          {", found "}
          <span className="font-mono break-all">{finding.live_type}</span>
          {")"}
        </>
      )}
    </>
  );
}

/** What one run found: each object that was not as declared, then the count of the rest. */
function Findings({ result }: { result: SchemaCheckResult }) {
  const findings = result.findings ?? [];
  const rest = okLine(result.ok_count, findings.length);
  return (
    <>
      {findings.length > 0 && (
        <ul aria-label="What was found" className="m-0 pl-4 list-disc space-y-0.5">
          {findings.map((f) => (
            <li key={`${f.database}/${f.table}/${f.column}`}>
              <FindingLine finding={f} />
            </li>
          ))}
        </ul>
      )}
      {rest && <p className="m-0 text-text-muted">{rest}</p>}
    </>
  );
}

function HistoryRow({ result }: { result: SchemaCheckResult }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const findings = result.findings ?? [];
  return (
    <li className="py-1.5">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="font-medium">{stateWords(result.outcome, result.reason)}</span>
        <ListTime time={result.checked_at} quiet className="text-text-muted" />
        <span className="text-text-muted">by {runner(result.checked_by)}</span>
        {!result.of_current_content && <span className="text-text-muted">of earlier content</span>}
        {!result.of_current_definition && <span className="text-text-muted">of an earlier definition</span>}
        {findings.length > 0 && (
          <button
            type="button"
            aria-expanded={open}
            aria-controls={id}
            onClick={() => setOpen((v) => !v)}
            className="flex items-center gap-1 text-text-muted hover:text-text transition-colors"
          >
            <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />
            What was found
          </button>
        )}
      </div>
      {open && (
        <div id={id} className="mt-1 space-y-1">
          <Findings result={result} />
        </div>
      )}
    </li>
  );
}

/** What the check declares and who attached it, for every role that reads the check. A row
 *  is drawn only for a field the answer holds, and no list when it holds none. */
function Declared({ item }: { item: SchemaCheckItem }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const { objects } = item;
  const by = item.defined_by && item.defined_by !== "-" ? runner(item.defined_by) : "";
  if (objects.length === 0 && !by && !item.defined_at) return null;
  return (
    <MetaList>
      {objects.length > 0 && (
        <MetaRow label={DECLARES}>
          <button
            type="button"
            aria-expanded={open}
            aria-controls={id}
            onClick={() => setOpen((v) => !v)}
            className="flex items-center gap-1 text-text-muted hover:text-text transition-colors"
          >
            <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />
            {declaredCount(objects.length)}
          </button>
          {open && (
            <ul id={id} aria-label={DECLARED_COLUMNS} className="m-0 mt-1 pl-4 list-disc space-y-0.5">
              {objects.map((o) => (
                // An object with no type declares only that the column exists.
                <li key={`${o.database}/${o.table}/${o.column}`}>
                  <span className="font-mono break-all">{`${o.database}.${o.table}.${o.column}`}</span>
                  {o.type && <span className="font-mono break-all">{`: ${o.type}`}</span>}
                </li>
              ))}
            </ul>
          )}
        </MetaRow>
      )}
      {by && <MetaRow label={ATTACHED_BY}>{by}</MetaRow>}
      {item.defined_at && (
        <MetaRow label={ATTACHED}>
          <ListTime time={item.defined_at} />
        </MetaRow>
      )}
    </MetaList>
  );
}

/**
 * What a namespace admin does with the check: attach one, change it, keep its objects for
 * the content on screen, detach it. Each control stays in view for every role, unavailable
 * with the role it needs. A save carries `sha`, the hash of the content on screen, never one
 * read for the purpose; content served without a hash takes no check, and Detach, which
 * binds no content, stays. The row has two slots for its host: `children` is its first
 * control and `last` its last, after Detach.
 */
function CheckControls({
  place,
  target,
  name,
  sha,
  item,
  onChanged,
  children,
  last,
}: Pick<SchemaCheckProps, "place" | "target"> & {
  name: string;
  sha: string | null;
  /** The attached check; null when the target has none. */
  item: SchemaCheckItem | null;
  /** After a write that changed the check: the panel reads it again. */
  onChanged: () => void;
  children?: ReactNode;
  last?: ReactNode;
}) {
  const roleReason = useOpReason("knowledge.schema_checks.set", place.namespace);
  const bindReason = roleReason ?? (sha === null ? NO_HASH : null);
  const [dialogOpen, setDialogOpen] = useState(false);
  // Keep or Detach is out: the three controls are busy together.
  const [busy, setBusy] = useState(false);
  // What a refused Keep said, and the content it was said of: other content does not show it.
  const [keepLine, setKeepLine] = useState<{ text: string; state: "warning" | "danger"; sha: string } | null>(null);
  const mounted = useMounted();
  // One write of the check is out at a time: a second press, or another control, would
  // send over it, and the later answer would stand for both.
  const writing = useRef(false);

  const onKeep = async () => {
    if (!item || sha === null || writing.current) return;
    writing.current = true;
    setBusy(true);
    setKeepLine(null);
    try {
      await setSchemaCheck(place, target, {
        ifMatchSha256: sha,
        source: item.source,
        objects: item.objects.map((o) => ({
          database: o.database,
          table: o.table,
          column: o.column,
          type: o.type ?? "",
        })),
      });
      toast("Check attached to the current content", "ok");
      onChanged();
    } catch (e) {
      if (!mounted.current) return;
      const changed = e instanceof ApiError && e.status === 409;
      setKeepLine({ text: changed ? KEEP_REFUSED : errorLine(e), state: changed ? "warning" : "danger", sha });
    } finally {
      writing.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const onDetach = async () => {
    if (writing.current || !(await confirmAction(detachConfirm(name))) || writing.current) return;
    writing.current = true;
    setBusy(true);
    try {
      await detachSchemaCheck(place, target);
      toast("Check detached", "ok");
      onChanged();
    } catch (e) {
      toastError("Couldn't detach the check", e);
    } finally {
      writing.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const openDialog = (
    <Unavailable reason={bindReason}>
      <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => setDialogOpen(true)}>
        {item ? "Change check" : "Attach check"}
      </BusyButton>
    </Unavailable>
  );
  return (
    <>
      <div className="flex flex-wrap gap-2">
        {children}
        {item?.state === "out_of_date" && (
          <Unavailable reason={bindReason}>
            <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void onKeep()}>
              Keep these objects for the current content
            </BusyButton>
          </Unavailable>
        )}
        {item?.state !== "missing" && openDialog}
        {item && (
          <Unavailable reason={roleReason}>
            <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void onDetach()}>
              Detach
            </BusyButton>
          </Unavailable>
        )}
        {last}
      </div>
      {keepLine && keepLine.sha === sha && (
        <Alert role="alert" state={keepLine.state} size="small" text={keepLine.text} />
      )}
      {dialogOpen && sha !== null && (
        <Suspense fallback={null}>
          <SchemaCheckDialog
            place={place}
            target={target}
            name={name}
            sha={sha}
            item={item}
            onSaved={onChanged}
            onClose={() => setDialogOpen(false)}
          />
        </Suspense>
      )}
    </>
  );
}

/**
 * The schema check of one shared memory or document: its state in words, what the newest
 * run found, Run check, the admin's controls over the check, the columns it declares, who
 * attached it and when, and the earlier results. A drift offers a report of the item that
 * cites the newest result. Every value is the server's; the panel derives none and offers
 * no write to the item.
 */
export function SchemaCheckPanel({ place, target, read }: SchemaCheckProps) {
  const readReason = useOpReason("knowledge.schema_checks.get", place.namespace);
  const roleReason = useOpReason("knowledge.schema_checks.run", place.namespace);
  const [view, setView] = useState<View>({ kind: "loading" });
  // Bumped to read the check again: Retry, a run the server refused, and a changed check.
  const [attempt, setAttempt] = useState(0);
  const [running, setRunning] = useState(false);
  // What a refused run said, in the server's words.
  const [runLine, setRunLine] = useState<{ text: string; state: "warning" | "danger" } | null>(null);
  // When a refused run may be sent again, and the clock the countdown reads.
  const [waitUntil, setWaitUntil] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const [historyOpen, setHistoryOpen] = useState(false);
  const [olderBusy, setOlderBusy] = useState(false);
  const [olderFailure, setOlderFailure] = useState<string | null>(null);
  const historyId = useId();
  const historyToggle = useRef<HTMLButtonElement>(null);
  // The last page removes Load older, which held the focus: the History heading takes it.
  const markOlder = useLastPageFocus({
    loading: olderBusy,
    more: view.kind === "check" && view.nextBefore !== null,
    rows: () => [],
    fallback: () => historyToggle.current,
  });
  const mounted = useMounted();
  // Whether a read of the first page is out: a run that answers meanwhile is followed by a
  // read of its own, so the earlier read's answer never stands over the run's.
  const reading = useRef(false);
  // Counts the first pages shown: a page of older results belongs to the list it was asked from.
  const firstPages = useRef(0);
  // What is shown now, for a run that answers after the view changed under it.
  const shown = useRef(view.kind);
  shown.current = view.kind;
  // The section as drawn, and whether a write changed the check since the last read.
  const root = useRef<HTMLDivElement>(null);
  const refocus = useRef(false);

  const name = target.kind === "document" ? target.uri : target.key;
  const agent = target.kind === "memory" ? target.agent : "";
  useAbortableEffect(
    async (signal, live) => {
      reading.current = false;
      // An unread role reads nothing.
      if (readReason) return;
      reading.current = true;
      try {
        const got = await getSchemaCheck(place, target, { signal });
        if (!live()) return;
        reading.current = false;
        firstPages.current += 1;
        // A page of older results asked from the list this one replaces is not waited for.
        setOlderBusy(false);
        setOlderFailure(null);
        setView(
          got.found && got.item
            ? { kind: "check", item: got.item, results: got.results ?? [], nextBefore: got.next_before ?? null }
            : { kind: "none" },
        );
      } catch (e) {
        if (!live()) return;
        reading.current = false;
        setView(isOpAbsentNotMissing(e) ? { kind: "absent" } : { kind: "error", error: e });
      }
    },
    [readReason, place.org, place.namespace, target.kind, name, agent, read.sha, attempt],
  );

  // The read after a changed check may remove the control that held the focus (Keep, Detach,
  // the button a first Attach was opened from). Focus that fell to the page, or to a host
  // dialog that caught it, goes to the section's first control; focus a person moved
  // elsewhere stays there.
  useEffect(() => {
    // A run's answer changes the view too: the hand-off waits for the read.
    if (!refocus.current || reading.current || view.kind === "loading") return;
    refocus.current = false;
    const section = root.current;
    if (section && document.activeElement?.contains(section)) section.querySelector<HTMLElement>("button")?.focus();
  }, [view]);

  useEffect(() => {
    if (!waitUntil) return;
    const tick = setInterval(() => {
      const at = Date.now();
      setNow(at);
      // The line that said to wait goes with the wait.
      if (at >= waitUntil) {
        setWaitUntil(0);
        setRunLine(null);
      }
    }, 1000);
    return () => clearInterval(tick);
  }, [waitUntil]);
  const waitS = waitUntil ? Math.max(0, Math.ceil((waitUntil - now) / 1000)) : 0;

  const onRun = async () => {
    setRunning(true);
    setRunLine(null);
    try {
      const ran = await runSchemaCheck(place, target);
      if (!mounted.current) return;
      const listed = shown.current === "check";
      setView((cur) => ({
        kind: "check",
        item: ran.item,
        results: joined([ran.result], cur.kind === "check" ? cur.results : []),
        nextBefore: cur.kind === "check" ? cur.nextBefore : null,
      }));
      // A read that began before this run may answer the list as it was, and a run that
      // answers where no list is shown has no earlier result beside it: read again.
      if (reading.current || !listed) setAttempt((n) => n + 1);
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof ApiError && e.status === 503) {
        // The server says which of its reasons refused the run; the wait is counted here.
        const seconds = Math.ceil(Number(e.detail.retry_after_s) || e.retryAfter || DEFAULT_WAIT_S);
        setRunLine({ text: errorLine(e), state: "warning" });
        // One reading of the clock: the countdown starts at the seconds the answer named.
        const at = Date.now();
        setNow(at);
        setWaitUntil(at + seconds * 1000);
        return;
      }
      // A 409 names its remedy: the check is of earlier content, or its target holds none.
      setRunLine({ text: errorLine(e), state: e instanceof ApiError && e.status === 409 ? "warning" : "danger" });
      setAttempt((n) => n + 1);
    } finally {
      if (mounted.current) setRunning(false);
    }
  };

  const onOlder = async (before: string) => {
    markOlder([]);
    setOlderBusy(true);
    setOlderFailure(null);
    const asked = firstPages.current;
    try {
      const got = await getSchemaCheck(place, target, { before, limit: PAGE });
      // A list read again since has its own next page: this one is not appended to it.
      if (!mounted.current || asked !== firstPages.current) return;
      setView((cur) =>
        cur.kind === "check"
          ? { ...cur, results: joined(cur.results, got.results ?? []), nextBefore: got.next_before ?? null }
          : cur,
      );
    } catch (e) {
      if (mounted.current && asked === firstPages.current)
        setOlderFailure(`Couldn't load older results: ${errorLine(e, { read: true })}`);
    } finally {
      if (mounted.current && asked === firstPages.current) setOlderBusy(false);
    }
  };

  if (readReason) return <p className="m-0 pb-4 text-xs text-text-muted">{readReason}</p>;
  if (view.kind === "loading") return <Loading label="Loading schema check" />;
  if (view.kind === "absent") return <p className="m-0 pb-4 text-xs text-text-muted">{ABSENT}</p>;
  if (view.kind === "error")
    return (
      <div ref={root}>
        <ListState
          kind="error"
          things="schema check"
          error={view.error}
          onRetry={() => {
            setView({ kind: "loading" });
            setAttempt((n) => n + 1);
          }}
        />
      </div>
    );

  const refusedLine = runLine && <Alert role="alert" state={runLine.state} size="small" text={runLine.text} />;
  const onChanged = () => {
    refocus.current = true;
    setAttempt((n) => n + 1);
  };
  const controls = { place, target, name, sha: read.sha, onChanged };
  if (view.kind === "none")
    return (
      <div ref={root} className="pb-4 space-y-2 text-xs">
        <p className="m-0 text-text-muted">{NO_CHECK}</p>
        <CheckControls {...controls} item={null} />
        {refusedLine}
      </div>
    );

  const { item, results, nextBefore } = view;
  // The state's judgement is the result the server names as the newest, for the three states
  // that have one. A build serves no result that holds a finding it does not know, so the
  // first result served may be an older run.
  const top = judged(item.state) ? results.find((r) => r.result_id === item.last_result?.result_id) : undefined;
  const earlier = top ? results.filter((r) => r !== top) : results;
  const runReason =
    roleReason ?? (item.state === "out_of_date" ? RUN_OUT_OF_DATE : waitS > 0 ? runAgainIn(waitS) : null);
  return (
    <div ref={root} className="pb-4 space-y-2 text-xs text-text">
      <div className="flex flex-wrap items-center gap-2">
        <Badge text={stateWords(item.state, top?.reason)} state={stateTone(item.state)} size="sm" />
        <span className="text-text-muted">{`Source: ${item.source}`}</span>
      </div>
      {top && (
        <p className="m-0 text-text-muted">
          Checked <ListTime time={top.checked_at} /> by {runner(top.checked_by)}
        </p>
      )}
      {STATE_NOTE[item.state] && <p className="m-0">{STATE_NOTE[item.state]}</p>}
      {top && <Findings result={top} />}
      <CheckControls
        {...controls}
        item={item}
        last={
          // A drift's newest result alone: a run that could not judge says nothing of the
          // item, and an earlier result may be of earlier content.
          item.state === "drift" &&
          top && (
            <ReportProblemButton
              place={place}
              target={target}
              read={{ write: read.write }}
              checkResult={top.result_id}
              label={REPORT_RESULT}
            />
          )
        }
      >
        {item.state !== "missing" && (
          <Unavailable reason={runReason}>
            <BusyButton type="secondary" htmlType="button" busy={running} onClick={() => void onRun()}>
              Run check
            </BusyButton>
          </Unavailable>
        )}
      </CheckControls>
      {refusedLine}
      <Declared item={item} />
      <section>
        <button
          ref={historyToggle}
          type="button"
          aria-expanded={historyOpen}
          aria-controls={historyId}
          onClick={() => setHistoryOpen((v) => !v)}
          className="flex items-center gap-1.5 font-medium text-text-muted hover:text-text transition-colors"
        >
          <Icon name={historyOpen ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />
          History
        </button>
        {historyOpen && (
          <div id={historyId} className="mt-1 space-y-2">
            {earlier.length > 0 ? (
              <ul aria-label="Earlier results" className="m-0 p-0 list-none divide-y divide-border">
                {earlier.map((r) => (
                  <HistoryRow key={r.result_id} result={r} />
                ))}
              </ul>
            ) : (
              !nextBefore && <p className="m-0 text-text-muted">No earlier result.</p>
            )}
            {nextBefore && (
              <BusyButton type="secondary" htmlType="button" busy={olderBusy} onClick={() => void onOlder(nextBefore)}>
                Load older
              </BusyButton>
            )}
            {olderFailure && <Alert role="alert" state="danger" size="small" text={olderFailure} />}
          </div>
        )}
      </section>
    </div>
  );
}
