import { cleanup, render, screen, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SearchReference } from "../../api/reports";
import { ReportSearch } from "./ReportSearch";

const REQUEST = "0b6c1f0e-5d0f-4a39-9f7b-6d1a2c3e4f50";
const HEADING = "What the search answered, as the caller reported it";
const UNMARKED =
  "A hit is unmarked when its read was not recorded, was recorded after the report was filed, or was another caller's. Hits you may not know are left out.";
/** A memory version: its row's write time in nanoseconds, above what a number holds. */
const VERSION = "1765000000000000123";

const search = (over: Partial<SearchReference> = {}): SearchReference => ({
  request_id: REQUEST,
  op: "memory.search",
  abstain_code: "below_threshold",
  term_leg: "",
  retrieval_risk: "abstain",
  degraded: [],
  hits: [],
  ...over,
});

afterEach(cleanup);

/** The block as an opened report of `team` draws it. */
const show = (reference: SearchReference) => render(<ReportSearch search={reference} namespace="team" />);

describe("ReportSearch", () => {
  it("labels the search verdict as reported by the caller", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    show(
      search({
        degraded: ["rerank: input_order_kept (ReadTimeout)", "rerank: input_order_kept (ReadTimeout)"],
      }),
    );
    expect(screen.getByRole("heading", { level: 3, name: HEADING })).toBeInTheDocument();
    expect(screen.getByText("memory.search")).toBeInTheDocument();
    expect(screen.getByText(REQUEST)).toBeInTheDocument();
    // A code the caller sent has its row; one it left empty has none.
    expect(screen.getByText("Abstain code").nextElementSibling).toHaveTextContent("below_threshold");
    expect(screen.getByText("Retrieval risk").nextElementSibling).toHaveTextContent("abstain");
    expect(screen.queryByText("Term leg")).not.toBeInTheDocument();
    expect(screen.getAllByText("rerank: input_order_kept (ReadTimeout)")).toHaveLength(1);
    // The note sits in its labelled row: the block records an earlier search, so it says
    // no lead-in and announces nothing.
    expect(screen.getByText("Degraded").nextElementSibling).toHaveTextContent(
      /^rerank: input_order_kept \(ReadTimeout\)$/,
    );
    expect(screen.queryByText("Part of this answer is missing:")).not.toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    // Nothing on the block says the server checked the verdict.
    expect(screen.queryByText(/confirmed|verified/i)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Copy the search's request id" }));
    expect(writeText).toHaveBeenCalledWith(REQUEST);
  });

  it("marks a hit found in the read record", () => {
    show(
      search({
        hits: [
          { kind: "memory", key: "policy/refunds", version_text: VERSION, recorded: true },
          { kind: "document", key: "kb://refunds", version_text: "4", recorded: false },
          { kind: "memory", key: "policy/returns", version_text: "0" },
        ],
      }),
    );
    const [recorded, document, unversioned] = screen.getAllByRole("listitem");
    expect(within(recorded).getByText("Memory")).toBeInTheDocument();
    expect(within(recorded).getByText("policy/refunds")).toBeInTheDocument();
    expect(within(recorded).getByText("In the read record")).toBeInTheDocument();
    // A memory's revision is its write time, read from the decimal text.
    expect(within(recorded).getByRole("time")).toHaveAttribute("datetime", new Date(1765000000000).toISOString());
    expect(within(document).getByText("Document")).toBeInTheDocument();
    expect(within(document).getByText("Revision 4")).toBeInTheDocument();
    expect(within(document).queryByText("In the read record")).not.toBeInTheDocument();
    // A hit that named no revision shows none.
    expect(unversioned).toHaveTextContent(/^Memorypolicy\/returns$/);
    expect(screen.getAllByText("In the read record")).toHaveLength(1);
  });

  // Fails when the request id is text alone, or its link opens another page, another
  // namespace or another request.
  it("the request id links to what the request served", () => {
    show(search());
    const link = screen.getByRole("link", { name: "What this request served" });
    const to = new URL(link.getAttribute("href") ?? "", window.location.origin);
    expect(to.pathname).toBe("/runs");
    expect(Object.fromEntries(new URLSearchParams(to.search))).toEqual({ namespace: "team", request: REQUEST });
  });

  it("says why a hit is unmarked", () => {
    show(search({ hits: [{ kind: "memory", key: "policy/refunds", version_text: "0" }] }));
    expect(screen.queryByText("In the read record")).not.toBeInTheDocument();
    expect(screen.getByText(UNMARKED)).toBeInTheDocument();
    expect(screen.queryByText("No hits to show.")).not.toBeInTheDocument();
  });

  it("does not say the caller named no hits", () => {
    const { container } = show(search());
    // The reader may have been served fewer hits than the caller named.
    expect(screen.getByText("Hits").nextElementSibling).toHaveTextContent("No hits to show.");
    expect(screen.getByText(UNMARKED)).toBeInTheDocument();
    expect(screen.queryAllByRole("listitem")).toHaveLength(0);
    expect(container).not.toHaveTextContent(/named no|sent no|no hits were|without hits|0 hits/i);
    // The words come in this order: the empty state, then why a hit may be missing.
    const text = container.textContent ?? "";
    expect(text.indexOf("No hits to show.")).toBeLessThan(text.indexOf(UNMARKED));
  });
});
