import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CONFIRM_MAX, confirmSections } from "../../api/livingDocs";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { toast } from "../Toast";
import { mark } from "./fixtures";
import { type GroupItem, GroupConfirmDialog } from "./GroupConfirmDialog";

vi.mock("../../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/livingDocs")>()),
  confirmSections: vi.fn(),
}));
vi.mock("../Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../Toast")>()),
  toast: vi.fn(),
}));

const TITLE = "Confirm all back to anchored text (2)";
const item = (namespace: string, title: string, section: string, n = 0): GroupItem => ({
  org: "acme",
  namespace,
  sourceUri: `loom://${title}`,
  title,
  mark: mark({ mark_id: `${title}-${n}`, section, trust: "back" }),
});

function open(items: GroupItem[], writerReason: (ns: string) => string | null = () => null) {
  const onDone = vi.fn();
  render(
    <GroupConfirmDialog
      open
      onOpenChange={() => {}}
      title={TITLE}
      items={items}
      writerReason={writerReason}
      onDone={onDone}
    />,
  );
  return { dialog: screen.getByRole("dialog", { name: TITLE }), onDone };
}

const send = async (dialog: HTMLElement) => {
  await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), "Code came back");
  await userEvent.click(within(dialog).getByRole("button", { name: TITLE }));
};

describe("GroupConfirmDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists the sections it closes, with no axe violation", async () => {
    const { dialog } = open([item("team", "Setup", "Install"), item("team", "Runbook", "Deploy")]);
    expect(dialog).toHaveTextContent("These sections:");
    expect(within(dialog).getByText("Install")).toBeInTheDocument();
    expect(within(dialog).getByText("Deploy")).toBeInTheDocument();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("sends one call per document, a document's calls one after another of at most the op's bound", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    const many = Array.from({ length: CONFIRM_MAX + 1 }, (_, n) => item("team", "Setup", `Step ${n}`, n));
    const { dialog, onDone } = open([...many, item("team", "Runbook", "Deploy")]);
    await send(dialog);
    const calls = vi.mocked(confirmSections).mock.calls;
    // Setup's second call waits for its first; Runbook's goes beside it.
    expect(calls.map(([, uri, body]) => [uri, body.confirm.length])).toEqual([
      ["loom://Setup", CONFIRM_MAX],
      ["loom://Runbook", 1],
      ["loom://Setup", 1],
    ]);
    expect(onDone).toHaveBeenCalled();
  });

  it("sends at most four documents at once", async () => {
    let inFlight = 0;
    let most = 0;
    vi.mocked(confirmSections).mockImplementation(async () => {
      most = Math.max(most, ++inFlight);
      await new Promise((r) => setTimeout(r, 5));
      inFlight--;
      return { outcome: "updated", confirm_results: [] };
    });
    const docs = Array.from({ length: 9 }, (_, n) => item("team", `Doc ${n}`, "Intro"));
    const { dialog } = open(docs);
    await send(dialog);
    await waitFor(() => expect(confirmSections).toHaveBeenCalledTimes(9));
    expect(most).toBe(4);
  });

  it("says which documents were not confirmed, and reads the list again for the others", async () => {
    vi.mocked(confirmSections)
      .mockResolvedValueOnce({ outcome: "updated", confirm_results: [] })
      .mockResolvedValueOnce({
        outcome: "updated",
        confirm_results: [{ index: 0, section: "Deploy", result: "conflict" }],
        note: "Not confirmed: Deploy changed again in 89abcdef0123. Read that change first.",
      });
    const { dialog, onDone } = open([item("team", "Setup", "Install"), item("team", "Runbook", "Deploy")]);
    await send(dialog);
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "Documents not confirmed: 1. Not confirmed: Deploy changed again in 89abcdef0123. Read that change first.",
    );
    expect(onDone).toHaveBeenCalled();
  });

  // Fails when a document an older server confirmed nothing of counts as confirmed.
  it("says a confirm the server did not apply, and counts that document as not confirmed", async () => {
    vi.mocked(confirmSections)
      .mockResolvedValueOnce({ outcome: "updated", confirm_results: [] })
      .mockResolvedValueOnce({ outcome: "updated", ignored_args: ["confirm"] });
    const { dialog, onDone } = open([item("team", "Setup", "Install"), item("team", "Runbook", "Deploy")]);
    await send(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      `Documents not confirmed: 1. Not applied by this server: ${TITLE}. Try again after the upgrade.`,
    );
    expect(toast).toHaveBeenCalledExactlyOnceWith("Documents confirmed: 1.", "ok");
    expect(onDone).toHaveBeenCalled();
  });

  it("stays in view with why when the caller writes none of the documents", () => {
    const { dialog } = open([item("ops", "Runbook", "Deploy")], () => "Needs writer on ops.");
    expect(within(dialog).getByText("Left out: Runbook. Needs writer on ops.")).toBeInTheDocument();
    const confirm = within(dialog).getByRole("button", { name: TITLE });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(confirm).toHaveAccessibleDescription("None of these documents is one you can write.");
  });
});
