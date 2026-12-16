import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MarkOut } from "../../api/knowledge";
import { confirmSections } from "../../api/livingDocs";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { mark, part } from "./fixtures";
import { MarkCallout } from "./MarkCallout";

vi.mock("../../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/livingDocs")>()),
  confirmSections: vi.fn(),
}));
vi.mock("../Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../Toast")>()),
  toast: vi.fn(),
}));

const TARGET = { org: "acme", namespace: "team", sourceUri: "summaries/billing.md", revision: 6 };
const NOTE = "built from specs/billing.md, now revision 4, was 3: check it before relying on this page";

const sourcePart = (over: Parameters<typeof part>[0] = {}) =>
  part({
    key: "edge-1",
    kind: "derived_from",
    channel: "",
    declared: "",
    declared_in: "",
    state: "revised",
    repo: "",
    change_kind: "",
    latest_commit: "",
    place: null,
    source: {
      readable: true,
      state: "revised",
      namespace: "team",
      source_uri: "specs/billing.md",
      title: "Billing spec",
      revision: 3,
      revision_now: 4,
    },
    ...over,
  });

const builtFrom = (over: Partial<MarkOut> = {}): MarkOut =>
  mark({
    mark_id: "m-9",
    cause: "source",
    section: "",
    repos: [],
    first_commit: "",
    latest_commit: "",
    latest_commit_author: "",
    parts: [sourcePart()],
    note: NOTE,
    ...over,
  });

function renderCallout(m: MarkOut, onOpenSource = vi.fn()) {
  return render(
    <MarkCallout
      mark={m}
      id="c-9"
      target={TARGET}
      owner={{ kind: "loom" }}
      writeReason={null}
      onOpenSource={onOpenSource}
      onConfirmed={() => {}}
      onReload={() => {}}
    />,
  );
}

async function confirmWith(note: string) {
  await userEvent.click(screen.getByRole("button", { name: "Still accurate" }));
  const dialog = await screen.findByRole("dialog", { name: "Still accurate" });
  await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), note);
  await userEvent.click(within(dialog).getByRole("button", { name: "Still accurate" }));
}

describe("MarkCallout for a page built from other documents", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" }, whoami: null });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("prints the server's note as served, lists no part key, and opens the source, with no axe violation", async () => {
    const onOpenSource = vi.fn();
    const { container } = renderCallout(builtFrom(), onOpenSource);
    const region = screen.getByRole("region", { name: "Whole document" });
    expect(within(region).getByText(NOTE)).toBeInTheDocument();
    expect(region).not.toHaveTextContent("edge-1");
    await userEvent.click(within(region).getByRole("button", { name: "View source" }));
    expect(onOpenSource).toHaveBeenCalledWith("specs/billing.md", "team");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("confirms each open source at its revision now, the deleted one with its last revision", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    const deleted = sourcePart({
      key: "edge-2",
      state: "deleted",
      source: {
        readable: true,
        state: "deleted",
        namespace: "legal",
        source_uri: "terms.md",
        revision: 2,
        revision_now: 5,
      },
    });
    renderCallout(builtFrom({ parts: [sourcePart(), deleted] }));
    await confirmWith("Same totals");
    expect(confirmSections).toHaveBeenCalledWith(TARGET, TARGET.sourceUri, {
      confirm: [
        {
          section: "",
          seen_source: { namespace: "team", source_uri: "specs/billing.md", revision: 4, deleted: false },
        },
        { section: "", seen_source: { namespace: "legal", source_uri: "terms.md", revision: 5, deleted: true } },
      ],
      note: "Same totals",
      expected_revision: 6,
    });
  });

  it("lists each open source as Built from names it, in a source's state words", async () => {
    const returned = sourcePart({
      key: "edge-4",
      state: "returned",
      source: { readable: true, state: "returned", namespace: "team", source_uri: "specs/refunds.md", revision: 2 },
    });
    const deleted = sourcePart({
      key: "edge-5",
      state: "deleted",
      source: { readable: true, state: "deleted", namespace: "legal", source_uri: "terms.md", revision: 2 },
    });
    renderCallout(builtFrom({ parts: [sourcePart(), returned, deleted] }));
    await userEvent.click(screen.getByRole("button", { name: "Still accurate" }));
    const dialog = await screen.findByRole("dialog", { name: "Still accurate" });
    expect(
      within(dialog)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "Billing spec · Source revised",
      "specs/refunds.md · Back to the text used",
      // Another namespace's source is named with its namespace.
      "legal/terms.md · Source deleted",
    ]);
  });

  it("names the mark after the sources when a source is no longer available", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    const gone = sourcePart({ key: "edge-3", state: "gone", source: { readable: false, state: "gone" } });
    renderCallout(builtFrom({ parts: [sourcePart(), gone] }));
    await confirmWith("Still holds");
    expect(vi.mocked(confirmSections).mock.calls[0][2].confirm).toEqual([
      { section: "", seen_source: { namespace: "team", source_uri: "specs/billing.md", revision: 4, deleted: false } },
      { section: "", mark_id: "m-9" },
    ]);
  });

  it("shows the server's note on who can check a source the caller cannot read, in place of Still accurate", () => {
    const cannot = "Only someone who can read this page's sources can check this; ask a steward who can";
    const unread = sourcePart({ change_readable: false, source: { readable: false, state: "revised" } });
    renderCallout(builtFrom({ change_readable: false, cannot_check_note: cannot, parts: [unread] }));
    expect(screen.getByText(cannot)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Still accurate" })).toBeNull();
    expect(screen.queryByRole("button", { name: "View source" })).toBeNull();
  });

  it("prints the server's conflict note when the source moved on, and writes nothing", async () => {
    const moved = "Not confirmed: specs/billing.md is now at revision 5. Read that revision first.";
    vi.mocked(confirmSections).mockResolvedValue({
      outcome: "conflict",
      note: moved,
      confirm_results: [{ index: 0, section: "", result: "conflict" }],
    });
    renderCallout(builtFrom());
    await confirmWith("Same totals");
    expect(await screen.findByText(moved)).toBeInTheDocument();
  });
});
