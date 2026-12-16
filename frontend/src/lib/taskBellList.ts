// What the bell's list shows per inbox. Apart from `lib/taskBell.ts`, which the shell
// carries: this loads with the list, on the bell's first open.
import type { InboxCount } from "../api/tasks";
import { isQuestionInbox, waitsOnPerson } from "./taskBell";

export interface InboxAttention {
  inbox: string;
  triage: number;
  /** Blocked on a person — in the badge. */
  blockedHuman: number;
  /** Blocked on the sender or an external event — listed, not counted. */
  blockedOther: number;
  oldest: string | null;
}

/** Per inbox, what the bell lists — inboxes with nothing waiting on a person are left out,
 *  even when they hold tasks blocked on a sender, and so are question inboxes, which the
 *  bell lists as questions. */
export function attentionByInbox(counts: readonly InboxCount[]): InboxAttention[] {
  const by = new Map<string, InboxAttention>();
  for (const c of counts) {
    if ((c.status !== "triage" && c.status !== "blocked") || isQuestionInbox(c.inbox)) continue;
    let a = by.get(c.inbox);
    if (!a) {
      a = { inbox: c.inbox, triage: 0, blockedHuman: 0, blockedOther: 0, oldest: null };
      by.set(c.inbox, a);
    }
    if (c.status === "triage") a.triage += c.n;
    else if (c.blocked_on === "human") a.blockedHuman += c.n;
    else a.blockedOther += c.n;
    if (waitsOnPerson(c) && c.oldest && (!a.oldest || c.oldest < a.oldest)) a.oldest = c.oldest;
  }
  return [...by.values()].filter((a) => a.triage + a.blockedHuman > 0).sort((x, y) => x.inbox.localeCompare(y.inbox));
}
