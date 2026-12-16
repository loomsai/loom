import { lazy, Suspense, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { getRun, type RunGetResponse } from "../../api";
import { listPrecedents, readDecision, type DecisionRow, type Precedent } from "../../api/decisions";
import { cancelTask, type Caller, type TaskRow } from "../../api/tasks";
import { DecisionDate } from "../../components/DecisionTrust";
import { Alert, ExternalLink, Loading, Unavailable } from "../../components/ui";
import { useAbortableEffect } from "../../lib/hooks";
import { questionBrief, questionState, type QuestionBrief } from "../../lib/questions";
import { openRun } from "../../lib/runLinks";
import { answeredViaWords, decisionMaker, prLabel, questionFor, viaNamesMaker } from "../../lib/runWords";
import { useStore } from "../../lib/state";
import { toastError } from "../../components/Toast";
import { PanelSection as Section } from "./TaskBits";

// A PR's review brief loads on the first PR opened, so the Tasks page does not carry it.
const ReviewBriefDrawer = lazy(() =>
  import("../code/ReviewBriefDrawer").then((m) => ({ default: m.ReviewBriefDrawer })),
);

/** Why a question the asking run left is dismissed (`task.cancel`'s reason). */
export const RUN_ENDED_REASON = "asking run ended";
const PRECEDENTS = 3;

type Read<T> = { kind: "loading" } | { kind: "failed" } | { kind: "done"; value: T };

/** The option a closed question's outcome chose, as the brief labels it. */
function chosenLabel(brief: QuestionBrief, choice: string): string {
  if (choice === "other") return "Other";
  const id = choice === "recommended" ? brief.recommended : choice;
  return brief.options.find((o) => o.id === id)?.label ?? "";
}

function Options({ brief }: { brief: QuestionBrief }) {
  return (
    <Section title="Options">
      <ul className="m-0 p-0 list-none space-y-2">
        {brief.options.map((o) => (
          <li key={o.id}>
            <span className="inline-flex flex-wrap items-center gap-2">
              <span className="font-medium break-words">{o.label}</span>
              {o.id === brief.recommended && <Badge text="Recommended" state="info" size="sm" />}
            </span>
            {o.why && <p className="m-0 text-text-muted break-words">{o.why}</p>}
          </li>
        ))}
      </ul>
      {brief.recommendedReason && (
        <p className="mt-2 mb-0 text-text-muted break-words">Recommended because: {brief.recommendedReason}</p>
      )}
    </Section>
  );
}

function Links({ links, onOpenPr }: { links: QuestionBrief["links"]; onOpenPr: (() => void) | null }) {
  if (links.files.length === 0 && links.prNumber === 0 && links.urls.length === 0) return null;
  return (
    <Section title="Links">
      <ul className="m-0 p-0 list-none space-y-1">
        {links.files.map((f) => (
          <li key={f} className="font-mono text-xs break-all">
            {f}
          </li>
        ))}
        {links.prNumber > 0 && (
          <li>
            {onOpenPr ? (
              <Link component="button" type="button" size="sm" onClick={onOpenPr}>
                {prLabel(links.prNumber)}
              </Link>
            ) : (
              prLabel(links.prNumber)
            )}
          </li>
        )}
        {links.urls.map((u) => (
          <li key={u}>
            <ExternalLink href={u} className="break-all">
              {u}
            </ExternalLink>
          </li>
        ))}
      </ul>
    </Section>
  );
}

/** Earlier decisions on questions like this one, read with the viewer's own grants: the
 *  brief keeps only their keys, so no decision text crosses to the inbox's readers. */
function Precedents({ read }: { read: Read<Precedent[]> }) {
  const inspect = useStore((s) => s.inspect);
  return (
    <Section title="Precedents">
      {read.kind === "loading" && <Loading layout="inline" label="Loading the precedents" />}
      {read.kind === "failed" && <p className="m-0 text-text-muted">Couldn't load the precedents.</p>}
      {read.kind === "done" && read.value.length === 0 && <p className="m-0 text-text-muted">No precedent</p>}
      {read.kind === "done" && read.value.length > 0 && (
        <ul className="m-0 p-0 list-none space-y-2">
          {read.value.map((p) => (
            <li key={`${p.namespace ?? ""}/${p.memory_key}`}>
              <span className="font-medium break-words">{p.outcome}</span>
              <p className="m-0 text-text-muted break-words">{p.scenario}</p>
              <p className="m-0 text-xs text-text-muted">
                {[
                  answeredViaWords(p.answered_via ?? "", decisionMaker(p.decision_maker, p.run_id)),
                  `${Math.round(p.similarity * 100)}% similar`,
                ]
                  .filter(Boolean)
                  .join(" · ")}{" "}
                · <DecisionDate madeAt={p.made_at} origin={p.origin} />{" "}
                <Link
                  component="button"
                  type="button"
                  size="sm"
                  onClick={() =>
                    inspect(p.memory_key, { agent: "*", ...(p.namespace ? { namespace: p.namespace } : {}) })
                  }
                >
                  Open
                </Link>
              </p>
            </li>
          ))}
        </ul>
      )}
    </Section>
  );
}

/** The run that asked: its goal and the way to it, read when the run's namespace is one the
 *  viewer reads. A run that ended leaves the question waiting on nothing: one click
 *  dismisses it. */
function AskingRun({
  brief,
  read,
  open,
  writeReason,
  dismissing,
  onDismiss,
}: {
  brief: QuestionBrief;
  read: Read<RunGetResponse> | null;
  open: boolean;
  writeReason: string | null;
  /** The dismissal is sent: the button waits. */
  dismissing: boolean;
  onDismiss: () => void;
}) {
  if (!brief.runId) return null;
  const run = read?.kind === "done" && read.value.found ? read.value.run : null;
  return (
    <Section title="Asking run">
      {read === null && <p className="m-0 font-mono text-xs break-all">{brief.runId}</p>}
      {read?.kind === "loading" && <Loading layout="inline" label="Loading the asking run" />}
      {read?.kind === "failed" && <p className="m-0 text-text-muted">Couldn't load the asking run.</p>}
      {read?.kind === "done" && !run && <p className="m-0 text-text-muted">No run you can read has this id.</p>}
      {run && (
        <>
          <p className="m-0 break-words">{run.goal || <span className="text-text-muted">No goal recorded.</span>}</p>
          <Link component="button" type="button" size="sm" onClick={() => openRun(brief.runNamespace, brief.runId)}>
            Open run
          </Link>
          {open && run.status !== "active" && (
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <Alert state="warning" size="small" className="flex-1" text="Asking run ended" />
              <Unavailable reason={writeReason}>
                <Button type="secondary" htmlType="button" onClick={onDismiss} loading={dismissing}>
                  Dismiss
                </Button>
              </Unavailable>
            </div>
          )}
        </>
      )}
    </Section>
  );
}

/** A closed question's answer: the chosen option from the brief, then what the decision it
 *  recorded says (an `other` answer's text, the reason, who answered). The task's outcome
 *  holds neither text nor answerer. A decision that is gone, unreadable or since revised by
 *  a later answer leaves the label alone. `link`: the decision, when its namespace is one
 *  the viewer reads. */
function Answer({
  brief,
  task,
  decision,
  link,
}: {
  brief: QuestionBrief;
  task: TaskRow;
  decision: DecisionRow | null;
  link: { key: string; namespace: string } | null;
}) {
  const inspect = useStore((s) => s.inspect);
  const outcome = task.outcome;
  const choice = typeof outcome.choice === "string" ? outcome.choice : "";
  const label = choice ? chosenLabel(brief, choice) : (decision?.outcome ?? "");
  const via = typeof outcome.answered_via === "string" ? outcome.answered_via : (decision?.answered_via ?? "");
  const how = answeredViaWords(via, decision ? decisionMaker(decision.decision_maker, decision.run_id) : "");
  // An agent's words already name its maker.
  const by = decision?.decision_maker && !viaNamesMaker(via) ? `by ${decisionMaker(decision.decision_maker)}` : "";
  return (
    <Section title="Answer">
      <p className="m-0 font-medium break-words">{label || "Answered"}</p>
      {choice === "other" && decision?.outcome && (
        <p className="m-0 whitespace-pre-wrap break-words">{decision.outcome}</p>
      )}
      {decision?.reasoning && (
        <p className="m-0 text-text-muted whitespace-pre-wrap break-words">{decision.reasoning}</p>
      )}
      <p className="m-0 text-xs text-text-muted">
        {[how, by].filter(Boolean).join(" · ")}
        {link && (
          <>
            {" "}
            <Link
              component="button"
              type="button"
              size="sm"
              onClick={() => inspect(link.key, { agent: "*", namespace: link.namespace })}
            >
              Open decision
            </Link>
          </>
        )}
      </p>
    </Section>
  );
}

/** The body of a question in the task panel, in place of a brief's Objective: the question,
 *  whom it is for, its options with the recommendation, its links, the precedents like it,
 *  the run that asked and, once closed, its answer. The reads fail quietly to a line; none
 *  of them stands in the way of answering. */
export function QuestionPanel({
  identity,
  task,
  subject,
  fleet,
  writeReason,
  onChanged,
}: {
  identity: Caller;
  task: TaskRow;
  subject: string;
  fleet: readonly string[];
  writeReason: string | null;
  /** The question was dismissed here: its closed row. */
  onChanged: (closed: TaskRow) => void;
}) {
  const brief = questionBrief(task.brief);
  const open = task.status === "blocked";
  const state = questionState(task, Date.now());
  const answered = state === "answered" || state === "settled_by_precedent";
  const runReadable = !!brief?.runId && fleet.includes(brief.runNamespace);
  const outcome = task.outcome;
  const decisionKey = typeof outcome.decision_key === "string" ? outcome.decision_key : "";
  const decisionNs = typeof outcome.decision_namespace === "string" ? outcome.decision_namespace : "";
  const recordId = typeof outcome.decision_record_id === "string" ? outcome.decision_record_id : "";
  // Only a namespace the viewer reads is named: another refuses the whole read.
  const decisionReadable = decisionNs === task.namespace || fleet.includes(decisionNs);
  const others = brief && fleet.includes(brief.runNamespace) ? [brief.runNamespace] : [];

  const [precedents, setPrecedents] = useState<Read<Precedent[]>>({ kind: "loading" });
  const [run, setRun] = useState<Read<RunGetResponse>>({ kind: "loading" });
  const [decision, setDecision] = useState<DecisionRow | null>(null);
  // The linked PR's review brief, opened in place: mounted from the first opening on.
  const [prBrief, setPrBrief] = useState<boolean | null>(null);
  // The task Dismiss was sent for, kept until the panel reads it again (a new object): a
  // second click while task.cancel is out, or before the closed task is read, sends nothing.
  const [dismissed, setDismissed] = useState<TaskRow | null>(null);

  useAbortableEffect(
    async (_signal, live) => {
      if (!brief) return;
      setPrecedents({ kind: "loading" });
      try {
        // An answered question's own decision is its closest match, and it is the Answer
        // section, not a precedent: one more is asked for, so as many precedents remain.
        const out = await listPrecedents(identity, {
          query: brief.question,
          namespaces: [task.namespace, ...others],
          category: "question",
          topK: decisionKey ? PRECEDENTS + 1 : PRECEDENTS,
        });
        const value = out.precedents
          .filter((p) => !(p.memory_key === decisionKey && (p.namespace ?? "") === decisionNs))
          .slice(0, PRECEDENTS);
        if (live()) setPrecedents({ kind: "done", value });
      } catch {
        if (live()) setPrecedents({ kind: "failed" });
      }
    },
    [identity, task.task_id, brief?.question, others.join(","), decisionKey],
  );
  useAbortableEffect(
    async (_signal, live) => {
      if (!brief || !runReadable) return;
      setRun({ kind: "loading" });
      try {
        const value = await getRun({ org: identity.org, namespace: brief.runNamespace }, brief.runId);
        if (live()) setRun({ kind: "done", value });
      } catch {
        if (live()) setRun({ kind: "failed" });
      }
    },
    [identity.org, task.task_id, brief?.runId, brief?.runNamespace, runReadable],
  );
  useAbortableEffect(
    async (_signal, live) => {
      setDecision(null);
      if (!decisionKey || !decisionReadable) return;
      try {
        const d = await readDecision({ org: identity.org, namespace: decisionNs }, decisionKey);
        // A later answer to the same text revises the key: its record is another answer's.
        if (live() && d && (!recordId || !d.record_id || d.record_id === recordId)) setDecision(d);
      } catch {
        /* the label alone */
      }
    },
    [identity.org, decisionKey, decisionNs, recordId, decisionReadable],
  );

  if (!brief) {
    return (
      <Section title="Question">
        <p className="m-0 text-text-muted">This question's details can't be read.</p>
      </Section>
    );
  }
  // The PR is the asking run's repository's: without the run read, it names no repository.
  const prRepo = runReadable && run.kind === "done" && run.value.found ? (run.value.state?.repo ?? "") : "";
  const dismissing = dismissed === task;
  const dismiss = () => {
    if (dismissing) return;
    setDismissed(task);
    cancelTask(identity, task.task_id, RUN_ENDED_REASON)
      .then((out) => onChanged(out.task))
      .catch((e) => {
        setDismissed(null);
        toastError("Dismiss", e);
      });
  };
  return (
    <>
      <Section title="Question">
        <p className="m-0 whitespace-pre-wrap break-words">{brief.question}</p>
        {brief.context && (
          <p className="mt-1.5 mb-0 text-text-muted whitespace-pre-wrap break-words">{brief.context}</p>
        )}
      </Section>
      <Section title="For">
        <p className="m-0">{questionFor(brief.addressedTo, subject)}</p>
      </Section>
      <Options brief={brief} />
      <Links links={brief.links} onOpenPr={prRepo ? () => setPrBrief(true) : null} />
      {prBrief !== null && prRepo && (
        <Suspense fallback={null}>
          <ReviewBriefDrawer
            open={prBrief}
            onOpenChange={setPrBrief}
            target={{ repo: prRepo }}
            prNumber={brief.links.prNumber}
          />
        </Suspense>
      )}
      {answered && (
        <Answer
          brief={brief}
          task={task}
          decision={decision}
          link={decisionKey && decisionReadable ? { key: decisionKey, namespace: decisionNs } : null}
        />
      )}
      <Precedents read={precedents} />
      <AskingRun
        brief={brief}
        read={runReadable ? run : null}
        open={open}
        writeReason={writeReason}
        dismissing={dismissing}
        onDismiss={dismiss}
      />
    </>
  );
}
