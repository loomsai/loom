import { afterEach, describe, expect, it } from "vitest";
import { trustWord } from "../../lib/trust";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { check, mark } from "./fixtures";
import { TrustLine } from "./TrustLine";

describe("TrustLine", () => {
  afterEach(cleanup);

  it("draws one badge per word, worst first, with no axe violation", async () => {
    const row = {
      marks: [mark(), mark({ mark_id: "m-2", trust: "code_moved" }), mark({ mark_id: "m-3", trust: "back" })],
      tracks_code_in: ["r-1"],
    };
    const checks = [check({ state: "failing", reason_text: "the index build failed" })];
    const { container } = render(<TrustLine parts={trustWord(row, checks, null)} />);
    expect(container.firstElementChild).toHaveTextContent(
      /^Possibly stale \(1\)\s*Code moved \(1\)\s*Not checked: the index build failed$/,
    );
    expect(screen.queryByText(/back to anchored text/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("draws nothing for a document with no word", () => {
    const { container } = render(<TrustLine parts={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
