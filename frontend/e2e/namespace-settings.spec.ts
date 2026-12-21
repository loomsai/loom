// The Governance tab's attribution opt-out on a namespace's Settings and on a collection's
// Settings…: the dry run shows its counts and the confirm sends its hash, and the dry run's
// body is the one `tests/fixtures/settings_attribution_opt_out.json` holds, which the
// integration test sends through `loom call` and over HTTP. A server a release behind that
// ignores the field, or lacks `collection.settings_set`, is said, never shown as applied.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";
import { installApi, type InstallOptions, NAMESPACE, posted } from "./fixtures";

const FIXTURE: Record<string, unknown> = JSON.parse(
  fs.readFileSync(
    path.resolve(
      fileURLToPath(new URL(".", import.meta.url)),
      "../../tests/fixtures/settings_attribution_opt_out.json",
    ),
    "utf8",
  ),
);
const PERSON = (FIXTURE.attribution_opt_out_add as string[]).join("\n");
const HASH = "c".repeat(64);
const COLLECTION = "col-handbook";

/** Answers `namespace.get` for any namespace as a current server does, and `op`'s calls
 *  with a dry run's counts or, given the hash, the confirmed change's; the bodies sent.
 *  Routed after `installApi`, whose catch-all it overrides. */
async function serve(page: Page, op?: string): Promise<Record<string, unknown>[]> {
  await page.route("**/v1/namespace.get", (route) =>
    route.fulfill({
      json: {
        found: true,
        namespace: posted(route).namespace,
        owner_email: "e2e@example.com",
        description: "",
        tags: [],
        active: true,
        visibility: "private",
        classification: "standard",
        kind: "memory",
        consolidation_enabled: false,
        conflict_threshold: null,
        archived_on: null,
        preferred_namespaces: [],
        archived_down_rank_factor: null,
        attribution_opt_out: [],
        created_at: "",
        updated_at: "",
      },
    }),
  );
  const bodies: Record<string, unknown>[] = [];
  if (op)
    await page.route(`**/v1/${op}`, (route) => {
      const body = posted(route);
      bodies.push(body);
      const confirmed = typeof body.preview_sha256 === "string";
      return route.fulfill({
        json: {
          namespace: body.namespace,
          registered: confirmed,
          changed: confirmed,
          attribution_preview: {
            meeting_maps: 3,
            held: 0,
            mirrored: false,
            added: 1,
            removed: 0,
            preview_sha256: confirmed ? "" : HASH,
          },
        },
      });
    });
  return bodies;
}

/** Opens the Governance tab of a namespace's or a collection's settings. */
async function governance(page: Page, subject: "namespace" | "collection") {
  if (subject === "namespace") {
    await page.goto("/spaces");
    await page.getByRole("button", { name: `Actions for ${NAMESPACE}` }).click();
    await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
  } else {
    await page.goto(`/documents?collection=${COLLECTION}`);
    await page.getByRole("button", { name: `Actions for ${COLLECTION}` }).click();
    await page.getByRole("menuitem", { name: "Settings…" }).click();
  }
  const dialog = page.getByRole("dialog", { name: /^Settings · / });
  await dialog.getByRole("tab", { name: "Governance" }).click();
  return dialog;
}

/** Types the fixture's person into the Add people box and starts the dry run. */
async function addOptOut(
  page: Page,
  subject: "namespace" | "collection",
  { op, ...options }: InstallOptions & { op?: string } = {},
) {
  await installApi(page, { knowledgeRows: 2, ...options });
  const bodies = await serve(page, op);
  const dialog = await governance(page, subject);
  await dialog.getByLabel("Add people").fill(PERSON);
  await dialog.getByRole("button", { name: "Add…" }).click();
  return { dialog, bodies };
}

for (const [subject, op] of [
  ["namespace", "namespace.register"],
  ["collection", "collection.settings_set"],
] as const) {
  test(`a ${subject}'s opt-out shows its dry run and confirms it with the hash`, async ({ page }) => {
    const { dialog, bodies } = await addOptOut(page, subject, { op });
    const step = dialog.getByRole("group", { name: "Dry run" });
    await expect(step).toContainText("stored meeting maps are rewritten: 3");
    await expect(step).toContainText("people added to the list: 1");
    const [dry] = bodies;
    const { consumer: _consumer, org: _org, namespace, ...sent } = dry!;
    expect(namespace).toBe(subject === "namespace" ? NAMESPACE : COLLECTION);
    // A namespace's call carries its other settings too; a collection's only the change.
    if (subject === "collection") expect(sent).toEqual(FIXTURE);
    else expect(sent).toMatchObject(FIXTURE);
    await step.getByRole("button", { name: "Confirm" }).click();
    await expect(step).toBeHidden();
    expect(bodies[1]).toMatchObject({ attribution_opt_out_add: FIXTURE.attribution_opt_out_add, preview_sha256: HASH });
    expect(bodies[1]).not.toHaveProperty("dry_run");
  });
}

test("an opt-out an older server ignores is a failure, and the typed people stay", async ({ page }) => {
  const { dialog } = await addOptOut(page, "collection", {
    ignoring: { "collection.settings_set": ["attribution_opt_out_add"] },
  });
  await expect(dialog.getByRole("alert")).toHaveText(
    "Not applied by this server: Attribution opt-out. Try again after the upgrade.",
  );
  await expect(dialog.getByLabel("Add people")).toHaveValue(PERSON);
  await expect(dialog.getByRole("group", { name: "Dry run" })).toBeHidden();
});

test("a collection's settings on a server without collection.settings_set say so", async ({ page }) => {
  const { dialog } = await addOptOut(page, "collection", { absentOps: ["collection.settings_set"] });
  await expect(dialog.getByRole("alert")).toHaveText("This server does not serve collection settings yet.");
});
