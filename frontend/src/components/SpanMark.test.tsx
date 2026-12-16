import { cleanup, render } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { axeViolations } from "../test/axe";
import { spanPieces } from "../lib/discussion";
import { MarkedPieces, SpanMark } from "./SpanMark";

// Words marked for a reader to check: a `<mark>` whose note is hidden text a screen reader
// reads in place, never only a tooltip.

afterEach(cleanup);

describe("SpanMark", () => {
  it("holds the words and the note a screen reader reads after them", async () => {
    const { container } = render(
      <p>
        We ship <SpanMark note="low confidence 0.42, check the recording">Rusk</SpanMark> next week.
      </p>,
    );
    const mark = container.querySelector("mark");
    expect(mark?.textContent).toBe("Rusk (low confidence 0.42, check the recording)");
    expect(mark?.querySelector(".sr-only")?.textContent).toBe(" (low confidence 0.42, check the recording)");
    expect(mark).not.toHaveAttribute("title");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("marks each low-confidence span of a text, with its tooltip", async () => {
    const text = "Ben: we ship Rusk, eighteen.";
    const spans = [
      { char_start: 13, char_end: 17, asr_confidence: 0.42, offset_ms: 760_000 },
      { char_start: 19, char_end: 27, asr_confidence: 0.31, offset_ms: -1 },
    ];
    const { container } = render(
      <p>
        <MarkedPieces pieces={spanPieces(text, 0, text.length, spans)} />
      </p>,
    );
    const marks = [...container.querySelectorAll("mark")];
    expect(marks.map((m) => m.firstChild?.textContent)).toEqual(["Rusk", "eighteen"]);
    expect(marks[1]).toHaveAttribute("title", "Low confidence (0.31): check the recording");
    expect(marks[1].textContent).toBe("eighteen (low confidence 0.31, check the recording)");
    expect(container.textContent?.startsWith("Ben: we ship Rusk")).toBe(true);
    expect(await axeViolations(container)).toEqual([]);
  });
});
