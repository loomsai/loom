import { useId, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { getMemoryById, type LearningEntry } from "../../api";
import type { CuratorDraft, CuratorDraftEvidence } from "../../api/curator";
import { getReport, updateReport, type ReportDetail } from "../../api/reports";
import { Alert, Panel, Unavailable } from "../../components/ui";
import { ListTime } from "../../components/ui/ListTime";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { formatValue } from "../../lib/format";
import { isModifiedClick } from "../../lib/graphLink";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { focusViewHeading } from "../../lib/place";
import { resolveFailureWords } from "../../lib/reportReasons";
import { stateLabel, stateTone, WRITING } from "../../lib/reportWords";
import { navigationHref, useIdentity, useStore } from "../../lib/state";

/** What the row and the review say of a draft whose question left the namespace's gaps. */
const NO_QUESTION = "The question is no longer kept";
/** Why Accept is unavailable when the two reads of the draft hold different text. */
export const DRAFT_CHANGED = "The draft changed since its evidence was read. Close and open it again.";
/** Why Reject is unavailable until a reason is given. */
export const DRAFT_REJECT_NEEDS_REASON = "Give a reason for rejecting a curator draft.";
/** Why a draft drawn without its review cannot be accepted: the acceptance names the text
 *  a reviewer read beside its evidence, and the report that holds the evidence is not here. */
export const DRAFT_NOT_READ = "The evidence of this curator draft has not been read, so it cannot be accepted here.";
/** The server's refusal of a reviewer who is no person signed in under their own name. */
export const DRAFT_NEEDS_PERSON = "A human administrator must review the draft.";
/** What the review says of a draft whose report is no longer held, and why Accept is
 *  unavailable for it. */
export const REPORT_GONE = "The report is gone";
/** Why Accept is unavailable while the report a draft answers is not on screen. */
export const REPORT_NOT_READ = "The report this draft answers has not been read.";

/** The tick that resolves the report a draft answers with the fact its acceptance writes. */
export const RESOLVE_WITH_FACT = "Resolve the report with this fact";
/** What an acceptance says once the report it answers is resolved with its fact. */
export const ACCEPTED_AND_RESOLVED = "The draft is accepted and the report is resolved.";
/** What a rewrite says once the report it answers is resolved with its fact. */
export const REWRITTEN_AND_RESOLVED = "The draft is rewritten and the report is resolved.";
/** Why Save rewrite is unavailable while the text is the draft's own. */
export const REWRITE_SAME = "Change the text, or accept the draft as it is.";
/** Why Save rewrite is unavailable while there is no text. */
export const REWRITE_BLANK = "Write the fact's text.";
/** The most characters a rewrite's text may hold, as the server counts them. */
const REWRITE_MAX = 2000;
/** What a rewritten draft's row says of a fact that cannot be opened. */
const FACT_GONE = "The fact is no longer stored.";
/** The states of a report an acceptance offers to resolve. A report whose reporter was asked
 *  for more is resolved from the Reports tab. */
const RESOLVABLE: readonly string[] = ["open", "taken"];

/** What a candidate's source id starts with when its draft answers a missing-knowledge
 *  report; the report's id follows. */
const REPORT_SOURCE = "report:";

/** The id of the report the draft answers; "" for a draft that answers a question. */
export const reportOf = (entry: LearningEntry): string =>
  entry.source_resource_id?.startsWith(REPORT_SOURCE) ? entry.source_resource_id.slice(REPORT_SOURCE.length) : "";

/** What the review holds of the report a draft answers: null while it is read. */
type ReportRead = { report: ReportDetail } | { gone: true } | { error: unknown } | null;

/** The link to a report on the Reports tab. */
function ReportLink({ reportId }: { reportId: string }) {
  const navigate = useStore((s) => s.navigate);
  const query = { tab: "reports", report: reportId };
  return (
    <Link
      href={navigationHref("admin:review_queue", query)}
      size="sm"
      onClick={(e: MouseEvent) => {
        if (isModifiedClick(e)) return;
        e.preventDefault();
        navigate("admin:review_queue", { query });
      }}
    >
      Open the report
    </Link>
  );
}

/** The report a draft answers: its words as plain text, its reporter and its state, with a
 *  link to it on the Reports tab. A read that failed says so with Retry, and a report the
 *  server no longer holds reads as gone. */
function AnsweredReport({ reportId, read, onRetry }: { reportId: string; read: ReportRead; onRetry: () => void }) {
  if (read === null)
    return (
      <div role="status" className="text-sm text-text-muted">
        Reading the report
      </div>
    );
  if ("gone" in read) return <div className="text-sm text-text-muted">{REPORT_GONE}</div>;
  if ("error" in read)
    return (
      <div role="alert" className="space-y-2">
        <p className="m-0 text-sm">Couldn't load the report: {errorLine(read.error, { read: true })}</p>
        <Button type="secondary" htmlType="button" onClick={onRetry}>
          Retry
        </Button>
      </div>
    );
  return (
    <div className="space-y-1">
      <div className="text-sm whitespace-pre-wrap break-words">{read.report.problem}</div>
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
        <span>Reported by {read.report.reporter || "an unnamed reporter"}</span>
        <Badge text={stateLabel(read.report.state)} state={stateTone(read.report.state)} size="sm" />
        <ReportLink reportId={reportId} />
      </div>
    </div>
  );
}

/** The passage as plain text with each quoted span marked. The spans count code points, in
 *  order and apart; one that does not fit the passage is left unmarked. Nothing in the
 *  passage is drawn as markup or as a link. */
export function Passage({ passage, spans }: { passage: string; spans: number[][] }) {
  const points = Array.from(passage);
  const parts: ReactNode[] = [];
  let at = 0;
  for (const [start, end] of spans) {
    if (!(at <= start && start < end && end <= points.length)) continue;
    parts.push(points.slice(at, start).join(""));
    parts.push(
      <mark key={start} className="bg-accent/15 text-text font-medium">
        {points.slice(start, end).join("")}
      </mark>,
    );
    at = end;
  }
  parts.push(points.slice(at).join(""));
  return (
    <p className="m-0 border-l-2 border-border pl-2 text-sm text-text-muted whitespace-pre-wrap break-words">{parts}</p>
  );
}

/** What the quote check found of the draft's quotes: the passage with the quotes marked, or
 *  why there is none to show. */
function Evidence({ evidence }: { evidence: CuratorDraftEvidence }) {
  if (evidence.verdict === "found")
    return (
      <div>
        <div className="mb-1 text-xs font-medium text-text-muted">Quote found in the document</div>
        <Passage passage={evidence.passage ?? ""} spans={evidence.quote_spans ?? []} />
        <p className="m-0 mt-1 text-xs text-text-muted">
          The check compares words: it does not say whether they support the answer.
        </p>
      </div>
    );
  if (evidence.verdict === "not_in_cited_revision" || evidence.reason === "missing")
    return (
      <Alert
        role="status"
        state="danger"
        text={
          <>
            <strong>The evidence is gone.</strong> The quoted text is no longer in the document this draft cites. Reject
            the draft.
          </>
        }
      />
    );
  if (evidence.reason === "superseded")
    return (
      <Alert
        role="status"
        state="warning"
        text={
          <>
            <strong>The document changed since the draft.</strong> The quotes were read from an earlier text, so they
            could not be checked against the document as it is now.
          </>
        }
      />
    );
  return (
    <Alert
      role="status"
      state="warning"
      text={
        <>
          <strong>The evidence could not be checked.</strong>{" "}
          {evidence.reason ? `Reason: ${evidence.reason}` : "The check gave no reason."}
        </>
      }
    />
  );
}

/** One labelled part of the review. */
function Part({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <div className="mb-1 text-xs font-medium text-text-muted">{label}</div>
      {children}
    </div>
  );
}

/**
 * A curator's drafted answer in the Learnings list. The row keeps the draft's key as its
 * opener, with the question under it. Opened, the review shows the question, the drafted
 * answer, the passage it quotes with each quote marked, and the document, its revision and
 * who wrote it, all as plain text. Accept sends the hash of the text the list served, and is
 * unavailable when the evidence was read for other text. Reject needs a reason. Rewrite opens
 * a plain text field filled with the draft's text: Save rewrite sends the reviewer's text with
 * the same hash, under the rules of Accept, and is unavailable while the text is blank, the
 * draft's own or too long. A refused rewrite keeps the text.
 *
 * A draft that answers a missing-knowledge report shows the report in place of the question,
 * read under the reviewer's own token when the review opens. Accept is unavailable until the
 * report's words are on screen: while it is read, when the read failed and when it is gone.
 * While the report read is open or taken, a tick, on at first, offers to resolve it with the
 * accepted or rewritten fact: Accept and Save rewrite then pass the report's id and the
 * version read to `onDecide`.
 * Neither decision is available from a press until `onDecide` has settled, nor after a
 * decision that was written, until the list is read again. An acceptance that passed a report
 * reads it again, so a draft the list still holds gets no tick for a report now resolved.
 */
export function CuratorDraftPanel({
  entry,
  draft,
  open,
  onToggle,
  reason,
  onReason,
  reviewReason,
  personReason,
  onDecide,
}: {
  entry: LearningEntry;
  draft: CuratorDraft;
  open: boolean;
  onToggle: () => void;
  reason: string;
  onReason: (value: string) => void;
  /** Why the caller's role cannot decide, or null. */
  reviewReason: string | null;
  /** Why the caller cannot accept as a person, or null. */
  personReason: string | null;
  /** `report`: the report to resolve once the acceptance or the rewrite is written, as the
   *  review read it. `value`: the text of a rewrite. Answers whether the decision was written. */
  onDecide: (
    decision: "promote" | "reject" | "rewrite",
    report?: { reportId: string; version: number },
    value?: string,
  ) => Promise<boolean>;
}) {
  const region = useId();
  const hint = useId();
  const rewriteHint = useId();
  const identity = useIdentity();
  const reportId = reportOf(entry);
  // The reviewer's own text, while the rewrite field is open: null when it is closed.
  const [rewrite, setRewrite] = useState<string | null>(null);
  const [read, setRead] = useState<ReportRead>(null);
  const [retry, setRetry] = useState(0);
  const [resolve, setResolve] = useState(true);
  const [busy, setBusy] = useState(false);
  // Set before the first render that shows `busy`: a second press in the same turn sends nothing.
  const inFlight = useRef(false);
  // The list row a decision was written for. The row stays on screen until the list is read
  // again, and a press there would repeat the resolve at the version read before the first.
  const [decided, setDecided] = useState<LearningEntry | null>(null);
  const mounted = useMounted();
  useAbortableEffect(
    (signal, live) => {
      if (!reportId || !open) return;
      setRead(null);
      getReport({ org: identity.org, namespace: identity.namespace }, reportId, { signal })
        .then((r) => live() && setRead(r.found && r.report ? { report: r.report } : { gone: true }))
        .catch((e: unknown) => live() && setRead({ error: e }));
    },
    [identity.org, identity.namespace, reportId, open, retry],
  );
  const question = reportId
    ? "Answers a missing-knowledge report"
    : draft.question_state === "expired" || !draft.question
      ? NO_QUESTION
      : draft.question;
  // A report's words are on screen only once the read answered with them.
  const shown = read !== null && "report" in read && !!read.report.problem;
  const reportReason = !reportId || shown ? null : read !== null && "gone" in read ? REPORT_GONE : REPORT_NOT_READ;
  const changed = entry.content_sha256 !== draft.content_sha256;
  const settling = busy || decided === entry;
  const sending = settling ? WRITING : null;
  const rejectReason = reviewReason ?? sending ?? (reason.trim() ? null : DRAFT_REJECT_NEEDS_REASON);
  // A rewrite is sent under the rules of an acceptance, with a text of the reviewer's own.
  const drafted = formatValue(entry.proposed_value);
  const own = (rewrite ?? "").trim();
  // Code points, as the server counts the text.
  const length = Array.from(own).length;
  const textReason = !own
    ? REWRITE_BLANK
    : own === drafted.trim()
      ? REWRITE_SAME
      : length > REWRITE_MAX
        ? `The text is ${length.toLocaleString("en-US")} characters; the most is ${REWRITE_MAX.toLocaleString("en-US")}.`
        : null;
  const acceptRule = reviewReason ?? personReason ?? reportReason ?? (changed ? DRAFT_CHANGED : null);
  const acceptReason = acceptRule ?? sending;
  const saveReason = acceptRule ?? textReason ?? sending;
  // The report still waits on a maintainer, at the version this review read.
  const waiting = shown && RESOLVABLE.includes(read.report.state) ? read.report.version : null;
  const decide = async (decision: "promote" | "reject" | "rewrite") => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    try {
      const withReport = decision !== "reject" && resolve && waiting !== null;
      const written = await onDecide(
        decision,
        withReport ? { reportId, version: waiting } : undefined,
        decision === "rewrite" ? own : undefined,
      );
      if (written && mounted.current) {
        setDecided(entry);
        // A refused rewrite keeps the field and its text; a written one closes it.
        setRewrite(null);
        // The report may be resolved now: a draft still listed is reviewed beside it as it is.
        if (withReport) setRetry((n) => n + 1);
      }
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <Panel>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <span className="flex min-w-0 flex-wrap items-center gap-2">
          <Link
            component="button"
            type="button"
            size="sm"
            weight="mono"
            className="min-w-0 max-w-full break-all text-left"
            aria-expanded={open}
            aria-controls={region}
            onClick={onToggle}
          >
            {entry.memory_key}
          </Link>
          <Badge text="Curator draft" state="info" size="sm" />
        </span>
        <span className="text-xs text-text-muted tabular">
          <ListTime time={entry.proposed_at} quiet />
        </span>
      </div>
      <div className="mt-1 text-xs text-text-muted break-words">{question}</div>
      {open && (
        <div id={region} className="mt-3 space-y-3">
          {reportId ? (
            <Part label="Answers a report">
              <AnsweredReport reportId={reportId} read={read} onRetry={() => setRetry((n) => n + 1)} />
            </Part>
          ) : (
            <Part label="Question">
              <div className="text-sm break-words">{question}</div>
            </Part>
          )}
          <Part label="Drafted answer">
            <div className="text-sm text-text whitespace-pre-wrap break-words">{formatValue(entry.proposed_value)}</div>
          </Part>
          <Evidence evidence={draft.evidence} />
          <Part label="Document">
            <div className="text-sm break-all font-mono">{draft.source_uri || "No document is cited"}</div>
            <div className="text-xs text-text-muted">
              Revision {draft.revision ?? 0}
              {draft.source_actor && (
                <>
                  {" · written by "}
                  {draft.source_actor}
                  {draft.source_class && ` (${draft.source_class})`}
                </>
              )}
              {draft.source_ingested_at && (
                <>
                  {" · "}
                  <ListTime time={draft.source_ingested_at} />
                </>
              )}
            </div>
          </Part>
          <div>
            <TextAreaField
              label="Reason for the decision"
              value={reason}
              onChange={onReason}
              rows={2}
              aria-describedby={hint}
            />
            <p id={hint} className="m-0 mt-1 text-xs text-text-muted">
              Required to reject a curator draft. Recorded in the audit trail.
            </p>
            <p className="m-0 text-xs text-text-muted">A rejection cannot be undone.</p>
          </div>
          {rewrite !== null && (
            <div>
              {/* The text is the field's value: nothing in it is drawn as markup. */}
              <TextAreaField
                label="Your text"
                value={rewrite}
                onChange={setRewrite}
                rows={4}
                aria-describedby={rewriteHint}
              />
              <p id={rewriteHint} className="m-0 mt-1 text-xs text-text-muted">
                Saved as your own fact, citing the draft's document. The draft is closed and its wording is not served.
              </p>
            </div>
          )}
          <div className="flex flex-wrap items-center justify-end gap-2">
            {waiting !== null && (
              <Checkbox
                label={RESOLVE_WITH_FACT}
                checked={resolve}
                onCheckedChange={(checked) => setResolve(checked === true)}
                disabled={settling}
                className="mr-auto"
              />
            )}
            {rewrite === null ? (
              <>
                <Unavailable reason={rejectReason}>
                  <Button type="secondary" htmlType="button" iconLeft="cross" onClick={() => void decide("reject")}>
                    Reject
                  </Button>
                </Unavailable>
                <Unavailable reason={reviewReason ?? sending}>
                  <Button type="secondary" htmlType="button" iconLeft="pencil" onClick={() => setRewrite(drafted)}>
                    Rewrite
                  </Button>
                </Unavailable>
                <Unavailable reason={acceptReason}>
                  <Button type="secondary" htmlType="button" iconLeft="check" onClick={() => void decide("promote")}>
                    Accept
                  </Button>
                </Unavailable>
              </>
            ) : (
              <>
                <Unavailable reason={sending}>
                  <Button type="secondary" htmlType="button" onClick={() => setRewrite(null)}>
                    Cancel
                  </Button>
                </Unavailable>
                <Unavailable reason={saveReason}>
                  <Button type="secondary" htmlType="button" iconLeft="check" onClick={() => void decide("rewrite")}>
                    Save rewrite
                  </Button>
                </Unavailable>
              </>
            )}
          </div>
        </div>
      )}
    </Panel>
  );
}

/** "Open the fact" on the decided row of a rewritten draft. The fact is read by its id and
 *  opened in the memory drawer; one this namespace no longer serves says so. */
export function RewrittenFact({ memoryId }: { memoryId: string }) {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const [said, setSaid] = useState<string | null>(null);
  const mounted = useMounted();
  const open = async () => {
    setSaid(null);
    try {
      // The row is only named here, so a high-sensitivity value is not read.
      const row = await getMemoryById(identity.org, memoryId, { omit_high_value: true });
      if (!mounted.current) return;
      if (!row.found || row.namespace !== identity.namespace) setSaid(FACT_GONE);
      else inspect(row.memory_key, { agent: row.agent, userId: row.user_id, sessionId: row.session_id });
    } catch (e) {
      if (mounted.current) setSaid(`Couldn't open this fact: ${errorLine(e, { read: true })}`);
    }
  };
  return (
    <>
      {" · "}
      <Link component="button" type="button" size="sm" onClick={() => void open()}>
        Open the fact
      </Link>
      {said && (
        <span role="status" className="ml-2">
          {said}
        </span>
      )}
    </>
  );
}

/** The accepted or rewritten fact a report is resolved with, and the report as the review
 *  read it. */
export interface FactResolve {
  reportId: string;
  /** The version of the report the review read: the resolve's `expected_version`. */
  version: number;
  /** The key and the agent of the draft, which are those of the fact its acceptance or its
   *  rewrite wrote. */
  key: string;
  agent: string;
  /** The draft was rewritten: the notices say so in place of accepted. */
  rewritten?: boolean;
}

/** What the notice says of a report whose draft is accepted: why it is still open and
 *  whether another try is offered, the state it was found in, or that a try resolved it. */
type Outcome = { at: "open"; reason: string; retry: boolean } | { at: "state"; state: string } | { at: "resolved" };

interface Unresolved {
  key: string;
  agent: string;
  /** What was done with the draft, in the notice's words. */
  done: "accepted" | "rewritten";
  outcome: Outcome;
  /** A try is running. */
  busy: boolean;
}

/** Why a resolve did not go through, in the words the resolve dialog shows for the same
 *  answer. A report that is gone offers no further try. */
function unresolved(err: unknown): Outcome {
  const refusal = err instanceof ApiError ? err : null;
  if (refusal?.status === 404) return { at: "open", reason: "The report is gone.", retry: false };
  if (refusal?.status === 409 && refusal.code === "PRECONDITION_FAILED")
    return { at: "open", reason: "The report changed since it was read.", retry: true };
  return { at: "open", reason: resolveFailureWords(err, "reference"), retry: true };
}

/**
 * The second call of an acceptance or a rewrite that resolves its report, and the notices of the
 * ones that did not go through. `send` resolves the report with a reference to the fact, at
 * the version the review read, and sends no revision: the server reads the fact's. A resolve
 * that fails leaves one notice a report, which says the draft is accepted or rewritten and why the report
 * is still open, links to the report and offers "Try again". A try reads the report first:
 * one that is open or taken is resolved at the version just read, one in another state is
 * named with no further try. The notices are held by the page alone, for one namespace.
 */
export function useFactResolves(org: string, namespace: string) {
  const scope = `${org}/${namespace}`;
  const [held, setHeld] = useState<{ scope: string; reports: Record<string, Unresolved> }>({ scope, reports: {} });
  // Another namespace starts with no notice, during render, so none paints under its list.
  if (held.scope !== scope) setHeld({ scope, reports: {} });
  const reports = held.scope === scope ? held.reports : {};
  const trying = useRef(new Set<string>());
  const mounted = useMounted();

  /** Set, or with null drop, the notice of one report of the namespace the call was made in. */
  const put = (reportId: string, next: Unresolved | null) => {
    if (!mounted.current) return;
    setHeld((now) => {
      if (now.scope !== scope) return now;
      // A notice that changes keeps its place among the others.
      if (next) return { scope, reports: { ...now.reports, [reportId]: next } };
      const { [reportId]: _, ...rest } = now.reports;
      return { scope, reports: rest };
    });
  };
  const resolveWith = (reportId: string, version: number, key: string, agent: string) =>
    updateReport({ org, namespace }, reportId, {
      action: "resolve",
      resolution_kind: "memory",
      resolution_key: key,
      resolution_agent: agent,
      expected_version: version,
    });

  /** Whether the report was resolved; when not, its notice says why. */
  const send = async ({ reportId, version, key, agent, rewritten }: FactResolve): Promise<boolean> => {
    try {
      await resolveWith(reportId, version, key, agent);
      put(reportId, null);
      return true;
    } catch (e) {
      const done = rewritten ? "rewritten" : "accepted";
      put(reportId, { key, agent, done, outcome: unresolved(e), busy: false });
      return false;
    }
  };

  const tryAgain = async (reportId: string) => {
    const report = reports[reportId];
    if (!report || trying.current.has(reportId)) return;
    trying.current.add(reportId);
    put(reportId, { ...report, busy: true });
    let outcome: Outcome;
    try {
      const read = await getReport({ org, namespace }, reportId);
      if (!read.found || !read.report) outcome = { at: "open", reason: "The report is gone.", retry: false };
      else if (!RESOLVABLE.includes(read.report.state)) outcome = { at: "state", state: read.report.state };
      else {
        await resolveWith(reportId, read.report.version, report.key, report.agent);
        outcome = { at: "resolved" };
      }
    } catch (e) {
      outcome = unresolved(e);
    }
    trying.current.delete(reportId);
    // The report's "Try again" leaves with an outcome that offers no further try. It is named
    // by its report: a tab left and opened again draws another button than the one pressed.
    if (!(outcome.at === "open" && outcome.retry) && document.activeElement?.getAttribute("data-try") === reportId)
      focusViewHeading();
    put(reportId, { ...report, outcome, busy: false });
  };

  const notices = Object.entries(reports).map(([reportId, { outcome, busy, done }]) => {
    const dismiss = () => {
      put(reportId, null);
      // The button pressed leaves with the notice.
      focusViewHeading();
    };
    if (outcome.at === "resolved")
      return (
        <Alert
          key={reportId}
          role="status"
          state="success"
          className="mb-3"
          text={done === "rewritten" ? REWRITTEN_AND_RESOLVED : ACCEPTED_AND_RESOLVED}
          dismissible
          onDismiss={dismiss}
        />
      );
    return (
      <Alert
        key={reportId}
        role="alert"
        state="warning"
        className="mb-3"
        dismissible
        onDismiss={dismiss}
        text={
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span>
              {outcome.at === "state"
                ? `The draft is ${done}. The report's state is ${stateLabel(outcome.state)}.`
                : `The draft is ${done}. The report is still open: ${outcome.reason}`}
            </span>
            <ReportLink reportId={reportId} />
            {outcome.at === "open" && outcome.retry && (
              <Unavailable reason={busy ? WRITING : null}>
                <Button type="secondary" htmlType="button" data-try={reportId} onClick={() => void tryAgain(reportId)}>
                  Try again
                </Button>
              </Unavailable>
            )}
          </span>
        }
      />
    );
  });
  return { send, notices };
}
