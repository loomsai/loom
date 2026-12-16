import { expect, test, type Page } from "@playwright/test";
import { installApi, isRecord, pickOption } from "./fixtures";
import { violations } from "./axe";

// A person's own Library holds no source: Add a source there picks, or makes, the collection
// the source goes to. These fixtures exercise the browser's wiring of that flow. They do not
// qualify provider consent, ingestion or who the server lets read a copy.

const SUBJECT = "writer@example.com";
const OWN = "col-me-e2e";
const RESEARCH = "col-research";
const PLANS = "col-plans";
const LINK = "https://drive.google.com/file/d/1ExampleSelectedPdf/view";
const at = "2026-09-17T14:50:28Z";
const grant = (subject: string, role = "viewer") => ({
  subject,
  role,
  status: "active",
  granted_at: at,
  granted_by: SUBJECT,
});
const entry = (namespace: string, role: string, title: string, personal = false) => ({
  namespace,
  parent: "",
  personal,
  role,
  description: "",
  title,
});
const GRANTS: Record<string, ReturnType<typeof grant>[]> = {
  [RESEARCH]: [grant(SUBJECT, "writer"), grant("sam@example.com")],
  // What a new top-level collection carries: its creator's grant alone.
  [PLANS]: [grant(SUBJECT, "admin")],
};
const ACCESS_RULE = {
  reader_policy: "collection_wide",
  reason: "",
  stores_copy: true,
  later_matches: false,
  limits: [],
};

async function install(page: Page) {
  const state = {
    /** `collection.create` was sent: the list holds Plans from then on. */
    created: false,
    /** Where a source was added. */
    addedTo: "",
    creates: [] as Record<string, unknown>[],
    adds: [] as Record<string, unknown>[],
    /** The places whose source list was read, in order. */
    sourceLists: [] as string[],
  };
  await installApi(page, {
    viewer: true,
    savedNamespace: "bench",
    claims: ["bench", RESEARCH],
    mine: [
      {
        namespace: "bench",
        role: "writer",
        status: "active",
        visibility: "private",
        kind: "memory",
        description: "",
        joined_at: "2026-01-01T00:00:00Z",
        is_new: false,
      },
    ],
  });
  await page.route("**/v1/whoami", (route) =>
    route.fulfill({
      json: {
        authenticated: true,
        subject: SUBJECT,
        org: "dev",
        namespaces: ["bench", RESEARCH],
        roles: ["WRITER"],
        is_service_account: false,
      },
    }),
  );
  await page.route("**/v1/connection.list", (route) =>
    route.fulfill({
      json: {
        connections: ["gdrive", "notion", "linear"].map((kind) => ({
          kind,
          connected: kind === "gdrive",
          connect_available: true,
          account_email: kind === "gdrive" ? SUBJECT : null,
          scopes: [],
          connect_url: `/settings/connected-accounts?kind=${kind}`,
        })),
      },
    }),
  );
  await page.route("**/v1/collection.list", (route) =>
    route.fulfill({
      json: {
        collections: [
          entry(OWN, "admin", "", true),
          entry(RESEARCH, "writer", "Research"),
          ...(state.created ? [entry(PLANS, "admin", "Plans")] : []),
        ],
        next_cursor: null,
      },
    }),
  );
  await page.route("**/v1/collection.create", (route) => {
    const raw: unknown = route.request().postDataJSON();
    if (!isRecord(raw)) throw new Error("Expected a create request body");
    state.creates.push(raw);
    state.created = true;
    return route.fulfill({ json: { namespace: PLANS, parent: "", created: true, title: "Plans" } });
  });
  await page.route("**/v1/grants.list", (route) => {
    const ns = String((route.request().postDataJSON() as { namespace?: string }).namespace ?? "");
    return route.fulfill({ json: { rows: GRANTS[ns] ?? [] } });
  });
  await page.route("**/v1/knowledge.source.*", (route) => {
    const path = new URL(route.request().url()).pathname;
    const raw: unknown = route.request().postDataJSON();
    if (!isRecord(raw)) throw new Error("Expected a source request body");
    const ns = String(raw.namespace ?? "");
    if (path.endsWith(".list")) {
      state.sourceLists.push(ns);
      return route.fulfill({
        json: {
          sources: state.addedTo === ns ? [sourceRow()] : [],
          enabled: true,
          // A person's own place takes no source; the deployment adds them elsewhere.
          accepts_sources: ns !== OWN,
          self_service: true,
        },
      });
    }
    if (path.endsWith(".parse_links")) {
      return route.fulfill({
        json: { links: [{ link: LINK, kind: "gdrive", item: { type: "file", id: "selected-file" }, unreadable: "" }] },
      });
    }
    if (path.endsWith(".add")) {
      state.adds.push(raw);
      if (!raw.dry_run) state.addedTo = ns;
      return route.fulfill({
        json: {
          name: "selected-reading",
          kind: "gdrive",
          namespace: ns,
          config: {},
          dry_run: raw.dry_run,
          probe: { documents: 0, more: false, sample: [], checked: 1, sampled: false },
          access_rule: ACCESS_RULE,
        },
      });
    }
    return route.fulfill({ status: 400, json: { detail: "Unexpected source operation in this flow." } });
  });
  return state;
}

function sourceRow() {
  return {
    name: "selected-reading",
    kind: "gdrive",
    credential_mode: "connected",
    access: "namespace",
    access_rule: ACCESS_RULE,
    owner_subject: SUBJECT,
    owned_by_caller: true,
    config: {},
    items: [{ type: "file", id: "selected-file" }],
    created_by: SUBJECT,
    created_at: "2026-01-01T00:00:00Z",
    sync: {
      requested_at: "",
      last_synced_at: "",
      status: "",
      documents_seen: 0,
      changed: 0,
      removed: 0,
      unconverted: 0,
      unconverted_reasons: {},
      skipped: 0,
      error: "",
    },
  };
}

/** My files' Add a source, and the dialog it opens with nothing picked. */
async function openFromOwnLibrary(page: Page) {
  await page.goto(`/library?collection=${OWN}`);
  await page.getByRole("main").getByRole("button", { name: "Add a source", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Add a document source", exact: true });
  await expect(dialog.getByLabel("Destination", { exact: true })).toContainText("Pick a collection");
  await expect(dialog.getByText("Pick where the copies go.", { exact: true })).toBeVisible();
  return dialog;
}

test("from a person's own Library, New collection, Check and Add end on the collection that holds the source", async ({
  page,
}) => {
  const state = await install(page);
  const dialog = await openFromOwnLibrary(page);
  // The page read no source list; the dialog read the own place's, once, for the deployment.
  expect(state.sourceLists).toEqual([OWN]);
  const destination = dialog.getByLabel("Destination", { exact: true });
  const check = dialog.getByRole("button", { name: "Check", exact: true });
  const add = dialog.getByRole("button", { name: "Add source", exact: true });
  await expect(check).toBeDisabled();

  await dialog.getByRole("button", { name: "New collection", exact: true }).click();
  const create = page.getByRole("dialog", { name: "New collection", exact: true });
  await create.getByLabel("Title", { exact: true }).fill("Plans");
  // The top level: only the members the person adds read it.
  await expect(create.getByText(/only the members you add read it/)).toBeVisible();
  expect(state.creates).toEqual([]);
  await create.getByRole("button", { name: "Create", exact: true }).click();
  await expect(create).toHaveCount(0);
  expect(state.creates).toHaveLength(1);
  expect(state.creates[0]).toMatchObject({ org: "dev", parent: "", title: "Plans" });

  // What Create made is the pick, with the focus on it and its audience under it.
  await expect(destination).toContainText("Plans");
  await expect(destination).toBeFocused();
  await expect(dialog.getByRole("group", { name: "Who can see it" })).toContainText("Only you");
  await dialog.getByLabel(/^Name /).fill("selected-reading");
  await dialog.getByLabel("Content links (one per line)").fill(LINK);
  await check.click();
  await expect(dialog.getByText("Access checked for 1 item. This check does not import documents.")).toBeVisible();
  await expect(dialog.getByText("Of the people who can see Plans:", { exact: true })).toBeVisible();
  expect(await violations(page)).toEqual([]);
  await add.click();
  await expect(dialog).toHaveCount(0);
  expect(state.adds.map((body) => [body.namespace, body.dry_run])).toEqual([
    [PLANS, true],
    [PLANS, false],
  ]);

  // The page still shows the person's own files: Open is the way to the collection.
  await expect(page).toHaveURL(new RegExp(`collection=${OWN}`));
  const added = page.locator("[data-toast-kind]").filter({ hasText: "Added selected-reading to Plans" });
  await expect(added).toBeVisible();
  await expect(page.getByText(/stays in the Library, with no source/)).toHaveCount(0);
  await added.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`collection=${PLANS}`));
  // It lands on the collection, which shows its source and offers its sharing.
  await expect(page.getByRole("button", { name: "Sources (1)", exact: true })).toBeVisible();
  await expect(page.getByRole("main").getByRole("button", { name: "Share", exact: true })).toBeVisible();
  expect(await violations(page)).toEqual([]);
});

test("a destination changed after Check asks for another check", async ({ page }) => {
  const state = await install(page);
  const dialog = await openFromOwnLibrary(page);
  const destination = dialog.getByLabel("Destination", { exact: true });
  const check = dialog.getByRole("button", { name: "Check", exact: true });
  const add = dialog.getByRole("button", { name: "Add source", exact: true });

  await pickOption(dialog, "Destination", RESEARCH);
  await expect(destination).toContainText("Research");
  await expect(dialog.getByRole("group", { name: "Who can see it" })).toContainText("You and sam@example.com");
  await dialog.getByLabel(/^Name /).fill("selected-reading");
  await dialog.getByLabel("Content links (one per line)").fill(LINK);
  await check.click();
  await expect(add).toBeEnabled();

  // Cancel in New collection makes nothing and keeps the pick and its check.
  const newCollection = dialog.getByRole("button", { name: "New collection", exact: true });
  await newCollection.click();
  const create = page.getByRole("dialog", { name: "New collection", exact: true });
  await create.getByLabel("Title", { exact: true }).fill("Plans");
  await create.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(create).toHaveCount(0);
  await expect(newCollection).toBeFocused();
  expect(state.creates).toEqual([]);
  await expect(destination).toContainText("Research");
  await expect(add).toBeEnabled();

  // Its own Create picks what it made: the check answered for Research, so Add waits.
  await newCollection.click();
  await create.getByLabel("Title", { exact: true }).fill("Plans");
  await create.getByRole("button", { name: "Create", exact: true }).click();
  await expect(create).toHaveCount(0);
  await expect(destination).toContainText("Plans");
  await expect(add).toBeDisabled();
  await expect(
    dialog.getByText("The account, destination or form changed since the check: check again.", { exact: true }),
  ).toBeVisible();
  await expect(dialog.getByLabel(/^Name /)).toHaveValue("selected-reading");
  await check.click();
  await expect(add).toBeEnabled();
  expect(state.adds.map((body) => [body.namespace, body.dry_run])).toEqual([
    [RESEARCH, true],
    [PLANS, true],
  ]);

  // Closed with no source: the collection it made stays, and the person is told so.
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByText("Plans stays in the Library, with no source.", { exact: true })).toBeVisible();
  expect(state.addedTo).toBe("");
});
