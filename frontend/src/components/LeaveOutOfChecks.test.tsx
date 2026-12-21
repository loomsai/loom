/**
 * Leave out of content checks: one knowledge.update_metadata `check: false`, the document then
 * said to be left out; a server that did not apply `check` and a failed call leave it as it was.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  updateKnowledgeMetadata: vi.fn(),
}));
vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));
import { updateKnowledgeMetadata } from "../api";
import { LeaveOutOfChecks } from "./LeaveOutOfChecks";
import { toast, toastError } from "./Toast";

type Answer = Awaited<ReturnType<typeof updateKnowledgeMetadata>>;

function show(left = false, reason: string | null = null) {
  const onLeft = vi.fn();
  render(
    <LeaveOutOfChecks
      org="acme"
      namespace="team"
      sourceUri="docs/big.md"
      reason={reason}
      left={left}
      onLeft={onLeft}
    />,
  );
  return onLeft;
}

const button = () => screen.getByRole("button", { name: "Leave out of content checks" });

beforeEach(() => {
  vi.mocked(updateKnowledgeMetadata).mockReset();
  vi.mocked(toast).mockReset();
  vi.mocked(toastError).mockReset();
});
afterEach(cleanup);

describe("LeaveOutOfChecks", () => {
  it("sends check: false once and reports the document left out", async () => {
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({} as Answer);
    const onLeft = show();
    fireEvent.click(button());
    await waitFor(() => expect(onLeft).toHaveBeenCalledWith("docs/big.md"));
    expect(updateKnowledgeMetadata).toHaveBeenCalledTimes(1);
    expect(updateKnowledgeMetadata).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, "docs/big.md", {
      check: false,
    });
  });

  it("says a document already left out, with no button", () => {
    show(true);
    expect(screen.getByRole("status")).toHaveTextContent("Left out of content checks.");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("a server that did not apply check leaves the document in and says so", async () => {
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({ ignored_args: ["check"] } as unknown as Answer);
    const onLeft = show();
    fireEvent.click(button());
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Not applied by this server: Leave out of content checks. Try again after the upgrade.",
    );
    expect(button()).toBeInTheDocument();
    expect(toast).not.toHaveBeenCalled();
    expect(toastError).not.toHaveBeenCalled();
    expect(onLeft).not.toHaveBeenCalled();
  });

  it("a failed call is said and leaves the document in", async () => {
    const boom = new Error("boom");
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(boom);
    const onLeft = show();
    fireEvent.click(button());
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Couldn't leave docs/big.md out of content checks", boom),
    );
    expect(onLeft).not.toHaveBeenCalled();
  });

  it("a caller who cannot write the document gets the reason and no call", () => {
    show(false, "Needs writer access to team");
    fireEvent.click(button());
    expect(updateKnowledgeMetadata).not.toHaveBeenCalled();
  });
});
