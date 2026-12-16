import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// The consent to a copy rule's schedule: the row's Schedule switch opens the rule's preview
// with the schedule's form under its rows.

test("the Schedule switch opens the preview with the schedule on, axe clean with and without the range message", async ({
  page,
}) => {
  await installApi(page);
  await page.goto("/copy-rules");
  await page.getByRole("switch", { name: "Run on a schedule: runbooks" }).click();
  const dialog = page.getByRole("dialog", { name: "Preview copy rule" });
  await expect(dialog.getByRole("table", { name: "Memories the rule selects" })).toBeVisible();
  // The form opens on a daily schedule.
  await expect(dialog.getByRole("checkbox", { name: "Run on a schedule" })).toBeChecked();
  const every = dialog.getByRole("group", { name: "Every" });
  const field = every.getByRole("spinbutton", { name: "Every" });
  await expect(field).toHaveValue("1");
  await expect(every.getByLabel("Hours or days")).toHaveText("days");
  expect(await violations(page)).toEqual([]);
  // The range message's colour is measured here: the unit tests run axe without contrast.
  await field.fill("31");
  await expect(every.getByText("Enter 1 hour to 30 days.")).toBeVisible();
  expect(await violations(page)).toEqual([]);
});
