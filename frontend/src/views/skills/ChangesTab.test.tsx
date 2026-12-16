import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, getLatestSkill, getSkill, listGrants, type SkillDetail, type SkillFileEntry } from "../../api";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { Skills } from "../Skills";
import { ChangesTab, MAX_DIFF_LINES } from "./ChangesTab";

// The Changes tab: what it says changed between two revisions, how it shows a file too
// long to diff, what it shows with nothing published, and when the page offers it.

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listSkills: vi.fn(),
  getSkill: vi.fn(),
  getLatestSkill: vi.fn(),
  checkSkill: vi.fn(),
  decideSkill: vi.fn(),
  listGrants: vi.fn(),
}));

const file = (path: string, sha: string, text: string): SkillFileEntry => ({
  path,
  bytes: text.length,
  sha256: sha.repeat(64),
  text,
});

const BASE: SkillDetail = {
  found: true,
  namespace: "ns",
  name: "deploy-notes",
  kind: "team",
  description: "How this team deploys.",
  notice: "",
  content: "",
  files: [],
  state: "published",
};

/** Revision 2, the published one. */
const OLDER: SkillDetail = {
  ...BASE,
  revision: 2,
  revision_state: "published",
  content: "# Deploy\n\nShip on a weekday.\n",
  files: [
    file("references/gone.md", "1", "old steps\n"),
    file("references/same.md", "2", "the text as revision 2 was read\n"),
    file("references/steps.md", "3", "one\ntwo\n"),
  ],
};

/** Revision 3, a draft: one file added, one removed, one changed, one with the hash it had. */
const NEWER: SkillDetail = {
  ...BASE,
  description: "How this team deploys on weekdays.",
  revision: 3,
  revision_state: "draft",
  unserved_content: "# Deploy\n\nShip on a weekday, before noon.\n",
  unserved_files: [
    file("references/new.md", "4", "fresh\n"),
    // The same hash under another text: the summary reads the hash.
    file("references/same.md", "2", "the text as revision 3 was read\n"),
    file("references/steps.md", "5", "one\nthree\n"),
  ],
};

/** A skill with nothing published, as a read that names no revision answers it. */
const UNPUBLISHED: SkillDetail = { ...BASE, state: "unpublished" };

/** Answers each side by the revision asked: 0 is the published one. */
function sides(byRevision: Record<number, SkillDetail>) {
  vi.mocked(getSkill).mockImplementation(async (_id, _skill, opts = {}) => {
    const answer = byRevision[opts.revision ?? 0];
    if (!answer) throw new Error(`no answer for revision ${opts.revision}`);
    return answer;
  });
}

const tab = (from: number, to: number) => <ChangesTab namespace="ns" name="deploy-notes" from={from} to={to} />;

describe("The Changes tab", () => {
  beforeEach(() => {
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"], is_service_account: false },
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      deniedNamespace: null,
      myNamespaces: null,
      view: "skills",
    });
    resetNamespaceRoleCache();
    vi.mocked(listGrants).mockResolvedValue({ rows: [] });
    window.history.replaceState(null, "", "/skills");
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if a file whose hash is the same on both sides is listed as changed, or if a
  // file one side lacks is not named.
  it("summarises by file hash", async () => {
    sides({ 0: OLDER, 3: NEWER });
    const { container } = render(tab(0, 3));
    const summary = await screen.findByTestId("skill-changes-summary");
    expect(summary).toHaveTextContent(
      "Revision 2 to revision 3. The description changed. SKILL.md changed. " +
        "Added: references/new.md. Removed: references/gone.md. Changed: references/steps.md. " +
        "Unchanged: references/same.md.",
    );
    // Both sides are read once, each with every file's text.
    expect(vi.mocked(getSkill).mock.calls.map((call) => call[2])).toEqual([
      expect.objectContaining({ revision: 0, includeFiles: true }),
      expect.objectContaining({ revision: 3, includeFiles: true }),
    ]);
    const differ = screen.getByRole("list", { name: "Files that differ" });
    expect(
      within(differ)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["SKILL.md", "references/gone.md", "references/new.md", "references/steps.md"]);
    // One file at a time, the first that differs: its removed and added lines are marked.
    expect(screen.getByText("− SKILL.md, revision 2")).toBeVisible();
    expect(screen.getByText("Ship on a weekday, before noon.")).toBeVisible();
    expect(screen.queryByText("three")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    await userEvent.click(within(differ).getByRole("button", { name: "references/steps.md" }));
    expect(screen.getByText("three")).toBeVisible();
    expect(screen.getByText("− SKILL.md, revision 2")).not.toBeVisible();
    // A file one side lacks is shown whole, and says which side holds it.
    await userEvent.click(within(differ).getByRole("button", { name: "references/new.md" }));
    expect(screen.getByText("references/new.md is new in revision 3.")).toBeVisible();
    await userEvent.click(within(differ).getByRole("button", { name: "references/gone.md" }));
    expect(screen.getByText("references/gone.md is in revision 2 and not in revision 3.")).toBeVisible();
  });

  // Fails if a file over the line cap is diffed, or shown in part.
  it("shows a long file whole", async () => {
    const long = `${Array.from({ length: MAX_DIFF_LINES + 1 }, (_, i) => `line ${i + 1}`).join("\n")}`;
    sides({
      0: OLDER,
      3: {
        ...NEWER,
        unserved_files: [file("references/steps.md", "5", long)],
      },
    });
    render(tab(0, 3));
    const differ = await screen.findByRole("list", { name: "Files that differ" });
    await userEvent.click(within(differ).getByRole("button", { name: "references/steps.md" }));

    expect(screen.getByText(/holds more than 1,500 lines in one of the two revisions/)).toBeVisible();
    expect(screen.getByText("loom skill diff ns/deploy-notes --from 2 --to 3")).toBeVisible();
    const before = screen.getByRole("region", { name: "references/steps.md in revision 2" });
    const after = screen.getByRole("region", { name: "references/steps.md in revision 3" });
    expect(before.querySelector("pre")?.textContent).toBe("one\ntwo\n");
    expect(after.querySelector("pre")?.textContent).toBe(long);
    // No line is marked: the diff's header for this file is not drawn.
    expect(screen.queryByText("− references/steps.md, revision 2")).toBeNull();
  });

  // Fails if the tab is empty for a skill with nothing published, instead of saying every
  // file is new and naming them.
  it("lists every file as new with nothing published", async () => {
    sides({ 0: UNPUBLISHED, 3: NEWER });
    render(tab(0, 3));
    expect(await screen.findByText("Nothing is published yet: every file is new.")).toBeVisible();
    const files = screen.getByRole("list", { name: "New files" });
    expect(
      within(files)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["SKILL.md", "references/new.md", "references/same.md", "references/steps.md"]);
    expect(screen.queryByTestId("skill-changes-summary")).toBeNull();
  });

  // Fails if an archived skill, which had a published revision, is said to have none yet
  // and its files are listed as new.
  it("says an archived skill serves no revision", async () => {
    sides({ 0: { ...BASE, state: "archived" }, 3: NEWER });
    render(tab(0, 3));
    expect(
      await screen.findByText(
        "This skill is archived, so no revision is served now. History picks a revision to compare with revision 3.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/Nothing is published yet/)).toBeNull();
    expect(screen.queryByRole("list", { name: "New files" })).toBeNull();
    expect(screen.queryByTestId("skill-changes-summary")).toBeNull();
  });

  // Fails if a side that could not be read draws as a diff with nothing in it.
  it("shows the error when a side cannot be read", async () => {
    vi.mocked(getSkill).mockImplementation(async (_id, _skill, opts = {}) => {
      if (opts.revision) return NEWER;
      throw new ApiError({ status: 500, message: "boom" });
    });
    render(tab(0, 3));
    expect(await screen.findByText("Couldn't load these revisions")).toBeVisible();
    expect(screen.queryByTestId("skill-changes-summary")).toBeNull();
    expect(screen.queryByText(/Nothing is published yet/)).toBeNull();

    sides({ 0: OLDER, 3: NEWER });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByTestId("skill-changes-summary")).toBeVisible();
    // A revision deleted since the page was drawn is said, not diffed against nothing.
    cleanup();
    sides({ 0: OLDER, 3: { ...BASE, found: false } });
    render(tab(0, 3));
    expect(await screen.findByText("Revision 3 is not there to compare: it may have been deleted.")).toBeVisible();
  });

  // Fails if the page offers the tab when the read answered one revision: to a writer of
  // a skill with one revision, or to a reader of a published one.
  it("is absent with one readable revision", async () => {
    const draft: SkillDetail = {
      ...NEWER,
      revision: 1,
      state: "unpublished",
      open_draft: { revision: 1, content_sha256: "d".repeat(64), author: "human:bob", saved_at: null },
      history: [{ act: "save", revision: 1, actor: "human:bob", at: "2026-01-02 03:04:05" }],
    };
    vi.mocked(getLatestSkill).mockResolvedValue(draft);
    window.history.replaceState(null, "", "/skills?skill=ns/deploy-notes");
    render(<Skills />);
    await screen.findByRole("tab", { name: "Files" });
    expect(screen.getByRole("tab", { name: "History" })).toBeVisible();
    expect(screen.queryByRole("tab", { name: "Changes" })).toBeNull();
    cleanup();

    // A second revision in the answer offers it.
    vi.mocked(getLatestSkill).mockResolvedValue({
      ...draft,
      revision: 2,
      history: [...(draft.history ?? []), { act: "save", revision: 2, actor: "human:bob", at: "2026-01-03 00:00:00" }],
    });
    render(<Skills />);
    expect(await screen.findByRole("tab", { name: "Changes" })).toBeVisible();
    cleanup();

    // A reader below writer is answered no history: the published revision alone.
    vi.mocked(getLatestSkill).mockResolvedValue({ ...BASE, found: false });
    vi.mocked(getSkill).mockResolvedValue(OLDER);
    render(<Skills />);
    await screen.findByRole("tab", { name: "Files" });
    await waitFor(() => expect(screen.getByTestId("skill-raw")).toBeVisible());
    expect(screen.queryByRole("tab", { name: "Changes" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Checks" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "History" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Decision" })).toBeNull();
    cleanup();

    // The same reader on a superseded revision compares it with the published one.
    window.history.replaceState(null, "", "/skills?skill=ns/deploy-notes&revision=1");
    vi.mocked(getSkill).mockImplementation(async (_id, _skill, opts = {}) =>
      opts.history
        ? { ...BASE, found: false }
        : opts.revision === 1
          ? {
              ...OLDER,
              revision: 1,
              revision_state: "superseded",
              content: "",
              files: [],
              unserved_content: "# Deploy\n",
              unserved_files: [],
              notice:
                "Revision 1 was published and is no longer served: revision 2 is the published revision of this skill.",
            }
          : OLDER,
    );
    render(<Skills />);
    await userEvent.click(await screen.findByRole("tab", { name: "Changes" }));
    expect(await screen.findByTestId("skill-changes-summary")).toHaveTextContent("Revision 1 to revision 2.");
    expect(screen.getByText("Replaced by a newer published revision.")).toBeVisible();
  });
});
