import { expect, type Locator, type Page, test } from "@playwright/test";
import { violations } from "./axe";
import {
  CODE_REPO,
  codeReposFixture,
  type InstallOptions,
  installApi,
  knowledgeSourcesFixture,
  routeSourceRetention,
} from "./fixtures";

const NAME = "weekly-planning";

/** The repository card that holds the Zoom source, opened for an admin of its namespace, with
 *  the source's retention routed; the bodies that route was sent. */
async function openRepository(page: Page, options: InstallOptions = {}) {
  const repos = codeReposFixture().map((repo) => ({
    ...repo,
    my_status: "member" as const,
    my_role: "admin" as const,
    docs_namespace: "code-clickhouse",
  }));
  await installApi(page, { codeRepos: repos, knowledgeSources: knowledgeSourcesFixture(), ...options });
  const sent = await routeSourceRetention(page, NAME);
  await page.goto("/repositories");
  const repo = page.getByRole("region", { name: CODE_REPO, exact: true });
  await repo.getByRole("button", { name: CODE_REPO, exact: true }).click();
  return { repo, sent };
}

/** The source's Privacy and retention… dialog, opened from its row. */
async function openPrivacy(page: Page, repo: Locator) {
  await repo.getByRole("button", { name: `Actions for ${NAME}`, exact: true }).click();
  await page.getByRole("menuitem", { name: "Privacy and retention…", exact: true }).click();
  return page.getByRole("dialog", { name: "Privacy and retention" });
}

// A namespace admin sets a Zoom source's retention from its row: the preview counts what
// goes, the name typed confirms it, the row shows the pending deletion, and the row's
// Cancel stops it.
test("Privacy and retention… sets a retention, and the row's Cancel stops its deletion", async ({ page }) => {
  const { repo, sent } = await openRepository(page);
  await expect(repo.getByText("No retention: kept until someone deletes them in Loom", { exact: true })).toBeVisible();

  const dialog = await openPrivacy(page, repo);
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
    consumer: "loom-ui",
    org: expect.any(String),
    namespace: expect.any(String),
    name: NAME,
    cancel_pending: "pc_1",
  });
  await expect(repo.getByText(/will be deleted at/)).toHaveCount(0);
  await expect(repo.getByText("No retention: kept until someone deletes them in Loom", { exact: true })).toBeVisible();
});

// A server a release behind answers the recording links switch without applying it: the
// confirm step stays open with the name typed, and says so as a failure.
for (const width of [1400, 375]) {
  test(`recording links an older server ignored show as not applied at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const { repo } = await openRepository(page, { ignoring: { "knowledge.source.update": ["recording_links"] } });
    // Turning links on asks for the source's name first; the confirmed call goes on to the
    // older server's answer.
    await page.route(/\/v1\/knowledge\.source\.update$/, (route) => {
      const body = (route.request().postDataJSON() ?? {}) as Record<string, unknown>;
      if (body.confirm) return route.fallback();
      return route.fulfill({
        status: 422,
        json: { detail: { code: "CONFIRM_REQUIRED", message: "Type the source's name.", transcripts: 12 } },
      });
    });
    const dialog = await openPrivacy(page, repo);
    await dialog.getByRole("switch", { name: "Recording links" }).click();
    const typed = dialog.getByRole("textbox", { name: `Type ${NAME} to confirm` });
    await typed.fill(NAME);
    await dialog.getByRole("button", { name: "Turn on links", exact: true }).click();
    await expect(dialog.getByRole("alert")).toHaveText(
      "Not applied by this server: recording links. Try again after the upgrade.",
    );
    await expect(dialog.getByText(`Turn on recording links for ${NAME}?`)).toBeVisible();
    await expect(typed).toHaveValue(NAME);
    await expect(dialog.getByRole("switch", { name: "Recording links" })).not.toBeChecked();
    expect(await violations(page)).toEqual([]);
  });
}
