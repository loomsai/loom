import { cleanup, render, screen } from "../../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import type { MemoryProposal, ProposalSource } from "../../api";
import { MetaList } from "../../components/ui/Meta";
import { ProposalSourceRow } from "./ProposalSource";

afterEach(cleanup);

const P: MemoryProposal = {
  content_sha256: "a".repeat(64),
  memory_key: "deploy_window",
  memory_id: "m1",
  agent: "claude-code",
  value_preview: "Deploys run on Tuesdays",
  sensitivity: "",
  created_at: "2000-01-01 00:00:00",
  graded_passes: 0,
  graded_fails: 0,
  ready: "",
};

const source = (over: Partial<ProposalSource>): ProposalSource => ({
  source_class: "extracted",
  kind: "conversation",
  refs: [],
  state: "none",
  ...over,
});

/** The Source row's value for `stated`, or null when no row is drawn. */
function row(stated: ProposalSource | null | undefined): HTMLElement | null {
  cleanup();
  render(
    <MetaList>
      <ProposalSourceRow proposal={{ ...P, source: stated }} />
    </MetaList>,
  );
  const term = screen.queryByText("Source", { selector: "dt" });
  return term ? (term.nextElementSibling as HTMLElement) : null;
}

describe("The Source row of a proposal's review", () => {
  // Fails when a kind is drawn as its wire word, a readable source loses its references,
  // or a state is drawn with other words than the ones a reviewer is told.
  it("the review names the source and its state", () => {
    const kinds: Record<string, string> = {
      conversation: "A conversation",
      learning: "A reviewed learning",
      run: "A run",
      contrast: "Two sessions compared",
      document: "An imported document",
      memory: "A memory of another namespace",
      extracted: "Extracted from messages",
      observed: "Captured from tool activity",
      consolidated: "Consolidated from other memories",
      app: "An application's own source",
      other: "Another source",
      // A kind a later server names is not drawn as its wire word.
      newer_kind: "Another source",
    };
    for (const [kind, words] of Object.entries(kinds)) {
      expect(row(source({ kind }))).toHaveTextContent(
        `${words}. Nothing is kept to read.As its writer stated it (extracted)`,
      );
    }
    expect(row(source({ kind: "memory", refs: ["team-a/deploy/window"], state: "readable" }))).toHaveTextContent(
      /^A memory of another namespace: team-a\/deploy\/windowAs its writer/,
    );
    const readable = row(source({ kind: "contrast", refs: ["s-bad", "s-good"], state: "readable" }));
    expect(readable).toHaveTextContent(/^Two sessions compared: s-bad, s-goodAs its writer stated it \(extracted\)$/);
    expect(row(source({ kind: "run", state: "unavailable" }))).toHaveTextContent(
      /^A run\. Cannot be read: it no longer exists, or you may not read it\.As its writer/,
    );
    expect(row(source({ kind: "learning", state: "" }))).toHaveTextContent(
      /^A reviewed learning\. Could not be checked\.As its writer/,
    );
    // No class on the row: the line under it names none.
    expect(row(source({ source_class: "" }))).toHaveTextContent(/As its writer stated it$/);
  });

  // Fails when a proposal with no trace reads as one whose source was removed, or names a kind.
  it("a source that was not recorded reads differently from one that cannot be read", () => {
    const unrecorded = row(source({ kind: "manual", state: "not_recorded", source_class: "asserted" }));
    expect(unrecorded).toHaveTextContent(
      /^Not recorded\. The writer named no source\.As its writer stated it \(asserted\)$/,
    );
    expect(unrecorded).not.toHaveTextContent("Cannot be read");
    const gone = row(source({ state: "unavailable" }));
    expect(gone).toHaveTextContent("Cannot be read: it no longer exists, or you may not read it.");
    expect(gone).not.toHaveTextContent("Not recorded");
  });

  // Fails when a reference is drawn as markup or a link, or a reference the server sent for
  // a state other than `readable` is drawn at all.
  it("a reference is drawn as text", () => {
    const forged = '<a href="https://example.test/x">open</a>';
    const drawn = row(source({ kind: "document", refs: [forged, "docs/b.md"], state: "readable" }));
    expect(drawn?.querySelector("a")).toBeNull();
    expect(drawn?.querySelector(".font-mono")).toHaveTextContent(`${forged}, docs/b.md`);
    expect(row(source({ refs: ["thr-1"], state: "unavailable" }))).not.toHaveTextContent("thr-1");
  });

  // Fails when a server a release behind, which sends no `source`, gets an empty row or a label.
  it("a server that sends no source draws no row", () => {
    expect(row(undefined)).toBeNull();
    expect(row(null)).toBeNull();
  });
});
