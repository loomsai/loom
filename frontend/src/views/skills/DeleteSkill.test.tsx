import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  getSkill: vi.fn(),
  deleteSkill: vi.fn(),
}));
import { ApiError, deleteSkill, getSkill, type MyNamespaceEntry, type SkillDetail } from "../../api";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { DeleteSkillButton, DeleteSkillDialog } from "./DeleteSkill";

// Delete a skill or one revision: what the confirmation names before anything is deleted,
// who may open it, and what the answer says about the deleted text.

const act = (name: string, revision: number) => ({
  act: name,
  revision,
  actor: "human:alice",
  at: "2026-01-02 03:04:05",
});

/** A skill that holds revisions 1 and 3: revision 2 was deleted, and left no `save` act. */
const HELD: SkillDetail = {
  found: true,
  namespace: "team",
  name: "deploy-notes",
  kind: "team",
  description: "How this team deploys.",
  notice: "",
  content: "",
  files: [],
  revision: 1,
  state: "published",
  history: [act("save", 1), act("publish", 1), act("delete", 2), act("save", 3)],
};

const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

function signIn(roles: string[], rows: MyNamespaceEntry[] | null) {
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "alice", org: "dev", roles, namespaces: ["team"] },
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    deniedNamespace: null,
    myNamespaces: rows,
    view: "skills",
  });
}

describe("Delete a skill", () => {
  beforeEach(() => {
    signIn(["admin"], null);
    vi.mocked(getSkill).mockResolvedValue(HELD);
    vi.mocked(deleteSkill).mockResolvedValue({ deleted_revisions: 2, archived: true, text_removed: false });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if the confirmation omits the skill's name or how many revisions go with it, if
  // Delete is live before the count is read, or if the count is the highest revision number
  // where a revision was deleted before.
  it("names the skill and its revision count", async () => {
    let answer: (detail: SkillDetail) => void = () => {};
    vi.mocked(getSkill).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    const closed = vi.fn();
    const user = userEvent.setup();
    render(<DeleteSkillDialog target={{ namespace: "team", name: "deploy-notes", revision: 0 }} onClose={closed} />);
    const dialog = await screen.findByRole("dialog", { name: "Delete deploy-notes?" });
    // The read is of the skill's own namespace, with its history.
    expect(vi.mocked(getSkill).mock.calls[0][0]).toMatchObject({ org: "dev", namespace: "team" });
    expect(vi.mocked(getSkill).mock.calls[0][1]).toEqual({ name: "deploy-notes", kind: "team" });
    expect(vi.mocked(getSkill).mock.calls[0][2]).toMatchObject({ history: true });
    const confirm = within(dialog).getByRole("button", { name: "Delete" });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    await user.click(confirm);
    expect(vi.mocked(deleteSkill)).not.toHaveBeenCalled();

    answer(HELD);
    await waitFor(() => expect(dialog).toHaveTextContent(/deploy-notes and its 2 revisions from team/));
    expect(within(dialog).getByText(/audit log stay/)).toBeInTheDocument();
    expect(confirm).not.toHaveAttribute("aria-disabled");
    // Cancel comes first, so the dialog never opens with its focus on Delete.
    const buttons = within(dialog).getAllByRole("button");
    expect(buttons.indexOf(within(dialog).getByRole("button", { name: "Cancel" }))).toBeLessThan(
      buttons.indexOf(confirm),
    );
    expect(await axeViolations(dialog)).toEqual([]);

    await user.click(confirm);
    expect(vi.mocked(deleteSkill)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(deleteSkill).mock.calls[0].slice(0, 3)).toEqual([
      { org: "dev", namespace: "team" },
      "deploy-notes",
      0,
    ]);
    expect(await within(dialog).findByText("Deleted deploy-notes: 2 revisions.")).toBeInTheDocument();
    expect(within(dialog).getByText("The skill is archived: no revision is served.")).toBeInTheDocument();
    expect(closed).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Done" }));
    expect(closed).toHaveBeenCalledWith(true);
  });

  // Fails if the answer's word on the deleted text is dropped, if the page asks again by
  // itself, or if a repeat that the rate limit refuses is retried instead of worded.
  it("says whether the text is gone, and asks again only when told to", async () => {
    const user = userEvent.setup();
    render(<DeleteSkillDialog target={{ namespace: "team", name: "deploy-notes", revision: 0 }} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "Delete deploy-notes?" });
    await user.click(await within(dialog).findByRole("button", { name: "Delete" }));
    expect(await within(dialog).findByText("Removal started.")).toBeInTheDocument();
    expect(vi.mocked(deleteSkill)).toHaveBeenCalledTimes(1);

    vi.mocked(deleteSkill).mockRejectedValueOnce(
      new ApiError({ status: 429, code: "RATE_LIMITED", message: "too many deletes in this namespace" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Check again" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/too many deletes in this namespace/);
    expect(vi.mocked(deleteSkill)).toHaveBeenCalledTimes(2);
    expect(within(dialog).getByText("Removal started.")).toBeInTheDocument();

    vi.mocked(deleteSkill).mockResolvedValueOnce({ deleted_revisions: 0, archived: false, text_removed: true });
    await user.click(within(dialog).getByRole("button", { name: "Check again" }));
    expect(await within(dialog).findByText("No text of this skill is left.")).toBeInTheDocument();
    expect(vi.mocked(deleteSkill)).toHaveBeenCalledTimes(3);
    // The repeat deleted nothing more: what the first call deleted stays said.
    expect(within(dialog).getByText("Deleted deploy-notes: 2 revisions.")).toBeInTheDocument();
    expect(within(dialog).queryByText("Removal started.")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Check again" })).toBeNull();
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a revision's confirmation does not name the revision, or leaves out whether
  // deleting it stops the skill being served.
  it("names the revision and whether it is the served one", async () => {
    vi.mocked(deleteSkill).mockResolvedValue({ deleted_revisions: 1, archived: false, text_removed: true });
    const user = userEvent.setup();
    const { unmount } = render(
      <DeleteSkillDialog
        target={{ namespace: "team", name: "deploy-notes", revision: 3, served: false }}
        onClose={() => {}}
      />,
    );
    const dialog = await screen.findByRole("dialog", { name: "Delete revision 3 of deploy-notes?" });
    expect(within(dialog).getByText(/Revision 3 is not the served one/)).toBeInTheDocument();
    // A revision's delete needs no count: nothing is read first.
    expect(vi.mocked(getSkill)).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    expect(vi.mocked(deleteSkill).mock.calls[0].slice(1, 3)).toEqual(["deploy-notes", 3]);
    expect(await within(dialog).findByText("Deleted revision 3 of deploy-notes.")).toBeInTheDocument();
    expect(within(dialog).getByText("No text of this revision is left.")).toBeInTheDocument();
    unmount();

    render(
      <DeleteSkillDialog
        target={{ namespace: "team", name: "deploy-notes", revision: 1, served: true }}
        onClose={() => {}}
      />,
    );
    const served = await screen.findByRole("dialog", { name: "Delete revision 1 of deploy-notes?" });
    expect(within(served).getByText(/Revision 1 is the served one: the skill stops being served/)).toBeInTheDocument();
  });

  // Fails if a delete the server refuses reads as done, or closes the confirmation.
  it("keeps the confirmation open when the delete fails", async () => {
    vi.mocked(deleteSkill).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the delete could not be recorded" }),
    );
    const closed = vi.fn();
    const user = userEvent.setup();
    render(<DeleteSkillDialog target={{ namespace: "team", name: "deploy-notes", revision: 0 }} onClose={closed} />);
    const dialog = await screen.findByRole("dialog", { name: "Delete deploy-notes?" });
    await user.click(await within(dialog).findByRole("button", { name: "Delete" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/the delete could not be recorded/);
    expect(within(dialog).queryByText(/^Deleted/)).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(closed).toHaveBeenCalledWith(false);
  });

  // Fails if Delete is absent for a writer who is not an administrator, or live for one.
  it("shows it unavailable with the reason", async () => {
    signIn(["writer"], [grant("writer")]);
    const user = userEvent.setup();
    const { container, unmount } = render(
      <DeleteSkillButton
        target={{ namespace: "team", name: "deploy-notes", revision: 0 }}
        label="Delete…"
        onDeleted={() => {}}
      />,
    );
    const button = screen.getByRole("button", { name: "Delete…" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription("Needs admin on team. An admin of it can grant that.");
    await user.click(button);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(vi.mocked(getSkill)).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
    unmount();

    // An administrator of the skill's namespace opens the confirmation.
    signIn(["writer"], [grant("admin")]);
    const deleted = vi.fn();
    render(
      <DeleteSkillButton
        target={{ namespace: "team", name: "deploy-notes", revision: 0 }}
        label="Delete…"
        onDeleted={deleted}
      />,
    );
    const live = screen.getByRole("button", { name: "Delete…" });
    expect(live).not.toHaveAttribute("aria-disabled");
    await user.click(live);
    const dialog = await screen.findByRole("dialog", { name: "Delete deploy-notes?" });
    await user.click(await within(dialog).findByRole("button", { name: "Delete" }));
    await user.click(await within(dialog).findByRole("button", { name: "Done" }));
    expect(deleted).toHaveBeenCalledTimes(1);
  });
});
