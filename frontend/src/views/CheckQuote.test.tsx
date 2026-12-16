// "Check a quote" in the Library's document preview: a closed disclosure, a quote held to
// the lengths the server takes, and the three verdicts in words, with the sentence of the
// document's text a found quote stands in and why an unchecked one was not compared.
import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { CheckQuote, passageOf } from "./CheckQuote";

const api = vi.hoisted(() => ({ checkQuote: vi.fn() }));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));

const PLACE = { org: "acme", namespace: "team" };
const QUOTE = "invoices go out on Fridays";
const TEXT =
  "Billing\n\nReinvoices go out on Fridays. In most months, invoices go out\non Fridays unless the month ends. Refunds are \uFB01nal.";
const FOUND = { verdict: "found", reason: "" };

function open(text = TEXT) {
  const view = render(<CheckQuote place={PLACE} sourceUri="notes/billing.md" revision={3} text={text} />);
  fireEvent.click(screen.getByRole("button", { name: "Check a quote" }));
  return view;
}

async function check(quote: string) {
  fireEvent.change(screen.getByLabelText("Quote"), { target: { value: quote } });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Check quote" }));
  });
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Check a quote", () => {
  it("is closed until asked for", () => {
    render(<CheckQuote place={PLACE} sourceUri="notes/billing.md" revision={3} text={TEXT} />);
    const toggle = screen.getByRole("button", { name: "Check a quote" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByLabelText("Quote")).not.toBeInTheDocument();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Quote")).toHaveAccessibleDescription(/At least 12 characters/);
  });

  it("sends the quote for the document and its revision, and says where it was found", async () => {
    api.checkQuote.mockResolvedValue(FOUND);
    const { container } = open();
    await check(QUOTE);
    expect(api.checkQuote).toHaveBeenCalledWith(PLACE, "notes/billing.md", 3, QUOTE, expect.any(AbortSignal));
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Found");
    expect(status).toHaveTextContent("These words are in this document's text. The check compares words");
    expect(status).toHaveTextContent("it does not say whether they support a claim");
    // The sentence the words stand in, as the document has it, with the words marked: the
    // sentence before holds them inside "Reinvoices" and is not the place.
    expect(status).toHaveTextContent(
      "Where they are in the extracted text: In most months, invoices go out on Fridays unless the month ends.",
    );
    expect(status.querySelector("mark")).toHaveTextContent(/^invoices go out on Fridays$/);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows no place for a found quote this page cannot place", async () => {
    api.checkQuote.mockResolvedValue(FOUND);
    open();
    // The server folds compatibility forms such as a ligature; this page's search does not.
    await check("Refunds are final.");
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("These words are in this document's text. The check");
    expect(status).not.toHaveTextContent("Where they are");
    expect(status.querySelector("mark")).toBeNull();
  });

  it("places a quote on whole words, whatever the spacing between them, in its sentence", () => {
    expect(passageOf(TEXT, "invoices   go out on\tFridays")).toEqual({
      before: "In most months, ",
      quote: "invoices go out on Fridays",
      after: " unless the month ends.",
    });
    // A heading above a blank line is not part of the sentence, and words that end their
    // sentence have nothing after them.
    expect(passageOf(TEXT, "Reinvoices go out on Fridays.")).toEqual({
      before: "",
      quote: "Reinvoices go out on Fridays.",
      after: "",
    });
    // A quote whose edge is punctuation has no word to end there.
    expect(passageOf("a (b) c\n(see note) here", "(see note)")?.quote).toBe("(see note)");
    expect(passageOf("price is $5.00 (net) today", "is $5.00 (net)")).toEqual({
      before: "price ",
      quote: "is $5.00 (net)",
      after: " today",
    });
    // Cut inside a word at either edge, or in another case: no place.
    expect(passageOf(TEXT, "voices go out on Fridays")).toBeNull();
    expect(passageOf(TEXT, "invoices go out on Friday")).toBeNull();
    expect(passageOf(TEXT, "Invoices go out on fridays")).toBeNull();
    expect(passageOf(TEXT, "   ")).toBeNull();
  });

  it("cuts a long sentence and a long quote to a bound, between words", () => {
    const filler = "word ".repeat(80);
    const long = `${filler}the sweep keeps every pinned row ${filler}`;
    const place = passageOf(long, "keeps every pinned row");
    expect(place?.before).toMatch(/^… word .* the sweep $/);
    expect(place?.after).toMatch(/^ word .* word …$/);
    expect((place?.before.length ?? 0) + (place?.after.length ?? 0)).toBeLessThanOrEqual(2 * 160 + 4);
    const quote = `start ${"middle ".repeat(100)}end`;
    const shown = passageOf(`Then: ${quote}.`, quote)?.quote ?? "";
    expect(shown.length).toBe(2 * 160 + 3);
    expect(shown).toMatch(/^start middle .* … .* middle end$/);
  });

  it("says a quote that is not in the text is not found, and why a match can fail", async () => {
    api.checkQuote.mockResolvedValue({ verdict: "not_in_cited_revision", reason: "" });
    const { container } = open();
    await check("Invoices go out on Mondays.");
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Not found");
    expect(status).toHaveTextContent("The match is exact, so a retyped or reworded quote is not found.");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says a quote cut inside a word appears only as part of longer words", async () => {
    api.checkQuote.mockResolvedValue({ verdict: "not_in_cited_revision", reason: "partial_word" });
    open();
    await check("voices go out on Fridays");
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Not found");
    expect(status).toHaveTextContent(
      "These words appear in this document's text only as part of longer words: quote whole words.",
    );
  });

  it.each([
    ["superseded", "The document changed after it was opened here."],
    ["missing", "This library stores no live document at this address."],
    ["unreadable", "You can no longer read this document."],
    ["revision_not_recorded", "This document has no revision number yet"],
    ["quote_too_short", "The quote is shorter than 12 characters"],
    ["too_large", "This document's text is longer than a check reads."],
    ["over_budget", "This document is past what one check reads."],
    ["a_later_reason", "Nothing was compared (a_later_reason)."],
  ])("says why nothing was compared: %s", async (reason, words) => {
    api.checkQuote.mockResolvedValue({ verdict: "unchecked", reason });
    open();
    await check(QUOTE);
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Not checked");
    expect(status).toHaveTextContent(words);
  });

  it("refuses a quote outside the lengths the check takes, without a call", async () => {
    const { container } = open();
    // Twelve characters once the spacing is evened out, not as typed.
    await check("  too    short ");
    const field = screen.getByLabelText("Quote");
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveAccessibleDescription(/Enter at least 12 characters\..*At least 12 characters/);
    expect(await axeViolations(container)).toEqual([]);
    await check("x".repeat(2001));
    expect(field).toHaveAccessibleDescription(/Enter at most 2,000 characters\./);
    expect(api.checkQuote).not.toHaveBeenCalled();
    // The error leaves with the next keystroke.
    fireEvent.change(field, { target: { value: QUOTE } });
    expect(field).not.toHaveAttribute("aria-invalid");
  });

  it("drops a verdict when the quote changes", async () => {
    api.checkQuote.mockResolvedValue(FOUND);
    open();
    await check(QUOTE);
    expect(screen.getByRole("status")).toHaveTextContent("Found");
    fireEvent.change(screen.getByLabelText("Quote"), { target: { value: `${QUOTE} And more.` } });
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("draws no verdict for words that changed while their check ran", async () => {
    let answer: (a: unknown) => void = () => {};
    let signal: AbortSignal | undefined;
    api.checkQuote.mockImplementation((_p, _u, _r, _q, s: AbortSignal) => {
      signal = s;
      return new Promise((resolve) => (answer = resolve));
    });
    open();
    await check(QUOTE);
    fireEvent.change(screen.getByLabelText("Quote"), { target: { value: "Invoices go out on Mondays." } });
    const busyAfterTheChange = screen.getByRole("button", { name: "Check quote" }).hasAttribute("aria-busy");
    await act(async () => answer(FOUND));
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    // The check of the earlier words was given up at the change, and the button took a press again.
    expect(signal?.aborted).toBe(true);
    expect(busyAfterTheChange).toBe(false);
  });

  it("words a failed check with its request id and keeps the form", async () => {
    api.checkQuote.mockRejectedValue(
      new ApiError({
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "the store did not answer",
        requestId: "req-7",
      }),
    );
    const { container } = open();
    await check(QUOTE);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/^Couldn't check the quote: /);
    expect(alert).toHaveTextContent("req-7");
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(screen.getByLabelText("Quote")).toHaveValue(QUOTE);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("stays focusable while a check runs, and takes no second press", async () => {
    let answer: (a: unknown) => void = () => {};
    api.checkQuote.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    open();
    await check(QUOTE);
    const button = screen.getByRole("button", { name: "Check quote" });
    expect(button).toHaveAttribute("aria-busy", "true");
    fireEvent.click(button);
    expect(api.checkQuote).toHaveBeenCalledTimes(1);
    await act(async () => answer(FOUND));
    await waitFor(() => expect(button).not.toHaveAttribute("aria-busy"));
    expect(screen.getByRole("status")).toHaveTextContent("These words are in this document's text");
  });

  it("aborts the check in flight when the preview closes", async () => {
    let signal: AbortSignal | undefined;
    api.checkQuote.mockImplementation((_p, _u, _r, _q, s: AbortSignal) => {
      signal = s;
      return new Promise(() => {});
    });
    const { unmount } = open();
    await check(QUOTE);
    expect(signal?.aborted).toBe(false);
    unmount();
    expect(signal?.aborted).toBe(true);
  });
});
