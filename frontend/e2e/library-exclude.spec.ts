import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

const SOURCE = "board-calls";
const TITLE = "Board prep · 2026-11-04 15:00 UTC";
const ADDRESS = "https://api.zoom.us/v2/meetings/4Qm2dXXzQ0eXyZ1aBcD9wA==/recordings";
const HASH = "a".repeat(64);

// A namespace admin excludes a Zoom transcript from its source in the Library: the dialog
// offers the restorable exclusion, deleting it for good and never reading its meeting
// series; deleting it for good sends the document rule with the typed name and the dry
// run's hash, and the row leaves.
test("Exclude from its source… deletes a transcript for good after the typed name", async ({ page }) => {
  await installApi(page, {});
  const row = {
    source_uri: ADDRESS,
    title: TITLE,
    description: "",
    tags: [`source:${SOURCE}`, "source-kind:design_doc"],
    ingested_at: "2026-11-04T16:00:00Z",
    chunk_count: 2,
    superseded: false,
    has_blob: false,
  };
  let rows = [row];
  await page.route("**/v1/knowledge.list", (route) =>
    route.fulfill({ json: { rows, total: rows.length, next_cursor: null } }),
  );
  const sent: Record<string, unknown>[] = [];
  const would = {
    documents: 1,
    by_type: { meeting_transcript: 1 },
    decisions_deleted: 3,
    restorable: false,
    decisions_kept: 0,
    decisions_exact: true,
    documents_on_hold: 0,
    unknown_time: 0,
    as_of: "2026-12-13T13:00:00Z",
    expires_at: "2026-12-13T13:10:00Z",
    preview_sha256: HASH,
  };
  const preview = (rule_id: string) => ({
    index: 0,
    rule_id,
    kind: "document",
    matches: 1,
    partial: 0,
    sample: [],
    unchecked: { count: 0, reason: "" },
    warnings: [],
    meeting_id: "84512345678",
  });
  await page.route("**/v1/knowledge.source.set_rules", async (route) => {
    const body = (route.request().postDataJSON() ?? {}) as Record<string, unknown>;
    sent.push(body);
    const confirmed = !body.dry_run;
    if (confirmed) rows = [];
    return route.fulfill({
      json: {
        name: SOURCE,
        rules: [],
        previews: [preview(confirmed ? "r_16" : "")],
        would_delete: confirmed ? { ...would, preview_sha256: "" } : would,
        returns_now: 0,
        returns_now_exact: true,
        pending_changes: [],
        removed: "",
        changed: confirmed,
      },
    });
  });
  await page.goto("/documents");

  await page.getByRole("button", { name: `Actions for ${TITLE}`, exact: true }).click();
  await page.getByRole("menuitem", { name: "Exclude from its source…", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: `Exclude '${TITLE}' from ${SOURCE}?` });
  await expect(dialog.getByRole("radio", { name: "Keep a restorable copy for 89 days" })).toBeChecked();
  await expect(
    dialog.getByRole("radio", { name: "Never read this meeting series (meeting 84512345678)" }),
  ).toBeVisible();
  expect(sent).toEqual([
    {
      consumer: "loom-ui",
      org: expect.any(String),
      namespace: expect.any(String),
      name: SOURCE,
      add: [{ kind: "document", value: { address: ADDRESS }, note: TITLE }],
      dry_run: true,
    },
  ]);
  expect(await violations(page)).toEqual([]);

  await dialog.getByRole("radio", { name: "Delete for good now" }).click();
  await expect(dialog.getByText(/Loom deletes this transcript and 3 decisions mined only from it now/)).toBeVisible();
  const go = dialog.getByRole("button", { name: "Delete for good", exact: true });
  await expect(go).toBeDisabled();
  await dialog.getByRole("textbox", { name: `Type ${SOURCE} to confirm` }).fill(SOURCE);
  expect(await violations(page)).toEqual([]);
  await go.click();
  await expect(dialog).toHaveCount(0);
  expect(sent.at(-1)).toMatchObject({
    add: [{ kind: "document", value: { address: ADDRESS }, note: TITLE }],
    confirm: SOURCE,
    preview_sha256: HASH,
  });
  await expect(
    page.getByText(`Excluded ${TITLE} and deleted it for good. ${SOURCE} won't read it again.`),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: `Actions for ${TITLE}`, exact: true })).toHaveCount(0);
});
