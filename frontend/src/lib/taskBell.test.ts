import { describe, expect, it } from "vitest";
import type { InboxCount, QuestionCountRow } from "../api/tasks";
import { bellLabel, bellParts, questionsForMe } from "./taskBell";
import { attentionByInbox } from "./taskBellList";

const counts: InboxCount[] = [
  { inbox: "a", status: "triage", blocked_on: "", n: 2, oldest: "2026-09-20T01:00:00" },
  { inbox: "a", status: "todo", blocked_on: "", n: 9, oldest: "2026-09-20T02:00:00" },
  { inbox: "b", status: "blocked", blocked_on: "human", n: 1, oldest: "2026-09-19T00:00:00" },
  { inbox: "b", status: "blocked", blocked_on: "sender", n: 4, oldest: "2026-09-18T00:00:00" },
  { inbox: "c", status: "done", blocked_on: "", n: 40, oldest: null },
  { inbox: "d", status: "blocked", blocked_on: "external", n: 2, oldest: "2026-09-17T00:00:00" },
  // Questions are blocked on a person too, split by for_me: the questions part counts them.
  {
    inbox: "questions-team",
    status: "blocked",
    blocked_on: "human",
    for_me: true,
    n: 3,
    oldest: "2026-09-16T00:00:00",
  },
  { inbox: "questions-team", status: "blocked", blocked_on: "human", for_me: false, n: 1, oldest: null },
];

describe("the bell's task parts", () => {
  it("count triage and blocked-on-a-person, never the queue, the finished, a block on the sender or a question", () => {
    expect(bellParts(counts)).toEqual({ triage: 2, blocked: 1 });
    expect(bellParts([])).toEqual({ triage: 0, blocked: 0 });
  });

  it("list the inboxes with something waiting on a person, splitting the blocks, and no question inbox", () => {
    expect(attentionByInbox(counts)).toEqual([
      { inbox: "a", triage: 2, blockedHuman: 0, blockedOther: 0, oldest: "2026-09-20T01:00:00" },
      { inbox: "b", triage: 0, blockedHuman: 1, blockedOther: 4, oldest: "2026-09-19T00:00:00" },
    ]);
  });
});

describe("questionsForMe", () => {
  it("sums the rows for the caller, never another person's", () => {
    const row = (namespace: string, forMe: boolean, n: number): QuestionCountRow => ({
      namespace,
      inbox: `questions-${namespace}`,
      for_me: forMe,
      n,
      oldest: "2026-09-20T00:00:00",
    });
    expect(questionsForMe([row("team", true, 2), row("team", false, 3), row("factory", true, 1)])).toBe(3);
    expect(questionsForMe([])).toBe(0);
  });
});

describe("bellLabel", () => {
  it("names each part there is, singular or plural", () => {
    expect(bellLabel({ triage: 0, blocked: 1 }, 1)).toBe("1 question for you, 1 task blocked on a person");
    expect(bellLabel({ triage: 2, blocked: 3 }, 2)).toBe(
      "2 questions for you, 2 tasks in triage, 3 tasks blocked on a person",
    );
    expect(bellLabel({ triage: 1, blocked: 0 }, 0)).toBe("1 task in triage");
  });

  it("reads as the bell's name with nothing waiting", () => {
    expect(bellLabel({ triage: 0, blocked: 0 }, 0)).toBe("Tasks waiting for a person");
  });
});
