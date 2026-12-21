import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, SkillOpenDraft, SkillRow, WhoAmI } from "../../api";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { SkillDraftsPanel } from "./SkillDrafts";

// The Review queue's Skills tab: the request it lists the waiting drafts with, what a row
// says of its draft and where it leads, and what the tab shows to a role that decides on no
// draft, on a server without the skill ops and when its read fails. The client is the real
// one over a stubbed network, so each test reads the request as the server gets it.

const QUEUE = "/admin/review_queue?tab=skills";

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};

const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

/** The signed-in person's role on the namespace the panel lists. */
function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      view: "admin:review_queue",
    });
  });
}

/** A skill of `team` whose latest revision is a draft, as an administrator lists it. */
const waiting = (name: string, over: Partial<SkillRow> = {}, draft: Partial<SkillOpenDraft> = {}): SkillRow => ({
  namespace: "team",
  name,
  kind: "team",
  description: "",
  state: "published",
  published_revision: 2,
  latest_revision: 3,
  open_draft: {
    revision: 3,
    content_sha256: "d".repeat(64),
    author: "human:bob",
    source_class: "asserted",
    saved_at: "2026-01-02 03:04:05",
    ...draft,
  },
  updated_at: "2026-01-02 03:04:05",
  ...over,
});

const answer = (skills: SkillRow[], more: object = {}) =>
  new Response(JSON.stringify({ skills, total: skills.length, next_cursor: "", ...more }), { status: 200 });

/** Answers each `skill.list` call in turn; a call past the last answer lists nothing. */
function stubFetch(...answers: Response[]) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => answer([]));
  for (const response of answers) fetchMock.mockResolvedValueOnce(response);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const sent = (fetchMock: ReturnType<typeof stubFetch>, call = 0) =>
  JSON.parse(String(fetchMock.mock.calls[call][1]?.body)) as Record<string, unknown>;

const rowOf = (name: string) => screen.getByRole("link", { name }).closest("tr") as HTMLElement;

describe("The Review queue's Skills tab", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", QUEUE);
    resetNamespaceRoleCache();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    useStore.setState({ whoami: null, myNamespaces: null });
  });

  // Fails if the read is not sent for the picked namespace alone with `open_draft_only`,
  // keeps the op's default state (a new skill's draft would be missing), or a row lacks
  // "New skill" or "Update to revision N".
  it("lists the waiting drafts of the picked namespace", async () => {
    const fetchMock = stubFetch(
      answer([
        waiting("deploy-notes"),
        waiting(
          "oncall-handover",
          { state: "unpublished", published_revision: 0, latest_revision: 1 },
          { revision: 1 },
        ),
        waiting("retired-runbook", { state: "archived", published_revision: 0, latest_revision: 4 }, { revision: 4 }),
      ]),
    );
    seed("admin");
    const { container } = render(<SkillDraftsPanel />);
    const table = await screen.findByRole("table", { name: "Skill drafts" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/skill\.list$/);
    expect(sent(fetchMock)).toMatchObject({
      org: "acme",
      namespace: "team",
      namespace_scope: "this",
      kind: "team",
      state: "all",
      open_draft_only: true,
    });
    // The rows are asked for: the tab's read is not the badge's count.
    expect(sent(fetchMock)).not.toHaveProperty("count_only");
    // Name, what the draft is to the skill's readers, who saved it and when.
    const served = rowOf("deploy-notes");
    expect(within(served).getByText("Update to revision 2")).toBeInTheDocument();
    expect(within(served).getByText("bob")).toBeInTheDocument();
    expect(served.querySelector("time")).not.toBeNull();
    expect(within(rowOf("oncall-handover")).getByText("New skill")).toBeInTheDocument();
    // An archived skill serves no revision and is not new: the row says which it is.
    expect(within(rowOf("retired-runbook")).getByText("Draft of an archived skill")).toBeInTheDocument();
    // The server's count, and no decision control on the tab.
    expect(screen.getByText("3 drafts")).toBeInTheDocument();
    expect(within(table).queryByRole("button")).toBeNull();
    expect(screen.queryByRole("button", { name: /Publish|Send back|Load more/ })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a draft saved through a service account's token is not labelled, if "from
  // recorded work" shows for a class other than `derived`, or if a person's draft carries
  // either label.
  it("labels a service account's draft", async () => {
    stubFetch(
      answer([
        waiting("from-sessions", {}, { author: "process:sa:recorder-1a2b3c", source_class: "derived" }),
        waiting("from-ci", {}, { author: "process:sa:ci-4d5e6f", source_class: "asserted" }),
        waiting("by-hand", {}, { author: "human:bob", source_class: "derived" }),
      ]),
    );
    seed("admin");
    render(<SkillDraftsPanel />);
    await screen.findByRole("table", { name: "Skill drafts" });
    expect(
      within(rowOf("from-sessions")).getByText("saved by a service account, from recorded work"),
    ).toBeInTheDocument();
    expect(within(rowOf("from-ci")).getByText("saved by a service account")).toBeInTheDocument();
    expect(within(rowOf("by-hand")).queryByText(/service account|recorded work/)).toBeNull();
  });

  // Fails if a viewer, to whom the server lists no draft, reads the drafts, sees an error
  // in place of the role it needs, or sees no tab content at all.
  it("makes no call below writer", async () => {
    const fetchMock = stubFetch();
    seed("viewer");
    render(<SkillDraftsPanel />);
    expect(await screen.findByText("Needs writer on team. An admin of it can grant that.")).toBeVisible();
    await act(async () => {});
    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails if the link leaves out the revision or the Changes tab, names another skill, or
  // a plain click does not open the skill's page with the way back to the queue.
  it("a row opens Changes at its revision", async () => {
    stubFetch(answer([waiting("deploy-notes")]));
    seed("admin");
    render(<SkillDraftsPanel />);
    const link = await screen.findByRole("link", { name: "deploy-notes" });
    const href = new URL(link.getAttribute("href") ?? "", window.location.origin);
    expect(href.pathname).toBe("/skills");
    expect(Object.fromEntries(href.searchParams)).toMatchObject({
      skill: "team/deploy-notes",
      revision: "3",
      tab: "changes",
    });

    await userEvent.click(link);
    expect(useStore.getState().view).toBe("skills");
    expect(window.location.pathname).toBe("/skills");
    expect(Object.fromEntries(new URLSearchParams(window.location.search))).toMatchObject({
      skill: "team/deploy-notes",
      revision: "3",
      tab: "changes",
    });
    expect((window.history.state as { loomBack?: string }).loomBack).toBe("Review queue");
  });

  // Fails if an empty answer shows a table or an error, or leaves no way to the Skills page.
  it("says no draft waits, with the way to the Skills page", async () => {
    stubFetch(answer([]));
    seed("admin");
    render(<SkillDraftsPanel />);
    expect(await screen.findByText("No skill draft waits in this namespace")).toBeVisible();
    expect(screen.queryByRole("table")).toBeNull();
    const link = screen.getByRole("link", { name: "Open Skills" });
    expect(new URL(link.getAttribute("href") ?? "", window.location.origin).pathname).toBe("/skills");
  });

  // Fails if a server without the skill ops gets an error state or a Retry, or if any other
  // failure is shown as "not available" or as an empty list.
  it("says skills are not available on a server without the ops, and offers Retry on any other failure", async () => {
    stubFetch(new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 }));
    seed("admin");
    const { unmount } = render(<SkillDraftsPanel />);
    expect(await screen.findByText("Skills are not available on this deployment yet.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    unmount();

    const fetchMock = stubFetch(
      new Response(JSON.stringify({ error: { code: "INTERNAL", message: "boom" } }), { status: 500 }),
      answer([waiting("deploy-notes")]),
    );
    render(<SkillDraftsPanel />);
    expect(await screen.findByText("Couldn't load skill drafts")).toBeVisible();
    expect(screen.queryByText("No skill draft waits in this namespace")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("link", { name: "deploy-notes" })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  // Fails if the tab stops at the first page, sends no cursor for the next one, or prints
  // the rows on hand as the namespace's count.
  it("pages with the answer's cursor and counts with the server's total", async () => {
    const fetchMock = stubFetch(
      answer([waiting("deploy-notes"), waiting("oncall-handover")], { total: 3, next_cursor: "after-oncall" }),
      answer([waiting("release-checks")], { total: 3 }),
    );
    seed("admin");
    render(<SkillDraftsPanel />);
    await screen.findByRole("link", { name: "deploy-notes" });
    expect(screen.getByText("First 2 of 3 drafts")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByRole("link", { name: "release-checks" })).toBeInTheDocument();
    expect(sent(fetchMock, 1)).toMatchObject({
      namespace_scope: "this",
      open_draft_only: true,
      cursor: "after-oncall",
    });
    expect(screen.getAllByRole("link").map((a) => a.textContent)).toEqual([
      "deploy-notes",
      "oncall-handover",
      "release-checks",
    ]);
    expect(screen.getByText("3 drafts")).toBeInTheDocument();
    // The last page takes the button away, and the focus goes to the row it added.
    await waitFor(() => expect(screen.queryByRole("button", { name: "Load more" })).toBeNull());
    expect(document.activeElement).toBe(screen.getByRole("link", { name: "release-checks" }));
  });

  // Fails if the count above the rows stays the first page's when a draft is saved between
  // two pages: the server counts on every page.
  it("counts with the total the last page answered", async () => {
    stubFetch(
      answer([waiting("deploy-notes"), waiting("oncall-handover")], { total: 3, next_cursor: "after-oncall" }),
      answer([waiting("release-checks"), waiting("rollback-steps")], { total: 4 }),
    );
    seed("admin");
    render(<SkillDraftsPanel />);
    await screen.findByRole("link", { name: "deploy-notes" });
    expect(screen.getByText("First 2 of 3 drafts")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByRole("link", { name: "rollback-steps" })).toBeInTheDocument();
    expect(screen.getAllByRole("link")).toHaveLength(4);
    expect(screen.getByText("4 drafts")).toBeInTheDocument();
    expect(screen.queryByText("3 drafts")).toBeNull();
  });

  // Fails if a server that answers no total gets a count the tab made up from its rows.
  it("prints no count when the server answers none", async () => {
    stubFetch(new Response(JSON.stringify({ skills: [waiting("deploy-notes")], next_cursor: "" }), { status: 200 }));
    seed("admin");
    render(<SkillDraftsPanel />);
    await screen.findByRole("link", { name: "deploy-notes" });
    expect(screen.queryByText(/\d+ drafts?$/)).toBeNull();
  });
});
