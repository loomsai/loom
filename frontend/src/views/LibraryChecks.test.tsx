/**
 * Library › Checks: the namespace's document check in three sections, each place opening
 * its document, Load more paging a finding with its cursor, a skipped rule said as not
 * checked and never clean, shared boilerplate dimmed and not counted.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../test/axe";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  inspectChecks: vi.fn(),
  inspectFinding: vi.fn(),
  updateKnowledgeMetadata: vi.fn(),
}));
import {
  DOCUMENT_CHECK_CODES,
  inspectChecks,
  inspectFinding,
  updateKnowledgeMetadata,
  type DocumentCheckCode,
  type DocumentFinding,
  type FindingSection,
  type KnowledgeInspection,
} from "../api";
import { CHECK_SECTIONS, LibraryChecks } from "./LibraryChecks";

function finding(
  code: DocumentCheckCode,
  count: number,
  sections: FindingSection[] = [],
  more?: string,
): DocumentFinding {
  return {
    code,
    kind: "usage_heuristic",
    severity: count ? "warning" : "info",
    rule_version: 1,
    source_op: "knowledge.inspect",
    count,
    share: 0,
    population: null,
    sample_limit: 20,
    samples: [],
    samples_complete: !more,
    detail: `${code} detail`,
    remedy: `${code} remedy`,
    exceptions: "",
    uncertainty: "",
    ingested: 0,
    ingested_samples: [],
    sections,
    next_sample_cursor: more ?? null,
  };
}

const place = (source_uri: string, section: string, extra: Partial<FindingSection> = {}): FindingSection => ({
  source_uri,
  section,
  detail: "",
  line: 0,
  ...extra,
});

/** knowledge.inspect's answer with the given findings; every other check ran clean. */
function report(found: DocumentFinding[], extra: Partial<KnowledgeInspection> = {}): KnowledgeInspection {
  const byCode = new Map(found.map((f) => [f.code, f]));
  return {
    findings: DOCUMENT_CHECK_CODES.map((c) => byCode.get(c) ?? finding(c, 0)),
    coverage: { rules_run: [...DOCUMENT_CHECK_CODES], rules_skipped: [], complete: true },
    skipped: [],
    ...extra,
  } as KnowledgeInspection;
}

const open = vi.fn();

function show(writeReason: string | null = null) {
  return render(
    <main>
      <LibraryChecks org="acme" namespace="team" onOpenDocument={open} writeReason={writeReason} />
    </main>,
  );
}

beforeEach(() => {
  vi.mocked(inspectChecks).mockReset();
  vi.mocked(inspectFinding).mockReset();
  vi.mocked(updateKnowledgeMetadata).mockReset();
  open.mockReset();
});
afterEach(cleanup);

describe("LibraryChecks", () => {
  it("files every code under exactly one section", () => {
    expect(CHECK_SECTIONS.flatMap((s) => s.codes).sort()).toEqual([...DOCUMENT_CHECK_CODES].sort());
  });

  it("renders the three sections", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([
        finding("anchor_broken", 1, [place("docs/a.md", "Billing", { detail: "`settle` missing" })]),
        finding("anchor_precision_low", 1),
        finding("document_over_budget", 1, [place("docs/big.md", "")]),
      ]),
    );
    show();
    expect(await screen.findByRole("region", { name: "Links and anchors" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Repositories" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Content" })).toBeTruthy();
    expect(inspectChecks).toHaveBeenCalledWith({ org: "acme", namespace: "team", sample_limit: 20 }, expect.anything());
    const links = screen.getByRole("region", { name: "Links and anchors" });
    expect(within(links).getByRole("listitem", { name: "Broken anchors" })).toHaveTextContent("1 found");
    expect(links).toHaveTextContent("Checked, none found: Unusable anchors, Broken document links, Sources gone");
  });

  it("a place links to its document and section", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([finding("document_link_broken", 1, [place("docs/a.md", "Setup", { line: 7, detail: "missing.md" })])]),
    );
    show();
    const link = await screen.findByRole("button", { name: "docs/a.md › Setup:7" });
    fireEvent.click(link);
    expect(open).toHaveBeenCalledWith("docs/a.md");
  });

  it("Show all pages with the cursor", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([finding("anchor_broken", 2, [place("docs/a.md", "One")], "c1")]),
    );
    vi.mocked(inspectFinding).mockResolvedValue(report([finding("anchor_broken", 1, [place("docs/b.md", "Two")])]));
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByRole("button", { name: "docs/b.md › Two" })).toBeTruthy();
    expect(inspectFinding).toHaveBeenCalledWith({
      org: "acme",
      namespace: "team",
      finding: "anchor_broken",
      sample_cursor: "c1",
    });
    expect(screen.getByRole("button", { name: "docs/a.md › One" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("says a server that ignores the cursor did not apply it", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([finding("anchor_broken", 2, [place("docs/a.md", "One")], "c1")]),
    );
    vi.mocked(inspectFinding).mockResolvedValue(
      report([finding("anchor_broken", 2, [place("docs/a.md", "One")])], {
        ignored_args: ["finding", "sample_cursor"],
      }),
    );
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("This server does not support finding; nothing was listed.")).toBeTruthy();
    expect(screen.getAllByRole("button", { name: "docs/a.md › One" })).toHaveLength(1);
  });

  it("a skipped rule reads Not checked", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([], {
        coverage: {
          rules_run: DOCUMENT_CHECK_CODES.filter((c) => c !== "near_duplicate_sections"),
          rules_skipped: ["near_duplicate_sections"],
          complete: false,
        },
        skipped: ["near_duplicate_sections: more than 20000 sections; ask for this finding alone"],
      }),
    );
    show();
    const content = await screen.findByRole("region", { name: "Content" });
    expect(content).toHaveTextContent("Not checked: more than 20000 sections; ask for this finding alone");
    expect(content).not.toHaveTextContent(/Checked, none found: Near-duplicate/);
    expect(screen.queryByText("No check findings in team.")).toBeNull();
  });

  it("says a code an older server does not run is not checked", async () => {
    const older = report([]);
    vi.mocked(inspectChecks).mockResolvedValue({
      ...older,
      findings: older.findings.filter((f) => f.code !== "section_over_budget"),
      coverage: { ...older.coverage, rules_run: DOCUMENT_CHECK_CODES.filter((c) => c !== "section_over_budget") },
    });
    show();
    expect(await screen.findByText("Not checked: this server does not run this check")).toBeTruthy();
  });

  it("boilerplate is dimmed and not counted", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([
        finding("near_duplicate_sections", 2, [
          place("docs/a.md", "Setup", { group: 1 }),
          place("docs/b.md", "Setup", { group: 1 }),
          place("docs/c.md", "License", { group: 2, boilerplate: true }),
        ]),
      ]),
    );
    show();
    const card = await screen.findByRole("listitem", { name: "Near-duplicate sections" });
    expect(within(card).getByText("Group 1")).toBeTruthy();
    const shared = within(card).getByText("Shared boilerplate (not counted)").closest("li");
    expect(shared).toHaveAttribute("data-boilerplate", "true");
    expect(shared?.className).toContain("opacity-60");
    expect(within(shared as HTMLElement).queryByRole("button", { name: "Leave out of content checks" })).toBeNull();
    expect(card).toHaveTextContent("2 found");
  });

  it("shows a near-duplicate finding whose groups are all boilerplate", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([finding("near_duplicate_sections", 0, [place("docs/c.md", "License", { group: 1, boilerplate: true })])]),
    );
    show();
    const card = await screen.findByRole("listitem", { name: "Near-duplicate sections" });
    const shared = within(card).getByText("Shared boilerplate (not counted)").closest("li");
    expect(shared).toHaveAttribute("data-boilerplate", "true");
    expect(card).toHaveTextContent("0 found");
    expect(screen.queryByText("No check findings in team.")).toBeNull();
  });

  it("leaves a content finding's document out of content checks", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([finding("document_over_budget", 1, [place("docs/big.md", "")])]),
    );
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({} as Awaited<ReturnType<typeof updateKnowledgeMetadata>>);
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Leave out of content checks" }));
    expect(await screen.findByText("Left out of content checks.")).toBeTruthy();
    expect(updateKnowledgeMetadata).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, "docs/big.md", {
      check: false,
    });
  });

  it("offers no content-check switch on links and anchors", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(report([finding("anchor_broken", 1, [place("docs/a.md", "Billing")])]));
    show();
    await screen.findByRole("button", { name: "docs/a.md › Billing" });
    expect(screen.queryByRole("button", { name: "Leave out of content checks" })).toBeNull();
  });

  it("says a clean namespace has no findings", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(report([]));
    show();
    expect(await screen.findByText("No check findings in team.")).toBeTruthy();
  });

  it("says a failed read", async () => {
    vi.mocked(inspectChecks).mockRejectedValue(new Error("boom"));
    show();
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^Couldn't run the document checks: /));
  });

  it("axe finds no violation", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(
      report([
        finding("anchor_broken", 1, [place("docs/a.md", "Billing")], "c1"),
        finding("near_duplicate_sections", 2, [
          place("docs/a.md", "Setup", { group: 1 }),
          place("docs/b.md", "Setup", { group: 1 }),
        ]),
      ]),
    );
    show();
    await screen.findByRole("button", { name: "Load more" });
    expect(await axeViolations(document.body)).toEqual([]);
  });
});
