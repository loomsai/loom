/** The guide dialog reads a namespace's guide, edits it from the revision it read, and on a
 *  save someone else got in first shows their text and saves again on top of it. */
import { describe, it, expect, vi, beforeEach } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, render, screen, fireEvent, waitFor, within } from "../test/rtl";
import { GuideDialog } from "./GuideDialog";
import * as api from "../api";
import { useStore } from "../lib/state";
import { toast } from "../components/Toast";
import { axeViolations } from "../test/axe";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getNamespaceGuide: vi.fn(),
    saveNamespaceGuide: vi.fn(),
    guideHistory: vi.fn(),
    getNamespace: vi.fn(),
  };
});
vi.mock("../components/Toast", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../components/Toast")>();
  return { ...actual, toast: vi.fn(), toastError: vi.fn() };
});

const GUIDE: api.NamespaceGuide = {
  found: true,
  revision: 3,
  content: "Keys: acct/<id>/plan",
  summary: "Per-account plans",
  note: "",
  updated_by: "process:sa:billing-bot",
  updated_at: "2026-10-21T10:00:00Z",
};

const open = (canEdit: boolean, onSaved = () => {}) =>
  render(<GuideDialog open onOpenChange={() => {}} org="o" namespace="billing" canEdit={canEdit} onSaved={onSaved} />);

/** Revision 2, as `namespace.guide_get` answers it by number. */
const EARLIER: api.NamespaceGuide = {
  ...GUIDE,
  revision: 2,
  content: "Keys: account/<id>",
  summary: "Accounts",
  updated_by: "human:alice",
};
const listed = (n: number, chars = 20): api.GuideRevision => ({
  revision: n,
  note: "",
  updated_by: "a@x",
  updated_at: "",
  chars,
});

/** Opens the dialog on a guide at revision 3 with its history shown, as a writer. */
async function openHistory(onSaved = () => {}, revisions = [listed(3), listed(2), listed(1)]) {
  vi.mocked(api.guideHistory).mockResolvedValue(revisions);
  vi.mocked(api.getNamespaceGuide).mockImplementation(async (_org, _namespace, opts) =>
    opts?.revision === 2 ? EARLIER : GUIDE,
  );
  open(true, onSaved);
  await userEvent.click(await screen.findByRole("button", { name: "History" }));
}

/** A read the test answers when it chooses. */
function held<T>() {
  let answer: (value: T) => void = () => {};
  const promise = new Promise<T>((resolve) => {
    answer = resolve;
  });
  return { promise, answer };
}

async function confirmRestore() {
  await userEvent.click(await screen.findByRole("button", { name: "Restore revision 2" }));
  const dialog = await screen.findByRole("dialog", { name: "Restore revision 2" });
  await userEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
}

beforeEach(() => {
  useStore.setState({ whoami: null });
  vi.mocked(toast).mockReset();
  vi.mocked(api.getNamespace).mockReset().mockResolvedValue(null);
  vi.mocked(api.getNamespaceGuide).mockReset().mockResolvedValue(GUIDE);
  vi.mocked(api.saveNamespaceGuide).mockReset();
  vi.mocked(api.guideHistory).mockReset().mockResolvedValue([]);
});

describe("GuideDialog", () => {
  it("shows the guide with its revision and writer, and no Edit to a reader", async () => {
    open(false);
    expect(await screen.findByText("Keys: acct/<id>/plan")).toBeInTheDocument();
    expect(screen.getByText(/Revision 3 by process:sa:billing-bot/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("offers a writer to write the first guide", async () => {
    vi.mocked(api.getNamespaceGuide).mockResolvedValue({ ...GUIDE, found: false, revision: 0, content: "" });
    open(true);
    expect(await screen.findByRole("button", { name: "Write the guide" })).toBeInTheDocument();
  });

  it("saves from the revision it read", async () => {
    vi.mocked(api.saveNamespaceGuide).mockResolvedValue({ written: true, conflict: false, revision: 4, current: null });
    const onSaved = vi.fn();
    open(true, onSaved);
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await userEvent.type(screen.getByLabelText("Guide (Markdown)"), "{Enter}Tag stale");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    // The summary was not edited, so it is not sent: the server keeps the current one.
    expect(api.saveNamespaceGuide).toHaveBeenCalledWith("o", "billing", {
      content: "Keys: acct/<id>/plan\nTag stale",
      note: "",
      expected_revision: 3,
    });
  });

  it("closes an open editor when a reason appears, and saves nothing", async () => {
    const view = open(true);
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Guide (Markdown)")).toBeInTheDocument();
    view.rerender(
      <GuideDialog
        open
        onOpenChange={() => {}}
        org="o"
        namespace="billing"
        canEdit={false}
        editReason="Needs writer on billing. An admin of it can grant that."
        onSaved={() => {}}
      />,
    );
    await waitFor(() => expect(screen.queryByLabelText("Guide (Markdown)")).toBeNull());
    expect(api.saveNamespaceGuide).not.toHaveBeenCalled();
  });

  it("on a conflict keeps the draft, shows the newer text and saves on top of it", async () => {
    const newer = {
      ...GUIDE,
      revision: 4,
      content: "Keys: acct/<id>/plan\nTag tier:N",
      summary: "Plans and tiers",
      updated_by: "human:bob",
    };
    vi.mocked(api.saveNamespaceGuide)
      .mockResolvedValueOnce({ written: false, conflict: true, revision: 4, current: newer })
      .mockResolvedValueOnce({ written: true, conflict: false, revision: 5, current: null });
    const onSaved = vi.fn();
    open(true, onSaved);
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await userEvent.clear(screen.getByLabelText("Guide (Markdown)"));
    await userEvent.type(screen.getByLabelText("Guide (Markdown)"), "mine");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/Revision 4 by human:bob.* was saved while you edited/)).toBeInTheDocument();
    expect(screen.getByText(/Tag tier:N/)).toBeInTheDocument();
    expect(screen.getByText("Their summary: Plans and tiers")).toBeInTheDocument();
    expect(screen.getByLabelText("Guide (Markdown)")).toHaveValue("mine");
    expect(onSaved).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const second = vi.mocked(api.saveNamespaceGuide).mock.calls[1]?.[2];
    expect(second?.expected_revision).toBe(4);
    // The untouched summary field took theirs, and is not sent back over it.
    expect(screen.getByLabelText(/Summary/)).toHaveValue("Plans and tiers");
    expect(second).not.toHaveProperty("summary");
  });

  it("sends an edited summary, and keeps it over a newer one after a conflict", async () => {
    const newer = { ...GUIDE, revision: 4, summary: "Plans and tiers", updated_by: "human:bob" };
    vi.mocked(api.saveNamespaceGuide)
      .mockResolvedValueOnce({ written: false, conflict: true, revision: 4, current: newer })
      .mockResolvedValueOnce({ written: true, conflict: false, revision: 5, current: null });
    const onSaved = vi.fn();
    open(true, onSaved);
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await userEvent.clear(screen.getByLabelText(/Summary/));
    await userEvent.type(screen.getByLabelText(/Summary/), "Mine");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/was saved while you edited/)).toBeInTheDocument();
    expect(vi.mocked(api.saveNamespaceGuide).mock.calls[0]?.[2]).toMatchObject({ summary: "Mine" });
    expect(screen.getByLabelText(/Summary/)).toHaveValue("Mine");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(vi.mocked(api.saveNamespaceGuide).mock.calls[1]?.[2]).toMatchObject({
      summary: "Mine",
      expected_revision: 4,
    });
  });

  it("lists the earlier revisions under History, without the one shown", async () => {
    const revision = (n: number, note = "") => ({
      revision: n,
      summary: "Plans",
      note,
      updated_by: "a@x",
      updated_at: "",
      chars: 20,
    });
    vi.mocked(api.guideHistory).mockResolvedValueOnce([revision(3), revision(2, "split the tiers"), revision(1)]);
    open(false);
    await userEvent.click(await screen.findByRole("button", { name: "History" }));
    expect(await screen.findByText("Revision 2 by a@x")).toBeInTheDocument();
    expect(screen.getByText("— split the tiers")).toBeInTheDocument();
    expect(screen.getByText("Revision 1 by a@x")).toBeInTheDocument();
    expect(screen.queryByText("Revision 3 by a@x")).toBeNull();
    // The summary says what the namespace holds, not why a revision changed.
    expect(screen.queryByText(/— Plans/)).toBeNull();
    // A reader with no reason to show is offered no restore, as it is offered no Edit.
    expect(screen.queryByRole("button", { name: /^Restore/ })).toBeNull();
  });

  it("offers Retry when the history fails to read", async () => {
    vi.mocked(api.guideHistory).mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce([]);
    open(false);
    await userEvent.click(await screen.findByRole("button", { name: "History" }));
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.guideHistory).toHaveBeenCalledTimes(2));
  });

  it("shows why the current revision changed beside its byline", async () => {
    vi.mocked(api.getNamespaceGuide).mockResolvedValue({ ...GUIDE, note: "added the tier keys" });
    open(false);
    expect(await screen.findByText("— added the tier keys")).toBeInTheDocument();
  });

  it("offers no History on a guide's first revision", async () => {
    vi.mocked(api.getNamespaceGuide).mockResolvedValue({ ...GUIDE, revision: 1 });
    open(false);
    expect(await screen.findByText(/Revision 1/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "History" })).toBeNull();
  });

  it("a guide restore writes a new revision", async () => {
    vi.mocked(api.saveNamespaceGuide).mockResolvedValue({ written: true, conflict: false, revision: 4, current: null });
    const onSaved = vi.fn();
    await openHistory(onSaved);
    expect(await axeViolations(screen.getByRole("dialog", { name: "Guide for billing" }))).toEqual([]);
    await userEvent.click(await screen.findByRole("button", { name: "Restore revision 2" }));
    // The confirmation shows the text that becomes the guide and what the write does.
    const dialog = await screen.findByRole("dialog", { name: "Restore revision 2" });
    expect(dialog).toHaveTextContent("Keys: account/<id>");
    expect(dialog).toHaveTextContent("A new revision is written with it; nothing is deleted.");
    expect(api.getNamespaceGuide).toHaveBeenLastCalledWith("o", "billing", { revision: 2 });
    expect(api.saveNamespaceGuide).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    // On top of the revision the dialog read, with the earlier text and a note that says
    // so; the summary is not sent, so the current one stays.
    expect(api.saveNamespaceGuide).toHaveBeenCalledWith("o", "billing", {
      content: "Keys: account/<id>",
      note: "Restored revision 2",
      expected_revision: 3,
    });
    expect(toast).toHaveBeenCalledWith("Restored revision 2 as revision 4", "ok");
  });

  it("a guide that moved since it was read refuses the restore, and shows what it holds now", async () => {
    const newer = { ...GUIDE, revision: 4, content: "Keys: acct/<id>/plan\nTag tier:N", updated_by: "human:bob" };
    vi.mocked(api.saveNamespaceGuide).mockResolvedValue({
      written: false,
      conflict: true,
      revision: 4,
      current: newer,
    });
    const onSaved = vi.fn();
    await openHistory(onSaved);
    await confirmRestore();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.stringMatching(
          /^Revision 4 by human:bob.* was saved while you read the guide\. Nothing was restored\.$/,
        ),
        "info",
      ),
    );
    expect(await screen.findByText(/Tag tier:N/)).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Restore revision 2" })).toBeNull();
    expect(onSaved).not.toHaveBeenCalled();
    // The list is read again, so the revision that refused it is in it.
    await waitFor(() => expect(api.guideHistory).toHaveBeenCalledTimes(2));
  });

  it("keeps the confirmation open with the reason when the save fails", async () => {
    vi.mocked(api.saveNamespaceGuide).mockRejectedValue(new Error("another edit of this guide is being saved"));
    await openHistory();
    await confirmRestore();
    const dialog = await screen.findByRole("dialog", { name: "Restore revision 2" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("another edit of this guide is being saved");
  });

  it("says so when the earlier text is the guide's own, and writes nothing", async () => {
    vi.mocked(api.saveNamespaceGuide).mockResolvedValue({
      written: false,
      conflict: false,
      revision: 3,
      current: null,
    });
    const onSaved = vi.fn();
    await openHistory(onSaved);
    await confirmRestore();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("The guide already reads as revision 2", "info"));
    expect(onSaved).not.toHaveBeenCalled();
    // The guide is the one the dialog read: it is not read again.
    expect(api.getNamespaceGuide).toHaveBeenCalledTimes(2);
  });

  it("shows the guide someone else saved with the earlier text, and writes nothing", async () => {
    // The same text was saved after the dialog read the guide: the save answers unwritten
    // at the newer revision, not a conflict.
    vi.mocked(api.saveNamespaceGuide).mockResolvedValue({
      written: false,
      conflict: false,
      revision: 4,
      current: null,
    });
    const onSaved = vi.fn();
    await openHistory(onSaved);
    const newer = { ...GUIDE, revision: 4, content: EARLIER.content, updated_by: "human:bob" };
    vi.mocked(api.getNamespaceGuide).mockImplementation(async (_org, _namespace, opts) =>
      opts?.revision === 2 ? EARLIER : newer,
    );
    await confirmRestore();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("The guide already reads as revision 2", "info"));
    expect(await screen.findByText(/Revision 4 by human:bob/)).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Restore revision 2" })).toBeNull();
    expect(onSaved).not.toHaveBeenCalled();
    // The list is read again, so the revision that holds the text is in it.
    await waitFor(() => expect(api.guideHistory).toHaveBeenCalledTimes(2));
  });

  it("holds Restore busy while its revision is read, and reads no second one", async () => {
    await openHistory();
    const read = held<api.NamespaceGuide>();
    vi.mocked(api.getNamespaceGuide).mockImplementation(() => read.promise);
    const second = await screen.findByRole("button", { name: "Restore revision 2" });
    await userEvent.click(second);
    await waitFor(() => expect(second).toHaveAttribute("aria-busy", "true"));
    // A press on another revision while that one is read asks for nothing.
    await userEvent.click(screen.getByRole("button", { name: "Restore revision 1" }));
    expect(api.getNamespaceGuide).toHaveBeenCalledTimes(2);
    expect(api.getNamespaceGuide).toHaveBeenLastCalledWith("o", "billing", { revision: 2 });
    read.answer(EARLIER);
    expect(await screen.findByRole("dialog", { name: "Restore revision 2" })).toHaveTextContent("Keys: account/<id>");
    expect(second).not.toHaveAttribute("aria-busy");
  });

  it("drops a revision read for a restore once the editor opened", async () => {
    await openHistory();
    const read = held<api.NamespaceGuide>();
    vi.mocked(api.getNamespaceGuide).mockImplementation(() => read.promise);
    await userEvent.click(await screen.findByRole("button", { name: "Restore revision 2" }));
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    await act(async () => {
      read.answer(EARLIER);
      await read.promise;
    });
    // No confirmation opens over the draft, which confirming would close unsaved.
    expect(screen.queryByRole("dialog", { name: "Restore revision 2" })).toBeNull();
    expect(screen.getByLabelText("Guide (Markdown)")).toHaveValue("Keys: acct/<id>/plan");
  });

  it("drops a revision read for a restore once the caller's role no longer saves", async () => {
    vi.mocked(api.guideHistory).mockResolvedValue([listed(3), listed(2), listed(1)]);
    const view = open(true);
    await userEvent.click(await screen.findByRole("button", { name: "History" }));
    const read = held<api.NamespaceGuide>();
    vi.mocked(api.getNamespaceGuide).mockImplementation(() => read.promise);
    await userEvent.click(await screen.findByRole("button", { name: "Restore revision 2" }));
    expect(api.getNamespaceGuide).toHaveBeenLastCalledWith("o", "billing", { revision: 2 });
    view.rerender(
      <GuideDialog
        open
        onOpenChange={() => {}}
        org="o"
        namespace="billing"
        canEdit={false}
        editReason="Needs writer on billing. An admin of it can grant that."
        onSaved={() => {}}
      />,
    );
    await act(async () => {
      read.answer(EARLIER);
      await read.promise;
    });
    // No confirmation opens: its Restore would close it with no write and no message.
    expect(screen.queryByRole("dialog", { name: "Restore revision 2" })).toBeNull();
    expect(api.saveNamespaceGuide).not.toHaveBeenCalled();
  });

  it("offers no restore of a revision that cleared the guide", async () => {
    await openHistory(() => {}, [listed(3), listed(2, 0), listed(1)]);
    expect(await screen.findByRole("button", { name: "Restore revision 1" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restore revision 2" })).toBeNull();
  });

  it("shows a restore unavailable with the reason an edit gives", async () => {
    const reason = "Needs writer on billing. An admin of it can grant that.";
    vi.mocked(api.guideHistory).mockResolvedValue([listed(3), listed(2), listed(1)]);
    render(
      <GuideDialog
        open
        onOpenChange={() => {}}
        org="o"
        namespace="billing"
        canEdit={false}
        editReason={reason}
        onSaved={() => {}}
      />,
    );
    await userEvent.click(await screen.findByRole("button", { name: "History" }));
    const restore = await screen.findByRole("button", { name: "Restore revision 2" });
    expect(restore).toHaveAccessibleDescription(reason);
    await userEvent.click(restore);
    expect(api.getNamespaceGuide).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog", { name: "Restore revision 2" })).toBeNull();
  });
});

describe("GuideDialog under a namespace's review rule", () => {
  // A token made for an agent that holds the writer role.
  const SERVICE_ACCOUNT: api.WhoAmI = {
    authenticated: true,
    subject: "sa:release-bot",
    org: "o",
    roles: ["USER"],
    is_service_account: true,
  };
  const NEEDS_A_PERSON = "This namespace requires independent review: a person saves the guide.";
  const row = (review_policy?: string): api.NamespaceInfo => ({
    namespace: "billing",
    owner_email: "owner@example.com",
    description: "",
    tags: [],
    active: true,
    consolidation_enabled: false,
    conflict_threshold: null,
    review_policy,
    created_at: "",
    updated_at: "",
  });

  // Fails when Edit or Restore takes a press the server would refuse, or says another reason.
  it("offers no edit where the save would be refused", async () => {
    useStore.setState({ whoami: SERVICE_ACCOUNT });
    vi.mocked(api.getNamespace).mockResolvedValue(row("independent"));
    await openHistory();
    const edit = screen.getByRole("button", { name: "Edit" });
    expect(edit).toHaveAttribute("aria-disabled", "true");
    expect(edit).toHaveAccessibleDescription(NEEDS_A_PERSON);
    await userEvent.click(edit);
    expect(screen.queryByLabelText("Guide (Markdown)")).toBeNull();
    const restore = await screen.findByRole("button", { name: "Restore revision 2" });
    expect(restore).toHaveAccessibleDescription(NEEDS_A_PERSON);
    await userEvent.click(restore);
    expect(screen.queryByRole("dialog", { name: "Restore revision 2" })).toBeNull();
    // The row is read once, as the dialog opens, and only the guide shown was read.
    expect(api.getNamespace).toHaveBeenCalledTimes(1);
    expect(vi.mocked(api.getNamespace).mock.calls[0][0]).toEqual({ org: "o", namespace: "billing" });
    expect(api.getNamespaceGuide).toHaveBeenCalledTimes(1);
    expect(api.saveNamespaceGuide).not.toHaveBeenCalled();
  });

  // Fails when a draft, or a namespace with no guide yet, opens the editor before the rule is known.
  it.each<[string, Partial<Parameters<typeof GuideDialog>[0]>, api.NamespaceGuide]>([
    ["a draft", { initialContent: "Keys: acct/<id>/tier" }, GUIDE],
    ["a namespace with no guide", { startEditing: true }, { ...GUIDE, found: false, revision: 0, content: "" }],
  ])("opens no editor on %s where the save would be refused", async (_what, props, guide) => {
    useStore.setState({ whoami: SERVICE_ACCOUNT });
    // A stored word this dashboard does not set reads as on.
    vi.mocked(api.getNamespace).mockResolvedValue(row("two_person"));
    vi.mocked(api.getNamespaceGuide).mockResolvedValue(guide);
    render(
      <GuideDialog open onOpenChange={() => {}} org="o" namespace="billing" canEdit onSaved={() => {}} {...props} />,
    );
    const edit = await screen.findByRole("button", { name: guide.found ? "Edit" : "Write the guide" });
    expect(edit).toHaveAccessibleDescription(NEEDS_A_PERSON);
    expect(screen.queryByLabelText("Guide (Markdown)")).toBeNull();
  });

  // Fails when a rule that is off, or a read that failed, takes Edit from a caller the
  // server may let save: a failed read leaves the server to refuse.
  it.each<[string, () => Promise<api.NamespaceInfo | null>]>([
    ["is off", async () => row("off")],
    ["is not served", async () => row()],
    ["could not be read", async () => Promise.reject(new Error("lost"))],
  ])("leaves Edit to a service account when the rule %s", async (_what, read) => {
    useStore.setState({ whoami: SERVICE_ACCOUNT });
    vi.mocked(api.getNamespace).mockImplementation(read);
    open(true);
    const edit = await screen.findByRole("button", { name: "Edit" });
    expect(edit).not.toHaveAttribute("aria-disabled");
    await userEvent.click(edit);
    expect(screen.getByLabelText("Guide (Markdown)")).toBeInTheDocument();
  });

  // Fails when a person's dialog makes the added read.
  it("a person's dialog reads no namespace row", async () => {
    useStore.setState({ whoami: { ...SERVICE_ACCOUNT, subject: "me@example.com", is_service_account: false } });
    open(true);
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Guide (Markdown)")).toBeInTheDocument();
    expect(api.getNamespace).not.toHaveBeenCalled();
  });

  // Fails when a caller who is offered no edit is read the row an edit would need.
  it("a reader's dialog reads no namespace row", async () => {
    useStore.setState({ whoami: SERVICE_ACCOUNT });
    open(false);
    expect(await screen.findByText("Keys: acct/<id>/plan")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(api.getNamespace).not.toHaveBeenCalled();
  });
});
