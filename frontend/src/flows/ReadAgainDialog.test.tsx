/**
 * Read again: the update's check comes before the statement, the notice shows once the
 * check passed, Read again stays off until the box is ticked and sends the channel with
 * the statement; a refused check names the channel, and an older build's answer keeps the
 * dialog open.
 */
import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { updateKnowledgeSource } from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations, unlabeledControls } from "../test/axe";
import { ReadAgainDialog, readAgainBody } from "./ReadAgainDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  updateKnowledgeSource: vi.fn(),
}));

const NOTICE = "Loom now reads the public messages of this channel again.";
const NOT_APPLIED = "Not applied by this server: reading the channel again. Try again after the upgrade.";
const LEADERSHIP = { id: "C0123ABCD", name: "leadership", status: "channel_private", read_from: "" };
const UPDATED = {
  name: "eng-slack",
  items: [],
  include: [],
  config: {},
  added: [],
  removed: [],
  probe: { documents: 0, more: false, sample: [] },
};
const asked = () =>
  new ApiError({
    status: 422,
    code: "BAD_CONFIG",
    message: "members_notified: …",
    detail: { reason: "members_not_notified", notice: NOTICE, channels: [{ ...LEADERSHIP, status: "ok" }] },
  });

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({ sessionExpired: false });
});
afterEach(() => cleanup());

function open(days = 30) {
  const onDone = vi.fn();
  const onClose = vi.fn();
  render(
    <ReadAgainDialog
      org="acme"
      namespace="eng"
      source="eng-slack"
      channel={LEADERSHIP}
      backfillDays={days}
      onDone={onDone}
      onClose={onClose}
    />,
  );
  return { onDone, onClose };
}

describe("ReadAgainDialog", () => {
  it("says what it checks and what it reads", () => {
    expect(readAgainBody("#leadership", 30)).toBe(
      "Loom checks that #leadership is public, not shared with another organisation, and that the app is in it. It then reads the channel from now, and threads started in the 30 days before.",
    );
    expect(readAgainBody("#leadership", 0)).toMatch(/It then reads the channel from now on\.$/);
  });

  it("checks before the box, shows the notice, and sends the channel with the statement", async () => {
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(asked()).mockResolvedValueOnce(UPDATED);
    const { onDone, onClose } = open();
    expect(screen.getByRole("dialog", { name: "Read #leadership again" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
    const read = screen.getByRole("button", { name: "Read again" });
    expect(read).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({ read_again: ["C0123ABCD"] });
    expect(await screen.findByText(NOTICE)).toBeInTheDocument();
    expect(screen.getByText("Post this in #leadership before you tick the box below.")).toBeInTheDocument();
    const box = screen.getByRole("checkbox", {
      name: "I've told the members of #leadership that Loom reads this channel again, including threads started in the last 30 days",
    });
    expect(read).toBeDisabled();
    // After its check: the notice, the box tied to its help and the notice, no unnamed control.
    expect(box.getAttribute("aria-describedby")?.split(" ")).toHaveLength(3);
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
    await userEvent.click(box);
    await userEvent.click(read);
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[1]?.[2]).toEqual({
      read_again: ["C0123ABCD"],
      members_notified: true,
    });
    expect(onClose).toHaveBeenCalled();
  });

  it("names the channel a refused check could not read", async () => {
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "SOURCE_UNREACHABLE",
        message: "refused",
        detail: { channels: [{ id: "C0123ABCD", name: "leadership", reason: "channel_private" }] },
      }),
    );
    open();
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText("#leadership is private. Loom reads public channels only.")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check again" })).toBeEnabled();
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("says an older build answered when one refuses the check or the save", async () => {
    const older = () =>
      new ApiError({
        status: 422,
        code: "BAD_CONFIG",
        message: "name a channel to add or remove, mine_decisions or repo",
      });
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(older())
      .mockRejectedValueOnce(asked())
      .mockRejectedValueOnce(older());
    const { onDone, onClose } = open();
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("status")).toHaveTextContent(NOT_APPLIED);
    expect(screen.queryByRole("checkbox")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Check again" }));
    await userEvent.click(await screen.findByRole("checkbox"));
    await userEvent.click(screen.getByRole("button", { name: "Read again" }));
    expect(await screen.findByRole("status")).toHaveTextContent(NOT_APPLIED);
    expect(onDone).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails when a save an older build answered without `read_again` reads as done.
  it("keeps the dialog open when the save's answer names read_again as ignored", async () => {
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(asked())
      .mockResolvedValueOnce({ ...UPDATED, ignored_args: ["read_again"] });
    const { onDone, onClose } = open();
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    await userEvent.click(await screen.findByRole("checkbox"));
    await userEvent.click(screen.getByRole("button", { name: "Read again" }));
    expect(await screen.findByRole("status")).toHaveTextContent(NOT_APPLIED);
    expect(onDone).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });
});
