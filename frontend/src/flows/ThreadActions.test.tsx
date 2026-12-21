import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as api from "../api";
import { ApiError } from "../lib/errors";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastErrorLine } from "../components/Toast";
import { ThreadActions } from "./ThreadActions";

vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastErrorLine: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    renameThread: vi.fn(async () => ({ updated: true })),
    createThreadRow: vi.fn(async () => ({ thread_id: "t1" })),
    deleteThread: vi.fn(async () => ({ total: 3 })),
    getConversationThread: vi.fn(async () => ({ found: false, msg_count: 0, agent: "" })),
  };
});

const identity = { org: "acme", namespace: "team" };
const thread = { thread_id: "t1", agent: "claude-code", title: "Deploy plan", label: "Deploy plan" };

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const WRITER_NEEDED = "Needs writer on team. An admin of it can grant that.";
const ADMIN_NEEDED = "Needs admin on team. An admin of it can grant that.";

describe("ThreadActions", () => {
  it("shows a role that reaches neither op both items unavailable, each with the role it needs", async () => {
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={WRITER_NEEDED}
        deleteReason={ADMIN_NEEDED}
        onChanged={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    const rename = await screen.findByRole("menuitem", { name: "Rename" });
    expect(rename).toHaveAttribute("aria-disabled", "true");
    expect(rename).toHaveAccessibleDescription(WRITER_NEEDED);
    const del = screen.getByRole("menuitem", { name: "Delete" });
    expect(del).toHaveAccessibleDescription(ADMIN_NEEDED);
    await userEvent.click(rename);
    expect(screen.queryByRole("dialog", { name: "Rename conversation" })).toBeNull();
    await userEvent.click(del);
    expect(confirmAction).not.toHaveBeenCalled();
    expect(api.deleteThread).not.toHaveBeenCalled();
  });

  it("renames a thread and deletes one with the thread id confirmed", async () => {
    vi.mocked(api.getConversationThread).mockResolvedValueOnce({
      found: true,
      msg_count: 3,
      agent: "claude-code",
      created_at: "2000-01-01 00:00:00",
    } as never);
    const onChanged = vi.fn();
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={null}
        deleteReason={null}
        onChanged={onChanged}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    const field = within(dialog).getByLabelText("Title");
    await userEvent.clear(field);
    await userEvent.type(field, "Release plan");
    await userEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(api.renameThread).toHaveBeenCalledWith(identity, "claude-code", "t1", "Release plan"));
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    await waitFor(() => expect(api.deleteThread).toHaveBeenCalledWith(identity, "claude-code", "t1"));
    expect(onChanged).toHaveBeenCalledTimes(2);
  });

  it("titles a thread built by appends, which has no row to update, by writing one", async () => {
    vi.mocked(api.getConversationThread).mockResolvedValueOnce({
      found: true,
      msg_count: 1,
      agent: "claude-code",
      created_at: null,
    } as never);
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={null}
        deleteReason={ADMIN_NEEDED}
        onChanged={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    await userEvent.clear(within(dialog).getByLabelText("Title"));
    await userEvent.type(within(dialog).getByLabelText("Title"), "Release plan");
    await userEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() =>
      expect(api.createThreadRow).toHaveBeenCalledWith(identity, "claude-code", "t1", "Release plan"),
    );
    expect(api.renameThread).not.toHaveBeenCalled();
  });

  it("writes the row when it was deleted after the read but turns remain", async () => {
    vi.mocked(api.getConversationThread)
      .mockResolvedValueOnce({ found: true, msg_count: 1, agent: "codex", created_at: "2000-01-01 00:00:00" } as never)
      .mockResolvedValueOnce({ found: true, msg_count: 1, agent: "cursor", created_at: null } as never);
    vi.mocked(api.renameThread).mockResolvedValueOnce({ updated: false });
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={null}
        deleteReason={ADMIN_NEEDED}
        onChanged={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(api.createThreadRow).toHaveBeenCalledWith(identity, "claude-code", "t1", "Deploy plan"));
  });

  it("renames as the agent that owns the thread's row, not the last writer", async () => {
    vi.mocked(api.getConversationThread).mockResolvedValueOnce({
      found: true,
      msg_count: 3,
      agent: "codex",
      created_at: "2000-01-01 00:00:00",
    } as never);
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={null}
        deleteReason={ADMIN_NEEDED}
        onChanged={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(api.renameThread).toHaveBeenCalledWith(identity, "codex", "t1", "Deploy plan"));
    expect(api.createThreadRow).not.toHaveBeenCalled();
  });

  const clickDelete = async () => {
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={WRITER_NEEDED}
        deleteReason={null}
        onChanged={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
  };

  it("deletes the whole session with one call, and says it is for good", async () => {
    await clickDelete();
    await waitFor(() => expect(toast).toHaveBeenCalledWith('Deleted "Deploy plan"', "ok"));
    // One call: the server's delete spans every agent's turns.
    expect(api.deleteThread).toHaveBeenCalledTimes(1);
    expect(api.deleteThread).toHaveBeenCalledWith(identity, "claude-code", "t1");
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Delete this session?",
        message: expect.stringContaining("removed for good. Memories learned from it stay."),
      }),
    );
  });

  it("says a delete that has not finished will be retried", async () => {
    vi.mocked(api.deleteThread).mockResolvedValueOnce({ total: 0, status: "in_progress", deleted_at: null });
    await clickDelete();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Delete did not finish; Loom retries it.", "info"));
  });

  it("says a session with none of the caller's turns is not theirs to delete", async () => {
    vi.mocked(api.deleteThread).mockRejectedValueOnce(new ApiError({ status: 404, code: "NOT_FOUND" }));
    await clickDelete();
    await waitFor(() =>
      expect(toastErrorLine).toHaveBeenCalledWith("This session is not yours to delete.", expect.any(ApiError)),
    );
  });

  it.each([
    [403, "part of session 't1' was written by another writer; an admin of 'team' can delete it"],
    [503, "your earlier session deletes have not finished; retry in a minute"],
  ])("says a %i refusal in the server's words", async (status, message) => {
    vi.mocked(api.deleteThread).mockRejectedValueOnce(new ApiError({ status, message }));
    await clickDelete();
    await waitFor(() => expect(toastErrorLine).toHaveBeenCalledWith(`${message}.`, expect.any(ApiError)));
  });

  it("says another failure as a failed delete", async () => {
    vi.mocked(api.deleteThread).mockRejectedValueOnce(new Error("down"));
    await clickDelete();
    await waitFor(() => expect(toastErrorLine).toHaveBeenCalledWith("Delete failed: down", expect.any(Error)));
  });

  it("writes no row for a conversation deleted while the rename was open, and reads the list again", async () => {
    vi.mocked(api.getConversationThread).mockResolvedValueOnce({ found: false, msg_count: 0, agent: "" } as never);
    const onChanged = vi.fn();
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={null}
        deleteReason={ADMIN_NEEDED}
        onChanged={onChanged}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("This conversation was deleted", "info"));
    expect(onChanged).toHaveBeenCalled();
    expect(api.renameThread).not.toHaveBeenCalled();
    expect(api.createThreadRow).not.toHaveBeenCalled();
  });

  it("titles a row another agent wrote after the read instead of writing over it", async () => {
    vi.mocked(api.getConversationThread)
      .mockResolvedValueOnce({ found: true, msg_count: 1, agent: "codex", created_at: "2000-01-01 00:00:00" } as never)
      .mockResolvedValueOnce({
        found: true,
        msg_count: 1,
        agent: "cursor",
        created_at: "2000-01-02 00:00:00",
      } as never);
    vi.mocked(api.renameThread).mockResolvedValueOnce({ updated: false });
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={null}
        deleteReason={ADMIN_NEEDED}
        onChanged={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(api.renameThread).toHaveBeenLastCalledWith(identity, "cursor", "t1", "Deploy plan"));
    expect(api.createThreadRow).not.toHaveBeenCalled();
  });

  it("asks to try again when the thread's row keeps changing under the rename", async () => {
    const head = { found: true, msg_count: 1, agent: "codex", created_at: "2000-01-01 00:00:00" } as never;
    vi.mocked(api.getConversationThread).mockResolvedValueOnce(head).mockResolvedValueOnce(head);
    vi.mocked(api.renameThread).mockResolvedValueOnce({ updated: false }).mockResolvedValueOnce({ updated: false });
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={null}
        deleteReason={ADMIN_NEEDED}
        onChanged={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "The conversation changed during the rename; try again",
    );
    expect(api.renameThread).toHaveBeenCalledTimes(2);
    expect(api.createThreadRow).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Rename conversation" })).toBeInTheDocument();
  });

  it("writes no row when the conversation went between the read and the update", async () => {
    vi.mocked(api.getConversationThread)
      .mockResolvedValueOnce({ found: true, msg_count: 1, agent: "codex", created_at: "2000-01-01 00:00:00" } as never)
      .mockResolvedValueOnce({ found: false, msg_count: 0, agent: "" } as never);
    vi.mocked(api.renameThread).mockResolvedValueOnce({ updated: false });
    const onChanged = vi.fn();
    render(
      <ThreadActions
        identity={identity}
        thread={thread}
        renameReason={null}
        deleteReason={ADMIN_NEEDED}
        onChanged={onChanged}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for Deploy plan" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("This conversation was deleted", "info"));
    expect(api.renameThread).toHaveBeenCalledWith(identity, "codex", "t1", "Deploy plan");
    expect(api.createThreadRow).not.toHaveBeenCalled();
    expect(onChanged).toHaveBeenCalled();
  });

  it("starts a rename of an untitled thread from an empty title, not the line the list shows", async () => {
    const untitled = { ...thread, title: "", label: "how do I deploy?" };
    render(
      <ThreadActions
        identity={identity}
        thread={untitled}
        renameReason={null}
        deleteReason={ADMIN_NEEDED}
        onChanged={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Actions for how do I deploy?" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename conversation" });
    expect(within(dialog).getByLabelText("Title")).toHaveValue("");
    expect(within(dialog).getByRole("button", { name: "Rename" })).toBeDisabled();
  });
});
