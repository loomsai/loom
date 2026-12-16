import { cleanup, render, screen, within } from "../../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import type { DocumentFinding, KnowledgeInspection, PostingsState } from "../../api";
import { fmtInt } from "../../lib/format";
import { DocumentInspection } from "./DocumentInspection";

const MODEL = "text-embedding-3-small";

// knowledge.inspect on a namespace with one live document and nothing else to report, as
// server/knowledge/app/inspect.py builds it.
const BASE: KnowledgeInspection = {
  org: "dev",
  namespace: "team",
  computed_at: "2026-11-01T10:00:00",
  documents: {
    live: 1,
    deleted: 0,
    newest_ingested_at: null,
    by_format: [{ name: "markdown", live: 1, deleted: 0 }],
    by_source_scheme: [{ name: "https", live: 1, deleted: 0 }],
    earlier_revisions: 0,
    unnumbered: 0,
    retired_versions: 0,
  },
  chunks: {
    embedder_model: MODEL,
    live: 12,
    searchable: 12,
    unembedded: 0,
    by_model: [{ model: MODEL, live: 12, embedded: 12 }],
  },
  decisions: { definition: "Live decisions that cite a section of a document.", all_documents: null },
  listed: [],
  listed_complete: true,
  findings: [],
  coverage: { rules_run: [], rules_skipped: [], complete: true },
  ingestions: {
    sources: 0,
    without_document: 0,
    replaced: 0,
    pending: 0,
    processing: 0,
    stalled: 0,
    ready: 0,
    partial: 0,
    failed: 0,
    cancelled: 0,
    oldest_open_queued_at: null,
    worker_enabled: true,
    extractor_configured: true,
    without_document_listed: [],
  },
  extraction: { documents: 0, incomplete: 0, lost: [] },
  ingest_findings: [],
  memory_findings: [],
  skipped: [],
};

// The block of a namespace that holds no chunk and no state row (PostingsState's defaults).
const NONE: PostingsState = {
  state: "none",
  chunk_rows: 0,
  rankable_chunks: 0,
  checked_at: null,
  filled_by_last_check: 0,
  orphans_found_by_last_check: 0,
  reset_requested_at: null,
};

// The server's times carry their zone; these are minutes before the test runs.
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

function line(postings: PostingsState | null | undefined, over: Partial<KnowledgeInspection> = {}) {
  cleanup();
  render(<DocumentInspection result={{ ...BASE, ...over, postings }} />);
  return screen.queryByTestId("docs-lexical-index")?.textContent ?? null;
}

afterEach(cleanup);

describe("DocumentInspection", () => {
  it("shows the lexical index line for each state", () => {
    expect(
      line({ ...NONE, state: "complete", chunk_rows: 1_200_000, rankable_chunks: 1_200_000, checked_at: ago(12) }),
    ).toBe("Lexical index: complete, checked 12m ago");
    expect(line({ ...NONE, state: "filling", chunk_rows: 492_000, rankable_chunks: 1_200_000 })).toBe(
      `Lexical index: filling, 41% of ${fmtInt(1_200_000)} chunks`,
    );
    expect(line({ ...NONE, rankable_chunks: 1_200 })).toBe(`Lexical index: not started, ${fmtInt(1_200)} chunks`);
    expect(line(NONE)).toBe("Lexical index: not started, 0 chunks");
  });

  it("never reads a fill as past the whole, nor a started one as 0%", () => {
    // Postings of chunks search no longer ranks (another embedding model) stay counted.
    expect(line({ ...NONE, state: "filling", chunk_rows: 14, rankable_chunks: 12 })).toBe(
      "Lexical index: filling, 100% of 12 chunks",
    );
    expect(line({ ...NONE, state: "filling", chunk_rows: 1, rankable_chunks: 1_200_000 })).toBe(
      `Lexical index: filling, <1% of ${fmtInt(1_200_000)} chunks`,
    );
    expect(line({ ...NONE, state: "filling", chunk_rows: 1, rankable_chunks: 1 })).toBe(
      "Lexical index: filling, 100% of 1 chunk",
    );
    expect(line({ ...NONE, state: "filling" })).toBe("Lexical index: filling, 0 chunks");
  });

  it("says a reset is pending in place of counts the reset is about to delete", () => {
    expect(
      line({
        ...NONE,
        state: "complete",
        chunk_rows: 12,
        rankable_chunks: 12,
        checked_at: ago(50),
        reset_requested_at: ago(3),
      }),
    ).toBe("Lexical index: reset requested 3m ago, its postings are deleted and written again");
  });

  // Fails when the line stops at the state and leaves out what the last check wrote and found.
  it("says what the last check filled and found", () => {
    expect(
      line({
        ...NONE,
        state: "complete",
        chunk_rows: 1_200_000,
        rankable_chunks: 1_200_000,
        checked_at: ago(12),
        filled_by_last_check: 1_500,
        orphans_found_by_last_check: 3,
      }),
    ).toBe(`Lexical index: complete, checked 12m ago. The last check filled ${fmtInt(1_500)} and found 3 orphans.`);
  });

  // Fails when a zero count is printed beside the other, or one orphan reads as several.
  it("says one count alone when the other is zero", () => {
    expect(
      line({
        ...NONE,
        state: "filling",
        chunk_rows: 492_000,
        rankable_chunks: 1_200_000,
        filled_by_last_check: 492_000,
      }),
    ).toBe(`Lexical index: filling, 41% of ${fmtInt(1_200_000)} chunks. The last check filled ${fmtInt(492_000)}.`);
    expect(
      line({
        ...NONE,
        state: "complete",
        chunk_rows: 12,
        rankable_chunks: 12,
        checked_at: ago(12),
        orphans_found_by_last_check: 1,
      }),
    ).toBe("Lexical index: complete, checked 12m ago. The last check found 1 orphan.");
  });

  // Fails when a pending reset shows counts of the postings it is about to delete.
  it("says nothing of the last check while a reset is pending", () => {
    const checked: PostingsState = {
      ...NONE,
      state: "complete",
      chunk_rows: 12,
      rankable_chunks: 12,
      checked_at: ago(50),
      filled_by_last_check: 7,
      orphans_found_by_last_check: 2,
    };
    // The same block says its counts once no reset is pending.
    expect(line(checked)).toBe(
      "Lexical index: complete, checked 50m ago. The last check filled 7 and found 2 orphans.",
    );
    expect(line({ ...checked, reset_requested_at: ago(3) })).toBe(
      "Lexical index: reset requested 3m ago, its postings are deleted and written again",
    );
  });

  it("says a failed read was not read, and shows no line for an answer without the block", () => {
    expect(line(null, { skipped: ["postings: TimeoutError"] })).toBe("Lexical index: not read");
    expect(line(undefined)).toBeNull();
    // Without the server's embedder nothing says which chunks search ranks: one sentence.
    expect(line(null, { chunks: { ...BASE.chunks, embedder_model: "", live: null } })).toBeNull();
  });

  it("counts the ranking finding in chunks and lists no document under it", () => {
    const finding: DocumentFinding = {
      code: "lexical_ranks_from_text",
      kind: "system_state",
      severity: "info",
      rule_version: 1,
      source_op: "knowledge.inspect",
      count: 150_000,
      population: 150_000,
      share: 1,
      sample_limit: 20,
      samples: [],
      samples_complete: false,
      detail: "Lexical search ranks this namespace from chunk text.",
      remedy: "Wait for the worker that fills the postings.",
      refs: ["loom lexical-postings-status --org <org>"],
      exceptions: "",
      uncertainty: "",
      ingested: 0,
      ingested_samples: [],
    };
    render(
      <DocumentInspection
        result={{
          ...BASE,
          findings: [finding],
          postings: { ...NONE, state: "filling", chunk_rows: 30_000, rankable_chunks: 150_000 },
        }}
      />,
    );
    const card = screen.getByRole("listitem", { name: "Lexical search ranks from chunk text" });
    expect(within(card).getByText(`${fmtInt(150_000)} chunks of ${fmtInt(150_000)} (100%)`)).toBeTruthy();
    expect(within(card).queryByText(/more not listed/)).toBeNull();
    expect(screen.getByTestId("docs-lexical-index").textContent).toBe(
      `Lexical index: filling, 20% of ${fmtInt(150_000)} chunks`,
    );
  });

  it("names each place of a document check by document, section and line, apart from the chunks", () => {
    const check = (code: string, over: Partial<DocumentFinding>): DocumentFinding => ({
      code,
      kind: "contract_violation",
      severity: "warning",
      rule_version: 1,
      source_op: "knowledge.inspect",
      count: 1,
      population: 4,
      share: 0.25,
      sample_limit: 20,
      samples: ["guide/intro.md"],
      samples_complete: true,
      detail: "Markdown links to a Loom document that does not exist for you.",
      remedy: "Point the link at the document's current address, or remove it.",
      exceptions: "",
      uncertainty: "",
      ingested: 0,
      ingested_samples: [],
      ...over,
    });
    const links = check("document_link_broken", {
      sections: [
        {
          source_uri: "guide/intro.md",
          section: "Setup",
          detail: "link to `old.md`: no Loom document there",
          line: 12,
        },
      ],
      next_sample_cursor: null,
    });
    const precision = check("anchor_precision_low", {
      kind: "usage_heuristic",
      population: 1,
      share: 1,
      samples: [],
      repositories: [
        {
          repo: "a1b2c3d4e5",
          dimension: "channel",
          value: "automatic",
          precision: 0.2,
          closed: 40,
          remedy: "Turn automatic anchors down for this repository.",
        },
      ],
    });
    render(
      <DocumentInspection
        result={{
          ...BASE,
          findings: [links, precision],
          coverage: { rules_run: ["document_link_broken", "anchor_precision_low"], rules_skipped: [], complete: true },
          anchors: {
            anchored_documents: 2,
            anchors: [
              { state: "fresh", channel: "frontmatter", anchors: 5, tracking: 5 },
              { state: "missing", channel: "inline", anchors: 1, tracking: 1 },
            ],
            open_marks: 1,
            open_marks_by_state: { "code.missing": 1 },
          },
        }}
      />,
    );
    const section = screen.getByRole("region", { name: "Anchors and links" });
    expect(within(section).getByTestId("docs-anchors").textContent).toBe("6 anchors in 2 documents · open marks: 1");
    const card = within(section).getByRole("listitem", { name: "Broken document links" });
    const places = within(card).getByRole("list", { name: "Places of Broken document links" });
    expect(places.textContent).toBe("guide/intro.md › Setup:12 · link to `old.md`: no Loom document there");
    const low = within(section).getByRole("listitem", { name: "Low flag precision" });
    expect(within(low).getByText("1 repository of 1 (100%)")).toBeTruthy();
    expect(within(low).getByRole("list", { name: "Repositories of Low flag precision" }).textContent).toBe(
      "a1b2c3d4e5: automatic 20% of 40 · Turn automatic anchors down for this repository.",
    );
    // The chunk section lists none of them.
    const chunks = screen.getByRole("region", { name: "Live chunks" });
    expect(within(chunks).queryByRole("listitem", { name: "Broken document links" })).toBeNull();
  });
});
