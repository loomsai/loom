import { useContext, useEffect, useId, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import {
  applyCorrection,
  type CorrectionDetail as Correction,
  type CorrectionOutcome,
  type CorrectionPlanCitation,
  type CorrectionPlanItem,
  type CorrectionPlanReference,
  type CorrectionReportLine,
} from "../../api/corrections";
import { NameBadge } from "../../components/AgentBadge";
import { confirmAction } from "../../components/ConfirmDialog";
import { DiffView } from "../../components/DiffView";
import { PageLink, referencePage } from "../../components/PageLink";
import { Alert, MetaList, MetaRow, Panel, SectionHeading, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { citationReason, FOUND_NOTE } from "../../lib/citationReasons";
import { publishedWords, worded } from "../../lib/corrections";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { fmtInt, formatValue } from "../../lib/format";
import { useMounted } from "../../lib/hooks";
import { reviewDecided } from "../../lib/state";
import { CorrectionReasonDialog } from "./CorrectionReasonDialog";
import { Passage } from "./CuratorDraftReview";
import { ReportNames } from "./reportNames";

const ACTION: Record<string, string> = { revise: "Revise", add: "Add", procedure: "Revise procedure" };
const READERS: Record<string, string> = { namespace: "Everyone who reads this namespace", user: "One user" };
const VERDICT: Record<string, string> = {
  found: "found",
  not_in_cited_revision: "not in the cited revision",
  unchecked: "not checked",
};
const AFFECTED: Record<string, string> = {
  memory: "Memory",
  shared_definition: "Shared definition",
  procedure: "Procedure",
};
/** Why Accept is unavailable, by the reason code the server gives for it. */
const ACCEPT_REFUSAL: Record<string, string> = {
  signed_out: "Sign-in is off on this server, so nobody can accept.",
  service_account: "A service account cannot accept.",
  role: "Only an admin of this namespace can accept.",
  actor: "You prepared this plan.",
  filer: "This plan rests on your report; another admin must accept it.",
};
/** The sentence for a reason code; for one this build does not know, that the caller cannot. */
const acceptRefusal = (code: string) =>
  Object.hasOwn(ACCEPT_REFUSAL, code) ? ACCEPT_REFUSAL[code] : "You cannot accept this plan.";
/** Why an accept stored an item stale: its target moved; any other code is a citation's. */
const STALE: Record<string, string> = {
  target_changed: "the target changed since the plan was prepared",
  target_not_found: "the procedure is no longer there",
  key_holds_row: "the key now holds a memory",
  not_in_cited_revision: "the quote is not in the cited revision",
};
/** Why a report the plan resolves stays open after an accept. */
const REPORT_OPEN: Record<string, string> = {
  under_test: "the procedure revision is still under test",
  awaits_promotion: "the corrected fact is not promoted yet",
  not_served_revision: "readers are served another revision",
  revision_replaced: "the procedure serves another graph",
  resolve_failed: "resolving failed; accept again to retry",
};
/** The reasons with which an unchecked citation makes an accept store the plan stale. */
const SOURCE_CHANGED = new Set(["superseded", "missing", "too_large"]);
/** The plan states that still take a decision. */
const DECIDABLE = new Set(["awaiting_review", "partly_applied"]);

export const PLAN_STALE_WARNING =
  "A target or a source changed since this plan was prepared. Accepting checks every item again first: if a target or a source still differs, the plan is marked stale and none of its items that are not published yet is published.";
export const PLAN_CHANGED = "The plan changed since you opened it. Read it again before accepting.";

/** What the accept's confirm says: of a plan an accept would mark stale, that; of one with
 *  every item published, that it settles the reports still open; else what it publishes of
 *  the items not published yet. A procedure revision serves at once, under test. */
function acceptConfirmText(left: CorrectionPlanItem[], openReports: number, warned: boolean): string {
  if (warned) return `${PLAN_STALE_WARNING} An accept is not undone.`;
  if (left.length === 0)
    return `Every item is published. The accept resolves what it can of the ${openReports === 0 ? "reports" : openReports === 1 ? "report" : `${fmtInt(openReports)} reports`} still open.`;
  const procedures = left.filter((item) => item.action === "procedure").length;
  const facts = left.length - procedures;
  const said: string[] = [];
  if (facts > 0)
    said.push(
      `${facts === 1 ? "1 item is" : `${fmtInt(facts)} items are`} published as shown, and readers are served ${facts === 1 ? "it" : "them"} from now on.`,
    );
  if (procedures > 0)
    said.push(
      `${procedures === 1 ? "1 procedure revision is" : `${fmtInt(procedures)} procedure revisions are`} published and served at once, and ${procedures === 1 ? "it stays" : "each stays"} under test until its procedure's evaluation keeps it or restores the graph before it.`,
    );
  return [...said, "An accept is not undone: a later correction replaces what it published."].join(" ");
}

/** A revision's name: the head of its content hash. */
const short = (sha256: string) => sha256.slice(0, 12);

/** What an accept did with one item: a promoted definition, the procedure revision that
 *  serves, else the published row, named by its content hash: its version is above 2^53,
 *  which a parsed JSON number rounds. */
function outcomeWords(outcome: CorrectionOutcome): string {
  if (outcome.state === "applied")
    return (
      publishedWords(outcome) ?? (outcome.content_sha256 ? `Published ${short(outcome.content_sha256)}` : "Published")
    );
  if (outcome.state === "refused") return `Refused: ${outcome.code ?? ""}`;
  if (outcome.state === "stale") {
    const reason = outcome.reason ?? "";
    return `Stale: ${Object.hasOwn(STALE, reason) ? STALE[reason] : citationReason(reason)}`;
  }
  return outcome.state;
}

/** What an accept did with one report the plan resolves: the words that follow the
 *  report's link. */
function reportWords(line: CorrectionReportLine): string {
  if (line.state === "resolved") return `resolved on revision ${line.resolution_revision ?? ""}`;
  if (line.state === "dismissed") return "was dismissed";
  const why =
    line.reason === "item_refused"
      ? `item ${line.item ?? ""} was not published`
      : worded(REPORT_OPEN, line.reason ?? "");
  return `stays open: ${why}`;
}

/** A report as the link to it on the Review queue's Reports tab, named by what it is
 *  about (`ReportNames`). */
function ReportLink({ reportId, namespace }: { reportId: string; namespace: string }) {
  const reportName = useContext(ReportNames);
  return (
    <PageLink view="admin:review_queue" query={{ tab: "reports", report: reportId }} namespace={namespace} mono={false}>
      {reportName(reportId)}
    </PageLink>
  );
}

/** Whether an accept would store the plan stale for `item`: its target moved, or a source
 *  it cites changed. A citation that reads `not_in_cited_revision` is left out: one the
 *  plan was stored with reads so on every read and holds no accept back. */
const staleNow = (item: CorrectionPlanItem) =>
  item.target_changed === true ||
  (item.citations ?? []).some((c) => c.verdict === "unchecked" && SOURCE_CHANGED.has(c.reason ?? ""));

export interface CorrectionPlanProps {
  org: string;
  namespace: string;
  correction: Correction;
  /** The plan's state in the list's words, with how many of its changes are published. */
  state: string;
  /** An accept or a rejection ran, or a refusal says the plan is not as shown: the
   *  correction and the list behind it are out of date. */
  onChanged: () => void;
}

/**
 * The change plan of a correction: what each item replaces and what it says instead, the
 * citations it rests on as the server checked them for this reader on this read, and what
 * an accept did. Everything shown is the correction the detail holds.
 *
 * Accept sends the hash of the plan that is shown, so a plan that changed since is refused
 * and not published. The server decides who may accept: the button works only where its
 * `actions` names the call, and stays in view with the reason where they do not. A plan
 * whose target or source changed can still be sent: the server checks every item again
 * and, where one still differs, stores the plan stale and publishes none of the items not
 * published yet. Every value, passage and reference is drawn as text; a report and a
 * run's reference are the link to that record's page, a report's named by what it is about.
 */
export function CorrectionPlan({ org, namespace, correction, state, onChanged }: CorrectionPlanProps) {
  const [busy, setBusy] = useState(false);
  const [line, setLine] = useState<string | null>(null);
  // A 409 that named no stale plan: the sentence shows unless the plan read again is stale.
  const [changed, setChanged] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  // Set before the first render that shows `busy`: a second press in the same turn sends nothing.
  const inFlight = useRef(false);
  // A decision was sent from here: the read after it may take the buttons away.
  const decided = useRef(false);
  const heading = useId();
  const mounted = useMounted();

  const planState = correction.plan_state ?? "";
  const decidable = DECIDABLE.has(planState);
  const actions = correction.actions ?? [];
  const items = correction.plan ?? [];
  const outcomes = correction.outcomes ?? [];
  const reports = correction.reports ?? [];
  const published = new Set(outcomes.filter((o) => o.state === "applied").map((o) => o.item));
  // An accept judges only the items it has not published.
  const left = items.filter((item) => !published.has(item.item));
  const warned = decidable && left.some(staleNow);
  // An accept that publishes nothing new is not called a publish.
  const publishes = !warned && left.length > 0;

  useEffect(() => {
    // The buttons leave with the decision: the focus they held goes to the plan's heading.
    if (decided.current && !decidable) document.getElementById(heading)?.focus();
  }, [decidable, heading]);

  const accept = async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    // An accept is not undone, so a stray click asks first.
    const yes = await confirmAction({
      title: publishes ? "Accept and publish this plan?" : "Accept this plan?",
      message: acceptConfirmText(left, reports.filter((report) => report.state === "open").length, warned),
      confirmLabel: publishes ? "Accept and publish" : "Accept",
    });
    if (!yes || !mounted.current) {
      inFlight.current = false;
      return;
    }
    decided.current = true;
    setBusy(true);
    setLine(null);
    setChanged(false);
    try {
      await applyCorrection({ org, namespace }, correction.correction_id, correction.plan_sha256 ?? "");
      reviewDecided();
      // The read that follows serves what the accept did with each item and report.
      if (mounted.current) onChanged();
    } catch (error) {
      if (!mounted.current) return;
      const refusal = error instanceof ApiError ? error : null;
      if (refusal?.status === 409 && refusal.code === "PRECONDITION_FAILED") {
        // The plan is not the one shown: read it again. A stale plan says why by item.
        setChanged(refusal.detail.reason !== "stale");
        onChanged();
      } else if (refusal?.code === "AUTH_INSUFFICIENT" && typeof refusal.detail.item === "string") {
        setLine(`You cannot read a document item ${refusal.detail.item} cites; an admin who can must accept.`);
      } else setLine(errorLine(error));
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <section className="space-y-3">
      <SectionHeading label="Plan" id={heading} focusable />
      <MetaList>
        <MetaRow label="State">{state}</MetaRow>
        {correction.decided_by && (
          <MetaRow label="Decided by">
            <NameBadge name={correction.decided_by} />
          </MetaRow>
        )}
        {correction.decision_reason && (
          <MetaRow label="Rejection reason" className="whitespace-pre-wrap">
            {correction.decision_reason}
          </MetaRow>
        )}
        <MetaRow label="Hash" mono>
          {short(correction.plan_sha256 ?? "")}
        </MetaRow>
      </MetaList>
      {(outcomes.length > 0 || reports.length > 0) && (
        <div>
          <p className="section-label m-0">What the accept did</p>
          <ul className="m-0 list-none space-y-1 p-0 text-sm">
            {outcomes.map((outcome) => (
              <li key={`item:${outcome.item}`} className="flex flex-wrap items-baseline gap-x-2">
                <span className="min-w-0 break-all font-mono">{outcome.item}</span>
                <span className="min-w-0 break-words">{outcomeWords(outcome)}</span>
              </li>
            ))}
            {reports.map((report) => (
              <li key={`report:${report.report_id}`} className="min-w-0 break-words">
                <ReportLink reportId={report.report_id} namespace={namespace} /> {reportWords(report)}
              </li>
            ))}
          </ul>
        </div>
      )}
      <ol className="m-0 list-none space-y-3 p-0">
        {items.map((item) => (
          <Item key={item.item} item={item} published={published.has(item.item)} namespace={namespace} />
        ))}
      </ol>
      {changed && planState !== "stale" && <Alert role="alert" state="warning" text={PLAN_CHANGED} />}
      {line && <Alert role="alert" state="danger" text={line} />}
      {decidable && (
        <div className="space-y-2">
          {warned && <Alert state="warning" text={PLAN_STALE_WARNING} />}
          <div className="flex flex-wrap gap-2">
            <Unavailable
              reason={actions.includes("apply") ? null : acceptRefusal(correction.action_reasons?.apply ?? "")}
            >
              <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void accept()}>
                {publishes ? "Accept and publish" : "Accept"}
              </BusyButton>
            </Unavailable>
            {actions.includes("cancel") && (
              <Unavailable reason={busy ? "Wait for the accept to finish." : null}>
                <Button type="secondary" htmlType="button" onClick={() => setRejecting(true)}>
                  Reject plan…
                </Button>
              </Unavailable>
            )}
          </div>
        </div>
      )}
      {rejecting && (
        <CorrectionReasonDialog
          org={org}
          namespace={namespace}
          correctionId={correction.correction_id}
          title="Reject this plan"
          description="Nothing more of the plan is published, and what it published stays. The reason is stored on the correction."
          keepLabel="Keep the plan"
          submitLabel="Reject plan"
          waitReason="Wait for the rejection to finish."
          onClose={() => setRejecting(false)}
          onDone={() => {
            setRejecting(false);
            decided.current = true;
            // What an accept sent before left here is about the plan as it was.
            setLine(null);
            setChanged(false);
            reviewDecided();
            onChanged();
          }}
        />
      )}
    </section>
  );
}

/** A value as text in a box of its own, under what it is. */
function Content({ label, text }: { label: string; text: string }) {
  return (
    <div>
      <p className="section-label m-0">{label}</p>
      <div className="rounded-sm border border-border bg-surface-2 px-3 py-2 font-mono text-xs whitespace-pre-wrap break-words">
        {text}
      </div>
    </div>
  );
}

/** One item's existing and proposed content: a string as it is, any other value as JSON
 *  with two spaces of indentation, on both sides. */
function Change({ item }: { item: CorrectionPlanItem }) {
  if (item.proposed == null)
    return <p className="m-0 text-text-muted">The proposed content was removed by a redaction.</p>;
  const proposed = formatValue(item.proposed);
  if (item.action === "add") return <Content label="New" text={proposed} />;
  if (!item.existing)
    return (
      <>
        <p className="m-0 text-warn">You cannot read the current content.</p>
        <Content label="Proposed" text={proposed} />
      </>
    );
  const existing = item.action === "procedure" ? item.existing.graph : item.existing.value;
  return <DiffView prev={formatValue(existing)} next={proposed} prevLabel="Current" nextLabel="Proposed" />;
}

/** A citation of a document this reader is told of: where it points and how it reads now. */
function Citation({ citation }: { citation: CorrectionPlanCitation }) {
  const why = citation.reason ? citationReason(citation.reason) : worded(VERDICT, citation.verdict);
  return (
    <li className="space-y-1">
      <div className="flex flex-wrap items-baseline gap-x-2">
        <span className="min-w-0 break-all font-mono">{citation.key}</span>
        {(citation.version ?? 0) > 0 && (
          <span className="tabular text-text-muted">{`revision ${citation.version}`}</span>
        )}
        {citation.verdict !== "found" && <span className="text-warn">{why}</span>}
      </div>
      {citation.verdict === "found" && <Passage passage={citation.passage ?? ""} spans={citation.quote_spans ?? []} />}
    </li>
  );
}

function References({
  label,
  references,
  namespace,
}: {
  label: string;
  references: CorrectionPlanReference[];
  namespace: string;
}) {
  if (references.length === 0) return null;
  return (
    <div>
      <p className="section-label m-0">{label}</p>
      <ul className="m-0 list-none space-y-1 p-0">
        {references.map((reference, i) => {
          // A report or a run opens on its page; any other record stays text.
          const page = reference.ref ? referencePage(reference.ref) : null;
          return (
            <li key={`${i}:${reference.ref}`} className="min-w-0 break-all">
              {page?.query.report ? (
                <ReportLink reportId={page.query.report} namespace={namespace} />
              ) : page ? (
                <PageLink view={page.view} query={page.query} namespace={namespace}>
                  {reference.ref}
                </PageLink>
              ) : reference.ref ? (
                <span className="font-mono">{reference.ref}</span>
              ) : (
                <span className="text-text-muted">{`A ${reference.kind} that is not shown to you`}</span>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function Item({ item, published, namespace }: { item: CorrectionPlanItem; published: boolean; namespace: string }) {
  const citations = item.citations ?? [];
  // A citation arrives unnamed when the server names no document to this reader: one the
  // reader cannot read, one that is gone, one the check did not reach. It is counted,
  // never drawn, and the count gives no cause.
  const named = citations.filter((c) => c.key);
  const unnamed = citations.length - named.length;
  const verdicts = Object.entries(item.verdict_counts ?? {});
  const reasons = Object.entries(item.reason_counts ?? {}).filter(([, n]) => n > 0);
  return (
    <li data-plan-item="">
      <Panel padding="sm" bodyClassName="space-y-2 text-sm">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <span className="min-w-0 break-all font-mono">{item.item}</span>
          <span>{worded(ACTION, item.action)}</span>
          <span className="text-text-muted">{worded(READERS, item.readers)}</span>
          {/* A row this plan published is at another revision than the plan was written on. */}
          {item.target_changed === true && !published && (
            <Badge text="Changed since the plan" state="warning" size="sm" />
          )}
        </div>
        <Change item={item} />
        {citations.length === 0 ? (
          <p className="m-0 text-text-muted">No citations</p>
        ) : (
          <div className="space-y-1">
            <p className="section-label m-0">Citations</p>
            <ul className="m-0 list-none space-y-2 p-0">
              {named.map((citation, i) => (
                <Citation key={`${i}:${citation.key}`} citation={citation} />
              ))}
              {unnamed > 0 && (
                <li className="text-text-muted">
                  {`${fmtInt(unnamed)} ${unnamed === 1 ? "citation" : "citations"} with no document shown to you`}
                </li>
              )}
            </ul>
            <p className="m-0 tabular">
              {verdicts.map(([verdict, n]) => `${fmtInt(n)} ${worded(VERDICT, verdict)}`).join(", ")}
              {reasons.length > 0 &&
                `: ${reasons.map(([code, n]) => `${citationReason(code)} (${fmtInt(n)})`).join(", ")}`}
            </p>
            <p className="m-0 text-xs text-text-muted">{FOUND_NOTE}</p>
          </div>
        )}
        <References label="Conflicts with" references={item.conflicting ?? []} namespace={namespace} />
        <References label="Supported by" references={item.supports ?? []} namespace={namespace} />
        {(item.resolves ?? []).length > 0 && (
          <div>
            <p className="section-label m-0">Resolves</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {(item.resolves ?? []).map((report) => (
                <li key={report} className="min-w-0 break-all">
                  <ReportLink reportId={report} namespace={namespace} />
                </li>
              ))}
            </ul>
          </div>
        )}
        {(item.affects ?? []).length > 0 && (
          <div>
            <p className="section-label m-0">Changes</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {(item.affects ?? []).map((affected, i) => (
                <li key={`${i}:${affected.kind}`} className="flex flex-wrap items-baseline gap-x-2">
                  <span>{worded(AFFECTED, affected.kind ?? "memory")}</span>
                  <span className="min-w-0 break-all font-mono">{affected.memory_key}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </Panel>
    </li>
  );
}
