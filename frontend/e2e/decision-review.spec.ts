import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { decisionReviewed, installApi, meetingDecision, posted, queuePage, queueRow } from "./fixtures";

// A person reviews a decision mined from a meeting, against a mocked API. In the memory
// drawer a participant confirms it: Confirm takes Verify's place, sends the hash of the text
// the drawer shows, and the toast's Undo withdraws the confirmation. A writer edits and
// confirms it, or marks it wrong and undoes the mark. On the review queue's Meetings and
// chat tab a confirmed decision leaves the list, and one marked wrong moves to the Marked
// wrong view, where Reopen takes it back.

const KEY = "decision:redis";
const OPEN = `/memories?memory=${encodeURIComponent(KEY)}`;

test("a participant confirms a meeting decision as written, and Undo withdraws it", async ({ page }) => {
  await installApi(page);
  const reviews: Record<string, unknown>[] = [];
  let decision = meetingDecision(KEY);
  await page.route("**/v1/memory.get", (r) => r.fulfill({ json: decision }));
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    const answer = decisionReviewed(decision, call);
    decision = meetingDecision(KEY, {
      confirmation: answer.confirmation,
      review_actions: call.action === "confirm" ? ["withdraw"] : ["confirm"],
      caller_review: call.action === "confirm" ? "confirm" : "",
    });
    return r.fulfill({ json: answer });
  });
  await page.goto(OPEN);
  const drawer = page.getByRole("dialog", { name: KEY });
  const confirm = drawer.getByRole("button", { name: "Confirm" });
  await expect(confirm).toBeVisible();
  await drawer.getByRole("button", { name: "More actions" }).click();
  await expect(page.getByRole("menuitem", { name: "Verify" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  expect(await violations(page)).toEqual([]);

  await confirm.click();
  const toast = page.locator("[data-toast-viewport] [data-toast-kind]").filter({
    hasText: "Confirmed. Shown as confirmed by you (participant).",
  });
  await expect(toast).toBeVisible();
  expect(reviews[0]).toMatchObject({
    memory_id: decision.memory_id,
    action: "confirm",
    if_match_sha256: meetingDecision(KEY).content_sha256,
  });
  await expect(drawer.getByRole("button", { name: "Withdraw my confirmation" })).toBeVisible();

  await toast.getByRole("button", { name: "Undo" }).click();
  await expect(
    page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Confirmation withdrawn." }),
  ).toBeVisible();
  expect(reviews[1]).toMatchObject({ memory_id: decision.memory_id, action: "withdraw" });
  expect(reviews[1]).not.toHaveProperty("if_match_sha256");
  await expect(drawer.getByRole("button", { name: "Confirm" })).toBeVisible();
});

test("a writer edits and confirms a meeting decision, sending only the field changed", async ({ page }) => {
  await installApi(page);
  const reviews: Record<string, unknown>[] = [];
  let decision = meetingDecision(KEY, { review_actions: ["confirm", "correct", "reject"] });
  await page.route("**/v1/memory.get", (r) => r.fulfill({ json: decision }));
  await page.route("**/v1/memory.chain", (r) =>
    r.fulfill({
      json: {
        seed_decision: {
          memory_key: KEY,
          scenario: "Session cache",
          outcome: "Drop the Redis session cache",
          reasoning: "One cache is enough",
          alternatives: ["Keep both"],
          decision_maker: "",
          made_at: "2026-12-01T10:00:00Z",
        },
        nodes: [],
        edges: [],
      },
    }),
  );
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    const answer = {
      ...decisionReviewed(decision, { action: "confirm" }),
      content_sha256: "d".repeat(64),
    };
    decision = meetingDecision(KEY, { review_actions: ["withdraw"], caller_review: "correct" });
    return r.fulfill({ json: answer });
  });
  await page.goto(OPEN);
  const drawer = page.getByRole("dialog", { name: KEY });
  await expect(drawer.getByRole("button", { name: "Edit", exact: true })).toHaveCount(0);
  await drawer.getByRole("button", { name: "Edit and confirm…" }).click();
  const editor = page.getByRole("dialog", { name: "Edit and confirm" });
  const outcome = editor.getByLabel("Outcome");
  await expect(outcome).toHaveValue("Drop the Redis session cache");
  await outcome.fill("Keep the in-process cache at 80 MB");
  await editor.getByRole("button", { name: "Save and confirm" }).click();
  const edited = page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Edited and confirmed." });
  await expect(edited).toBeVisible();
  // No Undo: a withdraw takes back the confirmation, never the edit.
  await expect(edited.getByRole("button", { name: "Undo" })).toHaveCount(0);
  expect(reviews[0]).toMatchObject({
    action: "correct",
    if_match_sha256: meetingDecision(KEY).content_sha256,
    fields: { outcome: "Keep the in-process cache at 80 MB" },
  });
  await expect(drawer.getByRole("button", { name: "Withdraw my confirmation (your edit stays)" })).toBeVisible();
});

test("a writer marks a meeting decision wrong, and Undo reopens it", async ({ page }) => {
  await installApi(page);
  const reviews: Record<string, unknown>[] = [];
  const marked = {
    state: "unconfirmed",
    by: [],
    process_checked: false,
    stale_review: false,
    needs_evidence: false,
    marked_wrong: { actor: "human:e2e@example.com", at: "2026-12-14 08:00:00" },
  };
  let decision = meetingDecision(KEY, { review_actions: ["confirm", "correct", "reject"] });
  await page.route("**/v1/memory.get", (r) => r.fulfill({ json: decision }));
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    const reject = call.action === "reject";
    const answer = {
      ...decisionReviewed(decision, { action: "withdraw" }),
      status: reject ? "rejected" : "active",
      reopened: !reject,
    };
    decision = reject
      ? meetingDecision(KEY, {
          status: "rejected",
          confirmation: marked,
          review_actions: ["withdraw"],
          caller_review: "reject",
        })
      : meetingDecision(KEY, { review_actions: ["confirm", "correct", "reject"] });
    return r.fulfill({ json: answer });
  });
  await page.goto(OPEN);
  const drawer = page.getByRole("dialog", { name: KEY });
  await drawer.getByRole("button", { name: "Mark as wrong…" }).click();
  const dialog = page.getByRole("dialog", { name: "Mark as wrong" });
  await expect(dialog).toContainText("Loom will not mine it again from this quote in this transcript");
  await dialog.getByLabel(/Reason/).fill("Not decided in this meeting");
  await dialog.getByRole("button", { name: "Mark as wrong", exact: true }).click();
  const toast = page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Marked as wrong." });
  await expect(toast).toBeVisible();
  expect(reviews[0]).toMatchObject({ action: "reject", reason: "Not decided in this meeting" });
  await expect(drawer.getByText("Marked wrong", { exact: true })).toBeVisible();
  await expect(drawer.getByRole("button", { name: "Reopen" })).toBeVisible();

  await toast.getByRole("button", { name: "Undo" }).click();
  await expect(
    page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Decision reopened." }),
  ).toBeVisible();
  expect(reviews[1]).toMatchObject({ action: "withdraw" });
  await expect(drawer.getByRole("button", { name: "Mark as wrong…" })).toBeVisible();
});

test("the Meetings and chat tab lists a waiting decision with its marks, and Confirm takes it off", async ({
  page,
}) => {
  await installApi(page);
  const reads: Record<string, unknown>[] = [];
  const reviews: Record<string, unknown>[] = [];
  const row = queueRow("decision-rollout");
  await page.route("**/v1/decision.review_queue", (r) => {
    reads.push(posted(r));
    return r.fulfill({ json: queuePage(reviews.length ? [] : [row]) });
  });
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    return r.fulfill({ json: decisionReviewed(row, call) });
  });
  // The Review queue's counts: the tab counts what namespace.worklist counts.
  await page.route("**/v1/namespace.worklist", (r) =>
    r.fulfill({
      json: { kinds: [{ kind: "discussion_decision", total: reviews.length ? 0 : 1, settle_role: "writer" }] },
    }),
  );
  await page.goto("/admin/review_queue?tab=meetings_chat");
  const tab = page.getByRole("tab", { name: /Meetings and chat/ });
  await expect(tab).toHaveAttribute("aria-selected", "true");
  await expect(tab).toContainText("1");
  const item = page.getByRole("listitem").filter({ hasText: "Roll out payments in Rusk at 18%" });
  const flag = item.getByRole("button", { name: "18% · number" });
  await expect(flag).toHaveAccessibleDescription("18% (check flag: number)");
  const span = await flag.getAttribute("aria-describedby");
  await expect(item.locator(`blockquote [id="${span}"] mark`)).toHaveText(/18%/);
  await expect(item.getByText("Ana Ruiz: Where do we start?")).toBeVisible();
  await expect(item.getByText("Cy: Agreed.")).toBeVisible();
  // The caller took part in the waiting decision's meeting, so the list opens on their own
  // conversations, in the server's default window.
  expect(reads.at(-1)).toMatchObject({ namespace: "bench", participant_mine: true });
  expect(reads.at(-1)).not.toHaveProperty("window_days");
  expect(await violations(page)).toEqual([]);

  await item.getByRole("button", { name: "Confirm" }).click();
  const dialog = page.getByRole("dialog", { name: "Confirm" });
  await expect(dialog).toContainText("Confirming marks 1 check flag as checked: 18% · number.");
  expect(reviews).toHaveLength(0);
  await dialog.getByRole("button", { name: "Confirm" }).click();
  await expect(page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Confirmed." })).toBeVisible();
  expect(reviews[0]).toMatchObject({
    memory_id: "m-decision-rollout",
    action: "confirm",
    if_match_sha256: row.content_sha256,
  });
  await expect(page.getByText("Nothing from conversations you were in.")).toBeVisible();
});

test("a writer marks a waiting decision wrong, finds it under Marked wrong, and Reopen takes it back", async ({
  page,
}) => {
  await installApi(page);
  const reviews: Record<string, unknown>[] = [];
  let markedWrong = false;
  const waiting = queueRow("decision-rollout", { review_actions: ["confirm", "correct", "reject"] });
  const marked = queueRow("decision-rollout", {
    confirmation: {
      state: "unconfirmed",
      by: [],
      process_checked: false,
      stale_review: false,
      needs_evidence: false,
      marked_wrong: { actor: "human:e2e@example.com", at: "2026-12-14T08:00:00Z" },
    },
    review_actions: ["withdraw"],
    caller_review: "reject",
  });
  await page.route("**/v1/decision.review_queue", (r) => {
    const read = posted(r);
    const rows = read.marked_wrong ? (markedWrong ? [marked] : []) : markedWrong ? [] : [waiting];
    return r.fulfill({ json: queuePage(rows) });
  });
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    markedWrong = call.action === "reject";
    const answer = {
      ...decisionReviewed(waiting, { action: "withdraw" }),
      status: markedWrong ? "rejected" : "active",
      reopened: !markedWrong,
    };
    return r.fulfill({ json: answer });
  });
  const toast = (text: string) => page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: text });
  const row = () => page.getByRole("listitem").filter({ hasText: "Roll out payments in Rusk at 18%" });
  await page.goto("/admin/review_queue?tab=meetings_chat");
  await row().getByRole("button", { name: "Mark as wrong…" }).click();
  const dialog = page.getByRole("dialog", { name: "Mark as wrong" });
  await dialog.getByRole("button", { name: "Mark as wrong", exact: true }).click();
  await expect(toast("Marked as wrong.")).toBeVisible();
  expect(reviews[0]).toMatchObject({
    memory_id: "m-decision-rollout",
    action: "reject",
    if_match_sha256: waiting.content_sha256,
  });
  await expect(row()).toHaveCount(0);

  await page.getByRole("button", { name: "Marked wrong", exact: true }).click();
  await expect(row().getByText(/Marked wrong by e2e@example\.com/)).toBeVisible();
  await row().getByRole("button", { name: "Reopen" }).click();
  await expect(toast("Decision reopened.")).toBeVisible();
  expect(reviews[1]).toMatchObject({ memory_id: "m-decision-rollout", action: "withdraw" });
  await expect(page.getByText("No decision is marked wrong.")).toBeVisible();
});
