// One run on the Active board: two lines, in the order a person needs them. A full row opens
// the run's detail; a presence row (a run in a namespace the viewer does not read) says whom
// to ask instead, since there is no detail to open.
import { memo, useId } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { Popover } from "@clickhouse/click-ui/Popover";
import type { ActiveRun } from "../../api";
import { ChecksLine, DetailsHidden, RunStateChip, VisibleToLine } from "../../components/RunBits";
import { ListRow, Tip, TipTarget } from "../../components/ui";
import { PopoverTrigger } from "../../components/ui/Menu";
import { openQuestion } from "../../lib/questions";
import { goalText, prLabel, shortHome, UNREAD_QUESTION, whoName, whoOf } from "../../lib/runWords";
import { OverlapBadge } from "./OverlapBadge";

export const COMPARE_HIDDEN = "Details hidden: Compare needs a run you can read";
export const COMPARE_TASK = "Compare runs of this task";
export const READING_TASK = "Reading the runs of this task";
const BACK = "Runs";

/** The key a run is selected and focused by: its namespace and id. */
export const boardKey = (r: Pick<ActiveRun, "namespace" | "run_id">) => `${r.namespace}\n${r.run_id}`;

/** "Answer 2 open questions" on the viewer's own run, "2 open questions" on another's. */
export function questionsLabel(n: number, own: boolean): string {
  if (own) return n === 1 ? "Answer the open question" : `Answer ${n} open questions`;
  return n === 1 ? "1 open question" : `${n} open questions`;
}

/** A presence row's button: "maya's codex run on feat/x". */
export function presenceLabel(r: ActiveRun): string {
  const who = whoOf(r.actor, false);
  const whose = who.kind === "person" ? `${who.name}'s` : "A service's";
  return `${whose} ${r.client || "agent"} run${r.branch ? ` on ${r.branch}` : ""}`;
}

export interface BoardRowProps {
  run: ActiveRun;
  checked: boolean;
  /** The selection is at its cap and this row is not in it. */
  full: boolean;
  /** The board reads more than one namespace: each row names its own. */
  showNamespace: boolean;
  onToggle: (key: string) => void;
  onOpen: (run: ActiveRun) => void;
  onCompareTask: (taskId: string) => void;
  /** The runs of this row's task are being read for Compare. */
  taskReading: boolean;
  /** Opens a PR's review brief by its repository; without it a PR number is text. */
  onOpenPr?: (repo: string, pr: number) => void;
}

export const BoardRow = memo(function BoardRow({
  run,
  checked,
  full,
  showNamespace,
  onToggle,
  onOpen,
  onCompareTask,
  taskReading,
  onOpenPr,
}: BoardRowProps) {
  const hiddenId = useId();
  const key = boardKey(run);
  const own = run.own === true;
  const who = whoOf(run.actor, own);
  const presence = run.presence_only;
  // Click UI's Checkbox takes no ref, so the tip hangs on a wrapper; focus reaches it from
  // the box inside, and the reason is the box's description as Unavailable makes it.
  const box = presence ? (
    <>
      <Tip content={COMPARE_HIDDEN} describes={false}>
        <span className="inline-flex">
          <Checkbox
            checked={false}
            aria-disabled="true"
            aria-label={`Compare run ${run.run_id}`}
            aria-describedby={hiddenId}
            onClick={(e) => e.preventDefault()}
            className="list-row-control"
          />
        </span>
      </Tip>
      <span id={hiddenId} className="sr-only">
        {COMPARE_HIDDEN}
      </span>
    </>
  ) : (
    <Checkbox
      checked={checked}
      disabled={full && !checked}
      aria-label={`Compare run ${run.run_id}`}
      onClick={(e) => {
        e.stopPropagation();
        onToggle(key);
      }}
      className="list-row-control"
    />
  );
  const chip = (
    <RunStateChip
      state={run.state}
      reason={run.reason}
      stateSince={run.state_since}
      lastActivityAt={run.last_activity_at}
      startedAt={run.started_at}
      who={who}
      client={run.client}
      checks={run.checks}
      quiet
    />
  );
  const namespace = showNamespace && <span className="font-mono">{run.namespace}</span>;
  const checks = run.checks.length > 0 && <ChecksLine checks={run.checks} />;
  if (presence) {
    return (
      <ListRow leading={box} data-presence="">
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-sm">
          {chip}
          <Popover>
            <PopoverTrigger>
              <button
                type="button"
                data-row-open=""
                data-focus-key={`run:${run.namespace}/${run.run_id}`}
                className="list-row-open min-w-0 truncate font-medium"
              >
                {presenceLabel(run)}
              </button>
            </PopoverTrigger>
            <Popover.Content align="start" className="w-[min(360px,90vw)]">
              <DetailsHidden actor={run.actor} namespace={run.namespace} />
            </Popover.Content>
          </Popover>
        </div>
        <div className="mt-1 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-muted">
          <span className="font-mono">{run.namespace}</span>
          {(run.intents?.sample ?? []).map((path) => (
            <span key={path} className="font-mono">
              {path}
            </span>
          ))}
          {checks}
        </div>
      </ListRow>
    );
  }
  const doing = run.doing || run.last_action;
  const goal = goalText(run.goal);
  const n = run.open_questions;
  const oldest = run.oldest_question;
  return (
    <ListRow leading={box} checked={checked}>
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-sm">
        {chip}
        {/* Which terminal, on the viewer's own run; whose, on another's. */}
        {own ? (
          run.cwd && <span className="font-mono text-xs text-text-muted">{shortHome(run.cwd)}</span>
        ) : (
          <span className="text-xs text-text-muted">{whoName(who)}</span>
        )}
        <button
          type="button"
          data-row-open=""
          data-focus-key={`run:${run.namespace}/${run.run_id}`}
          onClick={() => onOpen(run)}
          className="list-row-open min-w-0 flex-1 truncate font-medium"
        >
          {goal || <span className="text-text-muted">(no goal)</span>}
        </button>
      </div>
      <div className="mt-1 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-muted">
        {doing && <span className="min-w-0 truncate">{doing}</span>}
        {run.client && <Badge size="sm" state="neutral" text={run.client} />}
        {run.branch && <span className="font-mono">{run.branch}</span>}
        {namespace}
        {checks}
        <span className="list-row-control">
          <OverlapBadge overlaps={run.intents?.overlaps ?? []} />
        </span>
        {n > 0 &&
          (oldest ? (
            <Link
              component="button"
              type="button"
              size="sm"
              className="list-row-control"
              onClick={() => openQuestion(oldest.namespace, oldest.inbox, oldest.question_id, BACK)}
            >
              {questionsLabel(n, own)}
            </Link>
          ) : (
            // Every open question of the run waits in an inbox the viewer does not read (or the
            // server names none): a count, and why it opens nothing.
            <TipTarget tip={UNREAD_QUESTION} className="list-row-control inline-flex rounded">
              {questionsLabel(n, false)}
            </TipTarget>
          ))}
        {(run.pr_numbers ?? []).map((pr) =>
          onOpenPr && run.repo ? (
            <Link
              key={pr}
              component="button"
              type="button"
              size="sm"
              className="list-row-control"
              onClick={() => onOpenPr(run.repo, pr)}
            >
              {prLabel(pr)}
            </Link>
          ) : (
            <span key={pr}>{prLabel(pr)}</span>
          ),
        )}
        {run.task_id && (
          <Link
            component="button"
            type="button"
            size="sm"
            className="list-row-control"
            aria-disabled={taskReading || undefined}
            onClick={() => onCompareTask(run.task_id ?? "")}
          >
            {taskReading ? READING_TASK : COMPARE_TASK}
          </Link>
        )}
        {own && run.visible_to && <VisibleToLine visibleTo={run.visible_to} />}
      </div>
    </ListRow>
  );
});
