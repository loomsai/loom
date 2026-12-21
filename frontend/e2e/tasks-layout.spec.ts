import { expect, test } from "@playwright/test";
import { dockAssistant, installApi, TASK_INBOX } from "./fixtures";

// A task row beside the open detail panel, at the widths where the two share the page:
// the title keeps its room and no two parts of the row overlap.

for (const [width, docked] of [
  [1280, false],
  [1400, false],
  [1440, false],
  // The assistant docked at the push minimum too: the page keeps 640 px.
  [1280, true],
] as const) {
  test(`at ${width} px${docked ? " with the assistant docked, the detail a sheet over the list," : ", the detail beside the list,"} a task row keeps its title and no two parts overlap`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    if (docked) await dockAssistant(page);
    await page.goto("/tasks");
    await page.getByRole("row", { name: /^Task 1/ }).click();
    // Beside the docked assistant the page is too narrow for the column: the panel is a sheet.
    if (docked) await expect(page.locator(".tq-panel[data-sheet]")).toBeVisible();
    else await expect(page.getByRole("complementary", { name: "Task detail" })).toBeVisible();
    const problems = await page.evaluate(() => {
      const out: string[] = [];
      const box = (e: Element) => e.getBoundingClientRect();
      const hits = (a: DOMRect, b: DOMRect) =>
        a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1;
      for (const row of document.querySelectorAll(".tq-row")) {
        const title = row.querySelector(".title");
        if (!title || box(title).width < 40)
          out.push(`${row.getAttribute("aria-label")}: title ${box(title!).width}px`);
        // The priority, the title, each piece of the meta (Accept, assignee, age, menu) and the
        // second line (the kind, the state's line).
        const parts = [...row.querySelectorAll(".tq-pri, .title, .tq-meta > *, .tq-sub > *")].filter(
          (e) => box(e).width > 0,
        );
        for (let i = 0; i < parts.length; i++)
          for (let j = i + 1; j < parts.length; j++)
            if (!parts[i].contains(parts[j]) && hits(box(parts[i]), box(parts[j])))
              out.push(`${row.getAttribute("aria-label")}: ${parts[i].className} over ${parts[j].className}`);
      }
      // A group's name stays on one line.
      for (const name of document.querySelectorAll("[id^='tq-group-']"))
        if (box(name).height > 24) out.push(`group ${name.textContent} wraps`);
      return out;
    });
    expect(problems).toEqual([]);
  });
}

// An inbox's counts in the 208 px rail, with tasks in every open group: the count goes under
// the name, which keeps its whole width, and nothing leaves the rail.
test("an inbox with tasks in all four open groups keeps its name whole in the rail", async ({ page }) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await installApi(page);
  const row = (status: string, n: number, blocked_on = "") => ({
    inbox: TASK_INBOX,
    status,
    blocked_on,
    for_me: true,
    n,
    oldest: "2026-09-20T01:00:00",
  });
  await page.route("**/v1/task.counts", (route) =>
    route.fulfill({
      json: { counts: [row("triage", 1), row("todo", 3), row("in_progress", 2), row("blocked", 1, "human")] },
    }),
  );
  await page.goto("/tasks");
  const rail = page.getByRole("navigation", { name: "Inboxes" });
  const inbox = rail.getByRole("button", {
    name: new RegExp(`^${TASK_INBOX}\\s*1 in triage · 3 to do · 2 running · 1 waiting$`),
  });
  await expect(inbox).toBeVisible();
  const problems = await inbox.evaluate((button) => {
    const out: string[] = [];
    const name = button.querySelector<HTMLElement>(".nm")!;
    const count = button.querySelector<HTMLElement>(".cnt")!;
    if (name.scrollWidth > name.clientWidth) out.push(`name cut to ${name.clientWidth}px of ${name.scrollWidth}px`);
    const outer = button.getBoundingClientRect();
    for (const part of [name, count]) {
      const box = part.getBoundingClientRect();
      if (box.right > outer.right + 1 || box.left < outer.left - 1) out.push(`.${part.className} leaves the inbox`);
    }
    return out;
  });
  expect(problems).toEqual([]);
});
