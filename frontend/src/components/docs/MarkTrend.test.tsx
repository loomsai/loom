import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { MarkTrend } from "./MarkTrend";

const DAYS = [
  { day: "2026-12-01", open: 2, raised: 2, cleared: 0 },
  { day: "2026-12-02", open: 3, raised: 2, cleared: 1 },
];

describe("MarkTrend", () => {
  afterEach(cleanup);

  it("draws the line for the eye and opens the days as a table, with no axe violation", async () => {
    const { container } = render(<MarkTrend days={DAYS} />);
    const toggle = screen.getByRole("button", { name: "As a table" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("table")).toBeNull();
    await userEvent.click(toggle);
    const table = screen.getByRole("table", { name: "Open marks, last 30 days" });
    expect(table.querySelectorAll("tbody tr")).toHaveLength(2);
    expect(table.querySelector("tbody tr:last-child")).toHaveTextContent("321");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("draws nothing with no day", () => {
    const { container } = render(<MarkTrend days={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
