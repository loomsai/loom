// One drawer for a pull request's review brief, whichever page opens it: a Catch up row, a
// PR packs row, Go to PR, a run's detail, a board row or a question's panel. It reads the
// merged brief, else the open one, and shows the runs linked to the pull request and its
// changed symbols in the order a reviewer reads them, each with why its lines exist.
import { useId, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { codeCoverage, reviewBrief, type CodeId, type ReadingStep, type ReviewBriefResponse } from "../../api";
import { Modal } from "../../components/ui/Modal";
import { ListState } from "../../components/ui/ListState";
import { Loading, SectionHeading } from "../../components/ui";
import {
  headNotInMirror,
  NOT_INDEXED,
  notInHistory,
  PR_HISTORY_OFF,
  STORED_ORDER,
  stepRoleWords,
  WHY_OPEN_PR,
} from "../../lib/codeWords";
import { useAbortableEffect } from "../../lib/hooks";
import { sharedCodeRepos } from "../../lib/sharedReads";
import { prLabel } from "../../lib/runWords";
import { useIdentity } from "../../lib/state";
import { LinkedRuns } from "./LinkedRuns";
import { DecisionRef, WhyPanel } from "./WhyPanel";

/** The pull request's repository: its code namespace, or a repository (`owner/name`) that the
 *  drawer resolves to its trunk code namespace first. */
export type BriefTarget = { namespace: string } | { repo: string };

/** The trunk code namespace of `repo` from the repository list the page shares: the
 *  `primary_namespace` of the rows whose `repo` is equal in any case, returned only when the
 *  row of that namespace is itself readable; null when absent or unreadable. Never
 *  `default_branch`, which the server sends as '' on a host that keeps no mirror. */
export async function trunkNamespaceOf(org: string, repo: string): Promise<string | null> {
  const rows = await sharedCodeRepos(org);
  const name = repo.toLowerCase();
  const trunk = rows.find((r) => r.repo.toLowerCase() === name && r.primary_namespace)?.primary_namespace;
  if (!trunk) return null;
  return rows.some((r) => r.namespace === trunk && r.readable !== false) ? trunk : null;
}

type Read =
  | { kind: "loading" }
  | { kind: "message"; text: string; retry: boolean }
  | { kind: "failed"; error: unknown }
  | { kind: "brief"; brief: ReviewBriefResponse; merged: boolean; id: CodeId };

/** The brief to show, read in order: the merged brief, else the open pull request's, else why
 *  there is none. No namespace (a repository not indexed, or one the viewer cannot read)
 *  makes no call: the two read alike. */
async function readBrief(org: string, target: BriefTarget, prNumber: number, signal: AbortSignal): Promise<Read> {
  const namespace = "namespace" in target ? target.namespace : await trunkNamespaceOf(org, target.repo);
  if (!namespace) return { kind: "message", text: NOT_INDEXED, retry: false };
  const id = { org, namespace };
  const merged = await reviewBrief(org, { namespace }, { prNumber, open: false }, signal);
  if (merged.source !== "missing") return { kind: "brief", brief: merged, merged: true, id };
  const open = await reviewBrief(org, { namespace }, { prNumber, open: true }, signal);
  if (open.overlay_note === "no_repo_entry") return { kind: "message", text: NOT_INDEXED, retry: false };
  if (open.overlay_note === "head_not_in_mirror")
    return { kind: "message", text: headNotInMirror(prNumber), retry: true };
  if (open.source !== "missing") return { kind: "brief", brief: open, merged: false, id };
  const coverage = await codeCoverage(id, { signal }).catch(() => null);
  const off = coverage && !coverage.pr_history_enabled ? ` ${PR_HISTORY_OFF}` : "";
  return { kind: "message", text: notInHistory(prNumber) + off, retry: true };
}

/** "billing/models.py:40–60"; an end not known (0) reads the first line alone. */
function lines(step: Pick<ReadingStep, "path" | "start_line" | "end_line">): string {
  if (!step.start_line) return step.path;
  const end = step.end_line > step.start_line ? `–${step.end_line}` : "";
  return `${step.path}:${step.start_line}${end}`;
}

function Step({ step, id, atCommit }: { step: ReadingStep; id: CodeId; atCommit: string | null }) {
  const [why, setWhy] = useState(false);
  const whyId = useId();
  const role = stepRoleWords(step);
  return (
    <li className="space-y-1 text-sm">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
        <span className="font-mono break-all">{step.qualified_name || step.path}</span>
        <span className="text-xs text-text-muted">
          {role.lead}
          {role.name && <span className="font-mono">{role.name}</span>}
          {role.rest}
        </span>
      </div>
      {step.qualified_name && <div className="font-mono text-xs text-text-muted break-all">{lines(step)}</div>}
      {step.decisions.length > 0 && (
        <ul className="m-0 list-none space-y-0.5 p-0 text-xs">
          {step.decisions.map((d) => (
            <DecisionRef key={`${d.namespace}\n${d.memory_key}`} d={d} />
          ))}
        </ul>
      )}
      {step.conventions.length > 0 && (
        <ul className="m-0 list-none space-y-0.5 p-0 text-xs">
          {step.conventions.map((c, i) => (
            // Two rows of one rule may read alike: the place keeps them apart.
            <li key={i} className="flex flex-wrap items-center gap-2">
              <Badge size="sm" text={c.verdict} state={c.verdict === "violated" ? "warning" : "neutral"} />
              <span className="min-w-0 break-words">{c.line}</span>
            </li>
          ))}
        </ul>
      )}
      {/* A test file's step names no lines to ask about. */}
      {step.start_line > 0 &&
        (atCommit === null ? (
          <p className="m-0 text-xs text-text-muted">{WHY_OPEN_PR}</p>
        ) : (
          <div>
            <Button
              type="empty"
              htmlType="button"
              iconLeft={why ? "chevron-down" : "chevron-right"}
              aria-expanded={why}
              aria-controls={whyId}
              onClick={() => setWhy((v) => !v)}
            >
              Why
            </Button>
            <div id={whyId} className="mt-1 pl-4">
              {why && <WhyPanel id={id} step={step} atCommit={atCommit} />}
            </div>
          </div>
        ))}
    </li>
  );
}

/** The symbols as the brief stores them, for a server that does not order them for reading:
 *  their names and places, with no Why (no step to ask about). */
function StoredRows({ rows }: { rows: Record<string, unknown>[] }) {
  return (
    <ol className="m-0 list-decimal space-y-1 pl-5 text-sm">
      {rows.map((r, i) => {
        const name = String(r.qualified_name ?? "");
        const path = String(r.path ?? "");
        const start = Number(r.start_line ?? 0);
        return (
          // Rows carry no id; their place is their order.
          <li key={i}>
            <span className="font-mono break-all">{name || path}</span>
            {name && (
              <span className="ml-2 font-mono text-xs text-text-muted">{start ? `${path}:${start}` : path}</span>
            )}
          </li>
        );
      })}
    </ol>
  );
}

function Brief({ brief, merged, id }: { brief: ReviewBriefResponse; merged: boolean; id: CodeId }) {
  const symbols = brief.sections.symbols;
  const steps = symbols?.steps;
  // A server that does not order steps for reading names `order` ignored, or sends no steps.
  const stored = (brief.ignored_args ?? []).includes("order");
  // A read of the linked runs that failed lists none: that says nothing of what is linked.
  const runsUnread = (brief.degraded ?? []).some((d) => d.endsWith("runs_unread"));
  return (
    <div className="space-y-4">
      <Badge size="sm" text={merged ? "Merged" : "Open"} state={merged ? "success" : "info"} />
      <section>
        <SectionHeading label="Linked runs" level={3} />
        {runsUnread ? (
          <p className="m-0 text-sm text-text-muted">Couldn't read the runs linked to this PR.</p>
        ) : (
          <LinkedRuns runs={brief.runs} />
        )}
      </section>
      <section>
        <SectionHeading label="Steps" level={3} />
        {stored || !steps ? (
          <>
            <p className="mb-2 mt-0 text-xs text-text-muted">{STORED_ORDER}</p>
            <StoredRows rows={symbols?.rows ?? []} />
          </>
        ) : (
          <ol className="m-0 list-decimal space-y-3 pl-5">
            {steps.map((s) => (
              <Step key={s.step} step={s} id={id} atCommit={merged ? brief.merge_sha : null} />
            ))}
          </ol>
        )}
      </section>
    </div>
  );
}

export interface ReviewBriefDrawerProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  target: BriefTarget;
  prNumber: number;
  title?: string;
  /** "confirm" when raised over another dialog (the run detail). */
  layer?: "dialog" | "confirm";
}

export function ReviewBriefDrawer({ open, onOpenChange, target, prNumber, title, layer }: ReviewBriefDrawerProps) {
  const { org } = useIdentity();
  // The answer, with the pull request it is for: another number or repository shows the
  // loader until its own answer, never the brief before it.
  const [answer, setAnswer] = useState<{ for: string; read: Read } | null>(null);
  const [tries, setTries] = useState(0);
  const want = `${org}\n${"namespace" in target ? `ns:${target.namespace}` : `repo:${target.repo}`}\n${prNumber}`;
  useAbortableEffect(
    async (signal, live) => {
      if (!open || prNumber <= 0) return;
      setAnswer(null);
      try {
        const next = await readBrief(org, target, prNumber, signal);
        if (live()) setAnswer({ for: want, read: next });
      } catch (error) {
        if (live()) setAnswer({ for: want, read: { kind: "failed", error } });
      }
    },
    [open, want, tries],
  );
  const read: Read = answer?.for === want ? answer.read : { kind: "loading" };
  const retry = () => setTries((n) => n + 1);
  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      title={title ? `${prLabel(prNumber)} · ${title}` : prLabel(prNumber)}
      className="max-w-[960px] w-full"
      initialFocus="dialog"
      layer={layer}
    >
      {read.kind === "loading" && <Loading layout="inline" label="Loading the review brief" />}
      {read.kind === "message" && (
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <p className="m-0">{read.text}</p>
          {read.retry && (
            <Button type="secondary" htmlType="button" onClick={retry}>
              Retry
            </Button>
          )}
        </div>
      )}
      {read.kind === "failed" && (
        <ListState kind="error" things="the review brief" error={read.error} onRetry={retry} />
      )}
      {read.kind === "brief" && <Brief brief={read.brief} merged={read.merged} id={read.id} />}
    </Modal>
  );
}
