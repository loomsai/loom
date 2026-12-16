import { useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Popover } from "@clickhouse/click-ui/Popover";
import { Title } from "@clickhouse/click-ui/Title";
import { listTasks, type InboxCount, type QuestionCountRow, type TaskListRow } from "../api/tasks";
import { relativeTime } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { openQuestion, questionCounts, QUESTION_KIND, type QuestionCounts } from "../lib/questions";
import { useStore } from "../lib/state";
import { bellParts } from "../lib/taskBell";
import { attentionByInbox } from "../lib/taskBellList";

// The question section reads at most this many inboxes, and this many questions of each.
const QUESTION_INBOXES = 5;
const QUESTIONS_PER_INBOX = 5;
const QUESTION_FIELDS = ["task_id", "inbox", "title", "created_at", "deadline", "q_addressed_to"];

type QuestionItem = TaskListRow & { namespace: string };

/** The questions for the person, read each time the bell opens: only the children of
 *  `Popover.Content` remount on an open, so a question answered meanwhile is gone and a new
 *  one listed. The oldest first. */
function QuestionsForYou({ questions, onOpen }: { questions: QuestionCounts; onOpen: (q: QuestionItem) => void }) {
  const org = useStore((s) => s.identity?.org ?? "");
  const headingId = useId();
  const [items, setItems] = useState<QuestionItem[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [reads, setReads] = useState(0);
  const targets = questions.inboxes.filter((q) => q.forMe > 0).slice(0, QUESTION_INBOXES);
  useAbortableEffect(
    async (_signal, live) => {
      setFailed(false);
      try {
        const lists = await Promise.all(
          targets.map((t) =>
            listTasks(
              { org, namespace: t.namespace },
              {
                inbox: t.inbox,
                kinds: [QUESTION_KIND],
                statuses: ["blocked"],
                forMe: true,
                limit: QUESTIONS_PER_INBOX,
                fields: QUESTION_FIELDS,
              },
            ).then((r) => r.tasks.map((task) => ({ ...task, namespace: t.namespace }))),
          ),
        );
        if (live()) setItems(lists.flat().sort((a, b) => a.created_at.localeCompare(b.created_at)));
      } catch {
        if (live()) setFailed(true);
      }
    },
    // On mount (each open) and on Retry.
    [reads],
  );
  return (
    <section aria-labelledby={headingId} className="pb-2 mb-2 border-b border-border">
      <Title type="h3" size="xs" id={headingId} className="pt-2 pb-1">
        Questions for you · {questions.forMe}
      </Title>
      {failed && (
        <div className="py-2 text-sm text-text-muted flex items-center gap-2">
          Couldn't load the questions
          <Button type="secondary" htmlType="button" onClick={() => setReads((n) => n + 1)}>
            Retry
          </Button>
        </div>
      )}
      {!failed && items === null && <div className="py-2 text-sm text-text-muted">Loading the questions…</div>}
      {/* The count can be a minute old: a question it counted may have been answered since. */}
      {!failed && items?.length === 0 && (
        <div className="py-2 text-sm text-text-muted">No question waits for you now.</div>
      )}
      {!failed &&
        items?.map((q) => (
          <button
            type="button"
            key={q.task_id}
            onClick={() => onOpen(q)}
            className="text-left -mx-2 w-[calc(100%+1rem)] px-2 py-2 rounded-sm hover:bg-surface-2 flex items-start gap-3 transition-colors"
          >
            <Icon name="chat" size="xs" aria-hidden="true" className="mt-1" />
            <span className="flex-1 min-w-0">
              <span className="block text-sm font-medium break-words">{q.title}</span>
              <span className="block text-xs text-text-muted mt-0.5">
                <span className="font-mono break-all">{q.inbox}</span> · {relativeTime(q.created_at)}
              </span>
            </span>
          </button>
        ))}
    </section>
  );
}

/** The task bell's popover: the questions for the person in every namespace they read, then
 *  this namespace's inboxes with something waiting, each opening the Tasks view on it.
 *  Loaded the first time the bell opens. */
export function TaskInboxList({
  counts,
  questions: questionRows,
  namespace: ns,
  close,
}: {
  counts: readonly InboxCount[];
  /** `task.counts`' open questions of every namespace the person reads. */
  questions: readonly QuestionCountRow[];
  namespace: string;
  close: () => void;
}) {
  const headingId = useId();
  const parts = bellParts(counts);
  const questions = questionCounts(questionRows);
  const inboxes = attentionByInbox(counts);
  // An item that navigates keeps Radix from handing the focus back to the trigger as the
  // popover closes: that lands after the arrival has focused the page it opened.
  const navigated = useRef(false);
  const go = (to: () => void) => {
    navigated.current = true;
    close();
    to();
  };
  // A new entry for Tasks on that inbox: the page being left keeps its URL and state.
  const openInbox = (inbox: string) => go(() => useStore.getState().navigate("tasks", { query: { inbox } }));
  return (
    <Popover.Content
      align="end"
      aria-labelledby={headingId}
      className="w-[min(400px,92vw)] max-h-[480px] overflow-y-auto"
      onCloseAutoFocus={(e: Event) => {
        if (!navigated.current) return;
        navigated.current = false;
        e.preventDefault();
      }}
    >
      <Title type="h2" size="sm" id={headingId} className="pb-2 border-b border-border">
        Tasks waiting · {parts.triage + parts.blocked}
      </Title>
      {questions.forMe > 0 && (
        <QuestionsForYou
          questions={questions}
          onOpen={(q) => go(() => openQuestion(q.namespace, q.inbox, q.task_id))}
        />
      )}
      {inboxes.length === 0 && questions.forMe === 0 && (
        <div className="py-6 text-sm text-text-muted text-center">
          Nothing waits for you.
          <div className="text-xs text-text-muted mt-1.5">
            Questions agents ask you, and review items in triage and blocked tasks in the inboxes of{" "}
            <span className="font-mono">{ns}</span>, show up here.
          </div>
          <Button
            type="secondary"
            htmlType="button"
            className="mt-3"
            onClick={() => {
              close();
              useStore.getState().setView("tasks");
            }}
          >
            Open tasks
          </Button>
        </div>
      )}
      {inboxes.map((a) => (
        <button
          type="button"
          key={a.inbox}
          onClick={() => openInbox(a.inbox)}
          className="text-left -mx-2 w-[calc(100%+1rem)] px-2 py-2.5 rounded-sm hover:bg-surface-2 flex items-start gap-3 transition-colors"
        >
          <Icon name="email" size="xs" aria-hidden="true" className="mt-1" />
          <div className="flex-1 min-w-0">
            <div className="text-sm font-medium font-mono break-all">{a.inbox}</div>
            <div className="text-xs text-text-muted mt-0.5">
              {[
                a.triage > 0 ? `${a.triage} in triage` : "",
                a.blockedHuman > 0 ? `${a.blockedHuman} blocked on a person` : "",
                a.blockedOther > 0 ? `${a.blockedOther} blocked on a sender or external event` : "",
                a.oldest ? `oldest ${relativeTime(a.oldest)}` : "",
              ]
                .filter(Boolean)
                .join(" · ")}
            </div>
          </div>
          <span className="text-xs text-text-muted mt-1 shrink-0 inline-flex items-center gap-1">
            Open <Icon name="arrow-right" size="xs" aria-hidden="true" />
          </span>
        </button>
      ))}
    </Popover.Content>
  );
}
