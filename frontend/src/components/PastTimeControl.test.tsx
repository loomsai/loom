import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Coverage, MemoryDetail } from "../api";
import { holdsLine, WITHHELD_WORDS } from "../lib/pastTimeWords";
import { axeViolations } from "../test/axe";
import { PastTimeAnswer, PastTimeControl, usePastTime } from "./PastTimeControl";

// The control of a read of the past: its two times live in the address, and it says what
// the answer shown covers.

const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: "2030-01-31T09:00:00Z",
  as_of: null,
  namespace: "team",
  complete: true,
  gaps: [],
  summary: "Memory as recorded at 2030-01-31 09:00:00 UTC in team. Complete.",
};

function Harness({ coverage = null }: { coverage?: Coverage | null }) {
  const [time, setTime] = usePastTime();
  return (
    <>
      <PastTimeControl time={time} onChange={setTime} coverage={coverage} />
      <output data-testid="chosen">{`${time.knownAsOf ?? "-"}|${time.asOf ?? "-"}`}</output>
    </>
  );
}

const search = () => new URLSearchParams(window.location.search);

beforeEach(() => window.history.replaceState({}, "", "/memories?memory=k"));
afterEach(() => {
  cleanup();
  window.history.replaceState({}, "", "/");
});

describe("PastTimeControl", () => {
  it("keeps the two times in the address, beside what it already holds", async () => {
    render(<Harness />);
    await userEvent.type(screen.getByLabelText("As recorded at"), "2030-01-31T09:00:00Z");
    await userEvent.type(screen.getByLabelText("About the date"), "2029-06-01");
    // Nothing moves until the form is sent: a half-typed time is not a read.
    expect(search().get("known_as_of")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show" }));
    expect(search().get("known_as_of")).toBe("2030-01-31T09:00:00Z");
    expect(search().get("as_of")).toBe("2029-06-01");
    expect(search().get("memory")).toBe("k");
    expect(screen.getByTestId("chosen").textContent).toBe("2030-01-31T09:00:00Z|2029-06-01");
  });

  it("opens on the times the address names, and Today drops them", async () => {
    window.history.replaceState({}, "", "/memories?memory=k&known_as_of=2030-01-31T09%3A00%3A00Z");
    render(<Harness />);
    expect(screen.getByLabelText("As recorded at")).toHaveValue("2030-01-31T09:00:00Z");
    expect(screen.getByLabelText("About the date")).toHaveValue("");
    await userEvent.click(screen.getByRole("button", { name: "Today" }));
    expect(search().has("known_as_of")).toBe(false);
    expect(search().has("as_of")).toBe(false);
    expect(screen.getByTestId("chosen").textContent).toBe("-|-");
    expect(screen.queryByRole("button", { name: "Today" })).toBeNull();
  });

  it("shows the coverage sentence with a complete mark, and no gaps to open", async () => {
    const { container } = render(<Harness coverage={COVERAGE} />);
    const line = within(screen.getByTestId("past-time-coverage"));
    expect(line.getByText(COVERAGE.summary)).toBeInTheDocument();
    expect(line.getByText("complete")).toBeInTheDocument();
    expect(line.queryByRole("button")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("marks an answer with gaps incomplete and opens them", async () => {
    const gaps = [
      { kind: "memory", reason: "retention_window", count: null },
      { kind: "memory", reason: "date_not_stated", count: 2 },
    ];
    render(<Harness coverage={{ ...COVERAGE, complete: false, gaps, summary: "Incomplete." }} />);
    const line = within(screen.getByTestId("past-time-coverage"));
    expect(line.getByText("incomplete")).toBeInTheDocument();
    expect(screen.queryByText("Keys past the retention window may have left.")).toBeNull();
    await userEvent.click(line.getByRole("button", { name: "2 gaps" }));
    expect(await screen.findByText("Keys past the retention window may have left.")).toBeInTheDocument();
    expect(screen.getByText("The answer rests on a date the writer did not state. (2)")).toBeInTheDocument();
  });

  it("shows no coverage line while no answer is shown", () => {
    render(<Harness />);
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
  });
});

// The answer under "As recorded at": the version served, the period it holds for with where
// its start came from, and for a redacted version why it is gone. The expected period is
// built with `holdsLine` on the fixture: the runner's zone is not pinned.

const VERSION: MemoryDetail = {
  found: true,
  value: "The harbour office opens at eight",
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  pinned: false,
  created_at: "2030-01-05T09:00:00Z",
  verdict: "value",
  recorded_at: "2030-01-05T09:00:00Z",
  since: "current",
  actor: "human:ana",
};

const answered = (more: Partial<MemoryDetail>) => (
  <PastTimeAnswer read={{ state: "answered", answer: { ...VERSION, ...more }, coverage: COVERAGE }} />
);

describe("PastTimeAnswer", () => {
  // Fails if the answer does not say whether its start date was stated or counted.
  it("a value says where its start came from", () => {
    const period = { valid_from: "2030-01-05T09:00:00Z", valid_basis: "first_write" };
    render(answered(period));
    const line = within(screen.getByTestId("past-time-value")).getByTestId("past-time-period");
    expect(line).toHaveTextContent(holdsLine(period) ?? "no period");
    expect(line).toHaveTextContent("(counted from its first write)");
    expect(screen.queryByTestId("past-time-redaction")).toBeNull();
  });

  // Fails if the end of the period is dropped from the answer's line.
  it("a value with an end reads to that end", () => {
    const period = { valid_from: "2030-01-05T00:00:00Z", valid_basis: "stated", valid_to: "2030-01-15T00:00:00Z" };
    render(answered(period));
    const line = screen.getByTestId("past-time-period");
    expect(line).toHaveTextContent(holdsLine(period) ?? "no period");
    expect(line.textContent).toMatch(/^Holds from .+ \(date stated\) to .+$/);
  });

  // Fails if an answer the server gave no period for draws an empty or made-up line.
  it("an answer with no start and no end draws no period line", () => {
    render(answered({ valid_from: null, valid_basis: null, valid_to: null }));
    expect(screen.getByTestId("past-time-value")).toHaveTextContent(String(VERSION.value));
    expect(screen.queryByTestId("past-time-period")).toBeNull();
  });

  // Fails if the stored reason is drawn raw, with the actor after its bar, or if the
  // verdict's sentence changes.
  it("a redacted version says why, without the stored actor", () => {
    const period = { valid_from: "2030-01-05T00:00:00Z", valid_basis: "stated" };
    render(answered({ verdict: "redacted", value: null, redaction_reason: "card number|human:ana", ...period }));
    expect(screen.getByTestId("past-time-verdict")).toHaveTextContent(
      /^This version was redacted\. Its text is not kept\.$/,
    );
    expect(screen.getByTestId("past-time-redaction")).toHaveTextContent(/^Redacted: card number$/);
    expect(screen.getByTestId("past-time-redaction").className).toContain("[overflow-wrap:anywhere]");
    // The reason first, then the period the version held for.
    const periodLine = screen.getByTestId("past-time-period");
    expect(periodLine).toHaveTextContent(holdsLine(period) ?? "no period");
    expect(
      screen.getByTestId("past-time-redaction").compareDocumentPosition(periodLine) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.queryByTestId("past-time-value")).toBeNull();
  });

  it("a redacted version with no reason draws no redaction line", () => {
    render(answered({ verdict: "redacted", value: null, redaction_reason: null }));
    expect(screen.getByTestId("past-time-verdict")).toBeInTheDocument();
    expect(screen.queryByTestId("past-time-redaction")).toBeNull();
    expect(screen.queryByTestId("past-time-period")).toBeNull();
  });

  // Fails if a text a deletion withholds shows the period or the reason of its version.
  it("a withheld text shows the withheld words alone", () => {
    const { container } = render(
      answered({ withheld: "refused", value: null, valid_from: "2030-01-05T00:00:00Z", valid_basis: "stated" }),
    );
    expect(container).toHaveTextContent(new RegExp(`^${WITHHELD_WORDS.replace(/\./g, "\\.")}$`));
    expect(screen.queryByTestId("past-time-period")).toBeNull();
    expect(screen.queryByTestId("past-time-redaction")).toBeNull();
  });
});
