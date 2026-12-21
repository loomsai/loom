import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { MarkOut, PartOut } from "../../api/knowledge";
import { confirmSections } from "../../api/livingDocs";
import { decisionConfirm, forgetDecisionVersions } from "../../lib/decisionParts";
import { ApiError } from "../../lib/errors";
import { openParts } from "../../lib/trust";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { toast } from "../Toast";
import {
  CANNOT_CHECK_DECISIONS,
  D2_SCENARIO,
  D_KEY,
  D_SCENARIO,
  decisionMark,
  decisionPart,
  hiddenPart,
  mark,
  part,
} from "./fixtures";
import { StillAccurateDialog } from "./StillAccurateDialog";

vi.mock("../../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/livingDocs")>()),
  confirmSections: vi.fn(),
}));
vi.mock("../Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../Toast")>()),
  toast: vi.fn(),
}));

const TARGET = { org: "acme", namespace: "team", sourceUri: "loom://docs/setup.md", revision: 3 };

function open(over: { onConfirmed?: () => void; onReload?: () => void; onOpenChange?: (o: boolean) => void } = {}) {
  render(
    <StillAccurateDialog
      open
      onOpenChange={over.onOpenChange ?? (() => {})}
      target={TARGET}
      mark={mark({ parts: [part(), part({ key: "sym:b", declared: "load", state: "moved", change_kind: "" })] })}
      mode="confirm"
      onConfirmed={over.onConfirmed ?? (() => {})}
      onReload={over.onReload ?? (() => {})}
    />,
  );
  return screen.getByRole("dialog", { name: "Still accurate" });
}

const confirmWith = async (dialog: HTMLElement, note: string) => {
  if (note) await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), note);
  await userEvent.click(within(dialog).getByRole("button", { name: "Still accurate" }));
};

describe("StillAccurateDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists every open part with its state and change, with no axe violation", async () => {
    const dialog = open();
    expect(dialog).toHaveTextContent(
      "Records that this section still holds after the change. It records no stewardship review.",
    );
    expect(within(dialog).getByText("parse_config · Changed · body change")).toBeInTheDocument();
    expect(within(dialog).getByText("load · Moved")).toBeInTheDocument();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("asks for the note before it sends anything", async () => {
    const dialog = open();
    await confirmWith(dialog, "");
    expect(within(dialog).getByRole("alert")).toHaveTextContent("Write why the section still holds.");
    expect(confirmSections).not.toHaveBeenCalled();
  });

  it("closes the mark and says so", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    const onConfirmed = vi.fn();
    const onOpenChange = vi.fn();
    await confirmWith(open({ onConfirmed, onOpenChange }), "Same behaviour");
    expect(toast).toHaveBeenCalledWith("Marked as still accurate.", "ok");
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onConfirmed).toHaveBeenCalled();
  });

  it("shows the server's note on a conflict, with Reload in place of the confirm", async () => {
    const note = "Setup > Config changed again in 89abcdef0123; read it again before you confirm.";
    vi.mocked(confirmSections).mockResolvedValue({
      outcome: "conflict",
      confirm_results: [{ index: 0, section: "Setup > Config", result: "conflict" }],
      note,
    });
    const onReload = vi.fn();
    const onConfirmed = vi.fn();
    const dialog = open({ onReload, onConfirmed });
    await confirmWith(dialog, "Same behaviour");
    expect(within(dialog).getByRole("alert")).toHaveTextContent(note);
    expect(within(dialog).queryByRole("button", { name: "Still accurate" })).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "Reload the document" }));
    expect(onReload).toHaveBeenCalled();
    expect(onConfirmed).not.toHaveBeenCalled();
  });

  it("says a document written since the revision read was not confirmed, with Reload", async () => {
    vi.mocked(confirmSections).mockResolvedValue({
      outcome: "conflict",
      current: { revision: 4, content_sha256: "c", actor: "human:dana", written_at: new Date().toISOString() },
    });
    const onReload = vi.fn();
    const onConfirmed = vi.fn();
    const dialog = open({ onReload, onConfirmed });
    await confirmWith(dialog, "Same behaviour");
    expect(vi.mocked(confirmSections).mock.calls[0][2]).toMatchObject({ expected_revision: 3 });
    const alert = within(dialog).getByRole("alert");
    expect(alert).toHaveTextContent("loom://docs/setup.md changed since you opened it. Nothing was saved.");
    expect(alert).toHaveTextContent("Live now: revision 4 by dana (person)");
    expect(within(dialog).queryByRole("button", { name: "Still accurate" })).toBeNull();
    await userEvent.click(within(alert).getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalled();
    expect(onConfirmed).not.toHaveBeenCalled();
  });

  it("says a server that ignores the confirm did not apply it", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", ignored_args: ["confirm", "note"] });
    const onConfirmed = vi.fn();
    const dialog = open({ onConfirmed });
    await confirmWith(dialog, "Same behaviour");
    expect(within(dialog).getByRole("status")).toHaveTextContent(
      "Not applied by this server: Still accurate. Try again after the upgrade.",
    );
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(onConfirmed).not.toHaveBeenCalled();
  });

  it("sends one seen_decision per readable open part", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    const decision = (key: string, over: Partial<PartOut> = {}) =>
      part({ key: `team/${key}`, kind: "decision", declared: "", state: "changed", change_kind: "", ...over });
    render(
      <StillAccurateDialog
        open
        onOpenChange={() => {}}
        target={TARGET}
        mark={mark({
          cause: "decision",
          section: "",
          repos: [],
          parts: [
            decision("decision:0123456789abcdef", {
              decision: { readable: true, namespace: "team", key: "decision:0123456789abcdef", version_now: 4 },
            }),
            decision("decision:fedcba9876543210", { decision: { readable: false } }),
          ],
        })}
        mode="confirm"
        onConfirmed={() => {}}
        onReload={() => {}}
      />,
    );
    await confirmWith(screen.getByRole("dialog", { name: "Still accurate" }), "Still holds");
    expect(vi.mocked(confirmSections).mock.calls[0][2].confirm).toEqual([
      { section: "", seen_decision: { namespace: "team", key: "decision:0123456789abcdef", version: 4 } },
    ]);
  });

  describe("on a decision mark", () => {
    const DOC = { org: "acme", namespace: "team-arch", sourceUri: "specs/upload.md", revision: 7 };
    const LINE = `Not confirmed: decision ${D_KEY} changed again since version 4; it is at version 5. Read it, then confirm with that version.`;
    const changed = () =>
      new ApiError({
        status: 409,
        message: LINE,
        requestId: "7f3a9c",
        detail: { reason: "decision_changed", namespace: "code-shop", key: D_KEY, version_now: 5 },
      });
    function openOn(
      m: MarkOut,
      over: { onConfirmed?: () => void; onReload?: () => void; onOpenChange?: (o: boolean) => void } = {},
    ) {
      render(
        <StillAccurateDialog
          open
          onOpenChange={over.onOpenChange ?? (() => {})}
          target={DOC}
          mark={m}
          mode="confirm"
          onConfirmed={over.onConfirmed ?? (() => {})}
          onReload={over.onReload ?? (() => {})}
        />,
      );
      return screen.getByRole("dialog", { name: "Still accurate" });
    }
    afterEach(forgetDecisionVersions);

    it("decision dialog words and entries", async () => {
      vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
      const dialog = openOn(decisionMark([decisionPart(), hiddenPart(1)]));
      expect(dialog).toHaveTextContent(
        "Records that this document still holds after these decision changes. It records no stewardship review.",
      );
      expect(dialog).toHaveTextContent("This confirms these parts of the mark:");
      const [line] = within(dialog).getAllByRole("listitem");
      expect(line).toHaveTextContent(
        `${D_SCENARIO} · superseded by ${D2_SCENARIO}` +
          `The document keeps resting on "${D_SCENARIO}" (code-shop/${D_KEY}), which was superseded. A later change to "${D2_SCENARIO}" will not mark it.`,
      );
      expect(within(dialog).getAllByRole("listitem")).toHaveLength(1);
      expect(dialog).toHaveTextContent(`1 decision you cannot read stays open. ${CANNOT_CHECK_DECISIONS}`);
      expect(await axeViolations(dialog)).toEqual([]);
      await confirmWith(dialog, "");
      expect(within(dialog).getByRole("alert")).toHaveTextContent("Write why the document still holds.");
      await confirmWith(dialog, "Still holds");
      expect(vi.mocked(confirmSections).mock.calls[0][2].confirm).toEqual([
        { section: "", seen_decision: { namespace: "code-shop", key: D_KEY, version: 4 } },
      ]);
    });

    it("words a withdrawn decision's keep line and the full header when every part is read", () => {
      const dialog = openOn(decisionMark([decisionPart({ change_kind: "retired" })]));
      expect(dialog).toHaveTextContent("This confirms every open part of the mark:");
      expect(within(dialog).getByRole("listitem")).toHaveTextContent(
        `${D_SCENARIO} · withdrawn` +
          `The document keeps resting on "${D_SCENARIO}" (code-shop/${D_KEY}), which was withdrawn; nothing marks it for that decision again.`,
      );
    });

    it("a superseded decision whose successor the reader cannot read or is gone names none", () => {
      const keeps = `The document keeps resting on "${D_SCENARIO}" (code-shop/${D_KEY}), which was superseded.`;
      const dialog = openOn(
        decisionMark([
          decisionPart({ successor: "", successor_readable: false, successor_scenario: "" }),
          decisionPart({
            key: "decision:0000000000000002",
            successor: "",
            successor_readable: false,
            successor_scenario: "a decision you cannot read",
          }),
        ]),
      );
      const [gone, hidden] = within(dialog).getAllByRole("listitem");
      expect(gone.textContent).toBe(`${D_SCENARIO} · superseded${keeps}`);
      expect(hidden.textContent).toBe(
        `${D_SCENARIO} · superseded by a decision you cannot read${keeps.replace(D_KEY, "decision:0000000000000002")}`,
      );
      expect(dialog).not.toHaveTextContent('""');
      expect(dialog).not.toHaveTextContent("A later change");
    });

    it("an unread part is named and stays open", async () => {
      vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
      const dialog = openOn(decisionMark([decisionPart(), hiddenPart(1, true)]));
      expect(dialog).toHaveTextContent("This confirms these parts of the mark:");
      expect(within(dialog).getAllByRole("listitem")).toHaveLength(1);
      expect(dialog).toHaveTextContent("1 decision could not be read just now and stays open; try again to check it.");
      expect(dialog).not.toHaveTextContent(CANNOT_CHECK_DECISIONS);
      await confirmWith(dialog, "Still holds");
      expect(vi.mocked(confirmSections).mock.calls[0][2].confirm).toEqual([
        { section: "", seen_decision: { namespace: "code-shop", key: D_KEY, version: 4 } },
      ]);
    });

    it("a 409 decision_changed shows the server's line with Reload", async () => {
      vi.mocked(confirmSections).mockRejectedValue(changed());
      const onReload = vi.fn();
      const onConfirmed = vi.fn();
      const m = decisionMark([decisionPart()]);
      const dialog = openOn(m, { onReload, onConfirmed });
      await confirmWith(dialog, "Still holds");
      const alert = await within(dialog).findByRole("alert");
      expect(alert.textContent).toBe(`${LINE}Reload the document`);
      expect(alert).not.toHaveTextContent(/Request id|7f3a9c/);
      expect(within(dialog).queryByRole("button", { name: "Still accurate" })).toBeNull();
      expect(within(dialog).getByLabelText("Why it still holds (required)")).toBeDisabled();
      expect(onReload).not.toHaveBeenCalled();
      await userEvent.click(within(alert).getByRole("button", { name: "Reload the document" }));
      expect(onReload).toHaveBeenCalledTimes(1);
      expect(onConfirmed).not.toHaveBeenCalled();
      expect(decisionConfirm(openParts(m), "acme")).toBe("updating");
    });

    it("after a 409 decision_changed every close reads the mark again", async () => {
      vi.mocked(confirmSections).mockRejectedValue(changed());
      const onReload = vi.fn();
      const onOpenChange = vi.fn();
      let dialog = openOn(decisionMark([decisionPart()]), { onReload, onOpenChange });
      await confirmWith(dialog, "Still holds");
      await within(dialog).findByRole("alert");
      await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(onReload).toHaveBeenCalledTimes(1);
      expect(onOpenChange).not.toHaveBeenCalled();
      cleanup();
      dialog = openOn(decisionMark([decisionPart()]), { onReload, onOpenChange });
      await confirmWith(dialog, "Still holds");
      await within(dialog).findByRole("alert");
      await userEvent.keyboard("{Escape}");
      expect(onReload).toHaveBeenCalledTimes(2);
      expect(onOpenChange).not.toHaveBeenCalled();
      cleanup();
      // A code conflict closes as before.
      vi.mocked(confirmSections).mockResolvedValue({
        outcome: "conflict",
        confirm_results: [{ index: 0, section: "Setup > Config", result: "conflict" }],
        note: "Setup > Config changed again.",
      });
      const code = open({ onReload, onOpenChange });
      await confirmWith(code, "Same behaviour");
      await within(code).findByRole("alert");
      await userEvent.click(within(code).getByRole("button", { name: "Cancel" }));
      expect(onOpenChange).toHaveBeenCalledWith(false);
      expect(onReload).toHaveBeenCalledTimes(2);
    });

    it("any other error keeps errorLine", async () => {
      vi.mocked(confirmSections).mockRejectedValue(
        new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "ClickHouse is busy", requestId: "7f3a9c" }),
      );
      const m = decisionMark([decisionPart()]);
      const dialog = openOn(m);
      await confirmWith(dialog, "Still holds");
      const alert = await within(dialog).findByRole("alert");
      expect(alert.textContent).toMatch(/Request id 7f3a9c\.$/);
      expect(within(dialog).getByRole("button", { name: "Still accurate" })).toBeInTheDocument();
      expect(decisionConfirm(openParts(m), "acme")).toBe("offer");
    });
  });
});
