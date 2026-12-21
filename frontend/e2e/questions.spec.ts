import { expect, test, type Page } from "@playwright/test";
import { installApi, NAMESPACE, TASK_INBOX } from "./fixtures";
import { violations } from "./axe";
import { installCoordination, questionTask, type QuestionSeed } from "./coordination";

// A person answers the questions agents ask from the Tasks page: the questions tile and the
// header bell count the ones for them across the namespaces they read, the bell opens one in
// its namespace, the dialog answers it with the recommendation or another option, and a
// question that is not theirs is under "All questions in this inbox" only.

const FACTORY = "factory";
const INBOX = `questions-${FACTORY}`;
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString().replace(/\.\d+Z$/, "");

// One task of the selected namespace blocked on a person: the bell's other part.
const BLOCKED = [{ inbox: "bench-bot", status: "blocked", blocked_on: "human", n: 1, oldest: "2026-09-20T01:00:00" }];

const memberRow = (namespace: string) => ({
  namespace,
  role: "admin",
  status: "active",
  visibility: "private",
  kind: "memory",
  description: "",
  joined_at: "2026-01-01T00:00:00Z",
  is_new: false,
});

function seeds(): QuestionSeed[] {
  return [
    { namespace: FACTORY, task: questionTask("q-older", INBOX, ago(40), { origin: "https://example.com/issues/7" }) },
    { namespace: FACTORY, task: questionTask("q-newer", INBOX, ago(10)) },
    {
      namespace: FACTORY,
      task: questionTask("q-maya", INBOX, ago(20), {}, { addressed_to: "human:maya@example.com" }),
    },
    // Asked after the older one and closed: the closed read returns the 50 most recently asked.
    ...Array.from({ length: 60 }, (_, i) => ({
      namespace: FACTORY,
      task: questionTask(`c-${i}`, INBOX, ago(30 - i * 0.25), { status: "done" }),
    })),
  ];
}

async function open(page: Page, width = 1400, height = 900) {
  await page.setViewportSize({ width, height });
  await installApi(page, { mine: [memberRow(NAMESPACE), memberRow(FACTORY)] });
  const calls = await installCoordination(page, { questions: seeds(), taskCounts: BLOCKED });
  await page.goto("/tasks");
  return calls;
}

test("the tile and the bell count the questions for the viewer, and the bell opens the older one in its namespace", async ({
  page,
}) => {
  await open(page);
  const tile = page.getByRole("button", { name: /^Questions for you: 2, oldest 40m ago, 3 in all$/ });
  await expect(tile).toBeVisible();
  const bell = page.getByRole("button", { name: "2 questions for you, 1 task blocked on a person" });
  await expect(bell).toBeVisible();
  expect(await violations(page)).toEqual([]);
  await bell.click();
  await expect(page.getByText("Questions for you · 2")).toBeVisible();
  await page.getByRole("button", { name: /Question q-older/ }).click();
  await expect(page).toHaveURL(new RegExp(`namespace=${FACTORY}.*inbox=${INBOX}.*task=q-older`));
  const panel = page.locator(".tq-panel");
  await expect(panel.getByRole("heading", { name: "Question q-older" })).toBeFocused();
  // The asking agent's origin opens in a new tab.
  await expect(panel.getByRole("link", { name: "https://example.com/issues/7 (opens in a new tab)" })).toHaveAttribute(
    "target",
    "_blank",
  );
  // A teammate's question is under All questions only.
  const scope = page.getByRole("group", { name: "Which questions" });
  await expect(page.getByRole("row", { name: "Question q-maya" })).toHaveCount(0);
  await scope.getByRole("button", { name: "All questions in this inbox" }).click();
  const maya = page.getByRole("row", { name: "Question q-maya" });
  await expect(maya).toBeVisible();
  await expect(maya.getByText("For maya@example.com")).toBeVisible();
});

test("the dialog accepts the recommendation, the row stays as Answered, and the next question opens from the bell", async ({
  page,
}) => {
  const calls = await open(page);
  await page.getByRole("button", { name: /^2 questions for you/ }).click();
  await page.getByRole("button", { name: /Question q-older/ }).click();
  const panel = page.locator(".tq-panel");
  await panel.getByRole("button", { name: "Answer" }).click();
  const dialog = page.getByRole("dialog", { name: "Answer a question" });
  await expect(dialog.getByText("Which retry policy should q-older use?")).toBeVisible();
  await expect(dialog.getByRole("radio", { name: "Three tries (recommended)" })).toBeChecked();
  expect(await violations(page)).toEqual([]);
  await dialog.getByRole("button", { name: "Accept recommendation" }).click();
  await expect(dialog).toHaveCount(0);
  expect(calls["question.answer"]?.[0]).toMatchObject({ question_id: "q-older", choice: "recommended" });
  // 60 questions asked after it are closed: the page keeps the row it just closed.
  await page
    .getByRole("rowgroup", { name: /^Closed/ })
    .getByRole("button", { name: /^Closed/ })
    .click();
  const answered = page.getByRole("rowgroup", { name: /^Closed/ }).getByRole("row", { name: "Question q-older" });
  await expect(answered).toBeVisible();
  await expect(answered.getByText(/Answered/)).toBeVisible();
  // With that panel still open, the bell opens the other question, with no reload.
  await page.getByRole("button", { name: /^1 question for you/ }).click();
  await page
    .getByRole("dialog", { name: /^Tasks waiting/ })
    .getByRole("button", { name: /Question q-newer/ })
    .click();
  await expect(panel.getByRole("heading", { name: "Question q-newer" })).toBeVisible();
  // Dismiss closes it with task.cancel, never an answer.
  await panel.getByRole("button", { name: "Dismiss…" }).click();
  const dismiss = page.getByRole("dialog", { name: "Dismiss question" });
  await dismiss.getByLabel(/Reason/).fill("Not ours to decide");
  await dismiss.getByRole("button", { name: "Dismiss" }).click();
  await expect(dismiss).toHaveCount(0);
  expect(calls["task.cancel"]?.[0]).toMatchObject({ task_id: "q-newer", reason: "Not ours to decide" });
  expect(calls["question.answer"]).toHaveLength(1);
  // The list shows the oldest 20 rows first. The newer question is below them.
  const closed = page.getByRole("rowgroup", { name: /^Closed/ });
  await closed.getByRole("button", { name: /^Show all \d+$/ }).click();
  const dismissed = closed.getByRole("row", { name: "Question q-newer" });
  await expect(dismissed.getByText(/Dismissed/)).toBeVisible();
});

test("a namespace's first question, asked while the page is open, opens from the bell and joins the inbox picker", async ({
  page,
}) => {
  await page.clock.install();
  await page.setViewportSize({ width: 1400, height: 900 });
  await installApi(page, { mine: [memberRow(NAMESPACE)] });
  // Mutable: the route answers from what the array holds at each call.
  const questions: QuestionSeed[] = [];
  await installCoordination(page, { questions });
  await page.goto(`/tasks?inbox=${TASK_INBOX}&task=00000000-0000-4000-8000-000000000001`);
  const panel = page.locator(".tq-panel");
  await expect(panel.getByRole("heading", { name: /^Task 1:/ })).toBeVisible();
  // An agent asks the namespace's first question: the server registers its inbox.
  const inbox = `questions-${NAMESPACE}`;
  questions.push({ namespace: NAMESPACE, task: questionTask("q-first", inbox, ago(1)) });
  await page.clock.runFor(60_000);
  await page.getByRole("button", { name: /^1 question for you/ }).click();
  await page
    .getByRole("dialog", { name: /^Tasks waiting/ })
    .getByRole("button", { name: /Question q-first/ })
    .click();
  await expect(panel.getByRole("heading", { name: "Question q-first" })).toBeFocused();
  await expect(
    page.getByRole("navigation", { name: "Inboxes" }).getByRole("button", { name: new RegExp(`^${inbox}`) }),
  ).toBeVisible();
});

test("on a phone the dialog fits the width", async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 375, height: 800 }, hasTouch: true });
  const page = await context.newPage();
  await installApi(page, { mine: [memberRow(NAMESPACE), memberRow(FACTORY)] });
  await installCoordination(page, { questions: seeds(), taskCounts: BLOCKED });
  await page.goto(`/tasks?namespace=${FACTORY}&inbox=${INBOX}&task=q-older`);
  const sheet = page.locator(".tq-panel");
  await sheet.getByRole("button", { name: "Answer" }).click();
  const dialog = page.getByRole("dialog", { name: "Answer a question" });
  await expect(dialog).toBeVisible();
  for (const el of [
    dialog.getByRole("radio", { name: "Three tries (recommended)" }),
    dialog.getByRole("radio", { name: "Other" }),
    dialog.getByRole("button", { name: "Accept recommendation" }),
    dialog.getByRole("button", { name: "Cancel" }),
  ]) {
    const box = await el.boundingBox();
    expect(box).not.toBeNull();
    if (box) expect(box.x + box.width).toBeLessThanOrEqual(375);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= 375)).toBe(true);
  await context.close();
});
