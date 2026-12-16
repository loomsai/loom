import { render, screen, within } from "../../test/rtl";
import { describe, expect, it } from "vitest";
import { axeViolations } from "../../test/axe";
import { DegradedNoteList, DegradedNotes } from "./DegradedNotes";

const LEAD_IN = "Part of this answer is missing:";
const UNREAD = "namespace.worklist: kind_unavailable (review)";
const RUNS = "namespace.worklist: runs_unavailable";

describe("DegradedNotes", () => {
  // Fails when a complete answer adds a node to the page that draws it.
  it("draws nothing for an empty list", () => {
    const { container } = render(
      <>
        <DegradedNotes notes={[]} className="mt-2" />
        <DegradedNoteList notes={[]} />
      </>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  // Fails when a note is reworded, joined into the sentence, repeated or reordered, or
  // when the block is not announced.
  it("draws the lead-in and each note once, in order, in a status region", () => {
    render(<DegradedNotes notes={[UNREAD, RUNS, UNREAD]} className="mt-2" />);
    const region = screen.getByRole("status");
    expect(region).toHaveClass("mt-2");
    expect(within(region).getByText(LEAD_IN)).toBeInTheDocument();
    // The text is the server's, parentheses included.
    expect(
      within(region)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([UNREAD, RUNS]);
  });

  // Fails when the list a labelled row holds says the lead-in again or is announced.
  it("the bare list has no lead-in and no status region", () => {
    const { container } = render(<DegradedNoteList notes={[UNREAD, RUNS, UNREAD]} />);
    expect(screen.getAllByRole("listitem").map((li) => li.textContent)).toEqual([UNREAD, RUNS]);
    expect(screen.queryByRole("status")).toBeNull();
    expect(container).not.toHaveTextContent(LEAD_IN);
  });

  it("is axe clean", async () => {
    const { container } = render(
      <main>
        <DegradedNotes notes={[UNREAD, RUNS]} />
      </main>,
    );
    expect(await axeViolations(container)).toEqual([]);
  });
});
