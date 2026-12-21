import { cleanup, render, screen } from "../../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { ChecksCell, checksWords, heldWords } from "./ProposalChecksCell";

// The state of a proposal's suite checks in a few words: a `missing` state tells a set
// with drifted cases from one with cases that could not run and from no set, and a held
// text's entry reads the same words.

const missing = { state: "missing", passed: 2, failed: 0, unavailable: 0 };

describe("ProposalChecksCell", () => {
  afterEach(cleanup);

  // Fails if a set whose pinned evidence drifted reads as no results, or as cases that
  // could not run: only a publish that pins the current evidence clears it.
  it("a missing state with drifted cases says to pin the current evidence", () => {
    expect(checksWords({ ...missing, drifted: 2 })).toEqual({
      text: "2 drifted: pin current evidence",
      state: "warning",
    });
    // drift is named before a case that could not run, and before results for an earlier
    // revision: a run before the publish that pins the current evidence would be spent
    expect(checksWords({ ...missing, unavailable: 1, drifted: 1 }).text).toBe("1 drifted: pin current evidence");
    expect(checksWords({ ...missing, state: "outdated", passed: 0, drifted: 1 }).text).toBe(
      "1 drifted: pin current evidence",
    );
    expect(checksWords({ ...missing, state: "outdated", passed: 0, drifted: 0 }).text).toBe("Results outdated");
    // a server a release behind serves no `drifted`
    expect(checksWords(missing).text).toBe("No results yet");
    expect(checksWords({ ...missing, unavailable: 3, drifted: 0 }).text).toBe("3 could not run");
    // a failure is still a failure
    expect(checksWords({ state: "failed", passed: 1, failed: 1, unavailable: 0, drifted: 1 }).text).toBe("1 failed");
  });

  it("a held text's entry passes its drifted cases through", () => {
    expect(heldWords({ ...missing, drifted: 1 })?.text).toBe("1 drifted: pin current evidence");
    expect(heldWords({ ...missing, drifted: null })?.text).toBe("No results yet");
    // a narrowed token is served no state
    expect(heldWords({ state: "", passed: null, failed: null, unavailable: null, drifted: null })).toBeNull();
  });

  it("the cell draws the drifted words with the requirement", () => {
    render(
      <ChecksCell checks={{ suite: "finance", revision: 5, ...missing, drifted: 2, required: true }} unread={false} />,
    );
    expect(screen.getByText("2 drifted: pin current evidence · required")).toBeInTheDocument();
  });
});
