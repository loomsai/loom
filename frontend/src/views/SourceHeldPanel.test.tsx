import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import type { HeldAnswer, HeldItem } from "../lib/knowledgeSources";
import { SEALING_UNAVAILABLE } from "../flows/HeldItemDialog";
import { SourceHeldPanel } from "./SourceHeldPanel";

const api = vi.hoisted(() => ({ knowledgeSourceHeld: vi.fn() }));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  ...api,
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const item = (n: number): HeldItem => ({
  item_id: `item-${n}`,
  source_uri: `kb://acme/runbook-${n}.md`,
  title: `Runbook ${n}`,
  kind: "api_key",
  revision: 2,
  chunk_idx: 0,
  preview: `deploy with [secret held: api_key 0a1b2c${n}d]`,
  held_at: "2026-11-02T10:00:00Z",
});
const answer = (over: Partial<HeldAnswer>): HeldAnswer => ({
  items: [],
  next_cursor: "",
  item_id: "",
  state: "",
  rewritten: false,
  revision: 0,
  ...over,
});
const ID = { org: "acme", namespace: "docs" };

function open(onChanged = vi.fn()) {
  render(<SourceHeldPanel org="acme" namespace="docs" name="wiki" onClose={vi.fn()} onChanged={onChanged} />);
  return onChanged;
}

describe("SourceHeldPanel", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("reads the list when it opens and says when nothing is held", async () => {
    api.knowledgeSourceHeld.mockResolvedValue(answer({}));
    open();
    expect(await screen.findByText("No held values.")).toBeInTheDocument();
    expect(api.knowledgeSourceHeld).toHaveBeenCalledTimes(1);
    expect(api.knowledgeSourceHeld).toHaveBeenCalledWith(ID, "wiki", {}, expect.anything());
  });

  it("offers Load more after a page that found none", async () => {
    api.knowledgeSourceHeld
      .mockResolvedValueOnce(answer({ next_cursor: "c1" }))
      .mockResolvedValueOnce(answer({ items: [item(2)] }));
    open();
    expect(await screen.findByText("None in the values read so far.")).toBeInTheDocument();
    expect(screen.queryByText("No held values.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Runbook 2")).toBeInTheDocument();
    expect(api.knowledgeSourceHeld).toHaveBeenLastCalledWith(ID, "wiki", { cursor: "c1" });
  });

  it("appends the next page with Load more, sending the cursor", async () => {
    api.knowledgeSourceHeld
      .mockResolvedValueOnce(answer({ items: [item(1)], next_cursor: "c1" }))
      .mockResolvedValueOnce(answer({ items: [item(2)] }));
    open();
    await screen.findByText("Runbook 1");
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Runbook 2")).toBeInTheDocument();
    expect(screen.getByText("Runbook 1")).toBeInTheDocument();
    expect(api.knowledgeSourceHeld).toHaveBeenLastCalledWith(ID, "wiki", { cursor: "c1" });
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("releases an item with confirm set to its id, then drops it from the list", async () => {
    api.knowledgeSourceHeld
      .mockResolvedValueOnce(answer({ items: [item(1), item(2)] }))
      .mockResolvedValueOnce(answer({ item_id: "item-1", state: "released", rewritten: true, revision: 3 }));
    const changed = open();
    const row = (await screen.findByText("Runbook 1")).closest("li")!;
    await userEvent.click(within(row).getByRole("button", { name: "Release" }));
    const dialog = await screen.findByRole("dialog", { name: "Release this held value?" });
    expect(within(dialog).queryByText("Deletes earlier versions of this document.")).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "Release" }));
    expect(api.knowledgeSourceHeld).toHaveBeenLastCalledWith(ID, "wiki", {
      action: "release",
      item_id: "item-1",
      confirm: "item-1",
    });
    expect(toast).toHaveBeenCalledWith("Released as revision 3", "ok");
    expect(screen.queryByText("Runbook 1")).toBeNull();
    expect(screen.getByText("Runbook 2")).toBeInTheDocument();
    expect(changed).toHaveBeenCalledTimes(1);
    // An item leaves the list without a new read.
    expect(api.knowledgeSourceHeld).toHaveBeenCalledTimes(2);
  });

  it("warns that a purge deletes earlier versions, and words a purge the next write applies", async () => {
    api.knowledgeSourceHeld
      .mockResolvedValueOnce(answer({ items: [item(1)] }))
      .mockResolvedValueOnce(answer({ item_id: "item-1", state: "purged", rewritten: false, revision: 2 }));
    open();
    const row = (await screen.findByText("Runbook 1")).closest("li")!;
    await userEvent.click(within(row).getByRole("button", { name: "Purge" }));
    const dialog = await screen.findByRole("dialog", { name: "Purge this held value?" });
    expect(within(dialog).getByText("Deletes earlier versions of this document.")).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Purge" }));
    expect(toast).toHaveBeenCalledWith("Purged; the next write of this document applies it", "ok");
    expect(await screen.findByText("No held values.")).toBeInTheDocument();
  });

  it("says when held values cannot be opened, and keeps the item", async () => {
    api.knowledgeSourceHeld.mockResolvedValueOnce(answer({ items: [item(1)] })).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "Held values cannot be opened",
        detail: { reason: "sealing_unavailable", retryable: false },
      }),
    );
    open();
    const row = (await screen.findByText("Runbook 1")).closest("li")!;
    await userEvent.click(within(row).getByRole("button", { name: "Release" }));
    const dialog = await screen.findByRole("dialog", { name: "Release this held value?" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Release" }));
    expect(await within(dialog).findByText(SEALING_UNAVAILABLE)).toBeInTheDocument();
    // No resend can pass: the dialog offers no button that sends the call again.
    expect(within(dialog).queryByRole("button", { name: "Release" })).toBeNull();
    expect(row).toBeInTheDocument();
    expect(api.knowledgeSourceHeld).toHaveBeenCalledTimes(2);
  });

  it("links each item to its document", async () => {
    api.knowledgeSourceHeld.mockResolvedValueOnce(answer({ items: [item(1)] }));
    open();
    const link = await screen.findByRole("link", { name: "Runbook 1" });
    expect(link.getAttribute("href")).toContain(`doc=${encodeURIComponent("kb://acme/runbook-1.md")}`);
  });
});
