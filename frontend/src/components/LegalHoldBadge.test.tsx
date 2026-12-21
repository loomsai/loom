import { act, cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import type { LegalHold } from "../api/legalHolds";
import { holdBadgeName, holdTip, LegalHoldBadge } from "./LegalHoldBadge";

beforeEach(() => {
  window.history.replaceState(null, "", "/documents");
  act(() => {
    useStore.setState({ authed: true, identity: { org: "acme", namespace: "eng", agent: "loom-ui" } });
  });
});

afterEach(cleanup);

describe("LegalHoldBadge", () => {
  it("is a link to the hold in the document's namespace", async () => {
    const user = userEvent.setup();
    const { container } = render(<LegalHoldBadge holdIds={["H-7"]} namespace="legal" />);
    const link = screen.getByRole("link", { name: "On legal hold H-7, open the hold" });
    expect(link.getAttribute("href")).toContain("hold=H-7");
    expect(link.getAttribute("href")).toContain("hold_ns=legal");
    expect(link).not.toHaveAttribute("tabindex");
    expect(await axeViolations(container)).toEqual([]);
    await user.click(link);
    const query = new URLSearchParams(window.location.search);
    expect(window.location.pathname).toBe("/admin/legal-holds");
    expect([query.get("hold"), query.get("hold_ns")]).toEqual(["H-7", "legal"]);
  });

  it("opens the lowest-numbered of several holds and takes no tab stop in a row", () => {
    render(<LegalHoldBadge holdIds={["H-12", "H-9"]} namespace="legal" inRow />);
    const link = screen.getByRole("link", { name: "On legal holds H-9 and H-12, open H-9" });
    expect(link).toHaveAttribute("tabindex", "-1");
    expect(link.getAttribute("href")).toContain("hold=H-9");
  });

  it("names three holds in a list", () => {
    expect(holdBadgeName(["H-3", "H-1", "H-2"])).toBe("On legal holds H-1, H-2 and H-3, open H-1");
  });

  it("says since when, by whom and for what matter once the page read the hold", () => {
    const hold = {
      hold_id: "H-7",
      namespace: "legal",
      reason: "Matter 2026-14",
      placed_by: "human:ana@acme.com",
      placed_at: "2025-12-03 10:00:00",
    } as LegalHold;
    expect(holdTip(["H-7"], hold)).toBe("On legal hold H-7 since Dec 3, 2025, placed by ana@acme.com · Matter 2026-14");
    expect(holdTip(["H-7"])).toBe("On legal hold H-7");
    expect(holdTip(["H-9", "H-7"], hold)).toBe("On legal holds H-7 and H-9");
  });
});
