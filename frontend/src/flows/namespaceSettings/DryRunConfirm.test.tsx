/** A dry run's step: the counts show before anything is confirmed, Confirm sends the dry
 *  run's hash, a subject that changed since is told and offered the dry run again, and
 *  Cancel sends nothing. */
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { render, screen } from "../../test/rtl";
import { DryRunConfirm } from "./DryRunConfirm";
import type { Preview } from "./fields";

const SUBJECT = { kind: "namespace", org: "acme", namespace: "team" } as const;
const PREVIEW: Preview = {
  hash: "a".repeat(64),
  counts: [
    { key: "meeting_maps", n: 3 },
    { key: "held", n: 1 },
  ],
};
const stale = new ApiError({
  status: 409,
  code: "PRECONDITION_FAILED",
  message: "changed",
  detail: { reason: "preview_changed" },
});

function step(props: Partial<Parameters<typeof DryRunConfirm>[0]> = {}) {
  const calls = { confirm: vi.fn(async () => undefined), rerun: vi.fn(async () => undefined), cancel: vi.fn() };
  render(
    <DryRunConfirm
      subject={SUBJECT}
      preview={PREVIEW}
      confirm={calls.confirm}
      rerun={calls.rerun}
      cancel={calls.cancel}
      {...props}
    />,
  );
  return calls;
}

describe("DryRunConfirm", () => {
  // Fails when a count is hidden before the confirm, or Confirm sends anything but the hash.
  it("shows the counts, and Confirm sends the dry run's hash", async () => {
    const { confirm } = step();
    const group = screen.getByRole("group", { name: "Dry run" });
    expect(group).toHaveTextContent("stored meeting maps are rewritten: 3");
    expect(group).toHaveTextContent("stored meeting maps a legal hold keeps, rewritten once it is released: 1");
    expect(confirm).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(confirm).toHaveBeenCalledWith(PREVIEW.hash);
    expect(await axeViolations(group)).toEqual([]);
  });

  // Fails when a stale preview is confirmed again, or the step closes instead of offering
  // the dry run again.
  it("after a 409 preview_changed says so and runs the dry run again", async () => {
    const { confirm, rerun } = step();
    confirm.mockRejectedValueOnce(stale);
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The namespace changed since the dry run. Run it again.",
    );
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Dry run" }));
    expect(rerun).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Confirm" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when another refusal of the same status is read as a stale preview.
  it("shows any other refusal in words and keeps Confirm", async () => {
    const { confirm } = step();
    confirm.mockRejectedValueOnce(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "Held by a hold.", detail: {} }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Held by a hold.");
    expect(screen.getByRole("button", { name: "Confirm" })).toBeInTheDocument();
  });

  // Fails when Cancel sends the change.
  it("Cancel sends nothing", async () => {
    const { confirm, rerun, cancel } = step();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(cancel).toHaveBeenCalledTimes(1);
    expect(confirm).not.toHaveBeenCalled();
    expect(rerun).not.toHaveBeenCalled();
  });

  // Fails when a dry run that found nothing to change can still be confirmed.
  it("shows a line in place of the counts, and keeps Confirm disabled when nothing changes", async () => {
    const { confirm } = step({ line: "No one on the list matches p@example.com.", nothing: true });
    const group = screen.getByRole("group", { name: "Dry run" });
    expect(group).toHaveTextContent("No one on the list matches p@example.com.");
    expect(group).not.toHaveTextContent("meeting maps");
    const button = screen.getByRole("button", { name: "Confirm" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(button);
    expect(confirm).not.toHaveBeenCalled();
  });

  // Fails when a confirm can be sent while another save of the dialog is out, which its
  // call could undo.
  it("keeps Confirm disabled while another save is out", async () => {
    const { confirm } = step({ locked: true });
    const button = screen.getByRole("button", { name: "Confirm" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(button);
    expect(confirm).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });
});
