import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { codeReposFixture, installApi, NAMESPACE } from "./fixtures";

// Explore's "Docs covering this file": a search result's disclosure reads the sections that
// cover its file, as the person's namespace for the card's repository, and a row opens its
// document in the Library.

const FILE = "src/Storages/MergeTree/MergeTreeData.cpp";
const DOC = "docs/runbooks/handbook-000.md";

test("a result's Docs covering lists its file's sections, and a row opens the document in the Library", async ({
  page,
}) => {
  await installApi(page, { codeRepos: codeReposFixture(), knowledgeRows: 4 });
  await page.route("**/v1/code.search", (route) =>
    route.fulfill({
      json: {
        results: [
          {
            unit_id: "u-1",
            path: FILE,
            start_line: 40,
            end_line: 90,
            symbol: "MergeTreeData::loadDataParts",
            kind: "function",
            signature: "",
            body: "",
            elided: false,
            description: "",
            tier: "",
            score: 0.8,
            churn: 0,
            amp: 0,
            tested: false,
          },
        ],
        route: "hybrid",
        abstain: false,
        abstain_reason: "",
        retrieval_risk: "low",
        retrieval_confidence: 0.9,
        tokens_returned: 120,
      },
    }),
  );
  const asked: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.covering", (route) => {
    asked.push(route.request().postDataJSON());
    return route.fulfill({
      json: {
        repo: "0123456789",
        code_namespace: "code-clickhouse",
        rows: [
          {
            namespace: NAMESPACE,
            source_uri: DOC,
            title: "Runbook 0: lane 0 recovery",
            text_owner: { kind: "loom" },
            location: `[${DOC}] Runbook 0: lane 0 recovery › Loading parts`,
            section: "Loading parts",
            section_path: ["Loading parts"],
            section_ordinal: 1,
            section_sha256: "",
            anchor: {
              declared: "src/Storages/MergeTree/**",
              channel: "frontmatter",
              kind: "glob",
              path: "src/Storages/MergeTree/",
              name: "",
              start_line: 0,
              end_line: 0,
              tracks: false,
            },
            rank_class: "glob",
            mark: null,
            use_guidance: "",
            in_hook: false,
            not_in_hook: "not_taken_up",
          },
        ],
        total: 1,
        checked: { repo: "0123456789", state: "checked", reason: "", reason_text: "", note: "" },
      },
    });
  });

  await page.goto("/repositories?repo=code-clickhouse&tab=explore");
  await expect(page.getByRole("tab", { name: "Explore" })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("textbox", { name: "Search code" }).fill("load data parts");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  const toggle = page.getByRole("button", { name: "Docs covering this file" });
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(asked).toEqual([]);
  await toggle.click();
  const location = page.getByRole("link", { name: `[${DOC}] Runbook 0: lane 0 recovery › Loading parts` });
  await expect(location).toBeVisible();
  await expect(page.getByText("covers src/Storages/MergeTree/** (Frontmatter)")).toBeVisible();
  await expect(page.getByText("Not in coding sessions: not taken up")).toBeVisible();
  expect(asked).toEqual([
    expect.objectContaining({ org: "dev", namespace: NAMESPACE, path: FILE, repo: "code-clickhouse" }),
  ]);
  expect(await violations(page)).toEqual([]);

  await location.click();
  await expect(page.getByRole("dialog", { name: "Runbook 0: lane 0 recovery" })).toBeVisible();
  expect(new URL(page.url()).searchParams.get("doc")).toBe(DOC);
});
