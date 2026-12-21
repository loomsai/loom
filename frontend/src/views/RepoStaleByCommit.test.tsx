import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type KnowledgeEntry, listKnowledge, type MyNamespaceEntry } from "../api";
import type { MarkOut } from "../api/knowledge";
import { confirmSections } from "../api/livingDocs";
import {
  CANNOT_CHECK_DECISIONS,
  COMMIT,
  D_KEY,
  D_SCENARIO,
  decisionMark,
  decisionPart,
  FIRST,
  hiddenPart,
  mark,
} from "../components/docs/fixtures";
import { forgetDecisionVersions } from "../lib/decisionParts";
import { needsMaintainer } from "../lib/callReason";
import { ApiError } from "../lib/errors";
import { needsRole, resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { useTrunkWriterReason } from "../lib/trunkRepository";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import { groupByCommit, RepoStaleByCommit } from "./RepoStaleByCommit";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listKnowledge: vi.fn(),
}));
vi.mock("../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/livingDocs")>()),
  confirmSections: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const moved = (over: Partial<MarkOut>) => mark({ trust: "code_moved", ...over });
const back = (over: Partial<MarkOut>) => mark({ trust: "back", demotes: false, ...over });
const OTHER = "aaaaaaaaaaaabbbbbbbbbbbbccccccccccccdddd";

const row = (namespace: string, title: string, marks: MarkOut[]): KnowledgeEntry =>
  ({ namespace, source_uri: `loom://${namespace}/${title}`, title, ingested_at: "", marks }) as KnowledgeEntry;

// Two documents moved by one commit, in a namespace the caller writes and in one they view.
const ROWS = [
  row("team", "Setup", [moved({ mark_id: "m-1", section: "Install" }), moved({ mark_id: "m-2", section: "Run" })]),
  row("ops", "Runbook", [moved({ mark_id: "m-3", section: "Deploy" })]),
  row("team", "Overview", [mark({ mark_id: "m-4", latest_commit: FIRST, latest_commit_author: "li" })]),
  row("team", "Glossary", [mark({ mark_id: "m-5", cause: "source", latest_commit: "" })]),
  // A document that also describes another repository: that one's marks are not this card's.
  row("team", "Platform", [moved({ mark_id: "m-6", section: "Gateway", repos: ["r-2"], latest_commit: OTHER })]),
];

const roles = (rows: [string, MyNamespaceEntry["role"]][]) =>
  useStore.setState({
    whoami: { authenticated: true, subject: "w", org: "acme", roles: ["WRITER"], namespaces: rows.map(([n]) => n) },
    myNamespaces: rows.map(([namespace, role]) => ({ namespace, role, visibility: "private" }) as MyNamespaceEntry),
  });

const ACTION = "Still accurate for every moved section of this commit";

/** The stale list as the card's panel mounts it, on the trunk of acme/shop. */
function Stale() {
  const writerReason = useTrunkWriterReason("code-acme-api", "acme/shop");
  return <RepoStaleByCommit org="acme" namespace="code-acme-api" repoId="r-1" writerReason={writerReason} />;
}

describe("RepoStaleByCommit", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    useStore.setState({ identity: { org: "acme", namespace: "code-acme-api", agent: "loom-ui" } });
    roles([
      ["team", "writer"],
      ["ops", "viewer"],
    ]);
    vi.mocked(listKnowledge).mockResolvedValue({ rows: ROWS, next_cursor: null });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists the stale sections by commit, oldest mark first, the built-from marks last, with no axe violation", async () => {
    const { container } = render(<Stale />);
    expect(await screen.findByText(`Commit ${COMMIT.slice(0, 12)}`)).toBeInTheDocument();
    expect(listKnowledge).toHaveBeenCalledWith(
      { org: "acme", namespace: "code-acme-api" },
      expect.objectContaining({ stale: true, repo: "r-1", order: "stale_since", limit: 50 }),
    );
    const groups = within(screen.getByRole("region", { name: "Possibly stale" }))
      .getAllByRole("listitem")
      .filter((li) => li.parentElement?.parentElement?.tagName === "SECTION");
    expect(groups.map((g) => g.querySelector("p")?.textContent?.split("by")[0].trim())).toEqual([
      `Commit ${COMMIT.slice(0, 12)}`,
      `Commit ${FIRST.slice(0, 12)}`,
      "Built from a source",
    ]);
    // Only a commit with moved sections offers the group confirm.
    expect(screen.getAllByRole("button", { name: ACTION })).toHaveLength(1);
    expect(screen.queryByText("Gateway")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("sends the group confirm only for the documents the caller writes, and names the others", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    render(<Stale />);
    await userEvent.click(await screen.findByRole("button", { name: ACTION }));
    const dialog = await screen.findByRole("dialog", { name: ACTION });
    expect(within(dialog).getByText(`Left out: Runbook. ${needsRole("writer", "ops", null)}`)).toBeInTheDocument();
    expect(within(dialog).queryByText("Deploy")).toBeNull();
    await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), "Renames only");
    await userEvent.click(within(dialog).getByRole("button", { name: ACTION }));
    expect(confirmSections).toHaveBeenCalledTimes(1);
    expect(confirmSections).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, "loom://team/Setup", {
      confirm: [
        { section: "Install", seen_commit: COMMIT },
        { section: "Run", seen_commit: COMMIT },
      ],
      note: "Renames only",
    });
  });

  it("counts in Confirm all back to anchored text only the sections the caller may confirm", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({
      rows: [
        row("team", "Setup", [back({ mark_id: "b-1", section: "Install" }), back({ mark_id: "b-2", section: "Run" })]),
        row("ops", "Runbook", [back({ mark_id: "b-3", section: "Deploy" })]),
      ],
      next_cursor: null,
    });
    render(<Stale />);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm all back to anchored text (2)" }));
    const dialog = await screen.findByRole("dialog", { name: "Confirm all back to anchored text (2)" });
    expect(within(dialog).getByText(`Left out: Runbook. ${needsRole("writer", "ops", null)}`)).toBeInTheDocument();
  });

  it("keeps the group action in view with the role it needs when the caller writes none of its documents", async () => {
    roles([
      ["team", "viewer"],
      ["ops", "viewer"],
    ]);
    render(<Stale />);
    const action = await screen.findByRole("button", { name: ACTION });
    expect(action).toHaveAttribute("aria-disabled", "true");
    expect(action).toHaveAccessibleDescription(needsRole("writer", "team", null));
  });

  it("a reader's Still accurate on the card names the maintainer", async () => {
    roles([
      ["code-acme-api", "viewer"],
      ["team", "writer"],
    ]);
    vi.mocked(listKnowledge).mockResolvedValue({
      rows: [row("code-acme-api", "Setup", [moved({ mark_id: "t-1", section: "Install" })])],
      next_cursor: null,
    });
    render(<Stale />);
    const action = await screen.findByRole("button", { name: ACTION });
    expect(action).toHaveAttribute("aria-disabled", "true");
    expect(action).toHaveAccessibleDescription(needsMaintainer("acme/shop"));
    expect(screen.queryByText(/Needs writer/)).toBeNull();
  });

  // Fails if a mixed group lists the trunk's documents as needing writer, a role a
  // repository does not grant.
  it("a mixed group names each left-out document under its own reason", async () => {
    roles([
      ["code-acme-api", "viewer"],
      ["team", "writer"],
      ["ops", "viewer"],
    ]);
    vi.mocked(listKnowledge).mockResolvedValue({
      rows: [
        row("team", "Setup", [moved({ mark_id: "m-1", section: "Install" })]),
        row("code-acme-api", "Guide", [moved({ mark_id: "t-1", section: "Run" })]),
        row("ops", "Runbook", [moved({ mark_id: "m-3", section: "Deploy" })]),
      ],
      next_cursor: null,
    });
    render(<Stale />);
    await userEvent.click(await screen.findByRole("button", { name: ACTION }));
    const dialog = await screen.findByRole("dialog", { name: ACTION });
    expect(within(dialog).getByText(`Left out: Guide. ${needsMaintainer("acme/shop")}`)).toBeInTheDocument();
    expect(within(dialog).getByText(`Left out: Runbook. ${needsRole("writer", "ops", null)}`)).toBeInTheDocument();
    expect(within(dialog).queryByText(/Needs writer on code-acme-api/)).toBeNull();
  });

  it("says a server that ignores the stale filter listed nothing", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({ rows: ROWS, next_cursor: null, ignored_args: ["stale", "repo"] });
    render(<Stale />);
    expect(await screen.findByText("This server does not support stale; nothing was listed.")).toBeInTheDocument();
    expect(screen.queryByText("Install")).toBeNull();
  });

  it("adds no page a server that ignores the stale filter answers to Load more", async () => {
    vi.mocked(listKnowledge).mockResolvedValueOnce({ rows: ROWS.slice(0, 1), next_cursor: "c2" });
    vi.mocked(listKnowledge).mockResolvedValueOnce({ rows: ROWS.slice(1), next_cursor: "c3", ignored_args: ["stale"] });
    render(<Stale />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("This server does not support stale; nothing was listed.")).toBeInTheDocument();
    expect(listKnowledge).toHaveBeenLastCalledWith(
      { org: "acme", namespace: "code-acme-api" },
      expect.objectContaining({ stale: true, repo: "r-1", cursor: "c2" }),
    );
    expect(screen.queryByText("Deploy")).toBeNull();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("lists a section the caller cannot check under no commit, with who can, and offers no group action", async () => {
    const note = "Only someone who can read acme/secret can check this; ask a steward who can";
    const unreadable = { change_readable: false, latest_commit: "", latest_commit_author: "", cannot_check_note: note };
    vi.mocked(listKnowledge).mockResolvedValue({
      rows: [
        row("team", "Setup", [back({ mark_id: "u-1", section: "Install", repos: ["r-1", "r-9"], ...unreadable })]),
      ],
      next_cursor: null,
    });
    const { container } = render(<Stale />);
    expect(await screen.findByText("Commit not shown")).toBeInTheDocument();
    expect(screen.getByText(note)).toBeInTheDocument();
    expect(screen.queryByText("Built from a source")).toBeNull();
    expect(screen.queryByRole("button", { name: /Confirm all back/ })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says a server that refuses the order listed nothing", async () => {
    vi.mocked(listKnowledge).mockRejectedValue(
      new ApiError({ status: 422, detail: { code: "VALIDATION_FAILED", errors: [{ loc: ["order"] }] } }),
    );
    render(<Stale />);
    expect(await screen.findByText("This server does not support order; nothing was listed.")).toBeInTheDocument();
  });
});

describe("RepoStaleByCommit's decision group", () => {
  const SEEN = (version: number) => ({ section: "", seen_decision: { namespace: "code-shop", key: D_KEY, version } });
  const LINE = `Not confirmed: decision ${D_KEY} changed again since version 4; it is at version 5. Read it, then confirm with that version.`;
  const UPDATING = "Loom is still updating this mark to the decision's latest version; try again in a minute.";
  const UNREAD = "Couldn't read the decisions this mark names; try again.";
  const specWith = (m: MarkOut, namespace = "team") => ({
    rows: [row(namespace, "Upload spec", [m])],
    next_cursor: null,
  });
  const atVersion = (v: number) => specWith(decisionMark([decisionPart({ version_now: v })]));
  const heading = () => screen.getByRole("heading", { name: "Possibly stale" });
  const item = async () => (await screen.findByText("Upload spec")).closest("li") as HTMLElement;

  beforeEach(() => {
    resetNamespaceRoleCache();
    useStore.setState({ identity: { org: "acme", namespace: "code-acme-api", agent: "loom-ui" } });
    roles([["team", "writer"]]);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    forgetDecisionVersions();
  });

  it("decision group sits after commit groups and before sources", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({
      rows: [...ROWS.slice(0, 4), row("team", "Upload spec", [decisionMark([decisionPart()])])],
      next_cursor: null,
    });
    const { container } = render(<Stale />);
    const region = await screen.findByRole("region", { name: "Possibly stale" });
    await within(region).findByText("A decision it rests on changed");
    const groups = within(region)
      .getAllByRole("listitem")
      .filter((li) => li.parentElement?.parentElement?.tagName === "SECTION");
    expect(groups.map((g) => g.querySelector("p")?.textContent?.split("by")[0].trim())).toEqual([
      `Commit ${COMMIT.slice(0, 12)}`,
      `Commit ${FIRST.slice(0, 12)}`,
      "A decision it rests on changed",
      "Built from a source",
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("a decision item lists its readable parts with Open decision links and its note", async () => {
    const m = decisionMark([decisionPart()]);
    vi.mocked(listKnowledge).mockResolvedValue(specWith(m));
    render(<Stale />);
    const it = await item();
    expect(it).toHaveTextContent(m.note ?? "");
    expect(it).toHaveTextContent(`${D_SCENARIO} · superseded by`);
    const link = within(it).getByRole("link", { name: `Open decision: ${D_SCENARIO}` });
    const params = new URL(link.getAttribute("href") ?? "", "http://x").searchParams;
    expect([params.get("namespace"), params.get("memory")]).toEqual(["code-shop", D_KEY]);
    expect(within(it).getByRole("button", { name: "Still accurate" })).not.toHaveAttribute("aria-disabled");
  });

  it("an unreadable-only decision item has no link and no Still accurate", async () => {
    vi.mocked(listKnowledge).mockResolvedValue(specWith(decisionMark([hiddenPart(1)])));
    const { container } = render(<Stale />);
    const it = await item();
    expect(it).toHaveTextContent(`1 decision you can't read changed. ${CANNOT_CHECK_DECISIONS}`);
    expect(within(it).getAllByText(new RegExp(CANNOT_CHECK_DECISIONS))).toHaveLength(1);
    expect(within(it).queryByRole("link")).toBeNull();
    expect(container.querySelector('a[href*="namespace=&"]')).toBeNull();
    expect(within(it).queryByRole("button", { name: "Still accurate" })).toBeNull();
  });

  it("an unread decision item offers Retry and a disabled Still accurate", async () => {
    vi.mocked(listKnowledge).mockResolvedValueOnce(specWith(decisionMark([hiddenPart(1, true)])));
    let answer: (v: never) => void = () => {};
    vi.mocked(listKnowledge).mockReturnValueOnce(
      new Promise((_, reject) => {
        answer = reject;
      }),
    );
    render(<Stale />);
    const it = await item();
    expect(it).toHaveTextContent(UNREAD);
    const still = within(it).getByRole("button", { name: "Still accurate" });
    expect(still).toHaveAttribute("aria-disabled", "true");
    expect(still).toHaveAccessibleDescription(UNREAD);
    await userEvent.click(within(it).getByRole("button", { name: "Retry" }));
    expect(document.activeElement).toBe(heading());
    expect(listKnowledge).toHaveBeenCalledTimes(2);
    answer(new ApiError({ status: 503, message: "ClickHouse is busy" }) as never);
    expect(await screen.findByText(/ClickHouse is busy/)).toBeInTheDocument();
    expect(document.activeElement).toBe(heading());
  });

  it("Still accurate on a decision item confirms and reads the list again", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    vi.mocked(listKnowledge).mockResolvedValueOnce(atVersion(4)).mockResolvedValueOnce({ rows: [], next_cursor: null });
    render(<Stale />);
    await userEvent.click(within(await item()).getByRole("button", { name: "Still accurate" }));
    const dialog = await screen.findByRole("dialog", { name: "Still accurate" });
    expect(dialog).toHaveTextContent("Records that this document still holds after these decision changes.");
    expect(dialog).toHaveTextContent(`${D_SCENARIO} · superseded by`);
    await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), "Still holds");
    await userEvent.click(within(dialog).getByRole("button", { name: "Still accurate" }));
    const target = { org: "acme", namespace: "team", sourceUri: "loom://team/Upload spec" };
    // No expected_revision: the list read none.
    expect(confirmSections).toHaveBeenCalledWith(target, target.sourceUri, {
      confirm: [SEEN(4)],
      note: "Still holds",
    });
    expect(await screen.findByText("No section that describes this repository is marked.")).toBeInTheDocument();
    expect(listKnowledge).toHaveBeenCalledTimes(2);
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await vi.waitFor(() => expect(document.activeElement).toBe(heading()));
  });

  it("Cancel on a decision item's dialog gives the focus back to its Still accurate", async () => {
    vi.mocked(listKnowledge).mockResolvedValue(atVersion(4));
    render(<Stale />);
    const still = within(await item()).getByRole("button", { name: "Still accurate" });
    await userEvent.click(still);
    const dialog = await screen.findByRole("dialog", { name: "Still accurate" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await vi.waitFor(() => expect(document.activeElement).toBe(still));
    expect(listKnowledge).toHaveBeenCalledTimes(1);
  });

  const refuse = () =>
    vi.mocked(confirmSections).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        message: LINE,
        detail: { reason: "decision_changed", namespace: "code-shop", key: D_KEY, version_now: 5 },
      }),
    );
  const confirmOnce = async () => {
    await userEvent.click(within(await item()).getByRole("button", { name: "Still accurate" }));
    const dialog = await screen.findByRole("dialog", { name: "Still accurate" });
    await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), "Still holds");
    await userEvent.click(within(dialog).getByRole("button", { name: "Still accurate" }));
    return dialog;
  };

  it("a 409 decision_changed: Reload reads the list and the next confirm sends the new version", async () => {
    refuse();
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    vi.mocked(listKnowledge).mockResolvedValueOnce(atVersion(4)).mockResolvedValue(atVersion(5));
    render(<Stale />);
    const dialog = await confirmOnce();
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(LINE);
    expect(within(dialog).queryByRole("button", { name: "Still accurate" })).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "Reload the document" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(listKnowledge).toHaveBeenCalledTimes(2);
    await vi.waitFor(() => expect(document.activeElement).toBe(heading()));
    await confirmOnce();
    expect(vi.mocked(confirmSections).mock.calls[1][2].confirm).toEqual([SEEN(5)]);
  });

  it("a 409 decision_changed with the list still at the old version says Loom is still updating", async () => {
    refuse();
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    vi.mocked(listKnowledge)
      .mockResolvedValueOnce(atVersion(4))
      .mockResolvedValueOnce(atVersion(4))
      .mockResolvedValue(atVersion(5));
    render(<Stale />);
    const dialog = await confirmOnce();
    await within(dialog).findByRole("alert");
    await userEvent.click(within(dialog).getByRole("button", { name: "Reload the document" }));
    const it = await item();
    await vi.waitFor(() => expect(it).toHaveTextContent(UPDATING));
    expect(within(it).queryByRole("button", { name: "Still accurate" })).toBeNull();
    await userEvent.click(within(it).getByRole("button", { name: "Retry" }));
    expect(document.activeElement).toBe(heading());
    expect(listKnowledge).toHaveBeenCalledTimes(3);
    await confirmOnce();
    expect(vi.mocked(confirmSections).mock.calls[1][2].confirm).toEqual([SEEN(5)]);
  });

  it("Cancel after a 409 decision_changed reads the list again", async () => {
    refuse();
    vi.mocked(listKnowledge).mockResolvedValue(atVersion(4));
    render(<Stale />);
    const dialog = await confirmOnce();
    await within(dialog).findByRole("alert");
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(listKnowledge).toHaveBeenCalledTimes(2);
    await vi.waitFor(() => expect(document.activeElement).toBe(heading()));
  });

  it("a reader's decision item names the maintainer", async () => {
    roles([["code-acme-api", "viewer"]]);
    vi.mocked(listKnowledge).mockResolvedValue(specWith(decisionMark([decisionPart()]), "code-acme-api"));
    render(<Stale />);
    const still = within(await item()).getByRole("button", { name: "Still accurate" });
    await vi.waitFor(() => expect(still).toHaveAttribute("aria-disabled", "true"));
    expect(still).toHaveAccessibleDescription(needsMaintainer("acme/shop"));
  });
});

describe("groupByCommit", () => {
  it("puts each code mark of the repository under its latest commit and every built-from mark in the last group", () => {
    const groups = groupByCommit("acme", "r-1", ROWS);
    expect(groups.map((g) => [g.commit, g.items.map((it) => it.mark.mark_id)])).toEqual([
      [COMMIT, ["m-1", "m-2", "m-3"]],
      [FIRST, ["m-4"]],
      ["", ["m-5"]],
    ]);
  });

  it("never puts a code mark served with no commit in the built-from group", () => {
    const rows = [row("team", "Setup", [mark({ mark_id: "u-1", change_readable: false, latest_commit: "" })])];
    const groups = groupByCommit("acme", "r-1", [...rows, ROWS[3]]);
    expect(groups.map((g) => [g.commit, g.kind, g.items.map((it) => it.mark.mark_id)])).toEqual([
      ["", "commit", ["u-1"]],
      ["", "source", ["m-5"]],
    ]);
  });

  it("puts a decision mark in the decision group whatever repositories it names", () => {
    const rows = [row("team", "Spec", [decisionMark([decisionPart()], { repos: ["r-9"] })])];
    expect(groupByCommit("acme", "r-1", [ROWS[3], ...rows]).map((g) => g.kind)).toEqual(["decision", "source"]);
  });

  it("groups another repository's code marks only on that repository's card", () => {
    const groups = groupByCommit("acme", "r-2", ROWS);
    expect(groups.map((g) => [g.commit, g.items.map((it) => it.mark.mark_id)])).toEqual([
      [OTHER, ["m-6"]],
      ["", ["m-5"]],
    ]);
  });
});
