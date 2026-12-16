// Why the lines of one reading step exist: the merged pull requests that last changed them,
// the runs that made those changes and the decisions linked to the file, read when the
// step's Why disclosure opens.
import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { codeWhy, type CodeDecisionRef, type CodeId, type CodeWhyResponse, type ReadingStep } from "../../api";
import { NoReadableRun } from "../../components/RunBits";
import { ListTime, Loading, SectionHeading } from "../../components/ui";
import { mappedLines, WHY_NEEDS_NEWER, whyCauseLines } from "../../lib/codeWords";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsentNotMissing } from "../../lib/opAbsent";
import { OPEN_DECISION } from "../../lib/runWords";
import { useStore } from "../../lib/state";
import { LinkedRuns } from "./LinkedRuns";

type Read =
  | { kind: "loading" }
  | { kind: "absent" }
  | { kind: "failed"; error: unknown }
  | { kind: "done"; why: CodeWhyResponse };

export const LOADING_WHY = "Loading why these lines exist";

/** A decision or constraint a code answer cites, with the way to open it. `className` goes on
 *  the link (a list row's control class, above the row's open button). */
export function DecisionRef({ d, className }: { d: CodeDecisionRef; className?: string }) {
  const inspect = useStore((s) => s.inspect);
  return (
    <li className="flex flex-wrap items-center gap-2">
      {d.kind === "constraint" && <Badge size="sm" text="Constraint" state="neutral" />}
      <span className="min-w-0 break-words">{d.line}</span>
      <Link
        component="button"
        type="button"
        size="sm"
        className={className}
        onClick={() => inspect(d.memory_key, { agent: "*", namespace: d.namespace })}
      >
        {OPEN_DECISION}
      </Link>
    </li>
  );
}

function plural(n: number, one: string): string {
  return `${n} ${one}${n === 1 ? "" : "s"}`;
}

function Answer({ why }: { why: CodeWhyResponse }) {
  const m = why.mapped;
  const moved = m?.start_line ? mappedLines(m.start_line, m.end_line || m.start_line) : "";
  return (
    <div className="space-y-2 text-sm">
      {why.verdict === "unknown" && (
        <ul className="m-0 list-none space-y-0.5 p-0">
          {whyCauseLines(why.causes).map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      )}
      {moved && <p className="m-0 text-xs text-text-muted">{moved}</p>}
      {why.prs.length > 0 && (
        <ul className="m-0 list-none space-y-1 p-0">
          {why.prs.map((pr) => (
            <li key={pr.pr_number} className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
              <span className="font-mono text-xs">#{pr.pr_number}</span>
              <span className="min-w-0 break-words">{pr.title}</span>
              {pr.author && <span className="text-xs text-text-muted">{pr.author}</span>}
              <ListTime time={pr.merged_at} className="text-xs text-text-muted" />
              <span className="text-xs text-text-muted">{plural(pr.lines_blamed, "line")}</span>
            </li>
          ))}
        </ul>
      )}
      {/* Under `unknown` an empty list says nothing of the runs: they may not have been read. */}
      {why.verdict === "no_readable_run" && <NoReadableRun />}
      {why.verdict === "found" && <LinkedRuns runs={why.runs} />}
      {why.verdict === "unknown" && why.runs.length > 0 && <LinkedRuns runs={why.runs} />}
      {why.related_decisions.length > 0 && (
        <div>
          <SectionHeading label="Related decisions" level={4} />
          <ul className="m-0 list-none space-y-1 p-0 text-xs">
            {why.related_decisions.map((d) => (
              <DecisionRef key={`${d.namespace}\n${d.memory_key}`} d={d} />
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/** Why the step's lines exist, as `atCommit` (the brief's merge commit) numbered them. A step
 *  whose end is not known reads its first line alone. */
export function WhyPanel({ id, step, atCommit }: { id: CodeId; step: ReadingStep; atCommit: string }) {
  const [read, setRead] = useState<Read>({ kind: "loading" });
  const [tries, setTries] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      setRead({ kind: "loading" });
      try {
        const why = await codeWhy(
          id,
          { path: step.path, startLine: step.start_line, endLine: step.end_line || step.start_line, atCommit },
          signal,
        );
        if (live()) setRead({ kind: "done", why });
      } catch (error) {
        if (live()) setRead(isOpAbsentNotMissing(error) ? { kind: "absent" } : { kind: "failed", error });
      }
    },
    [id.org, id.namespace, step.path, step.start_line, step.end_line, atCommit, tries],
  );
  if (read.kind === "loading") return <Loading layout="inline" label={LOADING_WHY} />;
  if (read.kind === "absent") return <p className="m-0 text-sm text-text-muted">{WHY_NEEDS_NEWER}</p>;
  if (read.kind === "failed") {
    return (
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="text-text-muted">
          Couldn't read why these lines exist: {errorLine(read.error, { read: true })}
        </span>
        <Button type="secondary" htmlType="button" onClick={() => setTries((n) => n + 1)}>
          Retry
        </Button>
      </div>
    );
  }
  return <Answer why={read.why} />;
}
