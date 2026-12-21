import { useContext, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import {
  getCorrection,
  type CorrectionDetail as Correction,
  type CorrectionReference,
  type CorrectionStage,
} from "../../api/corrections";
import { NameBadge } from "../../components/AgentBadge";
import { PageLink, referencePage } from "../../components/PageLink";
import { TableSkeleton } from "../../components/Skeleton";
import { Alert, ListTime, MetaList, MetaRow, Panel, SectionHeading, Unavailable } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import {
  CANCELLED_BY,
  CORRECTIONS_ABSENT,
  planWords,
  REASON,
  resultWords,
  RUN,
  stateWords,
  usd,
  worded,
} from "../../lib/corrections";
import { ApiError } from "../../lib/errors";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { reviewDecided } from "../../lib/state";
import { CorrectionPlan } from "./CorrectionPlan";
import { CorrectionReasonDialog } from "./CorrectionReasonDialog";
import { ReportNames } from "./reportNames";

const OUTCOME: Record<string, string> = { completed: "Completed", skipped: "Skipped", failed: "Failed" };
/** A reference the host did not read: the gap, in place of a revision. */
const GAP: Record<string, string> = { unreadable: "Not read: no access", missing: "Not read: missing" };
const EXTERNAL: Record<string, string> = { read: "Read", unavailable: "Unavailable", no_access: "No access" };

/** Whole hours or minutes where the seconds make them, else the seconds. */
function span(seconds: number): string {
  const [n, unit] =
    seconds % 3600 === 0
      ? [seconds / 3600, "hour"]
      : seconds % 60 === 0
        ? [seconds / 60, "minute"]
        : [seconds, "second"];
  return `${fmtInt(n)} ${unit}${n === 1 ? "" : "s"}`;
}

const NOT_AVAILABLE = "This correction is not available: it does not exist, or you cannot read it.";
/** Why Cancel is unavailable, by the reason code the server gives for it. */
const cancelRefusal = (code: string | undefined) =>
  code === "state" ? "This correction is already final." : "Only its opener or an admin of this namespace can cancel.";

type Read =
  | { at: "loading" }
  | { at: "read"; correction: Correction }
  | { at: "missing" }
  | { at: "absent" }
  | { at: "failed"; error: unknown };

export interface CorrectionDetailProps {
  org: string;
  namespace: string;
  correctionId: string;
  onBack: () => void;
  /** A cancel or a decision on its plan changed the correction: the list behind this one
   *  is out of date. */
  onChanged: () => void;
}

/**
 * One correction, in place of the list: its state, why it ended and the run it was made
 * in, its inputs and limits, and each stage the host recorded, in the stored order, with
 * what it inspected, what it read outside Loom and what it cost. A correction with a plan
 * shows it under the stages (`CorrectionPlan`), where it is accepted or rejected.
 *
 * The server decides what the caller reads: a correction that does not exist and one the
 * caller may not read are one sentence. Cancel is offered on an open correction where the
 * server's `actions` names it; where they do not, it stays in view with the reason. Every
 * string the server sends is drawn as text. An external address is never a link: the
 * server did not read it. A report or run reference links to its page in the dashboard,
 * which reads the record under the caller's token. It reads when it opens, on Retry, after
 * a cancel and after a decision on its plan.
 */
export function CorrectionDetail({ org, namespace, correctionId, onBack, onChanged }: CorrectionDetailProps) {
  const [read, setRead] = useState<Read>({ at: "loading" });
  const [reload, setReload] = useState(0);
  const [cancelling, setCancelling] = useState(false);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await getCorrection({ org, namespace }, correctionId, { signal });
        if (!live()) return;
        setRead(answer.found && answer.correction ? { at: "read", correction: answer.correction } : { at: "missing" });
      } catch (error) {
        if (!live()) return;
        // An id the server does not take as one names no correction: a Retry cannot find it.
        const refusedId = error instanceof ApiError && error.status === 422;
        // A server that does not serve the read: a Retry cannot reach it either.
        if (isOpAbsent(error)) setRead({ at: "absent" });
        else setRead(refusedId ? { at: "missing" } : { at: "failed", error });
      }
    },
    [org, namespace, correctionId, reload],
  );

  const held = read.at === "read" ? read.correction : null;
  return (
    <div className="space-y-4">
      <Link component="button" type="button" size="sm" onClick={onBack}>
        <Icon name="arrow-left" size="sm" aria-hidden="true" />
        Back to corrections
      </Link>
      {read.at === "loading" && <TableSkeleton label="Loading correction" />}
      {read.at === "missing" && <p className="m-0 text-sm text-text-muted">{NOT_AVAILABLE}</p>}
      {read.at === "absent" && <p className="m-0 text-sm text-text-muted">{CORRECTIONS_ABSENT}</p>}
      {read.at === "failed" && (
        <ListState
          kind="error"
          things="the correction"
          error={read.error}
          onRetry={() => {
            setRead({ at: "loading" });
            setReload((n) => n + 1);
          }}
        />
      )}
      {held && (
        <>
          <Facts correction={held} namespace={namespace} onCancel={() => setCancelling(true)} />
          <section>
            <SectionHeading label="Inputs" />
            <ul className="m-0 list-none space-y-1 p-0 text-sm">
              {(held.inputs ?? []).map((input, i) => (
                <Inspected key={`${i}:${input.ref}`} reference={input} namespace={namespace} />
              ))}
            </ul>
          </section>
          <section>
            <SectionHeading label="Limits" />
            <MetaList>
              <MetaRow label="Stages">{fmtInt(held.limits.max_stages)}</MetaRow>
              <MetaRow label="References">{fmtInt(held.limits.max_refs)}</MetaRow>
              <MetaRow label="Spend">${held.limits.max_usd}</MetaRow>
              <MetaRow label="Idle">{span(held.limits.max_idle_s)}</MetaRow>
            </MetaList>
          </section>
          <section>
            <SectionHeading label="Stages" />
            {(held.stages ?? []).length === 0 ? (
              <p className="m-0 text-sm text-text-muted">No stage recorded</p>
            ) : (
              <ol className="m-0 list-none space-y-3 p-0">
                {(held.stages ?? []).map((stage) => (
                  <Stage key={stage.stage} stage={stage} namespace={namespace} />
                ))}
              </ol>
            )}
          </section>
          {held.plan_state && (
            <CorrectionPlan
              // Another correction starts with no refusal of the one before.
              key={held.correction_id}
              org={org}
              namespace={namespace}
              correction={held}
              state={planWords(held, true)}
              onChanged={() => {
                setReload((n) => n + 1);
                onChanged();
              }}
            />
          )}
          {cancelling && (
            // The correction is read again before the write: one that is no longer open
            // gets no call, and the dialog closes on the correction as it is.
            <CorrectionReasonDialog
              org={org}
              namespace={namespace}
              correctionId={correctionId}
              title="Cancel this correction"
              description="The correction ends as cancelled, with the reason stored on it. Opening the same inputs again starts a new attempt."
              keepLabel="Keep it open"
              submitLabel="Cancel correction"
              waitReason="Wait for the cancel to finish."
              openOnly
              onClose={() => setCancelling(false)}
              onDone={() => {
                setCancelling(false);
                setReload((n) => n + 1);
                reviewDecided();
                onChanged();
              }}
            />
          )}
        </>
      )}
    </div>
  );
}

function Facts({
  correction,
  namespace,
  onCancel,
}: {
  correction: Correction;
  namespace: string;
  onCancel: () => void;
}) {
  const offered = (correction.actions ?? []).includes("cancel");
  // Offered on an open correction only: on a closed one the same call rejects its plan.
  const cancellable = correction.state === "open" || !offered;
  // Who cancelled it. Whoever accepted or rejected a plan is named in the plan.
  const canceller =
    correction.state === "cancelled" && correction.decided_by && correction.decided_by !== "-"
      ? correction.decided_by
      : null;
  return (
    <section className="space-y-3">
      <SectionHeading label="Correction" level={2} />
      <MetaList>
        <MetaRow label="Id" mono>
          {correction.correction_id}
        </MetaRow>
        <MetaRow label="State">{stateWords(correction.state)}</MetaRow>
        {correction.result && <MetaRow label="Result">{resultWords(correction.result)}</MetaRow>}
        {correction.reason && (
          <MetaRow label={REASON} className="whitespace-pre-wrap">
            {correction.reason}
          </MetaRow>
        )}
        {canceller && (
          <MetaRow label={CANCELLED_BY}>
            <NameBadge name={canceller} />
          </MetaRow>
        )}
        <MetaRow label="Opened by">
          <NameBadge name={correction.opened_by} />
        </MetaRow>
        {correction.run_id && (
          <MetaRow label={RUN}>
            <PageLink view="runs" query={{ run: correction.run_id }} namespace={namespace}>
              {correction.run_id}
            </PageLink>
          </MetaRow>
        )}
        <MetaRow label="Attempt">{fmtInt(correction.attempt)}</MetaRow>
        <MetaRow label="Opened">
          <ListTime time={correction.opened_at} />
        </MetaRow>
        <MetaRow label="Changed">
          <ListTime time={correction.updated_at} />
        </MetaRow>
        <MetaRow label="Cost">{usd(correction.cost_usd)}</MetaRow>
      </MetaList>
      {correction.interrupted && (
        <Alert
          state="warning"
          text={`Interrupted: no write for longer than its idle limit of ${span(correction.limits.max_idle_s)}.`}
        />
      )}
      {cancellable && (
        <Unavailable reason={offered ? null : cancelRefusal(correction.action_reasons?.cancel)}>
          <Button type="secondary" htmlType="button" onClick={onCancel}>
            Cancel correction…
          </Button>
        </Unavailable>
      )}
    </section>
  );
}

/** A reference as it was given, or its kind alone for a record the caller cannot read
 *  now, with the revision that was read. A report or a run is the link to its page; a
 *  report's link names what it is about (`ReportNames`). */
function Reference({ reference, namespace }: { reference: CorrectionReference; namespace: string }) {
  const reportName = useContext(ReportNames);
  const revision = reference.revision_text ?? "0";
  const page = reference.ref ? referencePage(reference.ref) : null;
  const report = page?.query.report;
  return (
    <>
      {page ? (
        <span className={report ? "min-w-0 [overflow-wrap:anywhere]" : "min-w-0 break-all"}>
          <PageLink view={page.view} query={page.query} namespace={namespace} mono={!report}>
            {report ? reportName(report) : reference.ref}
          </PageLink>
        </span>
      ) : reference.ref ? (
        <span className="min-w-0 break-all font-mono">{reference.ref}</span>
      ) : (
        <span className="text-text-muted">{`A ${reference.kind} that is not shown to you`}</span>
      )}
      {revision !== "0" && <span className="tabular text-text-muted">{`revision ${revision}`}</span>}
    </>
  );
}

/** A reference the correction read, an input or one a stage inspected, and whether the
 *  record changed since. An input has no `state`, so it never reads as a gap. */
function Inspected({
  reference,
  namespace,
}: {
  reference: CorrectionReference & { state?: string };
  namespace: string;
}) {
  const gap = reference.state ? GAP[reference.state] : undefined;
  return (
    <li className="flex flex-wrap items-baseline gap-x-2">
      {/* A gap keeps no revision: the reference alone, then why it was not read. */}
      <Reference reference={gap ? { ...reference, revision_text: "0" } : reference} namespace={namespace} />
      {gap ? (
        <span className="text-warn">{gap}</span>
      ) : reference.changed_since === true ? (
        <Badge text="Changed since" state="warning" size="sm" />
      ) : reference.changed_since === false ? null : (
        <span className="text-text-muted">Changed since: not known</span>
      )}
    </li>
  );
}

function Stage({ stage, namespace }: { stage: CorrectionStage; namespace: string }) {
  const { cost } = stage;
  const tokens =
    (cost.input_tokens ?? 0) > 0 || (cost.output_tokens ?? 0) > 0
      ? `${fmtInt(cost.input_tokens ?? 0)} input and ${fmtInt(cost.output_tokens ?? 0)} output tokens`
      : "";
  const inspected = stage.inspected ?? [];
  const external = stage.external ?? [];
  const outputs = stage.outputs ?? [];
  return (
    <li data-stage="">
      <Panel padding="sm" bodyClassName="space-y-2 text-sm">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <span className="min-w-0 break-all font-mono">{stage.stage}</span>
          <span>{worded(OUTCOME, stage.outcome)}</span>
          <span className="tabular text-text-muted">
            {[usd(cost.usd), tokens, cost.model, cost.source].filter(Boolean).join(", ")}
          </span>
        </div>
        {stage.reason && <p className="m-0 whitespace-pre-wrap break-words">{stage.reason}</p>}
        {inspected.length > 0 && (
          <div>
            <p className="section-label m-0">Inspected</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {inspected.map((reference, i) => (
                <Inspected key={`${i}:${reference.ref}`} reference={reference} namespace={namespace} />
              ))}
            </ul>
          </div>
        )}
        {external.length > 0 && (
          <div>
            <p className="section-label m-0">External sources</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {external.map((source, i) => (
                <li key={`${i}:${source.label}`} className="flex flex-wrap items-baseline gap-x-2">
                  <span className="min-w-0 break-words">{source.label}</span>
                  {/* Text, never a link: the server did not read the address. */}
                  {source.address && (
                    <span className="min-w-0 break-all font-mono text-text-muted">{source.address}</span>
                  )}
                  <span className="text-text-muted">{`${worded(EXTERNAL, source.state)}, not verified`}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
        {outputs.length > 0 && (
          <div>
            <p className="section-label m-0">Outputs</p>
            <ul className="m-0 list-none space-y-1 p-0">
              {outputs.map((output, i) => (
                <li key={`${i}:${output}`} className="min-w-0 break-all font-mono">
                  {output}
                </li>
              ))}
            </ul>
          </div>
        )}
      </Panel>
    </li>
  );
}
