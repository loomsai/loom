import { cleanup, render, screen } from "../../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import type { ProposalCitationCheck } from "../../api";
import { FOUND_NOTE } from "../../lib/citationReasons";
import { citationLine, ProposalCitations } from "./ProposalCitations";

afterEach(cleanup);

/** A check that ran: `counts` by verdict and `reasons` by code. */
const checked = (
  counts: Partial<Record<"found" | "not_in_cited_revision" | "unchecked", number>>,
  reasons: Record<string, number> = {},
): ProposalCitationCheck => ({
  checked: true,
  verdict_counts: { found: 0, not_in_cited_revision: 0, unchecked: 0, ...counts },
  reason_counts: reasons,
});

describe("A proposal's citation counts in the list", () => {
  // Fails when a verdict with a count is missing, a verdict at 0 is printed, or the note on
  // what "found" proves is absent.
  it("shows the count per verdict and the note beside the advice", () => {
    const check = checked({ found: 2, not_in_cited_revision: 1, unchecked: 1 }, { superseded: 1 });
    render(<ProposalCitations check={check} />);
    const line = "Citations: 2 found, 1 not in the cited revision, 1 unchecked (the document changed since)";
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(screen.getByText(FOUND_NOTE)).toBeInTheDocument();
    expect(citationLine(checked({ found: 3 }))).toBe("3 found");
    expect(citationLine(checked({ not_in_cited_revision: 2 }))).toBe("2 not in the cited revision");
  });

  // Fails when a proposal that cites nothing, or one a server a release behind lists, draws
  // a label, an empty row or a zero.
  it("shows nothing for a proposal without citations", () => {
    for (const check of [null, undefined]) {
      const { container } = render(<ProposalCitations check={check} />);
      expect(container).toBeEmptyDOMElement();
      cleanup();
    }
  });

  // Fails when a row the page's check did not read shows a count, or the note on a count
  // it does not show.
  it("says not checked on this page", () => {
    const { container } = render(<ProposalCitations check={{ checked: false, reason: "over_budget" }} />);
    expect(screen.getByText("Citations: not checked on this page")).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/\d/);
    expect(screen.queryByText(FOUND_NOTE)).toBeNull();
    // A check that ran and counted nothing is not three zeros.
    expect(citationLine(checked({}))).toBe("not checked");
  });

  // Fails when a zero stands in for a count that could not be computed, a reason is
  // missing, or a reason this build has no words for is dropped.
  it("shows the reason when the counts could not be computed", () => {
    expect(citationLine(checked({ unchecked: 2 }, { superseded: 1, unreadable: 1 }))).toBe(
      "2 unchecked (1 the document changed since, 1 you cannot read the document)",
    );
    expect(citationLine(checked({ unchecked: 2 }, { superseded: 1, unreadable: 1 }))).not.toMatch(/\b0\b/);
    expect(citationLine(checked({ found: 1, unchecked: 1 }, { revision_withdrawn: 1 }))).toBe(
      "1 found, 1 unchecked (revision_withdrawn)",
    );
    // One reason that covers every citation of the verdict stands alone.
    expect(citationLine(checked({ unchecked: 3 }, { over_budget: 3 }))).toBe(
      "3 unchecked (not checked: too many citations)",
    );
  });

  // Fails when a cut word is given as why a citation was not checked, or a reason of the
  // unchecked citations as why a quote was not found.
  it("attaches partial_word to the not found count", () => {
    expect(
      citationLine(checked({ found: 1, not_in_cited_revision: 1, unchecked: 1 }, { partial_word: 1, missing: 1 })),
    ).toBe(
      "1 found, 1 not in the cited revision (the quote cuts a word), 1 unchecked (the document is no longer available)",
    );
    // A quote that was never found carries no reason: the cut word explains one of the two.
    expect(citationLine(checked({ not_in_cited_revision: 2 }, { partial_word: 1 }))).toBe(
      "2 not in the cited revision (1 the quote cuts a word)",
    );
  });
});
