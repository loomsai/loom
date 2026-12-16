import { afterEach, describe, expect, it } from "vitest";
import type { QuestionCountRow, TaskListRow } from "../api/tasks";
import { repositoryText } from "../test/opNames";
import {
  mergeQuestionReads,
  notReusedNote,
  openQuestion,
  questionBrief,
  questionCounts,
  questionState,
  reuseNote,
} from "./questions";
import { questionFor } from "./runWords";
import { useStore } from "./state";

// The answer notes are the fixture's sentences, which the CLI prints too (null in a
// frontend-only checkout, which has no tests tree).
const text = await repositoryText("tests/fixtures", "run_words.json");
const notes = text === null ? null : (JSON.parse(text).answer_notes as Record<string, string>);

const BRIEF = {
  v: 1,
  question: "Round per line or per total?",
  context: "Invoices sum their lines.",
  options: [
    { id: "line", label: "Round each line", why: "Matches the PDF" },
    { id: "total", label: "Round the total" },
  ],
  recommended: "total",
  recommended_reason: "Fewer cents lost",
  links: { files: ["billing/models.py"], pr_number: 812, urls: ["https://example.com/x"] },
  run_id: "cc-1",
  run_namespace: "team",
  addressed_to: "human:me@example.com",
  asked_via: "mcp",
};

describe("questionBrief", () => {
  it("reads a version 1 brief", () => {
    expect(questionBrief(BRIEF)).toEqual({
      question: "Round per line or per total?",
      context: "Invoices sum their lines.",
      options: [
        { id: "line", label: "Round each line", why: "Matches the PDF" },
        { id: "total", label: "Round the total", why: "" },
      ],
      recommended: "total",
      recommendedReason: "Fewer cents lost",
      links: { files: ["billing/models.py"], prNumber: 812, urls: ["https://example.com/x"] },
      runId: "cc-1",
      runNamespace: "team",
      addressedTo: "human:me@example.com",
      askedVia: "mcp",
    });
  });

  it("refuses another version, fewer than two options and repeated ids", () => {
    expect(questionBrief({ ...BRIEF, v: 2 })).toBeNull();
    expect(questionBrief({ ...BRIEF, v: undefined })).toBeNull();
    expect(questionBrief({ ...BRIEF, options: [BRIEF.options[0]] })).toBeNull();
    expect(questionBrief({ ...BRIEF, options: [BRIEF.options[0], { ...BRIEF.options[1], id: "line" }] })).toBeNull();
    expect(questionBrief({ ...BRIEF, options: [BRIEF.options[0], { label: "no id" }] })).toBeNull();
    expect(questionBrief(null)).toBeNull();
  });
});

describe("whom a question is for", () => {
  it("names the viewer, another person or anyone", () => {
    expect(questionFor("human:me@example.com", "me@example.com")).toBe("For you");
    expect(questionFor("human:maya@example.com", "me@example.com")).toBe("For maya@example.com");
    expect(questionFor("", "me@example.com")).toBe("For anyone");
  });
});

describe("the answer notes", () => {
  it.skipIf(notes === null)("say when an answer settles later questions, in the fixture's words", () => {
    const final = ` ${notes?.final}`;
    expect(reuseNote("", "me@example.com")).toBe(notes?.anyone + final);
    expect(reuseNote("human:me@example.com", "me@example.com")).toBe(notes?.you + final);
    expect(reuseNote("human:maya", "me@example.com")).toBeNull();
    expect(notReusedNote("human:maya")).toBe(notes?.other.replace("<person>", "maya") + final);
  });
});

describe("questionState", () => {
  const NOW = Date.parse("2026-09-21T12:00:00Z");
  it("reads each task status as the question's", () => {
    expect(questionState({ status: "blocked", deadline: null }, NOW)).toBe("open");
    expect(questionState({ status: "blocked", deadline: "2026-09-21T11:00:00Z" }, NOW)).toBe("expired");
    expect(questionState({ status: "blocked", deadline: "2026-09-21T13:00:00Z" }, NOW)).toBe("open");
    expect(questionState({ status: "done", deadline: null, outcome: { choice: "a" } }, NOW)).toBe("answered");
    expect(questionState({ status: "done", deadline: null, outcome: { settled_by_precedent: true } }, NOW)).toBe(
      "settled_by_precedent",
    );
    for (const status of ["cancelled", "wont_do", "failed"] as const)
      expect(questionState({ status, deadline: null }, NOW)).toBe("dismissed");
  });
});

describe("mergeQuestionReads", () => {
  const row = (task_id: string, status: TaskListRow["status"]) => ({ task_id, status }) as TaskListRow;
  it("keeps one row per id, the closed version", () => {
    const merged = mergeQuestionReads([row("a", "blocked"), row("b", "blocked")], [row("b", "done"), row("c", "done")]);
    expect(merged.map((r) => [r.task_id, r.status])).toEqual([
      ["a", "blocked"],
      ["b", "done"],
      ["c", "done"],
    ]);
  });
});

describe("openQuestion", () => {
  afterEach(() => useStore.setState({ identity: null, view: "memories", arriveFocus: null }));

  it("switches namespace first, then opens the question with its panel to focus", () => {
    useStore.setState({ identity: { org: "dev", namespace: "bench", agent: "loom-ui" }, view: "memories" });
    openQuestion("factory", "questions-factory", "q-1", "run cc-1");
    const s = useStore.getState();
    expect(s.identity?.namespace).toBe("factory");
    expect(s.view).toBe("tasks");
    expect(s.arriveFocus).toBe("task-panel:q-1");
    const q = new URLSearchParams(window.location.search);
    expect([q.get("namespace"), q.get("inbox"), q.get("task")]).toEqual(["factory", "questions-factory", "q-1"]);
  });
});

describe("questionCounts", () => {
  const row = (over: Partial<QuestionCountRow>): QuestionCountRow => ({
    namespace: "team",
    inbox: "questions-team",
    for_me: true,
    n: 1,
    oldest: "2026-09-20T00:00:00",
    ...over,
  });

  it("sums each inbox's two for_me rows, for you and in all", () => {
    const q = questionCounts([
      row({ n: 2, oldest: "2026-09-20T05:00:00" }),
      row({ for_me: false, n: 3, oldest: "2026-09-19T00:00:00" }),
      row({ namespace: "factory", inbox: "questions-factory", n: 1, oldest: "2026-09-18T00:00:00" }),
      row({ namespace: "other", inbox: "questions-other", for_me: false, n: 4, oldest: "2026-09-10T00:00:00" }),
    ]);
    expect(q.forMe).toBe(3);
    expect(q.all).toBe(10);
    // The oldest for you, never the oldest of another person's.
    expect(q.oldestForMe).toBe("2026-09-18T00:00:00");
    expect(q.inboxes).toEqual([
      { namespace: "factory", inbox: "questions-factory", forMe: 1, all: 1, oldestForMe: "2026-09-18T00:00:00" },
      { namespace: "team", inbox: "questions-team", forMe: 2, all: 5, oldestForMe: "2026-09-20T05:00:00" },
      { namespace: "other", inbox: "questions-other", forMe: 0, all: 4, oldestForMe: null },
    ]);
  });

  it("counts nothing from no rows", () => {
    expect(questionCounts([])).toEqual({ forMe: 0, all: 0, oldestForMe: null, inboxes: [] });
  });
});
