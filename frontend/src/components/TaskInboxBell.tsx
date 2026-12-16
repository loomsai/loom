import { lazy, Suspense, useState } from "react";
import { Popover } from "@clickhouse/click-ui/Popover";
import { IconButton } from "./IconButton";
import { CountBadge } from "./CountBadge";
import { useFleetTaskCounts } from "../lib/fleetTaskCounts";
import { useStore } from "../lib/state";
import { bellLabel, bellParts, questionsForMe } from "../lib/taskBell";
import { PopoverTrigger } from "./ui/Menu";
const TaskInboxList = lazy(() => import("./TaskInboxList").then((m) => ({ default: m.TaskInboxList })));

/**
 * The task inbox bell: what waits for a person. Two parts, from one `task.counts` call a
 * minute (`useFleetTaskCounts`): the selected namespace's review items in triage and tasks
 * blocked on a human (a block on the sender or an external event is listed, not counted),
 * and the open questions for the person in every namespace they read. Nothing is read
 * before the membership list is known, and no bell shows for a person who reads no
 * namespace that holds tasks. The dropdown lists the questions for the person and the
 * inboxes with something waiting, each opening the Tasks view on it.
 */
export function TaskInboxBell() {
  const identity = useStore((s) => s.identity);
  const { ready, selected, questions } = useFleetTaskCounts();
  const [open, setOpen] = useState(false);
  // The list's chunk loads on the first open.
  const [opened, setOpened] = useState(false);

  if (!identity || !ready) return null;

  const parts = bellParts(selected);
  const forMe = questionsForMe(questions);
  const total = parts.triage + parts.blocked + forMe;
  const label = bellLabel(parts, forMe);
  return (
    <Popover
      open={open}
      onOpenChange={(v) => {
        setOpen(v);
        if (v) setOpened(true);
      }}
    >
      <span className="relative inline-flex">
        <PopoverTrigger>
          <IconButton icon="email" label={label} tooltip={label} />
        </PopoverTrigger>
        {/* Neutral: questions, triage items and blocks on a person wait, they have not failed. */}
        {total > 0 && <CountBadge count={total} />}
      </span>
      {opened && (
        <Suspense fallback={null}>
          <TaskInboxList
            counts={selected}
            questions={questions}
            namespace={identity.namespace}
            close={() => setOpen(false)}
          />
        </Suspense>
      )}
    </Popover>
  );
}
