import { expect, type Page, test } from "@playwright/test";
import { installApi, type InstallOptions, knowledgeSourcesFixture, mineAs, NAMESPACE } from "./fixtures";

const SOURCE = "design-docs";
const ITEM = "issue://example/app/7";
const PERSON = "bob@example.com";

/** Library → Sources, then a source's details, answered from the sources fixture. */
async function openDetails(page: Page, options: InstallOptions) {
  const sources = knowledgeSourcesFixture();
  const calls = await installApi(page, { knowledgeRows: 4, knowledgeSources: sources, ...options });
  await page.route("**/v1/knowledge.source.inspect", (route) =>
    route.fulfill({ json: { ...sources[0], documents: [] } }),
  );
  await page.goto("/library?sources=open");
  await page.getByRole("button", { name: SOURCE, exact: true }).click();
  const dialog = page.getByRole("dialog", { name: SOURCE });
  await expect(dialog.getByRole("heading", { name: "Overview", exact: true })).toBeVisible();
  return { calls, dialog };
}

// A namespace admin asks, in a source's Access section, why a person cannot read an item:
// one call with the place, the item and the person, and the answer's codes in its order,
// each with its sentence. An edit clears the answer.
test("Explain access answers with the reason codes of the item and the person", async ({ page }) => {
  const { calls, dialog } = await openDetails(page, {
    accessExplain: { reads: false, codes: ["namespace_grant", "not_listed"] },
  });
  const explain = dialog.getByRole("form", { name: "Explain access" });
  const before = page.url();
  await explain.getByLabel("Item").fill(ITEM);
  await explain.getByLabel("Person").fill(PERSON);
  await explain.getByRole("button", { name: "Explain", exact: true }).click();

  await expect(dialog.getByText("Cannot read", { exact: true })).toBeVisible();
  await expect(dialog.getByText(`For ${PERSON} on ${ITEM}`)).toBeVisible();
  const reasons = dialog.getByRole("list", { name: "Reasons" }).getByRole("listitem");
  await expect(reasons.locator("code")).toHaveText(["namespace_grant", "not_listed"]);
  await expect(reasons.nth(1)).toContainText("No entry of a copy's access list names the person");
  expect(calls.explain).toEqual([
    { consumer: "loom-ui", org: "dev", namespace: NAMESPACE, item: ITEM, principal: PERSON },
  ]);
  expect(page.url()).toBe(before);

  await explain.getByLabel("Person").fill("ana@example.com");
  await expect(dialog.getByRole("list", { name: "Reasons" })).toHaveCount(0);
  expect(calls.explain).toHaveLength(1);
});

// A server a release behind answers 404 for the op: the panel says it does not explain
// access yet, and shows no answer.
test("Explain access against a server that does not serve it says so and shows no answer", async ({ page }) => {
  const { dialog } = await openDetails(page, { absentOps: ["knowledge.access.explain"] });
  const explain = dialog.getByRole("form", { name: "Explain access" });
  await explain.getByLabel("Item").fill(ITEM);
  await explain.getByLabel("Person").fill(PERSON);
  await explain.getByRole("button", { name: "Explain", exact: true }).click();
  await expect(dialog.getByText("This server does not explain access yet. Try again after the upgrade.")).toBeVisible();
  await expect(dialog.getByText(/^(Can|Cannot) read$/)).toHaveCount(0);
  await expect(dialog.getByRole("list", { name: "Reasons" })).toHaveCount(0);
});

// A viewer of the place sees no Access section, so no Explain access.
test("a viewer's source details offer no Explain access", async ({ page }) => {
  const { calls, dialog } = await openDetails(page, { viewer: true, mine: mineAs("viewer") });
  await expect(dialog.getByRole("heading", { name: "Explain access" })).toHaveCount(0);
  await expect(dialog.getByRole("heading", { name: "Access", exact: true })).toHaveCount(0);
  expect(calls.explain).toEqual([]);
});
