import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE } from "./fixtures";

// A link names its namespace (`?namespace=`). One the account can read opens for the tab,
// and the saved pick stays; one it cannot read opens a page that says so, axe-clean, with
// the picker in the header; Continue opens the page on the namespace the picker shows.
// The denied account holds no platform admin role (`viewer`). That role's links read
// namespace.get first: the platform admin test below, and App.boot.test.tsx.

const JOINED = {
  namespace: "group-a-shared",
  role: "writer",
  status: "active",
  visibility: "private",
  kind: "memory",
  description: "Workspace A",
  joined_at: "2026-01-02T00:00:00Z",
  is_new: false,
};
const OWN = { ...JOINED, namespace: NAMESPACE, role: "admin", description: "" };

test("a link to a namespace the account can read opens it, and the address keeps naming it", async ({ page }) => {
  await installApi(page, { mine: [OWN, JOINED] });
  await page.goto(`/memories?namespace=${JOINED.namespace}`);
  await expect(page.getByRole("button", { name: `Namespace: ${JOINED.namespace}` })).toBeVisible();
  await expect(page.locator("main h1").first()).toHaveText("Memories");
  await expect(page).toHaveURL(new RegExp(`/memories\\?namespace=${JOINED.namespace}$`));
  expect(await page.evaluate(() => localStorage.getItem("loom_namespace_v1"))).toBe(NAMESPACE);
});

for (const width of [1400, 375]) {
  test(`a link to a namespace the account cannot read says so, axe-clean at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page, { viewer: true });
    await page.goto("/memories?namespace=group-b-shared");
    await expect(page.getByRole("heading", { level: 1, name: "No access to group-b-shared" })).toBeVisible();
    await expect(
      page.getByRole("heading", { level: 2, name: "Your account cannot read this namespace" }),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: `Namespace: ${NAMESPACE}` })).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });
}

test("Continue opens the page on the namespace the picker shows, with the focus on its heading", async ({ page }) => {
  await installApi(page, { viewer: true });
  await page.goto("/memories?namespace=group-b-shared");
  await page.getByRole("button", { name: `Continue in ${NAMESPACE}` }).click();
  await expect(page.locator("main h1").first()).toHaveText("Memories");
  await expect(page.locator("main h1").first()).toBeFocused();
  await expect(page).toHaveURL(new RegExp(`/memories\\?namespace=${NAMESPACE}$`));
});

test("sidebar navigation drops the denied namespace's task reference", async ({ page }) => {
  await installApi(page, { viewer: true });
  await page.goto("/tasks?namespace=group-b-shared&task=foreign");
  await expect(page.getByRole("heading", { name: "No access to group-b-shared" })).toBeVisible();
  await page.getByRole("link", { name: "Tasks", exact: true }).click();
  await expect(page).toHaveURL(
    (url) =>
      url.pathname === "/tasks" && url.searchParams.get("namespace") === NAMESPACE && !url.searchParams.has("task"),
  );
  await expect(page.locator("main h1").first()).toHaveText("Tasks");
});

test("a platform admin's link opens a namespace only namespace.get finds, and names an unknown one, axe-clean", async ({
  page,
}) => {
  await installApi(page, { mine: [OWN] });
  await page.route("**/v1/namespace.get", async (route) => {
    const asked = JSON.parse(route.request().postData() || "{}").namespace;
    await route.fulfill({
      json:
        asked === "group-b-shared"
          ? { found: true, active: true, kind: "memory", visibility: "private", description: "" }
          : { found: false },
    });
  });
  await page.goto("/memories?namespace=group-b-shared");
  await expect(page.getByRole("button", { name: "Namespace: group-b-shared" })).toBeVisible();
  await expect(page.locator("main h1").first()).toHaveText("Memories");
  await page.goto("/memories?namespace=nowhere");
  await expect(page.getByRole("heading", { level: 1, name: "No access to nowhere" })).toBeVisible();
  await expect(
    page.getByRole("heading", { level: 2, name: "Loom finds no namespace by this name that your role reaches" }),
  ).toBeVisible();
  expect(await violations(page)).toEqual([]);
});
