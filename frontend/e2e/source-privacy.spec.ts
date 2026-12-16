import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { CODE_REPO, codeReposFixture, installApi, knowledgeSourcesFixture, routeSourceRetention } from "./fixtures";

const NAME = "weekly-planning";

// A namespace admin sets a Zoom source's retention from its row: the preview counts what
// goes, the name typed confirms it, the row shows the pending deletion, and the row's
// Cancel stops it.
test("Privacy and retention… sets a retention, and the row's Cancel stops its deletion", async ({ page }) => {
  const repos = codeReposFixture().map((repo) => ({
    ...repo,
    my_status: "member" as const,
    my_role: "admin" as const,
    docs_namespace: "code-clickhouse",
  }));
  await installApi(page, { codeRepos: repos, knowledgeSources: knowledgeSourcesFixture() });
  const sent = await routeSourceRetention(page, NAME);
  await page.goto("/repositories");
  const repo = page.getByRole("region", { name: CODE_REPO, exact: true });
  await repo.getByRole("button", { name: CODE_REPO, exact: true }).click();
  await expect(repo.getByText("No retention: kept until someone deletes them in Loom", { exact: true })).toBeVisible();

  await repo.getByRole("button", { name: `Actions for ${NAME}`, exact: true }).click();
  await page.getByRole("menuitem", { name: "Privacy and retention…", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Privacy and retention" });
  await dialog.getByRole("switch", { name: "Delete automatically" }).click();
  await dialog.getByRole("spinbutton").fill("30");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog.getByRole("heading", { name: `Apply retention to ${NAME}?` })).toBeFocused();
  await expect(dialog.getByText(/214 meeting transcripts are older than 30 days/)).toBeVisible();
  expect(await violations(page)).toEqual([]);
  const go = dialog.getByRole("button", { name: "Delete and save", exact: true });
  await expect(go).toBeDisabled();
  await dialog.getByRole("textbox", { name: `Type ${NAME} to confirm` }).fill(NAME);
  await go.click();
  await expect(dialog).toHaveCount(0);
  expect(sent.at(-1)).toMatchObject({ retention_days: 30, confirm: NAME, preview_sha256: "a".repeat(64) });

  await expect(repo.getByText(/214 meeting transcripts will be deleted at \d\d:\d\d UTC/)).toBeVisible();
  await repo.getByRole("button", { name: `Cancel the deletion of 214 meeting transcripts from ${NAME}` }).click();
  const stop = page.getByRole("dialog", { name: "Stop the pending deletion?" });
  await stop.getByRole("button", { name: "Stop the deletion", exact: true }).click();
  await expect(stop).toHaveCount(0);
  expect(sent.at(-1)).toEqual({
    org: expect.any(String),
    namespace: expect.any(String),
    name: NAME,
    cancel_pending: "pc_1",
  });
  await expect(repo.getByText(/will be deleted at/)).toHaveCount(0);
  await expect(repo.getByText("No retention: kept until someone deletes them in Loom", { exact: true })).toBeVisible();
});
