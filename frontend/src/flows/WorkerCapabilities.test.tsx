// The panel that says what the server behind a worker account supports: the eight rows of
// an `ok` answer, the sentence for every other answer, and when it asks.
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { WorkerCapabilitiesDialog } from "./WorkerCapabilities";

const api = vi.hoisted(() => ({ workerCapabilities: vi.fn() }));
vi.mock("../api/knowledgeSources", () => ({ workerCapabilities: api.workerCapabilities }));

const ACCOUNT = {
  workerId: "6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10",
  profileDigest: "ab".repeat(32),
  connectionId: "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d",
};

const ANSWER = {
  status: "ok",
  listing: "supported",
  search: "unsupported",
  revisions: "supported",
  removal_evidence: "unsupported",
  subscriptions: "supported",
  list_changes: "unsupported",
  complete_enumeration: "unknown",
  document_permissions: "unsupported",
};

/** The panel behind a button, so a test opens it more than once. */
function Harness() {
  const [open, setOpen] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Open
      </button>
      {open && <WorkerCapabilitiesDialog org="acme" namespace="docs" {...ACCOUNT} onClose={() => setOpen(false)} />}
    </>
  );
}

/** Each row of the panel as [label, word, sentence]. */
function rows(dialog: HTMLElement): string[][] {
  return within(dialog)
    .getAllByRole("term")
    .map((term) => [
      term.textContent ?? "",
      ...[...(term.parentElement?.querySelectorAll("dd") ?? [])].map((dd) => dd.textContent ?? ""),
    ]);
}

const panel = () => screen.findByRole("dialog", { name: "What this server supports" });

describe("the panel of what a server supports", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  // Fails when a row is missing, out of order, or reads another word than its answer's.
  it("the eight keys render with their words", async () => {
    api.workerCapabilities.mockResolvedValue(ANSWER);
    render(<Harness />);
    const dialog = await panel();
    await within(dialog).findAllByRole("term");
    expect(rows(dialog)).toEqual([
      ["Lists its resources", "Yes", "Loom can show what this account can read, so you can pick from a list."],
      ["Search", "No", "Loom can search this server for resources by words."],
      ["Revisions", "Yes", "A read names a revision. Without one, Loom tells a change by comparing content."],
      [
        "Change notices for a resource",
        "Yes",
        "The server can tell Loom that a resource changed, so a refresh comes sooner.",
      ],
      ["Change notices for the list", "No", "The server can tell Loom that its list of resources changed."],
      ["A complete list", "Not known", "Nothing in a list promises to be everything this account can read."],
      [
        "Proof that a resource was removed",
        "No",
        "The server gives no proof that a resource is gone. A stored copy is removed only when the server denies the read.",
      ],
      [
        "Per-document permissions",
        "No",
        "Loom cannot read who may see a document on this server, so copies stay with their owner.",
      ],
    ]);
    expect(api.workerCapabilities).toHaveBeenCalledWith("acme", "docs", ACCOUNT, expect.anything());
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a word this dashboard cannot place, or a key the answer lacks, reads as
  // support, or when a key this dashboard does not know gets a row.
  it("an unknown key says not known", async () => {
    const { search: _search, ...rest } = ANSWER;
    api.workerCapabilities.mockResolvedValue({ ...rest, listing: "partial", webhooks: "supported" });
    render(<Harness />);
    const dialog = await panel();
    await within(dialog).findAllByRole("term");
    const words = new Map(rows(dialog).map(([label, word]) => [label, word]));
    expect(words.get("A complete list")).toBe("Not known");
    expect(words.get("Lists its resources")).toBe("Not known");
    expect(words.get("Search")).toBe("Not known");
    expect(words.size).toBe(8);
    expect(dialog).not.toHaveTextContent("webhooks");
  });

  // Fails when a refusal shows a row, or a refused account reads as the source's denial.
  it("a denied answer shows no key", async () => {
    api.workerCapabilities.mockResolvedValue({ ...ANSWER, status: "denied" });
    render(<Harness />);
    const dialog = await panel();
    expect(await within(dialog).findByText("Not available for this account")).toBeInTheDocument();
    expect(within(dialog).queryAllByRole("term")).toHaveLength(0);
    expect(within(dialog).queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("an unsupported answer shows no key", async () => {
    api.workerCapabilities.mockResolvedValue({ ...ANSWER, status: "unsupported" });
    render(<Harness />);
    const dialog = await panel();
    expect(await within(dialog).findByText("This server's answer could not be read.")).toBeInTheDocument();
    expect(within(dialog).queryAllByRole("term")).toHaveLength(0);
    expect(within(dialog).queryByRole("button", { name: "Try again" })).toBeNull();
  });

  // Fails when a status loses its sentence, shows a row, offers a retry that cannot help,
  // offers none where the status says the call may be repeated, or says a busy worker is
  // tried again when only the button asks again.
  it.each([
    ["reconnect", "Needs reconnecting: disconnect, then connect your account again.", false],
    ["unavailable", "The source worker is unavailable", false],
    ["overloaded", "The source worker is busy: try again.", true],
    ["timeout", "The source worker did not answer in time", true],
    // A status a later server sends reads as sent, never as an answer.
    ["quarantined", "quarantined", false],
  ])("each worker status reads its words and a retriable one offers Try again: %s", async (status, words, retry) => {
    api.workerCapabilities.mockResolvedValueOnce({ ...ANSWER, status }).mockResolvedValue(ANSWER);
    render(<Harness />);
    const dialog = await panel();
    expect(await within(dialog).findByText(words)).toBeInTheDocument();
    expect(within(dialog).queryAllByRole("term")).toHaveLength(0);
    if (!retry) {
      expect(within(dialog).queryByRole("button", { name: "Try again" })).toBeNull();
      return;
    }
    await userEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(await within(dialog).findAllByRole("term")).toHaveLength(8);
    expect(api.workerCapabilities).toHaveBeenCalledTimes(2);
  });

  // Fails when a failed request shows a row or nothing, or cannot be asked again.
  it("a failed request shows an error and Try again", async () => {
    api.workerCapabilities
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "no answer" }))
      .mockResolvedValue(ANSWER);
    render(<Harness />);
    const dialog = await panel();
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(within(dialog).queryAllByRole("term")).toHaveLength(0);
    await userEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(await within(dialog).findAllByRole("term")).toHaveLength(8);
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when a server that does not serve the read shows an error banner or a retry.
  it("a server without the operation says so", async () => {
    api.workerCapabilities.mockRejectedValue(new ApiError({ status: 404 }));
    render(<Harness />);
    const dialog = await panel();
    expect(await within(dialog).findByText("This server does not report what it supports.")).toBeInTheDocument();
    expect(within(dialog).queryAllByRole("term")).toHaveLength(0);
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Try again" })).toBeNull();
  });

  // Fails when a second opening shows an answer kept from the first.
  it("the panel asks again each time it opens", async () => {
    api.workerCapabilities.mockResolvedValue(ANSWER);
    render(<Harness />);
    await within(await panel()).findAllByRole("term");
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "Open" }));
    await within(await panel()).findAllByRole("term");
    expect(api.workerCapabilities).toHaveBeenCalledTimes(2);
  });

  // Fails when a closed panel leaves its request running against the worker.
  it("closing the panel aborts the request", async () => {
    let signal: AbortSignal | undefined;
    api.workerCapabilities.mockImplementation((_org, _namespace, _account, opts: { signal?: AbortSignal }) => {
      signal = opts.signal;
      return new Promise(() => {});
    });
    render(<Harness />);
    const dialog = await panel();
    await waitFor(() => expect(signal).toBeDefined());
    // Loading: the title and a busy line, no row.
    expect(within(dialog).getByRole("status")).toBeInTheDocument();
    expect(within(dialog).queryAllByRole("term")).toHaveLength(0);
    expect(signal?.aborted).toBe(false);
    await userEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(signal?.aborted).toBe(true));
  });
});
