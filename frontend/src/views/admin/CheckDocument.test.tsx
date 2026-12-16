import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AuditEntry } from "../../api";
import { listDocumentAudit } from "../../api/auditDocument";
import { ApiError } from "../../lib/errors";
import { ADDRESS_HELP, CheckDocument, FIRST_100, NONE, NOT_YET, REFUSED, type CheckSource } from "./CheckDocument";

vi.mock("../../api/auditDocument", () => ({
  listDocumentAudit: vi.fn(async () => ({ rows: [] })),
}));

const RECORDING: CheckSource[] = [{ name: "board-calls", kind: "recording" }];
const KINDS = { "board-calls": "recording" };

const row = (ts: string, event_type: string, subject: Record<string, unknown>): AuditEntry => ({
  ts,
  event_type,
  actor: "worker:knowledge-source-retention",
  subject: JSON.stringify(subject),
  request_id: "",
});
const removed = (address: string, item_time: string, cause = "store_deleted") =>
  row("2026-12-02T02:00:00Z", "knowledge.document.removed", {
    address_sha256: address,
    item_time,
    item_type: "meeting_transcript",
    cause,
    pass_id: "p_7d1e40b2c9f1",
    source: "board-calls",
  });

function open(sources: CheckSource[] | null = RECORDING) {
  render(
    <CheckDocument open onOpenChange={() => undefined} org="acme" namespace="legal" sources={sources} kinds={KINDS} />,
  );
}

async function checkAddress(value: string) {
  await userEvent.type(screen.getByLabelText("Address or link"), value);
  await userEvent.click(screen.getByRole("button", { name: "Check" }));
}

afterEach(() => {
  cleanup();
  vi.mocked(listDocumentAudit).mockReset();
  vi.mocked(listDocumentAudit).mockResolvedValue({ rows: [] });
});

describe("CheckDocument by address", () => {
  it("prints the newest deletion's sentence, then each row", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [
        row("2026-12-03T14:12:00Z", "knowledge.document.purged", {
          address_sha256: "h1",
          purge_cause: "store_deleted",
          pass_id: "p_9f2c41d07a3e",
        }),
        removed("h1", "2026-11-04T15:00:00"),
      ],
    });
    open();
    expect(screen.getByText(ADDRESS_HELP)).toBeInTheDocument();
    await checkAddress("https://drive.google.com/file/d/1AbC/view?usp=sharing");
    expect(
      await screen.findByText(/^Deleted for good after deletion at Zoom on Dec 3, 2026.*, pass p_9f2c41d07a3e\.$/),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(listDocumentAudit).toHaveBeenCalledWith(
      { org: "acme", namespace: "legal" },
      expect.objectContaining({ document: "https://drive.google.com/file/d/1AbC/view?usp=sharing", limit: 100 }),
    );
  });

  it("words one exclusion call by the list the matched hash is in", async () => {
    const call = {
      ...row("2026-12-03T14:12:00Z", "knowledge.source.exclude", {
        name: "board-calls",
        add: 1,
        remove: 1,
        address_sha256s: ["hX"],
        released_sha256s: ["hY"],
      }),
      actor: "human:ana@acme.com",
    };
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({ rows: [call], document_sha256s: ["hY"] });
    open();
    await checkAddress("https://drive.google.com/file/d/2QrS/view");
    expect(await screen.findByText(/^Let back in on .* by ana@acme\.com\.$/)).toBeInTheDocument();
    // The timeline names the actor as the sentence does.
    expect(screen.getByRole("listitem")).toHaveTextContent(/ · Let back in · ana@acme\.com$/);
  });

  it("says when nothing was recorded", async () => {
    open();
    await checkAddress("https://drive.google.com/file/d/1AbC/view");
    expect(await screen.findByText(NONE)).toBeInTheDocument();
  });

  it("says the server can't check documents yet when it ignored the field", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({ rows: [removed("h1", "")], ignored_args: ["document"] });
    open();
    await checkAddress("docs://contract.pdf");
    expect(await screen.findByText(NOT_YET)).toBeInTheDocument();
    expect(screen.queryByText(/Deleted for good/)).toBeNull();
  });

  it("says only an admin can check when refused", async () => {
    vi.mocked(listDocumentAudit).mockRejectedValueOnce(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "Needs an admin." }),
    );
    open();
    await checkAddress("docs://contract.pdf");
    expect(await screen.findByText(REFUSED)).toBeInTheDocument();
  });

  it("answers a Zoom link with no rows by pointing to the meeting date", async () => {
    open();
    await checkAddress("https://acme.zoom.us/rec/share/abc");
    expect(await screen.findByText(/Zoom links can't be matched to a stored transcript\./)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Check by meeting date" }));
    expect(screen.getByLabelText("Meeting date (UTC)")).toBeInTheDocument();
  });
});

describe("CheckDocument by meeting date", () => {
  it("is offered only with a recording source", () => {
    open([{ name: "eng-chat", kind: "slack" }]);
    expect(screen.queryByRole("button", { name: "Meeting date" })).toBeNull();
    expect(screen.getByLabelText("Address or link")).toBeInTheDocument();
  });

  it("sends the source and the day, and prints a sentence per transcript", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [removed("hA", "2026-11-04T15:00:00", "retention"), removed("hB", "2026-11-04T09:30:00", "retention")],
    });
    open();
    await userEvent.click(screen.getByRole("button", { name: "Meeting date" }));
    await userEvent.type(screen.getByLabelText("Meeting date (UTC)"), "2026-11-04");
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    const headings = await screen.findAllByRole("heading", { level: 3 });
    expect(headings.map((h) => h.textContent)).toEqual([
      "Meeting at Nov 4, 2026, 09:30 UTC",
      "Meeting at Nov 4, 2026, 15:00 UTC",
    ]);
    expect(listDocumentAudit).toHaveBeenCalledWith(
      { org: "acme", namespace: "legal" },
      expect.objectContaining({ document_source: "board-calls", document_day: "2026-11-04" }),
    );
  });

  it("checks the day before asking", async () => {
    open();
    await userEvent.click(screen.getByRole("button", { name: "Meeting date" }));
    await userEvent.type(screen.getByLabelText("Meeting date (UTC)"), "2026-11-4");
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText("Enter the day as YYYY-MM-DD.")).toBeInTheDocument();
    expect(listDocumentAudit).not.toHaveBeenCalled();
  });

  it("says when it shows the first 100 transcripts", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: Array.from({ length: 100 }, (_, i) => removed(`h${i}`, "2026-11-04T15:00:00", "retention")),
    });
    open();
    await userEvent.click(screen.getByRole("button", { name: "Meeting date" }));
    await userEvent.type(screen.getByLabelText("Meeting date (UTC)"), "2026-11-04");
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(screen.getByText(FIRST_100)).toBeInTheDocument());
  });
});
