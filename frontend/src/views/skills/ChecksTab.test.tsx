import { cleanup, render, screen, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, checkSkill, type SkillCheckResponse, type SkillDetail } from "../../api";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ChecksTab } from "./ChecksTab";

// The Checks tab: the operations the server stored with the revision, and what one check
// of the files the page read finds.

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  checkSkill: vi.fn(),
}));

const TEXT = "---\nname: deploy-notes\ndescription: How this team deploys.\n---\n\n# Deploy\n";

/** A draft as a writer's read answers it: every file's text, and the stored names. */
const DETAIL: SkillDetail = {
  found: true,
  namespace: "ns",
  name: "deploy-notes",
  kind: "team",
  description: "How this team deploys.",
  notice: "",
  content: "",
  files: [],
  revision: 3,
  state: "published",
  revision_state: "draft",
  unserved_content: TEXT,
  unserved_files: [{ path: "references/steps.md", bytes: 4, sha256: "a".repeat(64), text: "one\n" }],
  operations: [
    { name: "memory.search", kind: "op", known: true, path: "", line: 0 },
    { name: "memory.retired", kind: "op", known: false, path: "", line: 0 },
  ],
};

/** What a check of the same files answers: a finding, and operations of its own. */
const REPORT: SkillCheckResponse = {
  ok: true,
  refusals: [],
  findings: [
    { code: "long_line", path: "SKILL.md", line: 6, message: "SKILL.md line 6 is longer than most editors show." },
  ],
  name: "deploy-notes",
  description: "How this team deploys.",
  content_sha256: "d".repeat(64),
  bytes: 80,
  file_count: 2,
  operations: [{ name: "code.grep", kind: "op", known: true, path: "SKILL.md", line: 6 }],
};

describe("The Checks tab", () => {
  beforeEach(() => {
    useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } });
    vi.mocked(checkSkill).mockResolvedValue(REPORT);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if the operations are taken from the check made now instead of the names the
  // server stored with the revision, or if the findings are not the check's.
  it("draws stored operations and fresh findings apart", async () => {
    const { container } = render(<ChecksTab namespace="ns" detail={DETAIL} />);
    const findings = await screen.findByRole("list", { name: "Worth a look" });
    expect(within(findings).getByText(/SKILL\.md line 6 is longer than most editors show\./)).toBeVisible();

    const operations = screen.getByRole("list", { name: "Operations it names" });
    const rows = within(operations).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "memory.search",
      "memory.retirednot held by this server's build",
    ]);
    expect(screen.queryByText("code.grep")).toBeNull();
    // One check, in the skill's namespace, of the files the read answered.
    expect(vi.mocked(checkSkill)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(checkSkill).mock.calls[0][0]).toEqual({ org: "dev", namespace: "ns" });
    expect(vi.mocked(checkSkill).mock.calls[0][1]).toEqual([
      { path: "SKILL.md", text: TEXT },
      { path: "references/steps.md", text: "one\n" },
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a check that failed draws as a revision with nothing to look at.
  it("says the files were not checked when the check fails", async () => {
    vi.mocked(checkSkill).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    render(<ChecksTab namespace="ns" detail={DETAIL} />);
    expect(await screen.findByText("The files were not checked.")).toBeVisible();
    expect(screen.queryByText("Nothing to look at.")).toBeNull();
    // The stored operations do not come from the check, so they still show.
    expect(screen.getByRole("list", { name: "Operations it names" })).toBeVisible();
  });

  // Fails if the tab draws a stored operation without the role and the MCP reach the
  // server answered with the revision: a reviewer would not see what a session cannot call.
  it("marks a stored operation that MCP does not serve", async () => {
    const detail: SkillDetail = {
      ...DETAIL,
      operations: [
        {
          name: "memory.set",
          kind: "op",
          known: true,
          path: "",
          line: 0,
          required_role: "WRITER",
          mcp: "tool",
          toolsets: ["all", "core"],
        },
        {
          name: "admin/token.mint",
          kind: "op",
          known: true,
          path: "",
          line: 0,
          required_role: "ORG_ADMIN",
          mcp: "none",
          toolsets: [],
        },
      ],
    };
    const { container } = render(<ChecksTab namespace="ns" detail={detail} />);
    await screen.findByRole("list", { name: "Worth a look" });
    const rows = within(screen.getByRole("list", { name: "Operations it names" })).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "memory.setneeds writerin toolsets: all, core",
      "admin/token.mintneeds org adminNot served over MCP",
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });
});
