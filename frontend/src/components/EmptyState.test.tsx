import { render, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { EmptyState } from "./EmptyState";

describe("EmptyState", () => {
  it("folds its details behind a summary named by its words alone", () => {
    const { container } = render(<EmptyState icon="database" title="Nothing yet" details="How the list fills." />);
    const details = container.querySelector("details");
    expect(details?.open).toBe(false);
    const summary = details?.querySelector("summary") as HTMLElement;
    expect(summary.textContent).toBe("How it works");
    // The chevron is hidden, so the words alone name the toggle.
    expect(within(summary).queryByRole("img")).toBeNull();
  });
});
