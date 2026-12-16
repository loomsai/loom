// The one `task.counts` read of a person's task surfaces: the header bell, the Tasks page's
// rail and its questions tile. Shell code, beside the bell.
import { useCallback, useRef, useState } from "react";
import { sharedTaskCounts, type TaskCounts } from "../api/taskCounts";
import type { InboxCount, QuestionCountRow } from "../api/tasks";
import { readSession, useAfterPaint, writeSession } from "./afterPaint";
import { fleetView, type Fleet } from "./fleet";
import { useVisiblePoll } from "./hooks";
import { useStore } from "./state";

// A remembered answer is shown until the refresh replaces it: two poll intervals.
const SESSION_TTL_MS = 120_000;
const POLL_MS = 60_000;
const NO_FLEET: Fleet = { namespaces: [], total: 0 };
// The same empty list on every render until an answer lands, so a memo keyed on it holds.
const NONE: readonly never[] = [];

export interface FleetTaskCounts {
  /** The fleet is known and has a namespace: only then is anything read. */
  ready: boolean;
  fleet: Fleet;
  /** The selected namespace's counts per inbox × status. */
  selected: readonly InboxCount[];
  /** The open questions of every fleet namespace the server read. */
  questions: readonly QuestionCountRow[];
  /** An answer for this fleet has landed (or was remembered this session). */
  settled: boolean;
}

interface Answer {
  selected: InboxCount[];
  questions: QuestionCountRow[];
}

/** A server a release behind ignores `question_namespaces` and has no questions; a namespace
 *  missing from `question_namespaces_read` is one the caller no longer reads. */
function answerOf(out: TaskCounts): Answer {
  if (out.ignoredArgs.includes("question_namespaces")) return { selected: out.counts, questions: [] };
  const read = new Set(out.questionNamespacesRead);
  return { selected: out.counts, questions: out.questions.filter((q) => read.has(q.namespace)) };
}

/** One `task.counts` for the selected namespace and the open questions of the whole fleet
 *  (`fleetView`), after paint, then every minute while the tab is visible and again after
 *  a task changes on the Tasks page. A failed read keeps the last good answer; an answer
 *  a newer read overtook, or for a fleet the page has left, is dropped. `selectedAlone`:
 *  with an empty fleet (no namespace that holds runs), the selected namespace's counts are
 *  still read, with no questions: the Tasks page's rail counts its inboxes on any namespace. */
export function useFleetTaskCounts(opts: { selectedAlone?: boolean } = {}): FleetTaskCounts {
  const identity = useStore((s) => s.identity);
  const myNamespaces = useStore((s) => s.myNamespaces);
  const membershipSettled = useStore((s) => s.membershipSettled);
  const seq = useStore((s) => s.taskCountsSeq);
  const view = identity ? fleetView(myNamespaces, membershipSettled, identity.namespace) : null;
  const fleet = view?.kind === "ready" ? view.fleet : NO_FLEET;
  const ready = view?.kind === "ready" || (!!opts.selectedAlone && view?.kind === "empty");
  const org = identity?.org ?? "";
  const namespace = identity?.namespace ?? "";
  // The read's whole identity as one string: names hold no comma (NAMESPACE_NAME).
  const names = fleet.namespaces.join(",");
  const key = ready ? `${org}/${namespace}|${names}` : "";
  const keyNow = useRef(key);
  keyNow.current = key;

  const [held, setHeld] = useState<{ key: string; answer: Answer } | null>(null);
  // A new fleet starts on what this tab last read for it, if recent, during render, so no
  // frame shows another fleet's numbers.
  const [seededFor, setSeededFor] = useState("");
  if (seededFor !== key) {
    setSeededFor(key);
    const last = key ? readSession<Answer>(`taskbell:${key}`, SESSION_TTL_MS) : null;
    setHeld(last ? { key, answer: last } : null);
  }

  // The newest read sent per fleet: only its answer stands, so a read still out when a task
  // change asked again never puts back the counts from before the change.
  const newest = useRef(new Map<string, number>());
  const refresh = useCallback(() => {
    if (!key) return;
    const mine = (newest.current.get(key) ?? 0) + 1;
    newest.current.set(key, mine);
    sharedTaskCounts({ org, namespace }, names ? names.split(",") : [])
      .then((out) => {
        if (newest.current.get(key) !== mine) return;
        const answer = answerOf(out);
        writeSession(`taskbell:${key}`, answer);
        if (keyNow.current === key) setHeld({ key, answer });
      })
      .catch(() => {
        /* fail-quiet: the last good answer stands */
      });
  }, [key, org, namespace, names]);
  useAfterPaint(refresh, [refresh, seq], ready);
  useVisiblePoll(refresh, POLL_MS, ready);

  const answer = held?.key === key ? held.answer : null;
  return {
    ready,
    fleet,
    selected: answer?.selected ?? NONE,
    questions: answer?.questions ?? NONE,
    settled: answer !== null,
  };
}
